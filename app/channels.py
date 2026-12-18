"""External channels: Twilio (SMS, call recordings) and WhatsApp Cloud API. Each degrades gracefully when
unconfigured: messages are logged instead of sent, so the demo and the tests run without any keys."""
import logging
import os
import re

import httpx

log = logging.getLogger("channels")

TWILIO_API = os.getenv("TWILIO_API_BASE", "https://api.twilio.com").rstrip("/")  # overridable for tests
WHATSAPP_API = "https://graph.facebook.com/v20.0"
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # Gemini inline audio limit is ~20 MB; a 2-minute call is far smaller


def to_e164(number: str, default_cc: str = "234") -> str | None:
    """Normalise a phone number to E.164 (+2348031234567), which Twilio requires.
    Nigerian local format 08031234567 becomes +2348031234567. Returns None if it can't be a phone number."""
    n = re.sub(r"[\s\-().]", "", number or "")
    if n.startswith("00"):
        n = "+" + n[2:]
    if re.fullmatch(r"0\d{10}", n):  # Nigerian local mobile/landline format
        n = "+" + default_cc + n[1:]
    elif re.fullmatch(r"\d{8,15}", n):  # international number without the +
        n = "+" + n
    return n if re.fullmatch(r"\+[1-9]\d{6,14}", n) else None


def _twilio_creds() -> tuple[str, str, str] | None:
    sid, token = os.getenv("TWILIO_ACCOUNT_SID", ""), os.getenv("TWILIO_AUTH_TOKEN", "")
    sender = os.getenv("TWILIO_PHONE_NUMBER", "")
    return (sid, token, sender) if sid and token and sender else None


async def send_sms(to: list[str], message: str) -> dict:
    """Send one SMS per recipient through Twilio. Returns {"sent": n, "failed": [...]} (or {"demo": True})."""
    numbers = [n for n in dict.fromkeys(to_e164(x) for x in to) if n]
    creds = _twilio_creds()
    if not creds or not numbers:
        log.info("[SMS demo] to=%s msg=%s", numbers, message)
        return {"demo": True, "sent": 0, "failed": []}
    sid, token, sender = creds
    sent, failed = 0, []
    async with httpx.AsyncClient(timeout=20, auth=(sid, token)) as h:
        for n in numbers:
            try:
                r = await h.post(f"{TWILIO_API}/2010-04-01/Accounts/{sid}/Messages.json",
                                 data={"To": n, "From": sender, "Body": message})
                if r.status_code >= 400:
                    # Twilio explains failures in JSON: {"code": 21608, "message": "...unverified..."}
                    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                    log.warning("Twilio SMS to %s failed: HTTP %s code %s %s", n[:-4] + "****", r.status_code,
                                body.get("code"), body.get("message", "")[:160])
                    failed.append(n)
                else:
                    sent += 1
            except httpx.HTTPError as e:
                log.warning("Twilio SMS request failed: %s", type(e).__name__)
                failed.append(n)
    return {"sent": sent, "failed": failed}


def recording_url(recording_sid: str) -> str:
    sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    return f"{TWILIO_API}/2010-04-01/Accounts/{sid}/Recordings/{recording_sid}.mp3"


async def fetch_recording(recording_sid: str) -> bytes:
    """Download a call recording as MP3. Twilio protects recordings with the account credentials and may
    redirect to a storage URL, so redirects are followed (httpx drops the credentials on the cross-host hop)."""
    creds = _twilio_creds()
    if not creds:
        raise RuntimeError("Twilio is not configured")
    async with httpx.AsyncClient(timeout=60, auth=(creds[0], creds[1]), follow_redirects=True) as h:
        r = await h.get(recording_url(recording_sid))
        r.raise_for_status()
        if len(r.content) > MAX_AUDIO_BYTES:
            raise ValueError("Recording too large")
        return r.content


# ---------- WhatsApp Cloud API ----------
async def whatsapp_media(media_id: str) -> tuple[bytes, str]:
    """Download a WhatsApp voice note. Returns (bytes, mime type), e.g. audio/ogg for voice notes."""
    token = os.getenv("WHATSAPP_TOKEN", "")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as h:
        meta = await h.get(f"{WHATSAPP_API}/{media_id}", headers={"Authorization": f"Bearer {token}"})
        meta.raise_for_status()
        info = meta.json()
        r = await h.get(info["url"], headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        if len(r.content) > MAX_AUDIO_BYTES:
            raise ValueError("Voice note too large")
        mime = (info.get("mime_type") or r.headers.get("content-type") or "audio/ogg").split(";")[0].strip()
        return r.content, mime


async def whatsapp_reply(to: str, text: str):
    token, phone_id = os.getenv("WHATSAPP_TOKEN"), os.getenv("WHATSAPP_PHONE_ID")
    if not (token and phone_id):
        log.info("[WhatsApp demo] to=%s msg=%s", to, text)
        return
    async with httpx.AsyncClient(timeout=20) as h:
        await h.post(f"{WHATSAPP_API}/{phone_id}/messages",
                     headers={"Authorization": f"Bearer {token}"},
                     json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}})
