# WhatsApp → Google Photos

Forward any photo or video to this bot on WhatsApp and it uploads straight
into your Google Photos library.

## What it does

- Photos and videos sent as messages — or as documents — are uploaded via
  the Google Photos Library API. Captions become the photo's description.
- **Right date, not upload date.** The capture date is read from, in order:
  1. EXIF `DateTimeOriginal` (photo) / `mvhd` creation time (video),
  2. a date in the filename (`IMG_20230528_...`, `VID_20230528_...`),
  3. the WhatsApp message timestamp.
  The date is then stamped back into the file's EXIF / `mvhd` so Google
  Photos shows the right local date. Send files as documents to keep
  their original date — WhatsApp strips EXIF from photos sent as photos.
- **One summary per batch.** Forward 20 photos and you get one
  "✅ Uploaded: 20 photos" message (15s quiet, 45s max), not 20 replies.
- **Zip support.** Send a zip of photos/videos (max 100 files, 500 MB
  unpacked) and each entry is uploaded with its own date. Other files
  are counted as skipped, not silently ignored.
- **Owner-only.** The first person to message `hi` is paired; everyone
  else is turned away.
- Google Photos linking is a one-time in-chat flow: send `connect`,
  approve in the browser, send the code back.

## Setup

### 1. Meta / WhatsApp (needs a Meta developer account)

1. Go to developers.facebook.com → create an app → add the **WhatsApp** product.
2. API Setup gives you a free test phone number. Add your own WhatsApp
   number as a recipient — Meta sends a code on WhatsApp to confirm.
3. Create a **permanent token**: a system user with the
   `whatsapp_business_messaging` permission (the default token expires
   in 24h). Note the **Phone number ID**.
4. Set the webhook (see below) and subscribe to the **messages** field.

### 2. Webhook — pick one

**Option A: direct webhook (simplest if you have a public URL).**
Run the bot behind a public HTTPS URL and set Meta's webhook callback
URL to `https://<your-public-url>/webhook`, with the verify token from
your config.

**Option B: Apps Script relay (no server, no tunnel).**
Deploy `relay/Code.gs` as a Google Apps Script web app
(Execute as: Me, access: Anyone). Meta posts to the relay, and the bot
polls it every second. Put the web app URL and a poll secret in your
config as `relay_url` / `relay_secret`, and the same values in the
script as `VERIFY_TOKEN` / `POLL_SECRET`.

**Option C: WebSocket push.** If you have a worker that pushes webhook
payloads over a WebSocket, set `webhook_ws_url` in your config.

### 3. Google Photos (one-time)

1. Google Cloud project with the **Photos Library API** enabled.
2. OAuth consent screen + **Desktop** OAuth client → put `client_id`
   and `client_secret` into `gphotos_creds.json` (see below).
3. Message the bot `connect` → open the link → approve → send back
   `code <...>` (or paste the redirect URL). The refresh token is
   stored and access tokens refresh automatically.

### 4. Run

```bash
pip install -r requirements.txt
cp config.example.json config.json
# fill in your tokens in config.json (or use env vars:
# WA_TOKEN, WA_PHONE_NUMBER_ID, WA_VERIFY_TOKEN)
python3 wa_bot.py
```

Then message the test number `hi`.

## Config

| Key | What it is |
|---|---|
| `wa_token` | WhatsApp permanent token |
| `phone_number_id` | WhatsApp phone number ID |
| `owner_wa_id` | Your WhatsApp number (set automatically on first `hi`) |
| `verify_token` | Webhook verify token (generated on first run if empty) |
| `relay_url` / `relay_secret` | Apps Script relay (Option B only) |
| `webhook_ws_url` | WebSocket push URL (Option C only) |

`gphotos_creds.json` holds `{client_id, client_secret, refresh_token,
access_token, expiry}` for Google Photos.

## Commands

| Message | What it does |
|---|---|
| `hi` | Pair the bot with your number |
| `connect` | Link Google Photos (one-time OAuth) |
| `code <...>` | Complete the OAuth flow |
| `status` | Show connection status |
| `help` | Command list |

Anything else: send a photo/video and it's uploaded.

## Security — read this

**Never commit `config.json` or `gphotos_creds.json`.** They hold your
WhatsApp token and Google OAuth credentials. Both are in `.gitignore`.
Keep them `chmod 600` on your server.

## Files

- `wa_bot.py` — the bot (Flask webhook + relay poller + upload flow)
- `gphotos.py` — Google Photos uploader (OAuth refresh, upload, batchCreate)
- `relay/Code.gs` — Apps Script webhook relay (fill in the two placeholders)
- `config.example.json` — copy to `config.json` and fill in your values
