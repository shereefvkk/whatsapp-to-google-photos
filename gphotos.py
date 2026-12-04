"""Google Photos uploader via the Photos Library API (appendonly scope).

Two-step upload, per Google's docs:
  1. POST raw bytes to /v1/uploads  -> upload token
  2. POST /v1/mediaItems:batchCreate with the token -> media item in library

Credentials live in gphotos_creds.json (chmod 600):
  {client_id, client_secret, refresh_token, access_token, expiry}
Access tokens are refreshed automatically from the refresh token.
"""
from __future__ import annotations

import json
import logging
import os
import time

import requests

log = logging.getLogger("gphotos")

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://photoslibrary.googleapis.com/v1/uploads"
BATCH_CREATE_URL = "https://photoslibrary.googleapis.com/v1/mediaItems:batchCreate"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPES = ["https://www.googleapis.com/auth/photoslibrary.appendonly"]

BASE = os.path.dirname(os.path.abspath(__file__))
CREDS_PATH = os.path.join(BASE, "gphotos_creds.json")


class GPhotosError(Exception):
    pass


class NotConnected(GPhotosError):
    """No refresh token yet - the user must complete the OAuth consent flow."""


LOOPBACK_REDIRECT = "http://127.0.0.1:8085/"


def extract_code(text: str) -> str:
    """Pull the authorization code out of a pasted redirect URL or a bare code."""
    from urllib.parse import urlparse, parse_qs
    t = text.strip()
    if "code=" in t:
        q = parse_qs(urlparse(t).query)
        if q.get("code"):
            return q["code"][0]
    # bare code (strip any leftover URL junk)
    return t.split()[0].split("?")[0].split("&")[0]


def build_auth_url(client_id: str, redirect_uri: str = LOOPBACK_REDIRECT) -> str:
    from urllib.parse import urlencode

    return AUTH_URL + "?" + urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    })


def exchange_code(client_id: str, client_secret: str, code: str,
                  redirect_uri: str = LOOPBACK_REDIRECT) -> dict:
    r = requests.post(TOKEN_URL, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }, timeout=30)
    if r.status_code >= 400:
        raise GPhotosError(f"code exchange failed: {r.text[:200]}")
    return r.json()


class GPhotos:
    def __init__(self, creds_path: str = CREDS_PATH):
        self.creds_path = creds_path
        self._creds: dict | None = None

    # -- credentials -----------------------------------------------------
    def load(self) -> dict | None:
        if self._creds is not None:
            return self._creds
        if not os.path.exists(self.creds_path):
            return None
        with open(self.creds_path, encoding="utf-8") as f:
            self._creds = json.load(f)
        return self._creds

    def save(self, creds: dict) -> None:
        tmp = self.creds_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(creds, f, indent=2)
        os.replace(tmp, self.creds_path)
        os.chmod(self.creds_path, 0o600)
        self._creds = creds

    @property
    def connected(self) -> bool:
        c = self.load()
        return bool(c and c.get("refresh_token") and c.get("client_id")
                    and c.get("client_secret"))

    def _access_token(self) -> str:
        c = self.load()
        if not c or not c.get("refresh_token"):
            raise NotConnected("Google Photos not connected yet")
        if c.get("access_token") and c.get("expiry", 0) > time.time() + 60:
            return c["access_token"]
        r = requests.post(TOKEN_URL, data={
            "client_id": c["client_id"],
            "client_secret": c["client_secret"],
            "refresh_token": c["refresh_token"],
            "grant_type": "refresh_token",
        }, timeout=30)
        if r.status_code >= 400:
            raise GPhotosError(f"token refresh failed: {r.text[:200]}")
        tok = r.json()
        c["access_token"] = tok["access_token"]
        c["expiry"] = time.time() + int(tok.get("expires_in", 3600))
        self.save(c)
        return c["access_token"]

    # -- upload ----------------------------------------------------------
    def upload_bytes(self, data: bytes, mime: str) -> str:
        token = self._access_token()
        r = requests.post(
            UPLOAD_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/octet-stream",
                "X-Goog-Upload-Content-Type": mime,
                "X-Goog-Upload-Protocol": "raw",
            },
            data=data,
            timeout=120,
        )
        if r.status_code >= 400:
            raise GPhotosError(f"byte upload failed ({r.status_code}): {r.text[:200]}")
        return r.text.strip()

    def create_media_item(self, upload_token: str, filename: str,
                          description: str = "") -> dict:
        token = self._access_token()
        r = requests.post(
            BATCH_CREATE_URL,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            json={"newMediaItems": [{
                "description": description[:1000],
                "simpleMediaItem": {
                    "fileName": filename[:255],
                    "uploadToken": upload_token,
                },
            }]},
            timeout=60,
        )
        if r.status_code >= 400:
            raise GPhotosError(f"batchCreate failed ({r.status_code}): {r.text[:300]}")
        results = r.json().get("newMediaItemResults", [])
        if not results:
            raise GPhotosError("batchCreate returned no results")
        res = results[0]
        status = res.get("status", {})
        if status.get("code", 0) not in (0, None) and res.get("mediaItem") is None:
            raise GPhotosError(f"Google rejected the item: {status.get('message')}")
        return res.get("mediaItem", {})

    def upload_media(self, data: bytes, filename: str, mime: str,
                     description: str = "") -> dict:
        """Upload bytes to Google Photos; returns the created media item."""
        token = self.upload_bytes(data, mime)
        return self.create_media_item(token, filename, description)
