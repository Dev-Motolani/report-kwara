"""External channels: speech-to-text, SMS dispatch, WhatsApp. Every one degrades gracefully when unconfigured."""
import logging
import os

import httpx

log = logging.getLogger("channels")

# Responder phone numbers per agency keyword (set real numbers in .env as comma-separated lists)
RESPONDERS = {
    "Police": os.getenv("RESPONDERS_POLICE", ""),
    "FRSC": os.getenv("RESPONDERS_FRSC", ""),
    "Fire": os.getenv("RESPONDERS_FIRE", ""),
    "Water": os.getenv("RESPONDERS_WATER", ""),
    "Works": os.getenv("RESPONDERS_WORKS", ""),
    "KWSPHCDA": os.getenv("RESPONDERS_HEALTH", ""),
}


async def transcribe(audio_url: str, auth: tuple[str, str] | None = None, headers: dict | None = None) -> str:
    """Download audio and transcribe with OpenAI Whisper (only speech-to-text step; triage is Claude)."""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        log.warning("OPENAI_API_KEY not set; cannot transcribe %s", audio_url)
        return ""
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as h:
        audio = await h.get(audio_url, auth=auth, headers=headers or {})
        audio.raise_for_status()
        r = await h.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {key}"},
            files={"file": ("call.mp3", audio.content)},
            data={"model": "whisper-1"},
        )
        r.raise_for_status()
        return r.json().get("text", "")


def recipients_for(agency: str) -> list[str]:
    nums = []
    for k, v in RESPONDERS.items():
        if k.lower() in agency.lower() and v:
            nums += [n.strip() for n in v.split(",") if n.strip()]
    return nums


async def send_sms(to: list[str], message: str) -> dict:
    """Send SMS via Africa's Talking. Logs only when credentials are missing (demo mode)."""
    user, key = os.getenv("AT_USERNAME"), os.getenv("AT_API_KEY")
    if not (user and key and to):
        log.info("[SMS demo] to=%s msg=%s", to or "(no responders configured)", message)
        return {"demo": True}
    base = "https://api.sandbox.africastalking.com" if user == "sandbox" else "https://api.africastalking.com"
    data = {"username": user, "to": ",".join(to), "message": message}
    if os.getenv("AT_SENDER_ID"):
        data["from"] = os.environ["AT_SENDER_ID"]
    async with httpx.AsyncClient(timeout=20) as h:
        r = await h.post(f"{base}/version1/messaging", data=data,
                         headers={"apiKey": key, "Accept": "application/json"})
        return r.json()


async def whatsapp_media_url(media_id: str) -> tuple[str, dict]:
    token = os.getenv("WHATSAPP_TOKEN", "")
    async with httpx.AsyncClient(timeout=20) as h:
        r = await h.get(f"https://graph.facebook.com/v20.0/{media_id}",
                        headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        return r.json()["url"], {"Authorization": f"Bearer {token}"}


async def whatsapp_reply(to: str, text: str):
    token, phone_id = os.getenv("WHATSAPP_TOKEN"), os.getenv("WHATSAPP_PHONE_ID")
    if not (token and phone_id):
        log.info("[WhatsApp demo] to=%s msg=%s", to, text)
        return
    async with httpx.AsyncClient(timeout=20) as h:
        await h.post(f"https://graph.facebook.com/v20.0/{phone_id}/messages",
                     headers={"Authorization": f"Bearer {token}"},
                     json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}})
