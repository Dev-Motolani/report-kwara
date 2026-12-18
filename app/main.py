"""Report Kwara API: voice/WhatsApp intake -> Claude triage -> dedup -> dispatch -> live dashboard.

Runs locally with uvicorn and on Vercel as a serverless function (see index.py). Work is done inside
the request, not in background tasks, because Vercel may freeze a function once it has responded.
"""
import asyncio
import logging
import json
import os
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import FileResponse, PlainTextResponse, Response  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import auth, channels, db  # noqa: E402
from .kwara import locate  # noqa: E402
from .triage import triage  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("report_kwara")

DASHBOARD = Path(__file__).resolve().parent / "dashboard.html"
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")

app = FastAPI(title="Report Kwara")
db.init()


# ---------- core pipeline ----------
async def process_report(transcript: str, channel: str, caller: str = "") -> dict:
    ticket, engine = await asyncio.to_thread(triage, transcript)
    lat, lng, lga = locate(ticket.lga, ticket.specific_landmark, transcript)
    if ticket.lga != "Unknown":
        lga = ticket.lga
    incident, is_new = await asyncio.to_thread(
        db.upsert_incident, ticket, lat, lng, lga, channel, caller, transcript, engine
    )

    # Dispatch: alert responders once per incident, and again when it escalates to many reports
    if incident["status"] in ("OPEN", "DISPATCHED") and incident["urgency"] in ("CRITICAL", "HIGH") and (
        is_new or incident["report_count"] in (5, 15)
    ):
        msg = (f"REPORT KWARA #{incident['id']} [{incident['urgency']}] {incident['summary']} "
               f"@ {incident['landmark']}, {incident['lga']} LGA. Reports: {incident['report_count']}. "
               f"Map: https://maps.google.com/?q={incident['lat']},{incident['lng']}")
        await channels.send_sms(channels.recipients_for(incident["agency"]), msg[:459])

    log.info("Incident #%s %s (%s, new=%s, engine=%s)", incident["id"], ticket.category, ticket.urgency, is_new, engine)
    return {"incident": incident, "is_new": is_new, "ticket": ticket.model_dump(), "engine": engine}


# ---------- Dashboard / web intake ----------
class TextReport(BaseModel):
    transcript: str
    channel: str = "web"
    caller: str = ""


@app.post("/api/report", dependencies=[Depends(auth.require_staff)])
async def report(body: TextReport):
    if not body.transcript.strip():
        raise HTTPException(400, "Empty transcript")
    if len(body.transcript) > 4000:
        raise HTTPException(413, "Transcript too long")
    return await process_report(body.transcript, body.channel, body.caller)


@app.get("/api/config")
def config():
    """Public settings for the dashboard. The anon key is designed to be public: RLS limits what it can read."""
    return {
        "supabase_url": auth.SUPABASE_URL,
        "supabase_anon_key": auth.SUPABASE_ANON_KEY,
        "auth_required": auth.AUTH_ENABLED or auth.LOCKED,
        "config_error": auth.CONFIG_ERROR,
        "storage": "supabase" if db.USE_PG else "sqlite",
    }


@app.get("/api/incidents", dependencies=[Depends(auth.require_staff)])
def incidents(all: bool = False):
    return db.list_incidents(include_dismissed=all)


@app.get("/api/incidents/{inc_id}", dependencies=[Depends(auth.require_staff)])
def incident(inc_id: int):
    d = db.get_incident(inc_id)
    if not d:
        raise HTTPException(404)
    return d


@app.post("/api/incidents/{inc_id}/status", dependencies=[Depends(auth.require_staff)])
def update_status(inc_id: int, status: str = Query(pattern="^(OPEN|DISPATCHED|RESOLVED|DISMISSED)$")):
    db.set_status(inc_id, status)
    return db.get_incident(inc_id)


# ---------- Africa's Talking voice ----------
GREETING = ("Kaabo si Report Kwara. Welcome to Report Kwara. "
            "After the beep, tell us what happened and where. Press hash when you finish.")


@app.post("/voice/callback")
async def voice_callback(isActive: str = Form("1"), callerNumber: str = Form(""), recordingUrl: str = Form(""),
                         key: str = Query("")):
    """AT calls this when a call arrives, and again with isActive=0 (plus recordingUrl) when it ends.
    Configure the AT callback URL as PUBLIC_URL/voice/callback?key=AT_WEBHOOK_SECRET."""
    auth.verify_at_key(key)
    if isActive == "0":
        # Call is over, nobody is waiting on this response: safe to do the slow work here.
        if recordingUrl:
            try:
                text = await channels.transcribe(recordingUrl)
                if text:
                    res = await process_report(text, "voice", callerNumber)
                    await channels.send_sms([callerNumber], res["ticket"]["citizen_reply_audio_script"][:159])
            except Exception:
                log.exception("Voice processing failed for %s", recordingUrl)
        return PlainTextResponse("")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Record finishOnKey="#" maxLength="90" trimSilence="true" playBeep="true" callbackUrl="{PUBLIC_URL}/voice/recorded?key={quote(key)}">
    <Say voice="en-US-Standard-C">{GREETING}</Say>
  </Record>
</Response>"""
    return Response(xml, media_type="application/xml")


@app.post("/voice/recorded")
async def voice_recorded(key: str = Query("")):
    auth.verify_at_key(key)
    # Processing happens on the end-of-call notification above, so the caller isn't kept waiting here.
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<Response><Say>E se. Thank you. Your report has been received and help is being notified.</Say></Response>"""
    return Response(xml, media_type="application/xml")


# ---------- WhatsApp Cloud API ----------
@app.get("/whatsapp/webhook")
def wa_verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
              challenge: str = Query("", alias="hub.challenge")):
    if mode == "subscribe" and token == os.getenv("WHATSAPP_VERIFY_TOKEN", "reportkwara"):
        return PlainTextResponse(challenge)
    raise HTTPException(403)


@app.post("/whatsapp/webhook")
async def wa_incoming(request: Request):
    payload = json.loads(await auth.verify_whatsapp(request) or b"{}")
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []):
                await _process_wa(m)
    return {"ok": True}


async def _process_wa(m: dict):
    sender = m.get("from", "")
    try:
        if m.get("type") == "text":
            text = m["text"]["body"]
        elif m.get("type") in ("audio", "voice"):
            url, headers = await channels.whatsapp_media_url(m[m["type"]]["id"])
            text = await channels.transcribe(url, headers=headers)
        else:
            return
        if text:
            res = await process_report(text, "whatsapp", sender)
            await channels.whatsapp_reply(sender, res["ticket"]["citizen_reply_audio_script"])
    except Exception:
        log.exception("WhatsApp processing failed")


# ---------- dashboard ----------
@app.get("/")
def index():
    return FileResponse(DASHBOARD)
