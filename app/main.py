"""Report Kwara API: one public line (voice/WhatsApp) -> AI triage -> routed to departments -> each
department works its incidents on its own dashboard; the State Command Centre oversees all.

Runs locally with uvicorn and on Vercel as a serverless function (see index.py). Work is done inside
the request, not in background tasks, because Vercel may freeze a function once it has responded.
"""
import asyncio
import logging
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()

from typing import Literal  # noqa: E402

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import FileResponse, PlainTextResponse, Response  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from . import auth, channels, db  # noqa: E402
from .kwara import locate  # noqa: E402
from .triage import clean_assignments, triage  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("report_kwara")

DASHBOARD = Path(__file__).resolve().parent / "dashboard.html"
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")



@asynccontextmanager
async def lifespan(_app):
    # On a long-running server (local, VPS) check escalations every 30 s by itself. Serverless hosts (Vercel)
    # freeze between requests, so there an external scheduler calls /api/cron/escalate instead.
    task = None
    if not auth.ON_VERCEL and os.getenv("ESCALATION_LOOP", "1") != "0":
        async def loop():
            while True:
                await asyncio.sleep(30)
                try:
                    await run_escalations()
                except Exception as e:  # noqa: BLE001
                    log.warning("Escalation check failed: %s", type(e).__name__)
        task = asyncio.create_task(loop())
    yield
    if task:
        task.cancel()


app = FastAPI(title="Report Kwara", lifespan=lifespan)
db.init()


# ---------- core pipeline ----------
async def process_report(transcript: str, channel: str, caller: str = "") -> dict:
    """Triage a report, route it to departments, merge duplicates. Departments pick it up from their dashboards."""
    departments = await asyncio.to_thread(db.list_departments)
    ticket, engine = await asyncio.to_thread(triage, transcript, departments)
    assignments = clean_assignments(ticket, departments)
    lat, lng, lga = locate(ticket.lga, ticket.specific_landmark, transcript)
    if ticket.lga != "Unknown":
        lga = ticket.lga
    incident, is_new, added = await asyncio.to_thread(
        db.upsert_incident, ticket, assignments, lat, lng, lga, channel, caller, transcript, engine
    )
    log.info("Incident #%s %s (%s, new=%s, engine=%s) -> %s", incident["id"], ticket.category, ticket.urgency,
             is_new, engine, [a["department_id"] for a in assignments] or "no department")
    return {"incident": incident, "is_new": is_new, "added_departments": added,
            "ticket": ticket.model_dump(), "engine": engine}


# ---------- department scoping ----------
def _scope(inc: dict, staff: dict) -> dict:
    """What a staff member may see of an incident.

    Command centre: everything. Department: its own assignment in full; for other departments on the same
    incident, only who they are and their status (for coordination), not their instructions or notes.
    """
    active = [a for a in inc["assignments"] if a["status"] in db.ACTIVE_ASSIGNMENT]
    inc["needs_routing"] = inc["status"] == "OPEN" and not active
    if staff["role"] == "admin":
        return inc
    mine = [a for a in inc["assignments"] if a["department_id"] == staff["department_id"]]
    inc["my_assignment"] = mine[0] if mine else None
    inc["assignments"] = [a if a["department_id"] == staff["department_id"] else
                          {k: a[k] for k in ("department_id", "department_name", "status", "severity")}
                          for a in inc["assignments"]]
    inc.pop("needs_routing", None)
    return inc


def _require_access(inc_id: int, staff: dict) -> dict:
    inc = db.get_incident(inc_id)
    # 404 rather than 403 so departments can't probe which incident numbers exist elsewhere
    if not inc or (staff["role"] != "admin" and not any(a["department_id"] == staff["department_id"]
                                                         for a in inc["assignments"])):
        raise HTTPException(404, "Incident not found")
    return inc


# ---------- Dashboard API ----------
class TextReport(BaseModel):
    transcript: str
    channel: str = "web"
    caller: str = ""


@app.post("/api/report")
async def report(body: TextReport, staff: dict = Depends(auth.require_admin)):
    """Command centre: log a report by hand (walk-ins, radio) or simulate a call."""
    if not body.transcript.strip():
        raise HTTPException(400, "Empty transcript")
    if len(body.transcript) > 4000:
        raise HTTPException(413, "Transcript too long")
    res = await process_report(body.transcript, body.channel, body.caller)
    res["incident"] = _scope(res["incident"], staff)
    return res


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


@app.get("/api/me")
def me(staff: dict = Depends(auth.require_staff)):
    return staff


@app.get("/api/departments")
def departments(staff: dict = Depends(auth.require_staff)):
    rows = db.list_departments(active_only=False)
    if staff["role"] != "admin":  # duty numbers are for the command centre only
        for r in rows:
            r.pop("alert_phone", None)
    return rows


PHONES = r"^\s*(\+?\d{7,15})(\s*,\s*\+?\d{7,15})*\s*$"  # one or more numbers, comma-separated


class NewDepartment(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    name: str = Field(min_length=3, max_length=120)
    handles: str = Field(min_length=10, max_length=600)
    alert_phone: str | None = Field(default=None, pattern=PHONES)


class DepartmentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=3, max_length=120)
    handles: str | None = Field(default=None, min_length=10, max_length=600)
    active: bool | None = None
    alert_phone: str | None = Field(default=None, pattern=PHONES + "|^$")  # "" clears it


@app.post("/api/departments")
def onboard_department(body: NewDepartment, staff: dict = Depends(auth.require_admin)):
    """Onboard a ministry/agency. The AI starts routing to it on the next report, using `handles`."""
    if any(d["id"] == body.id for d in db.list_departments(active_only=False)):
        raise HTTPException(409, "A department with this id already exists")
    return db.add_department(body.id, body.name, body.handles, (body.alert_phone or "").replace(" ", "") or None)


@app.patch("/api/departments/{dept_id}")
def edit_department(dept_id: str, body: DepartmentUpdate, staff: dict = Depends(auth.require_admin)):
    """Command centre: change a department's description, duty phone(s) for escalation alerts, or deactivate it."""
    fields = body.model_dump(exclude_unset=True)
    if "alert_phone" in fields:
        fields["alert_phone"] = (fields["alert_phone"] or "").replace(" ", "") or None
    d = db.update_department(dept_id, fields)
    if not d:
        raise HTTPException(404, "Department not found")
    return d


# ---------- escalation: CRITICAL/HIGH work nobody has acknowledged ----------
def _minutes(env: str, default: str) -> tuple[float, float]:
    try:
        a, b = (float(x) for x in os.getenv(env, default).split(","))
        return a, b
    except ValueError:
        log.warning("%s must be two numbers of minutes, e.g. %s", env, default)
        a, b = (float(x) for x in default.split(","))
        return a, b


# (minutes until the department's duty phones are alerted, minutes until the command centre is alerted too)
ESCALATION = {"CRITICAL": _minutes("ESCALATE_CRITICAL_MIN", "3,10"), "HIGH": _minutes("ESCALATE_HIGH_MIN", "15,45")}
SMS_DASHBOARD = PUBLIC_URL if PUBLIC_URL.startswith("https://") else ""


def _alert_text(a: dict, level: int, minutes: float) -> str:
    where = ", ".join(x for x in (a["landmark"], a["lga"]) if x)
    m = f"{minutes:g} min"
    if level == 1:
        text = (f"REPORT KWARA {a['severity']} #{a['incident_id']} not acknowledged after {m}: {a['summary']} at {where}. "
                f"Task: {a['action_required']}")
    else:
        text = (f"ESCALATED: {a['department_name']} has not acknowledged {a['severity']} #{a['incident_id']} "
                f"after {m}: {a['summary']} at {where}.")
    text = text if len(text) <= 300 else text[:297] + "..."
    return text + (f" {SMS_DASHBOARD}" if SMS_DASHBOARD else "")


async def run_escalations() -> list[dict]:
    """Alert by SMS for unacknowledged CRITICAL/HIGH assignments. Safe to run often and concurrently:
    each alert is claimed in the database before it is sent, so it goes out at most once per level."""
    sent = []
    for severity, (t1, t2) in ESCALATION.items():
        for level, minutes in ((2, t2), (1, t1)):  # level 2 first so a late run sends one combined alert
            for a in db.due_for_escalation(severity, level, minutes):
                if not db.mark_escalated(a["id"], level):
                    continue  # another run got it
                to = db.department_alert_phones(a["department_id"])
                if level == 2:
                    to = list(dict.fromkeys(to + db.command_centre_phones()))
                ok = True
                if to:
                    try:
                        await channels.send_sms(to, _alert_text(a, level, minutes))
                    except Exception as e:  # noqa: BLE001 - the dashboard still shows it as overdue
                        ok = False
                        log.warning("Escalation SMS failed for assignment %s: %s", a["id"], type(e).__name__)
                else:
                    log.warning("No duty phone for %s; escalation of assignment %s is dashboard-only",
                                a["department_id"], a["id"])
                sent.append({"assignment_id": a["id"], "incident_id": a["incident_id"], "department_id": a["department_id"],
                             "level": level, "recipients": len(to), "sms_ok": ok and bool(to)})
    return sent


@app.api_route("/api/cron/escalate", methods=["GET", "POST"])
async def cron_escalate(authorization: str = Header("")):
    """Called every minute by a scheduler (Supabase pg_cron, Vercel Cron, cron-job.org) with
    `Authorization: Bearer <CRON_SECRET>`."""
    auth.verify_cron(authorization)
    return {"alerts": await run_escalations()}


@app.get("/api/incidents")
def incidents(department: str | None = None, all: bool = False, staff: dict = Depends(auth.require_staff)):
    if staff["role"] != "admin":
        department = staff["department_id"]  # a department can never widen its own view
    return [_scope(i, staff) for i in db.list_incidents(department_id=department, include_dismissed=all)]


@app.get("/api/incidents/{inc_id}")
def incident(inc_id: int, staff: dict = Depends(auth.require_staff)):
    return _scope(_require_access(inc_id, staff), staff)


class AssignmentUpdate(BaseModel):
    status: Literal["NEW", "ACKNOWLEDGED", "IN_PROGRESS", "RESOLVED", "REJECTED"]
    note: str | None = Field(default=None, max_length=1000)


@app.post("/api/assignments/{assignment_id}/status")
def update_assignment(assignment_id: int, body: AssignmentUpdate, staff: dict = Depends(auth.require_staff)):
    """A department updates its own part of an incident. REJECTED = 'not ours', which flags it for re-routing."""
    a = db.get_assignment(assignment_id)
    if not a or (staff["role"] != "admin" and a["department_id"] != staff["department_id"]):
        raise HTTPException(404, "Assignment not found")
    if body.status == "NEW" and staff["role"] != "admin":
        raise HTTPException(403, "Only the command centre can reset an assignment")
    inc_id = db.update_assignment(assignment_id, body.status, body.note, staff["id"])
    return _scope(db.get_incident(inc_id), staff)


class NewAssignment(BaseModel):
    department_id: str
    severity: Literal["CRITICAL", "HIGH", "MODERATE", "LOW"]
    action_required: str = Field(min_length=3, max_length=600)


@app.post("/api/incidents/{inc_id}/assign")
def assign(inc_id: int, body: NewAssignment, staff: dict = Depends(auth.require_admin)):
    """Command centre: route an incident to another department (or raise an existing one's severity)."""
    _require_access(inc_id, staff)
    if body.department_id not in {d["id"] for d in db.list_departments()}:
        raise HTTPException(400, "Unknown or inactive department")
    db.add_assignment(inc_id, body.department_id, body.severity, body.action_required,
                      f"Routed by {staff['email'] or 'command centre'}")
    return _scope(db.get_incident(inc_id), staff)


@app.post("/api/incidents/{inc_id}/status")
def incident_status(inc_id: int, status: Literal["OPEN", "RESOLVED", "DISMISSED"],
                    staff: dict = Depends(auth.require_admin)):
    """Command centre: close, dismiss (prank/duplicate) or reopen a whole incident."""
    _require_access(inc_id, staff)
    db.set_incident_status(inc_id, status)
    return _scope(db.get_incident(inc_id), staff)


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
