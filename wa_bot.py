#!/usr/bin/env python3
"""WhatsApp -> Google Photos upload assistant.

Forward any photo or video to this bot and it uploads it straight into
your Google Photos library (via the Photos Library API, appendonly scope).

One-time setup (Meta side):
  1. developers.facebook.com -> create an app -> add the WhatsApp product
  2. Use Meta's free test phone number; add your own WhatsApp number as a
     recipient (Meta sends you a code on WhatsApp to confirm)
  3. Permanent token (system user, whatsapp_business_messaging) + Phone number ID
  4. Webhook: callback URL = https://<your-public-url>/webhook,
     verify token from config.json, subscribe to the "messages" field.
     No public URL? Use the Apps Script relay in relay/ instead
     (see README) - the bot polls it, no tunnel needed
  5. WA_TOKEN / WA_PHONE_NUMBER_ID env (or config.json), then message the
     test number "hi"

One-time setup (Google side):
  1. Google Cloud project with the Photos Library API enabled + OAuth
     Desktop client -> client_id / client_secret into gphotos_creds.json
  2. Message the bot "connect" -> open the link, approve, send back the code
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, request

import gphotos

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
PID_PATH = os.path.join(BASE, "wa_bot.pid")
LOG_PATH = os.path.join(BASE, "wa_bot.log")

MAX_FILE_BYTES = 200 * 1024 * 1024  # Google Photos API per-file limit

ZIP_MIMES = {"application/zip", "application/x-zip-compressed",
             "multipart/x-zip"}
MAX_ZIP_ENTRIES = 100        # at most 100 files per zip
MAX_ZIP_TOTAL_BYTES = 500 * 1024 * 1024  # at most 500 MB unpacked
GRAPH = "https://graph.facebook.com/v21.0"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("waphotosbot")

app = Flask(__name__)

PHOTOS = gphotos.GPhotos()


# ---------------------------------------------------------------- config
def load_config() -> dict:
    cfg = {
        "verify_token": "",
        "wa_token": "",
        "phone_number_id": "",
        "owner_wa_id": None,
        "relay_url": "",
        "relay_secret": "",
        "webhook_ws_url": "",
    }
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if not cfg.get("verify_token"):
        cfg["verify_token"] = secrets.token_urlsafe(24)
    if not cfg.get("relay_secret"):
        cfg["relay_secret"] = secrets.token_urlsafe(24)
    for env_key, cfg_key in (
        ("WA_VERIFY_TOKEN", "verify_token"),
        ("WA_TOKEN", "wa_token"),
        ("WA_PHONE_NUMBER_ID", "phone_number_id"),
    ):
        if os.environ.get(env_key, "").strip():
            cfg[cfg_key] = os.environ[env_key].strip()
    return cfg


def save_config(cfg: dict) -> None:
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


_CONFIG_EXISTED = os.path.exists(CONFIG_PATH)
CFG = load_config()
if not _CONFIG_EXISTED:
    # First run only: persist the generated verify_token / relay_secret so
    # the webhook and the relay keep working across restarts. Never save
    # on later starts — an unconditional save here once persisted a test
    # process's in-memory values over the live token (2026-11-29).
    save_config(CFG)

def require_owner(frm: str) -> bool:
    owner = CFG.get("owner_wa_id")
    if not owner:
        CFG["owner_wa_id"] = frm
        save_config(CFG)
        return True
    return frm == owner


# Dedup: Meta retries a webhook delivery when the relay is slow, so the
# same message can arrive several times carrying the same id (wamid).
# Reply once only; a redelivery within 10 minutes is skipped.
_SEEN_MSG_IDS: dict[str, float] = {}
_SEEN_TTL_SECS = 600
_SEEN_MAX = 1000


def _already_seen(msg_id: str) -> bool:
    now = time.monotonic()
    if msg_id in _SEEN_MSG_IDS and now - _SEEN_MSG_IDS[msg_id] < _SEEN_TTL_SECS:
        return True
    _SEEN_MSG_IDS[msg_id] = now
    if len(_SEEN_MSG_IDS) > _SEEN_MAX:
        cutoff = now - _SEEN_TTL_SECS
        for k in [k for k, v in _SEEN_MSG_IDS.items() if v < cutoff]:
            del _SEEN_MSG_IDS[k]
    return False


# ---------------------------------------------------------------- WhatsApp API
# One shared connection (keep-alive) for all Meta calls and relay polls —
# a fresh TLS handshake on every request was costing ~0.3-0.5s each.
_SESSION = requests.Session()


def _headers() -> dict:
    return {"Authorization": f"Bearer {CFG['wa_token']}"}


def wa_post(payload: dict) -> dict:
    r = _SESSION.post(
        f"{GRAPH}/{CFG['phone_number_id']}/messages",
        headers={**_headers(), "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    if r.status_code >= 400:
        log.warning("wa send failed %s: %s", r.status_code, r.text[:300])
    return r.json() if r.text else {}


def send_text(to: str, body: str, reply_to: str | None = None) -> dict:
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": body[:4000], "preview_url": False},
    }
    if reply_to:
        # Quote-reply to a specific message (used to flag the exact
        # ignored item so the user can re-forward just that one).
        payload["context"] = {"message_id": reply_to}
    return wa_post(payload)


# Buttons under every reply. "Menu" is always first; the other two match
# the last command (e.g. Undo after an entry, Spend after a balance).
REPLY_BUTTONS = {}


def send_reply(to: str, body: str, buttons: list | None = None,
               reply_to: str | None = None) -> dict:
    """Send a reply with up to 3 quick buttons under it. Falls back to
    plain text when the body is too long for an interactive message
    (1024 chars) or no buttons are given. Returns the wa_post result,
    so callers can check whether the send was accepted."""
    if buttons and len(body) <= 1024:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {"buttons": [
                    {"type": "reply",
                     "reply": {"id": bid, "title": title}}
                    for bid, title in buttons[:3]]},
            },
        }
        if reply_to:
            payload["context"] = {"message_id": reply_to}
        return wa_post(payload)
    return send_text(to, body, reply_to=reply_to)


def mark_read(msg_id: str) -> None:
    try:
        wa_post({
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": msg_id,
        })
    except Exception:
        pass


def mark_read_async(msg_id: str) -> None:
    """Fire-and-forget read receipt: the ~1s API call must not sit on the
    reply's critical path (the reply is what the user is waiting for)."""
    t = threading.Thread(target=mark_read, args=(msg_id,), daemon=True)
    t.start()


def download_media(media_id: str) -> tuple[bytes | None, str | None]:
    r = _SESSION.get(f"{GRAPH}/{media_id}", headers=_headers(), timeout=30)
    if r.status_code >= 400:
        log.warning("media info failed %s: %s", r.status_code, r.text[:200])
        return None, None
    info = r.json()
    url, mime = info.get("url"), info.get("mime_type", "application/octet-stream")
    if not url:
        return None, None
    d = _SESSION.get(url, headers=_headers(), timeout=120)
    if d.status_code >= 400:
        return None, None
    return d.content, mime


# ---------------------------------------------------------------- upload flow
HELP_TEXT = (
    "📸 *WhatsApp → Google Photos*\n\n"
    "Just forward me any photo or video and I'll upload it straight to "
    "your Google Photos library.\n\n"
    "Commands:\n"
    "• *hi* - pair this bot with your number\n"
    "• *connect* - link your Google Photos account\n"
    "• *status* - show connection status\n"
    "• *help* - this message\n\n"
    "Captions you add become the photo's description in Google Photos.\n"
    "You can also send a zip of photos/videos and I'll unpack and upload "
    "them."
)

PHOTO_MIMES = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/heic": "heic", "image/heif": "heif", "image/gif": "gif",
    "image/bmp": "bmp", "image/tiff": "tiff",
}
VIDEO_MIMES = {
    "video/mp4": "mp4", "video/quicktime": "mov", "video/3gpp": "3gp",
    "video/3gpp2": "3g2", "video/webm": "webm", "video/mpeg": "mpg",
    "video/x-msvideo": "avi", "video/x-matroska": "mkv",
}


def ext_for(mime: str, filename: str = "") -> str | None:
    # Only photo/video mimes are acceptable, regardless of filename.
    if mime not in PHOTO_MIMES and mime not in VIDEO_MIMES:
        return None
    if "." in (filename or ""):
        ext = filename.rsplit(".", 1)[-1].lower()
        if 1 <= len(ext) <= 5 and ext.isalnum():
            return ext
    return PHOTO_MIMES.get(mime) or VIDEO_MIMES.get(mime)


IST = timezone(timedelta(hours=5, minutes=30))


def photo_taken_dt(msg: dict) -> datetime:
    """Best-effort capture time: the WhatsApp message timestamp, in IST."""
    try:
        ts = int(msg.get("timestamp") or 0)
        if ts > 0:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST)
    except (TypeError, ValueError):
        pass
    return datetime.now(IST)


def exif_original_time(data: bytes):
    """True capture date from a JPEG's EXIF, if it has one.

    Only files sent as files keep EXIF (WhatsApp strips it from photos
    sent as photos). Returns an IST-aware datetime, or None."""
    if data[:2] != b"\xff\xd8":
        return None
    try:
        import piexif
        exif_dict = piexif.load(data)
        stamp = exif_dict.get("Exif", {}).get(piexif.ExifIFD.DateTimeOriginal)
        if not stamp:
            return None
        if isinstance(stamp, bytes):
            stamp = stamp.decode("ascii", errors="ignore")
        taken = datetime.strptime(stamp.strip(), "%Y:%m:%d %H:%M:%S")
        offset = exif_dict.get("Exif", {}).get(piexif.ExifIFD.OffsetTimeOriginal)
        if offset:
            if isinstance(offset, bytes):
                offset = offset.decode("ascii", errors="ignore")
            sign = 1 if offset.strip().startswith("+") else -1
            hh, mm = offset.strip()[1:].split(":")
            tz = timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))
            return taken.replace(tzinfo=tz).astimezone(IST)
        return taken.replace(tzinfo=IST)
    except Exception:
        return None


def mvhd_creation_time(data: bytes):
    """True capture date from an MP4's mvhd creation time, if it has one.

    Phone videos carry their recording date here, and files sent as files
    keep their bytes intact. Returns an IST-aware datetime, or None when
    the box is missing or the time is empty or implausible."""
    if data[:8][4:8] != b"ftyp":
        return None
    try:
        import struct

        def find_box(buf, typ, start=0, end=None):
            end = len(buf) if end is None else end
            i = start
            while i + 8 <= end:
                size = struct.unpack(">I", buf[i:i + 4])[0]
                if size == 0:
                    size = end - i
                if size < 8:
                    break
                if bytes(buf[i + 4:i + 8]) == typ:
                    return i, i + size
                i += size
            return None

        moov = find_box(data, b"moov")
        if not moov:
            return None
        mvhd = find_box(data, b"mvhd", moov[0] + 8, moov[1])
        if not mvhd:
            return None
        mstart = mvhd[0]
        version = data[mstart + 8]
        if version == 1:
            ts = struct.unpack(">Q", data[mstart + 12:mstart + 20])[0]
        else:
            ts = struct.unpack(">I", data[mstart + 12:mstart + 16])[0]
        if ts <= 0:
            return None
        taken = datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ts)
        now = datetime.now(timezone.utc)
        if taken.year < 1990 or taken > now + timedelta(days=1):
            return None
        return taken.astimezone(IST)
    except Exception:
        return None


def filename_date(filename: str):
    """Capture date from a phone-style filename, if it carries one.

    Covers VID_20230528_093343, IMG_20230528_093343, 2023-05-28 09.33.43
    and plain 20230528. Returns an IST-aware datetime, or None."""
    import re
    if not filename:
        return None
    m = re.search(r"(\d{4})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})", filename)
    if m:
        y, mo, d, hh, mm, ss = (int(g) for g in m.groups())
    else:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})[.:](\d{2})[.:](\d{2})",
                      filename)
        if m:
            y, mo, d, hh, mm, ss = (int(g) for g in m.groups())
        else:
            m = re.search(r"(\d{4})(\d{2})(\d{2})", filename)
            if not m:
                m = re.search(r"(\d{4})-(\d{2})-(\d{2})", filename)
                if not m:
                    return None
            y, mo, d = (int(g) for g in m.groups())
            hh, mm, ss = 0, 0, 0
    try:
        taken = datetime(y, mo, d, hh, mm, ss, tzinfo=IST)
    except ValueError:
        return None
    now = datetime.now(IST)
    if taken.year < 1990 or taken > now + timedelta(days=1):
        return None
    return taken


def media_taken_dt(msg: dict, data: bytes, filename: str):
    """Capture date for an upload, best source first.

    WhatsApp sends no forwarded-from date (unlike Telegram), so the
    original date can only come from inside the file itself:
      1. EXIF DateTimeOriginal (photo) / mvhd creation time (video),
         which survive only when the file was sent as a document;
      2. a date in the filename (IMG_20230528_..., VID_...);
      3. the WhatsApp message timestamp (arrival time).
    Returns (taken, source) with source "exif", "mvhd", "filename" or "msg"."""
    taken = exif_original_time(data)
    if taken is not None:
        return taken, "exif"
    taken = mvhd_creation_time(data)
    if taken is not None:
        return taken, "mvhd"
    taken = filename_date(filename)
    if taken is not None:
        return taken, "filename"
    return photo_taken_dt(msg), "msg"


def stamp_exif_ist(data: bytes, taken: datetime) -> bytes:
    """Write IST capture time into a JPEG's EXIF so Google Photos shows the
    right local date/time (WhatsApp strips EXIF and API uploads otherwise
    display raw UTC). Returns original bytes on any failure."""
    if data[:2] != b"\xff\xd8":
        return data
    try:
        import io
        import piexif
        stamp = taken.strftime("%Y:%m:%d %H:%M:%S")
        try:
            exif_dict = piexif.load(data)
        except Exception:
            exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
        exif_ifd = exif_dict.get("Exif", {})
        exif_ifd[piexif.ExifIFD.DateTimeOriginal] = stamp
        exif_ifd[piexif.ExifIFD.DateTimeDigitized] = stamp
        exif_ifd[piexif.ExifIFD.OffsetTimeOriginal] = "+05:30"
        exif_ifd[piexif.ExifIFD.OffsetTimeDigitized] = "+05:30"
        exif_dict["Exif"] = exif_ifd
        zeroth = exif_dict.get("0th", {})
        zeroth[piexif.ImageIFD.DateTime] = stamp
        exif_dict["0th"] = zeroth
        buf = io.BytesIO()
        piexif.insert(piexif.dump(exif_dict), data, buf)
        return buf.getvalue()
    except Exception:
        log.warning("exif stamp failed, uploading as-is")
        return data


def stamp_mp4_ist(data: bytes, taken: datetime) -> bytes:
    """Write IST wall-clock into an MP4's mvhd creation/modification times.
    Google Photos displays API-uploaded items' stored timestamp literally
    (observed: upload-time UTC shown as-is), so we store the IST wall time
    as Mac-epoch seconds. Returns original bytes on any failure."""
    if data[:8][4:8] != b"ftyp":
        return data
    try:
        import struct

        def find_box(buf, typ, start=0, end=None):
            end = len(buf) if end is None else end
            i = start
            while i + 8 <= end:
                size = struct.unpack(">I", buf[i:i + 4])[0]
                if size == 0:
                    size = end - i
                if size < 8:
                    break
                if bytes(buf[i + 4:i + 8]) == typ:
                    return i, i + size
                i += size
            return None

        out = bytearray(data)
        moov = find_box(out, b"moov")
        if not moov:
            return data
        mvhd = find_box(out, b"mvhd", moov[0] + 8, moov[1])
        if not mvhd:
            return data
        mstart = mvhd[0]
        version = out[mstart + 8]
        wall = taken.replace(tzinfo=None)  # IST wall clock, stored as-is
        ts = int((wall - datetime(1904, 1, 1)).total_seconds())
        if ts < 0:
            return data
        if version == 1:
            struct.pack_into(">Q", out, mstart + 12, ts)
            struct.pack_into(">Q", out, mstart + 20, ts)
        else:
            struct.pack_into(">I", out, mstart + 12, ts & 0xFFFFFFFF)
            struct.pack_into(">I", out, mstart + 16, ts & 0xFFFFFFFF)
        return bytes(out)
    except Exception:
        log.warning("mp4 stamp failed, uploading as-is")
        return data


def media_summary(results: list[dict]) -> str:
    """One confirmation message for a batch of media results.

    Counts uploaded photos, videos and skipped files separately.
    """
    uploaded_photos = sum(1 for r in results
                          if r["status"] == "uploaded" and r["kind"] == "photo")
    uploaded_videos = sum(1 for r in results
                          if r["status"] == "uploaded" and r["kind"] == "video")
    skipped = [r for r in results if r["status"] == "skipped"]
    failed = [r for r in results if r["status"] == "failed"]
    unreadable = [r for r in results if r["status"] == "unreadable"]
    not_linked = any(r["status"] == "not_linked" for r in results)

    if not_linked and not uploaded_photos and not uploaded_videos:
        return ("🔌 Google Photos isn't linked yet. Send *connect* and "
                "I'll walk you through the one-time setup.")

    lines = []
    parts = []
    if uploaded_photos:
        parts.append(f"{uploaded_photos} photo"
                     + ("s" if uploaded_photos != 1 else ""))
    if uploaded_videos:
        parts.append(f"{uploaded_videos} video"
                     + ("s" if uploaded_videos != 1 else ""))
    if parts:
        lines.append("✅ Uploaded to Google Photos: " + ", ".join(parts))
    if skipped:
        lines.append(f"⏭️ Skipped: {len(skipped)} file"
                     + ("s" if len(skipped) != 1 else "")
                     + " (not a photo/video)")
    if unreadable:
        nums = ", ".join(f"#{r.get('seq', '?')}" for r in unreadable)
        word = "Items" if len(unreadable) != 1 else "Item"
        lines.append(f"⚠️ {word} {nums} couldn't be read "
                     "(WhatsApp didn't send the content)")
    if failed:
        if len(failed) == 1 and not parts and not skipped:
            return "❌ " + (failed[0].get("error") or "Upload failed.")
        lines.append(f"❌ Failed: {len(failed)} file"
                     + ("s" if len(failed) != 1 else ""))
        err = failed[0].get("error")
        if err:
            lines.append(f"   {err}")
    return "\n".join(lines)


# ---------------------------------------------------------------- batched confirmations
# Meta delivers each forwarded item as its own webhook payload, so a batch
# the user sends in one go arrives as many separate payloads. Confirmations
# are therefore batched: results accumulate per sender and one summary
# message goes out after a quiet period (or when the relay poller sees an
# empty queue and the buffer is stale). This keeps "20 photos in one go"
# to a single "20 photos" message.
MEDIA_FLUSH_QUIET_SECS = 15   # poller flushes buffers quieter than this
MEDIA_FLUSH_MAX_SECS = 45     # backstop: never hold a summary longer

_media_lock = threading.Lock()
_media_pending: dict[str, dict] = {}  # frm -> {"results", "last_add", "timer"}


def queue_media_result(frm: str, result: dict) -> int:
    """Queue one media result for the sender's batch. Returns the item's
    1-based position in the batch, so an unreadable item can be
    identified by number (WhatsApp renders a quote on an album item as
    the whole album, so the quote alone can't pinpoint the file)."""
    with _media_lock:
        buf = _media_pending.get(frm)
        if buf is None:
            buf = {"results": [], "last_add": 0.0, "timer": None}
            _media_pending[frm] = buf
        buf["results"].append(result)
        seq = len(buf["results"])
        result["seq"] = seq
        buf["last_add"] = time.time()
        if buf["timer"] is not None:
            buf["timer"].cancel()
        t = threading.Timer(MEDIA_FLUSH_MAX_SECS,
                            lambda: flush_media_results(frm))
        t.daemon = True
        t.start()
        buf["timer"] = t
        return seq


def flush_media_results(frm: str) -> None:
    with _media_lock:
        buf = _media_pending.pop(frm, None)
        if not buf or not buf["results"]:
            return
        if buf["timer"] is not None:
            buf["timer"].cancel()
        results = buf["results"]
    summary = media_summary(results)
    if summary:
        send_reply(frm, summary)


def flush_stale_media() -> None:
    """Flush buffers that have been quiet for a while (called by the relay
    poller when a poll cycle completes)."""
    now = time.time()
    stale = []
    with _media_lock:
        for frm, buf in _media_pending.items():
            if buf["results"] and now - buf["last_add"] >= MEDIA_FLUSH_QUIET_SECS:
                stale.append(frm)
    for frm in stale:
        flush_media_results(frm)


def sniff_mime(data: bytes) -> str:
    """Mime type from magic bytes, for zip entries with no usable
    extension."""
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:8][4:8] == b"ftyp":
        return "video/mp4"
    return ""


def upload_item(msg: dict, data: bytes, filename: str, mime: str,
                caption: str) -> dict:
    """Upload one photo/video's bytes to Google Photos. Returns a result
    dict (kind/status/filename/caption/error) for the batch summary."""
    ext = ext_for(mime or "", filename)
    if ext is None:
        return {"kind": "file", "status": "skipped",
                "filename": filename, "caption": caption,
                "error": "Not a photo/video Google Photos accepts "
                         f"(got {mime or 'unknown type'})."}
    kind = "photo" if mime in PHOTO_MIMES else "video"

    taken, date_source = media_taken_dt(msg, data, filename)
    log.info("date kind=%s source=%s taken=%s filename=%s", kind, date_source,
             taken.strftime("%Y-%m-%d %H:%M"), filename)
    if kind == "photo":
        data = stamp_exif_ist(data, taken)
    else:
        data = stamp_mp4_ist(data, taken)

    stamp = taken.strftime("%Y%m%d-%H%M%S")
    if not filename:
        filename = f"whatsapp-{stamp}.{ext}"
    mime = mime or "application/octet-stream"

    try:
        item = PHOTOS.upload_media(data, filename, mime, description=caption)
        mid = item.get("id", "")
        log.info("uploaded %s -> gphotos id=%s (%d bytes)", filename, mid, len(data))
        return {"kind": kind, "status": "uploaded",
                "filename": filename, "caption": caption}
    except gphotos.NotConnected:
        return {"kind": kind, "status": "not_linked",
                "filename": filename, "caption": caption}
    except gphotos.GPhotosError as e:
        log.warning("upload failed: %s", e)
        return {"kind": kind, "status": "failed",
                "filename": filename, "caption": caption,
                "error": f"Upload failed: {e}"}


def process_zip(msg: dict, data: bytes, filename: str,
                caption: str) -> list:
    """Unpack a zip and upload every photo/video inside it. Returns one
    result dict per entry; entries that aren't photos/videos count as
    skipped. The zip itself only counts once when it holds nothing."""
    import io
    import mimetypes
    import zipfile
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [{"kind": "file", "status": "failed",
                 "filename": filename, "caption": caption,
                 "error": "Couldn't open that zip file."}]
    entries = [info for info in zf.infolist()
               if not info.is_dir() and not info.filename.endswith("/")]
    total = sum(info.file_size for info in entries)
    if len(entries) > MAX_ZIP_ENTRIES or total > MAX_ZIP_TOTAL_BYTES:
        return [{"kind": "file", "status": "failed",
                 "filename": filename, "caption": caption,
                 "error": f"Zip too big (max {MAX_ZIP_ENTRIES} files, "
                          f"{MAX_ZIP_TOTAL_BYTES // (1024 * 1024)} MB unpacked)."}]
    if not entries:
        return [{"kind": "file", "status": "skipped",
                 "filename": filename, "caption": caption}]
    results = []
    for info in entries:
        # basenames only: no directories, no path traversal, nothing
        # written to disk
        name = info.filename.rsplit("/", 1)[-1]
        if not name or name.startswith("."):
            continue
        try:
            entry_data = zf.read(info)
        except Exception as e:
            log.warning("zip entry unreadable %s: %s", info.filename, e)
            results.append({"kind": "file", "status": "failed",
                            "filename": name, "caption": caption,
                            "error": "Couldn't read that file inside the zip."})
            continue
        mime = (mimetypes.guess_type(name)[0] or "") or sniff_mime(entry_data)
        # entries keep their original filenames, so the date logic reads
        # EXIF/mvhd/filename dates from each file as usual, falling back
        # to the zip message's timestamp
        results.append(upload_item(msg, entry_data, name, mime, caption))
    return results


def handle_media(to: str, msg: dict) -> list:
    """Process one media message. Sends nothing; returns a list of result
    dicts (one per file — a zip unpacks to one per entry) with kind
    (photo/video/file), status (uploaded/failed/skipped/not_linked),
    filename, caption and error. The caller queues each result and sends
    one summary message per batch."""
    mtype = msg.get("type")
    media = msg.get(mtype, {}) if mtype in ("image", "video", "document") else {}
    media_id = media.get("id")
    caption = (media.get("caption") or "").strip()
    filename = media.get("filename") or ""
    kind = {"image": "photo", "video": "video"}.get(mtype, "file")

    if not PHOTOS.connected:
        return [{"kind": kind, "status": "not_linked",
                 "filename": filename, "caption": caption}]
    if not media_id:
        return [{"kind": kind, "status": "failed",
                 "filename": filename, "caption": caption,
                 "error": "Couldn't read that message - try forwarding it again."}]

    data, mime = download_media(media_id)
    if data is None:
        return [{"kind": kind, "status": "failed",
                 "filename": filename, "caption": caption,
                 "error": "Couldn't download that file from WhatsApp. Try again."}]
    if len(data) > MAX_FILE_BYTES:
        return [{"kind": kind, "status": "failed",
                 "filename": filename, "caption": caption,
                 "error": "File too large for Google Photos (max 200 MB)."}]

    if mtype == "document" and ((mime or "") in ZIP_MIMES
                                or filename.lower().endswith(".zip")):
        return process_zip(msg, data, filename, caption)
    return [upload_item(msg, data, filename, mime, caption)]


def handle_text(to: str, text: str) -> None:
    def reply(_to: str, body: str) -> dict:
        return send_reply(_to, body)

    low = text.strip().lower()
    first, _, rest = low.partition(" ")

    if low in ("hi", "hello", "hey", "start"):
        reply(
            to,
            "👋 Hi! I'm your Google Photos upload assistant.\n\n"
            "Forward me any photo or video and I'll upload it to your "
            "Google Photos library.\n\n" + HELP_TEXT,
        )
        if not PHOTOS.connected:
            reply(to, "One thing first: send *connect* to link your "
                           "Google Photos account (one-time setup).")
        return
    if low == "help":
        reply(to, HELP_TEXT)
        return
    if low == "status":
        if PHOTOS.connected:
            reply(to, "✅ Google Photos is linked and ready. Forward me a "
                           "photo or video anytime.")
        else:
            reply(to, "🔌 Google Photos is not linked yet. Send *connect* "
                           "to set it up.")
        return
    if low == "connect":
        creds = PHOTOS.load() or {}
        if not creds.get("client_id"):
            reply(to, "🔧 I'm still waiting on the Google Cloud project setup "
                           "on my end - I'll tell you as soon as it's ready.")
            return
        if PHOTOS.connected:
            reply(to, "✅ Already connected to Google Photos.")
            return
        url = gphotos.build_auth_url(creds["client_id"])
        reply(to,
                  "🔗 Open this link on your phone and approve with the Google "
                  "account whose Photos you use:\n\n" + url +
                  "\n\nAfter you approve, the browser will show a "
                  "\"can't connect\" page - that's expected. Copy the link "
                  "from the address bar and send it back to me here "
                  "(or send *code* followed by the code).")
        return
    code_raw = None
    if first == "code" and rest.strip():
        code_raw = rest.strip()
    elif low.startswith("http") and "code=" in low:
        code_raw = low.strip()
    if code_raw:
        creds = PHOTOS.load() or {}
        if not creds.get("client_id") or not creds.get("client_secret"):
            reply(to, "🔧 Google client isn't configured on my end yet.")
            return
        code = gphotos.extract_code(code_raw)
        try:
            tok = gphotos.exchange_code(creds["client_id"], creds["client_secret"],
                                        code)
        except gphotos.GPhotosError as e:
            reply(to, f"❌ That code didn't work: {e}\nTry *connect* again.")
            return
        if not tok.get("refresh_token"):
            reply(to, "❌ Google didn't return a refresh token. Send *connect* "
                           "again and make sure to approve fully.")
            return
        creds.update({
            "refresh_token": tok["refresh_token"],
            "access_token": tok.get("access_token"),
            "expiry": time.time() + int(tok.get("expires_in", 3600)),
        })
        PHOTOS.save(creds)
        log.info("google photos connected (refresh token stored)")
        reply(to, "✅ Google Photos linked! Forward me a photo or video "
                       "and I'll upload it.")
        return

    reply(to, "📸 Forward me a photo or video and I'll upload it to Google "
                  "Photos. Send *help* for commands.")


# ---------------------------------------------------------------- webhook
def iter_messages(payload: dict):
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                frm = msg.get("from")
                if frm:
                    yield frm, msg


def process_payload(payload: dict) -> None:
    """Handle one Meta webhook payload (from Flask route or relay poller).

    Media results are queued per sender and confirmed with one summary
    message per batch (see queue_media_result); text commands still
    reply immediately.
    """
    for frm, msg in iter_messages(payload):
        try:
            if not require_owner(frm):
                send_text(frm, "⛔ This bot belongs to someone else.")
                continue
            msg_id = msg.get("id", "")
            if msg_id and _already_seen(msg_id):
                log.info("duplicate delivery %s skipped", msg_id)
                continue
            if msg_id:
                mark_read_async(msg_id)
            mtype = msg.get("type")
            if mtype == "text":
                body = msg.get("text", {}).get("body", "")
                handle_text(frm, body)
            elif mtype in ("image", "video", "document"):
                try:
                    results = handle_media(frm, msg)
                except Exception:
                    log.exception("failed handling media from %s", frm)
                    results = [{"kind": "file", "status": "failed",
                                "filename": "", "caption": "",
                                "error": "Upload failed: unexpected error."}]
                for res in results:
                    queue_media_result(frm, res)
            elif mtype == "unsupported":
                # Meta delivers one "unsupported" message of type "album"
                # per album the user sends. That is the album wrapper,
                # not a failed item: counting it as unreadable (and
                # quote-replying to it) was wrong - the quote showed the
                # whole album, and the count was inflated. Only
                # non-album unsupported messages are real unreadable
                # items.
                raw_type = (msg.get("unsupported") or {}).get("type")
                if raw_type == "album":
                    log.info("ignoring album container message from %s", frm)
                    continue
                log.info("unsupported message from %s: %s", frm, json.dumps(msg))
                seq = queue_media_result(
                    frm, {"kind": "file", "status": "unreadable",
                          "filename": "", "caption": ""})
                send_reply(frm, f"⚠️ Item #{seq} in this batch couldn't be read "
                                "— WhatsApp didn't send its content. Please "
                                "forward it again or send it fresh.",
                           reply_to=msg_id or None)
            else:
                # Unknown types (stickers, reactions, ...): stay silent,
                # the user only wants one confirmation per batch.
                log.info("ignoring message type %s from %s", mtype, frm)
        except Exception:
            log.exception("failed handling message from %s", frm)


@app.get("/webhook")
def webhook_verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == CFG.get("verify_token"):
        log.info("webhook verified")
        return Response(challenge, status=200, mimetype="text/plain")
    log.warning("webhook verify failed")
    return Response("forbidden", status=403)


@app.post("/webhook")
def webhook_receive():
    payload = request.get_json(force=True, silent=True) or {}
    process_payload(payload)
    return Response("ok", status=200)


# ---------------------------------------------------------------- direct webhook (WebSocket push)
# When webhook_ws_url is set in config (wss://<worker>/ws), a thread holds
# a WebSocket to the Cloudflare Worker and feeds pushed payloads straight
# into process_payload — no relay polling wait. The relay poller keeps
# running as a fallback; the message-id dedup answers each message once.
def webhook_ws_client() -> None:
    url = (CFG.get("webhook_ws_url") or "").strip()
    if not url:
        return
    import websocket  # websocket-client
    log.info("webhook ws client started (%s)", url[:60])
    backoff = 1.0
    while True:
        ws = None
        try:
            ws = websocket.create_connection(url, timeout=30)
            log.info("webhook ws connected")
            backoff = 1.0
            while True:
                msg = ws.recv()
                if not msg:
                    break
                try:
                    process_payload(json.loads(msg))
                except Exception:
                    log.exception("bad ws payload")
        except Exception as e:
            log.warning("webhook ws failed: %s", e)
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        time.sleep(min(backoff, 30))
        backoff *= 2


# ---------------------------------------------------------------- relay poller
# When a direct public webhook URL isn't available (no tunnel), Meta posts to
# a Google Apps Script relay (see relay/Code.gs.template) and this thread
# polls it every POLL_INTERVAL seconds and feeds payloads to process_payload.
POLL_INTERVAL = 1


def relay_poller() -> None:
    url = CFG.get("relay_url", "").strip()
    secret = CFG.get("relay_secret", "").strip()
    if not url or not secret:
        return
    log.info("relay poller started (%s)", url[:60])
    seen_warn = False
    while True:
        try:
            r = _SESSION.get(url, params={"action": "poll", "key": secret},
                             timeout=30)
            if r.status_code == 200:
                items = r.json() if r.text else []
                for item in items:
                    try:
                        process_payload(json.loads(item.get("body", "{}")))
                    except Exception:
                        log.exception("bad relay item")
                seen_warn = False
            elif not seen_warn:
                log.warning("relay poll HTTP %s", r.status_code)
                seen_warn = True
        except Exception as e:
            if not seen_warn:
                log.warning("relay poll failed: %s", e)
                seen_warn = True
        flush_stale_media()
        time.sleep(POLL_INTERVAL)


@app.get("/health")
def health():
    return {"ok": True, "gphotos": PHOTOS.connected,
            "owner": bool(CFG.get("owner_wa_id"))}


def main() -> None:
    if not CFG.get("wa_token") or not CFG.get("phone_number_id"):
        log.error("no WhatsApp token/phone_number_id configured "
                  "(WA_TOKEN / WA_PHONE_NUMBER_ID env or config.json)")
        sys.exit(0)
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))

    def _cleanup():
        try:
            os.unlink(PID_PATH)
        except OSError:
            pass

    atexit.register(_cleanup)
    threading.Thread(target=relay_poller, daemon=True).start()
    threading.Thread(target=webhook_ws_client, daemon=True).start()
    log.info("whatsapp->gphotos bot starting on port 5005")
    app.run(host="127.0.0.1", port=5005, threaded=True)


if __name__ == "__main__":
    main()
