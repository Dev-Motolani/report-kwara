"""Report Kwara API: one public line (voice/WhatsApp) -> AI triage -> routed to departments -> each
department works its incidents on its own dashboard; the State Command Centre oversees all.

Runs locally with uvicorn and on Vercel as a serverless function (see index.py). Work is done inside
the request, not in background tasks, because Vercel may freeze a function once it has responded.
"""
import asyncio
import logging
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from typing import Literal  # noqa: E402

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request  # noqa: E402
from fastapi import Path as PathParam  # noqa: E402
from fastapi.responses import FileResponse, PlainTextResponse, Response  # noqa: E402
from xml.sax.saxutils import escape as xml_escape  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from . import auth, channels, db, geocode, staff as staff_admin  # noqa: E402
from .kwara import locate  # noqa: E402
from . import demo, updates, voice  # noqa: E402
from .triage import clean_assignments, triage, triage_audio  # noqa: E402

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
                    await run_due_demo_calls()
                    await run_escalations()
                except Exception as e:  # noqa: BLE001
                    log.warning("Scheduled check failed: %s", type(e).__name__)
        task = asyncio.create_task(loop())
    yield
    if task:
        task.cancel()


app = FastAPI(title="Report Kwara", lifespan=lifespan)
db.init()


# ---------- core pipeline ----------
async def process_report(transcript: str, channel: str, caller: str = "", *, ticket=None, engine: str = "",
                         departments: list | None = None, timeout_ms: int | None = None,
                         recording_sid: str | None = None, call_sid: str | None = None) -> dict:
    """Triage a report (unless an audio ticket is passed in), route it to departments, merge duplicates.
    Departments pick it up from their dashboards."""
    if departments is None:
        departments = await asyncio.to_thread(db.list_departments)
    if ticket is None:
        ticket, engine = await asyncio.to_thread(triage, transcript, departments, timeout_ms)
    assignments = clean_assignments(ticket, departments)
    lat, lng, lga = locate(ticket.lga, ticket.specific_landmark, transcript)
    if ticket.lga != "Unknown":
        lga = ticket.lga
    # Precise pin from Google Places for the place the caller named; the landmark list above is the fallback
    place = (ticket.specific_landmark or "").strip()
    if (geocode.enabled() and ticket.category != "SPAM_UNCLEAR"
            and place.lower() not in ("", "unspecified", "unknown", "none")):
        g = await asyncio.to_thread(geocode.lookup, place, ticket.lga, 2.0 if timeout_ms else 3.0)
        if g:
            lat, lng, lga = g["lat"], g["lng"], g["lga"] or lga
            log.info("Located %r via Google Places: %s (%s)", place, g["name"], lga)
    incident, is_new, added = await asyncio.to_thread(
        db.upsert_incident, ticket, assignments, lat, lng, lga, channel, caller, transcript, engine,
        recording_sid, call_sid,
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


PHONES = r"^[\d\s+(),.\-]{7,200}$"  # loose shape check; _phones() validates each number properly


class NewDepartment(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    name: str = Field(min_length=3, max_length=120)
    handles: str = Field(min_length=10, max_length=600)
    alert_phone: str | None = Field(default=None, pattern=PHONES)


def _phones(value: str | None) -> str | None:
    """'0803 123 4567, +2348051234567' -> '+2348031234567,+2348051234567' (Twilio needs E.164)."""
    if not value or not value.strip():
        return None
    out = []
    for raw in value.split(","):
        n = channels.to_e164(raw)
        if not n:
            raise HTTPException(422, f"Not a valid phone number: {raw.strip()}")
        out.append(n)
    return ",".join(dict.fromkeys(out))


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
    return db.add_department(body.id, body.name, body.handles, _phones(body.alert_phone))


@app.patch("/api/departments/{dept_id}")
def edit_department(dept_id: str, body: DepartmentUpdate, staff: dict = Depends(auth.require_admin)):
    """Command centre: change a department's description, duty phone(s) for escalation alerts, or deactivate it."""
    fields = body.model_dump(exclude_unset=True)
    if "alert_phone" in fields:
        fields["alert_phone"] = _phones(fields["alert_phone"])
    d = db.update_department(dept_id, fields)
    if not d:
        raise HTTPException(404, "Department not found")
    return d


# ---------- staff: who can sign in, and to which department ----------
UUID = r"^[0-9a-fA-F-]{36}$"


class NewStaff(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    role: Literal["admin", "agent"] = "agent"
    department_id: str | None = None
    phone: str | None = Field(default=None, pattern=PHONES + "|^$")


class StaffUpdate(BaseModel):
    role: Literal["admin", "agent"] | None = None
    department_id: str | None = None
    phone: str | None = Field(default=None, pattern=PHONES + "|^$")


def _check_department(role: str, department_id: str | None) -> str | None:
    if role == "admin":
        return None  # the command centre sees everything
    if not department_id or department_id not in {d["id"] for d in db.list_departments(active_only=False)}:
        raise HTTPException(400, "Choose the department this person works for")
    return department_id


def _staff_row(user_id: str) -> dict:
    row = next((s for s in db.list_staff() if s["user_id"] == user_id), None)
    if not row:
        raise HTTPException(404, "Not on the staff list")
    return row


@app.get("/api/staff")
def list_staff(staff: dict = Depends(auth.require_admin)):
    ok, why = staff_admin.can_manage()
    return {"staff": db.list_staff(), "can_create": ok, "reason": why, "me": staff["id"]}


@app.post("/api/staff")
async def add_staff(body: NewStaff, staff: dict = Depends(auth.require_admin)):
    """Create a sign-in for a department officer or command-centre admin. Returns a temporary password ONCE; the
    person picks their own at first sign-in. An existing Supabase account with that email is linked instead."""
    email = body.email.strip().lower()
    dept = _check_department(body.role, body.department_id)
    phone = _phones(body.phone)
    if any((s["email"] or "").lower() == email for s in db.list_staff()):
        raise HTTPException(409, f"{email} is already on the staff list. Change their department below instead.")
    user = await staff_admin.find_user(email)
    password = None
    if not user:
        password = staff_admin.temp_password()
        user = await staff_admin.create_user(email, password)
    try:
        await asyncio.to_thread(db.upsert_staff, user["id"], body.role, dept, email, phone)
    except Exception:
        if password:  # don't leave an orphan account that nobody knows about
            await staff_admin.delete_user(user["id"])
        raise
    log.info("Staff added by %s: %s as %s %s", staff["email"], email, body.role, dept or "")
    return {"staff": _staff_row(user["id"]), "temp_password": password, "existing_account": password is None}


def _guard_last_admin(user_id: str, staff: dict, demoting: bool):
    if user_id == staff["id"]:
        raise HTTPException(400, "You can't remove yourself or change your own role. Ask another admin.")
    target = _staff_row(user_id)
    if demoting and target["role"] == "admin" and db.count_admins() <= 1:
        raise HTTPException(400, "This is the last command-centre admin")
    return target


@app.patch("/api/staff/{user_id}")
def edit_staff(body: StaffUpdate, user_id: str = PathParam(pattern=UUID), staff: dict = Depends(auth.require_admin)):
    fields = body.model_dump(exclude_unset=True)
    target = _staff_row(user_id)
    role = fields.get("role", target["role"])
    if "role" in fields or "department_id" in fields:
        _guard_last_admin(user_id, staff, demoting=role != "admin")
        fields["role"] = role
        fields["department_id"] = _check_department(role, fields.get("department_id", target["department_id"]))
    if "phone" in fields:
        fields["phone"] = _phones(fields["phone"])
    db.update_staff(user_id, fields)
    return _staff_row(user_id)


@app.delete("/api/staff/{user_id}")
async def remove_staff(user_id: str = PathParam(pattern=UUID), staff: dict = Depends(auth.require_admin)):
    """Take away someone's access at once (every request checks the staff list) and delete their sign-in."""
    target = _guard_last_admin(user_id, staff, demoting=True)
    await asyncio.to_thread(db.delete_staff, user_id)
    if staff_admin.can_manage()[0]:
        await staff_admin.delete_user(user_id)
    log.info("Staff removed by %s: %s", staff["email"], target["email"])
    return {"removed": user_id}


@app.post("/api/staff/{user_id}/password")
async def reset_staff_password(user_id: str = PathParam(pattern=UUID), staff: dict = Depends(auth.require_admin)):
    """A new temporary password for someone who forgot theirs (they choose their own again at next sign-in)."""
    if user_id == staff["id"]:
        raise HTTPException(400, "Use 'Forgot password?' on the sign-in page for your own account")
    target = _staff_row(user_id)
    password = staff_admin.temp_password()
    await staff_admin.set_password(user_id, password)
    log.info("Temporary password issued by %s for %s", staff["email"], target["email"])
    return {"temp_password": password, "email": target["email"]}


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
                if level == 2:  # nobody has picked it up: the caller should not be left wondering
                    try:
                        await updates.notify(a["incident_id"], "delay")
                    except Exception as e:  # noqa: BLE001
                        log.warning("Caller delay update failed: %s", type(e).__name__)
                sent.append({"assignment_id": a["id"], "incident_id": a["incident_id"], "department_id": a["department_id"],
                             "level": level, "recipients": len(to), "sms_ok": ok and bool(to)})
    return sent


@app.api_route("/api/cron/escalate", methods=["GET", "POST"])
async def cron_escalate(authorization: str = Header("")):
    """Called every minute by a scheduler (Supabase pg_cron, Vercel Cron, cron-job.org) with
    `Authorization: Bearer <CRON_SECRET>`."""
    auth.verify_cron(authorization)
    demo_calls = await run_due_demo_calls()  # scheduled demo callers keep arriving even with no dashboard open
    return {"alerts": await run_escalations(), "demo": demo_calls}


# ---------- scheduled demo callers (pitches) ----------
DEMO_MAX = 30
DEMO_CHANNELS = ("voice", "sms", "whatsapp")


async def run_due_demo_calls(limit: int = 3) -> list[dict]:
    """Deliver demo calls whose time has come, through the real pipeline. Sequential, in schedule order, so a
    second caller about the same emergency merges into the first caller's incident as a real one would.
    Called by Supabase Cron every 30 s and every 10 s by an open command-centre dashboard."""
    calls = await asyncio.to_thread(db.claim_due_demo_calls, limit)
    if not calls:
        return []
    departments = await asyncio.to_thread(db.list_departments)
    done = []
    for call in calls:
        try:
            res = await process_report(call["transcript"], call["channel"] or "voice", demo.DEMO_CALLER,
                                       departments=departments, timeout_ms=20_000)
            await asyncio.to_thread(db.finish_demo_call, call["id"], res["incident"]["id"])
            done.append({"id": call["id"], "incident_id": res["incident"]["id"], "merged": not res["is_new"],
                         "engine": res["engine"]})
        except Exception as e:  # noqa: BLE001 - one failed call must not stop the rest of the demo
            log.exception("Demo call %s failed", call["id"])
            await asyncio.to_thread(db.finish_demo_call, call["id"], None, type(e).__name__)
            done.append({"id": call["id"], "error": type(e).__name__})
    return done


class DemoCustom(BaseModel):
    transcript: str = Field(min_length=3, max_length=2000)
    language: str = Field("", max_length=40)
    channel: Literal["voice", "sms", "whatsapp"] = "voice"


class DemoSchedule(BaseModel):
    scenario_ids: list[str] = []
    custom: list[DemoCustom] = []
    start_at: float | None = None  # unix seconds; None = now
    gap_seconds: int = Field(45, ge=0, le=3600)


@app.get("/api/demo")
def demo_state(staff: dict = Depends(auth.require_admin)):
    return {"scenarios": demo.as_dicts(), "calls": db.list_demo_calls(), "now": time.time()}


@app.post("/api/demo/schedule")
async def demo_schedule(body: DemoSchedule, staff: dict = Depends(auth.require_admin)):
    unknown = [i for i in body.scenario_ids if i not in demo.SCENARIO_BY_ID]
    if unknown:
        raise HTTPException(422, f"Unknown scenario: {unknown[0]}")
    picked = [demo.SCENARIO_BY_ID[i] for i in body.scenario_ids]
    calls = ([{"label": label, "language": lang, "channel": ch, "transcript": text} for _, label, lang, ch, text in picked]
             + [{"label": "Custom: " + c.transcript.strip()[:40], "language": c.language.strip() or "Any",
                 "channel": c.channel, "transcript": c.transcript.strip()} for c in body.custom])
    if not calls:
        raise HTTPException(422, "Pick at least one caller")
    if len(calls) > DEMO_MAX:
        raise HTTPException(422, f"At most {DEMO_MAX} callers at a time")
    now = time.time()
    start = max(body.start_at or now, now)
    if start > now + 7 * 86400:
        raise HTTPException(422, "Schedule demos within the next 7 days")
    for i, c in enumerate(calls):
        c["run_at"] = start + i * body.gap_seconds
    await asyncio.to_thread(db.add_demo_calls, calls, staff["id"])
    first = await run_due_demo_calls(1) if start <= now + 1 else []  # "now" means now, not at the next cron run
    return {"scheduled": len(calls), "first_at": start, "last_at": calls[-1]["run_at"], "processed": first}


@app.post("/api/demo/run-due")
async def demo_run_due(staff: dict = Depends(auth.require_admin)):
    return {"processed": await run_due_demo_calls()}


@app.post("/api/demo/cancel")
def demo_cancel_all(staff: dict = Depends(auth.require_admin)):
    return {"cancelled": db.cancel_demo_calls()}


@app.post("/api/demo/{call_id}/cancel")
def demo_cancel(call_id: int, staff: dict = Depends(auth.require_admin)):
    return {"cancelled": db.cancel_demo_calls(call_id)}


@app.post("/api/demo/clear")
def demo_clear(staff: dict = Depends(auth.require_admin)):
    """Before the real pitch: remove incidents that only demo callers reported, and the demo history.
    Calls still scheduled are kept (cancel them separately)."""
    return {"incidents_removed": db.clear_demo(demo.DEMO_CALLER)}


@app.get("/api/incidents")
def incidents(department: str | None = None, all: bool = False, staff: dict = Depends(auth.require_staff)):
    if staff["role"] != "admin":
        department = staff["department_id"]  # a department can never widen its own view
    return [_scope(i, staff) for i in db.list_incidents(department_id=department, include_dismissed=all)]


@app.get("/api/incidents/{inc_id}")
def incident(inc_id: int, staff: dict = Depends(auth.require_staff)):
    inc = _scope(_require_access(inc_id, staff), staff)
    inc["caller_updates"] = db.list_caller_updates(inc_id)  # what the people who reported it have been told
    return inc


class AssignmentUpdate(BaseModel):
    status: Literal["NEW", "ACKNOWLEDGED", "IN_PROGRESS", "RESOLVED", "REJECTED"]
    note: str | None = Field(default=None, max_length=1000)


CALLER_UPDATE = {"ACKNOWLEDGED": "ack", "IN_PROGRESS": "working"}


async def _tell_callers(inc: dict, kind: str | None = None, dept: dict | None = None):
    """Keep the people who reported it informed. Never lets a failed message break the staff action."""
    try:
        if inc["status"] == "RESOLVED":
            await updates.notify(inc["id"], "resolved")
        elif inc["status"] == "DISMISSED":
            await updates.notify(inc["id"], "closed")
        elif kind and dept:
            await updates.notify(inc["id"], kind, dept["department_id"], dept["department_name"])
    except Exception as e:  # noqa: BLE001
        log.warning("Caller update for incident #%s failed: %s", inc["id"], type(e).__name__)


@app.post("/api/assignments/{assignment_id}/status")
async def update_assignment(assignment_id: int, body: AssignmentUpdate, staff: dict = Depends(auth.require_staff)):
    """A department updates its own part of an incident. REJECTED = 'not ours', which flags it for re-routing.
    The people who reported it are told when an agency acknowledges, starts work, or it is resolved."""
    inc = await asyncio.to_thread(_update_assignment, assignment_id, body, staff)
    await _tell_callers(inc, CALLER_UPDATE.get(body.status), await asyncio.to_thread(db.get_assignment, assignment_id))
    return inc


def _update_assignment(assignment_id: int, body: AssignmentUpdate, staff: dict):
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
async def incident_status(inc_id: int, status: Literal["OPEN", "RESOLVED", "DISMISSED"],
                          staff: dict = Depends(auth.require_admin)):
    """Command centre: close, dismiss (prank/duplicate) or reopen a whole incident. Callers are told it closed."""
    def change():
        _require_access(inc_id, staff)
        db.set_incident_status(inc_id, status)
        return _scope(db.get_incident(inc_id), staff)
    inc = await asyncio.to_thread(change)
    await _tell_callers(inc)
    return inc


def _first_reply(ticket: dict, incident_id: int) -> str:
    """The reply in the caller's language, plus their reference and how to ask for updates (not for unclear
    reports, which ask the caller to try again instead)."""
    reply = ticket["citizen_reply_audio_script"]
    if ticket.get("category") == "SPAM_UNCLEAR":
        return reply[:480]
    return updates.with_ref(reply, incident_id, ticket.get("detected_language"))


# ---------- Twilio: voice calls and SMS on the one public number ----------
# Twilio gives every webhook 15 s to answer, and Vercel stops work once a response is sent, so a call is a chain
# of short steps:  /voice/incoming (greeting + record)  ->  /voice/recorded ("please hold")  ->  /voice/process
# (Gemini listens, routes, writes a reply in the caller's language)  ->  <Play> /voice/audio/reply-N (Gemini
# speaks it)  ->  /voice/status at hang-up (SMS of the same reply, even if the caller hung up early).
IN_CALL_AI_MS = 10_000  # leaves room for the recording download and database writes inside Twilio's 15 s
RE_SID = r"^RE[0-9a-fA-F]{32}$"
CA_SID = r"^CA[0-9a-fA-F]{32}$"


def twiml(body: str) -> Response:
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>', media_type="application/xml")


def _say(text: str) -> str:
    return f'<Say voice="Polly.Joanna">{xml_escape(text)}</Say>'


def _media_url(request: Request, name: str) -> str:
    return f"{auth._public_base(request)}/voice/audio/{name}?sig={voice.sign(name)}"


@app.post("/voice/incoming")
async def voice_incoming(request: Request):
    """Twilio phone number > Voice > "A call comes in": POST {PUBLIC_URL}/voice/incoming"""
    await auth.verify_twilio(request)
    greeting = await asyncio.to_thread(voice.greeting_audio)  # cached after the first call
    intro = f"<Play>{xml_escape(_media_url(request, 'greeting'))}</Play>" if greeting else _say(voice.GREETING)
    base = auth._public_base(request)
    return twiml(f"{intro}"
                 f'<Record action="{base}/voice/recorded" method="POST" maxLength="120" timeout="5" '
                 f'finishOnKey="#" playBeep="true" trim="trim-silence"/>'
                 + _say("We did not hear anything. Please call again and tell us what happened and where.")
                 + "<Hangup/>")


@app.post("/voice/recorded")
async def voice_recorded(request: Request):
    """<Record> finished. Answer at once and hand over to /voice/process, which gets its own 15 s."""
    form = await auth.verify_twilio(request)
    rec = form.get("RecordingSid", "")
    if not re.match(RE_SID, rec) or int(form.get("RecordingDuration") or 0) < 1:
        return twiml(_say("We did not hear anything. Please call again and tell us what happened and where.")
                     + "<Hangup/>")
    base = auth._public_base(request)
    return twiml(_say("Thank you. Please hold.")
                 + f'<Redirect method="POST">{base}/voice/process?rec={rec}</Redirect>')


@app.post("/voice/process")
async def voice_process(request: Request, rec: str = Query("", pattern=RE_SID)):
    form = await auth.verify_twilio(request)
    caller, call_sid = form.get("From", ""), form.get("CallSid", "")
    departments = await asyncio.to_thread(db.list_departments)
    audio = None
    for attempt in range(4):  # Twilio may still be finalising the file for a moment after <Record> ends
        try:
            audio = await channels.fetch_recording(rec)
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                log.error("Could not download recording %s: %s", rec, type(e).__name__)
            else:
                await asyncio.sleep(0.6)
    if audio:
        transcript, ticket, engine = await asyncio.to_thread(triage_audio, audio, "audio/mpeg", departments,
                                                             IN_CALL_AI_MS)
    else:
        from .triage import unprocessed_ticket
        transcript, ticket, engine = "[Voice report: the recording could not be downloaded.]", unprocessed_ticket(), "unprocessed"
    try:
        res = await process_report(transcript, "voice", caller, ticket=ticket, engine=engine, departments=departments,
                                   recording_sid=rec, call_sid=call_sid if re.match(CA_SID, call_sid) else None)
    except Exception:
        log.exception("Could not save voice report %s", rec)
        return twiml(_say("Thank you. We received your call. If you are in danger, please call 112.") + "<Hangup/>")
    reply = res["ticket"]["citizen_reply_audio_script"]
    if engine == "gemini":
        # Gemini speaks the reply in the caller's language when Twilio fetches this URL
        name = "reply-%d" % res["incident"]["report_id"]
        return twiml(f"<Play>{xml_escape(_media_url(request, name))}</Play><Hangup/>")
    return twiml(_say(reply) + "<Hangup/>")


@app.get("/voice/audio/{name}")
async def voice_audio(name: str, sig: str = Query("")):
    """Audio for <Play>. Signed, because Twilio doesn't sign media fetches. Never errors: on any failure it
    returns a second of silence so the call carries on (the caller still gets the SMS)."""
    if not voice.check(name, sig):
        raise HTTPException(403)
    wav = None
    if name == "greeting":
        wav = await asyncio.to_thread(voice.greeting_audio)
    elif m := re.fullmatch(r"reply-(\d+)", name):
        r = await asyncio.to_thread(db.get_report, int(m.group(1)))
        if r:
            wav = await asyncio.to_thread(voice.tts, r["ticket"]["citizen_reply_audio_script"], voice.REPLY_STYLE, 12_000)
    return Response(wav or voice.SILENCE_WAV, media_type="audio/wav",
                    headers={"Cache-Control": "public, max-age=86400" if name == "greeting" else "no-store"})


@app.post("/voice/status")
async def voice_status(request: Request):
    """Twilio phone number > Voice > "Call status changes": POST {PUBLIC_URL}/voice/status
    When the call ends, text the caller the same reply in their language (they may have hung up early)."""
    form = await auth.verify_twilio(request)
    if form.get("CallStatus") != "completed" or not re.match(CA_SID, form.get("CallSid", "")):
        return Response(status_code=204)
    rid = await asyncio.to_thread(db.report_id_for_call, form["CallSid"])
    r = rid and await asyncio.to_thread(db.get_report, rid)
    if r and r["caller"]:
        await channels.send_sms([r["caller"]], _first_reply(r["ticket"], r["incident_id"]))
    return Response(status_code=204)


@app.post("/sms/incoming")
async def sms_incoming(request: Request):
    """Twilio phone number > Messaging > "A message comes in": POST {PUBLIC_URL}/sms/incoming
    A text report gets a reply in the same language, straight back in the response."""
    form = await auth.verify_twilio(request)
    body, sender = (form.get("Body") or "").strip(), form.get("From", "")
    if not body:
        return twiml("")
    asked, inc_id = updates.is_status_request(body)
    if asked:  # "STATUS" or "KW-12": where is my report? (never treated as a new report)
        reply = await asyncio.to_thread(updates.status_reply, sender, inc_id)
        return twiml(f"<Message>{xml_escape(reply[:480])}</Message>")
    try:
        res = await process_report(body[:4000], "sms", sender, timeout_ms=IN_CALL_AI_MS)
        reply = _first_reply(res["ticket"], res["incident"]["id"])
    except Exception:
        log.exception("SMS report failed")
        reply = "Report Kwara: we received your message. If you are in danger, call 112."
    return twiml(f"<Message>{xml_escape(reply[:480])}</Message>")


@app.get("/api/reports/{report_id}/recording")
async def report_recording(report_id: int, staff: dict = Depends(auth.require_staff)):
    """Play back the original call. Only the command centre and departments assigned to the incident."""
    r = await asyncio.to_thread(db.get_report, report_id)
    if not r or not r["recording_sid"]:
        raise HTTPException(404, "No recording")
    _require_access(r["incident_id"], staff)
    try:
        audio = await channels.fetch_recording(r["recording_sid"])
    except Exception as e:  # noqa: BLE001
        log.error("Recording %s unavailable: %s", r["recording_sid"], type(e).__name__)
        raise HTTPException(502, "Recording is not available from Twilio") from e
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=3600"})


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
            audio, mime = await channels.whatsapp_media(m[m["type"]]["id"])
            departments = await asyncio.to_thread(db.list_departments)
            text, ticket, engine = await asyncio.to_thread(triage_audio, audio, mime, departments)
            res = await process_report(text, "whatsapp", sender, ticket=ticket, engine=engine, departments=departments)
            await channels.whatsapp_reply(sender, _first_reply(res["ticket"], res["incident"]["id"]))
            return
        else:
            return
        if text:
            asked, inc_id = updates.is_status_request(text)
            if asked:
                await channels.whatsapp_reply(sender, await asyncio.to_thread(updates.status_reply, sender, inc_id))
                return
            res = await process_report(text, "whatsapp", sender)
            await channels.whatsapp_reply(sender, _first_reply(res["ticket"], res["incident"]["id"]))
    except Exception:
        log.exception("WhatsApp processing failed")


# ---------- dashboard ----------
@app.get("/")
def index():
    return FileResponse(DASHBOARD)
