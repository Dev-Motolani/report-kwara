"""Storage: incidents, the departments assigned to them, and staff scoping. 500 m / 2 h deduplication.

DATABASE_URL set   -> Supabase Postgres + PostGIS (ST_DWithin), used in production / on Vercel.
DATABASE_URL unset -> local SQLite file with a haversine check, for offline demos and tests.
The same SQL runs on both: %s placeholders become ? and SQLite gets a now() function.
"""
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

log = logging.getLogger("db")

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
# A non-postgres value (e.g. the https project URL pasted into the wrong field) must not silently fall back
# to SQLite: on Vercel that file is wiped between requests and reports would be lost.
CONFIG_ERROR = "" if (USE_PG or not DATABASE_URL) else (
    "DATABASE_URL must be the postgres connection string (Supabase > Connect > Transaction pooler, "
    "starts with postgresql://), not the project URL or a key.")
DB_PATH = Path(os.getenv("SQLITE_PATH", Path(__file__).resolve().parent.parent / "report_kwara.db"))
DEDUP_RADIUS_M = 500
DEDUP_WINDOW_S = 2 * 3600
SEVERITY_RANK = {"LOW": 0, "MODERATE": 1, "HIGH": 2, "CRITICAL": 3}
ASSIGNMENT_STATUSES = ("NEW", "ACKNOWLEDGED", "IN_PROGRESS", "RESOLVED", "REJECTED")
ACTIVE_ASSIGNMENT = ("NEW", "ACKNOWLEDGED", "IN_PROGRESS")

INCIDENT_COLS = ("id, created_at, updated_at, category, urgency, lga, landmark, summary, "
                 "lat, lng, report_count, trust_score, status, needs_verification")
ASSIGNMENT_COLS = ("a.id, a.incident_id, a.department_id, d.name AS department_name, a.severity, "
                   "a.action_required, a.reason, a.status, a.note, a.created_at, a.updated_at, a.escalation_level")

# Seeded on first start when the departments table is empty. Admins add more through the API.
# "handles" is what the AI reads to decide where a report goes, so keep it specific.
DEFAULT_DEPARTMENTS = [
    ("police", "Nigeria Police Force, Kwara State Command",
     "Crime in progress, robbery, kidnapping, armed attacks, gunshots, communal clashes, riots, "
     "assault, scene security at serious crashes or fires."),
    ("community_security", "Kwara State Community Security (Vigilante & Forest Guards)",
     "Rural and forest-area security: bandits, kidnappers in bush or farm areas, cattle rustling, "
     "farmer-herder clashes, suspicious armed groups near villages."),
    ("frsc", "Federal Road Safety Corps, Kwara Sector Command",
     "Road crashes, vehicles overturned or trapped, highway obstructions, crash rescue and traffic control."),
    ("fire", "Kwara State Fire Service",
     "Fires in homes, markets, vehicles, bush or tankers; gas leaks; people trapped in buildings or wreckage."),
    ("health_emergency", "Kwara State Ministry of Health (Ambulance & Hospitals)",
     "Injured or critically ill people needing an ambulance or hospital: crash victims, burns, gunshot wounds, "
     "obstetric emergencies, unconscious persons, mass-casualty events, suspected disease outbreaks."),
    ("phc", "Kwara State Primary Health Care Development Agency (KWSPHCDA)",
     "Problems at Primary Health Care centres: no staff, no drugs or vaccines, closed or damaged PHC, "
     "community health concerns needing follow-up."),
    ("sema", "Kwara State Emergency Management Agency (SEMA)",
     "Floods, windstorms, building collapse, erosion disasters, displaced families, relief materials."),
    ("water", "Kwara State Ministry of Water Resources",
     "Broken boreholes, water scarcity, burst pipes, contaminated water sources."),
    ("works", "Kwara State Ministry of Works & Transport",
     "Damaged or washed-out roads, collapsed bridges, dangerous potholes, blocked road drains, fallen trees on roads."),
    ("power", "Ministry of Energy / IBEDC Liaison",
     "Fallen electric poles, exploded or faulty transformers, exposed live wires, prolonged power outages."),
    ("communications", "Kwara State Ministry of Communications",
     "Telecom network outages, vandalised masts or fibre cables, and public information or announcements "
     "needed during major incidents."),
    ("education", "Kwara State Ministry of Education",
     "Damaged or unsafe schools, incidents at schools, pupils at risk."),
    ("environment", "Kwara State Ministry of Environment",
     "Refuse dumps, blocked drainage, pollution, erosion threatening homes, environmental hazards."),
]

if USE_PG:
    import psycopg
    from psycopg.rows import dict_row


@contextmanager
def conn():
    if CONFIG_ERROR:
        raise RuntimeError(CONFIG_ERROR)
    if USE_PG:
        # prepare_threshold=None: required for Supabase's transaction pooler (port 6543)
        with psycopg.connect(DATABASE_URL, row_factory=dict_row, prepare_threshold=None, connect_timeout=10) as c:
            yield c
    else:
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        c.create_function("now", 0, time.time)
        try:
            with c:
                yield c
        finally:
            c.close()


def _x(c, sql: str, params=()):
    return c.execute(sql if USE_PG else sql.replace("%s", "?"), params)


def _in(values) -> str:
    return ",".join(["%s"] * len(values))


def _row(r) -> dict:
    d = dict(r)
    for k in ("created_at", "updated_at"):
        if isinstance(d.get(k), datetime):
            d[k] = d[k].timestamp()
    if "needs_verification" in d:
        d["needs_verification"] = bool(d["needs_verification"])
    if "active" in d:
        d["active"] = bool(d["active"])
    return d


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS departments (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, handles TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    alert_phone TEXT, created_at REAL DEFAULT (now())
);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL, updated_at REAL,
    category TEXT, urgency TEXT, lga TEXT, landmark TEXT,
    summary TEXT, agency TEXT, lat REAL, lng REAL,
    report_count INTEGER DEFAULT 1, trust_score INTEGER,
    status TEXT DEFAULT 'OPEN', needs_verification INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER, created_at REAL, channel TEXT, caller TEXT,
    transcript TEXT, ticket_json TEXT, engine TEXT, recording_sid TEXT, call_sid TEXT
);
CREATE TABLE IF NOT EXISTS incident_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    department_id TEXT NOT NULL REFERENCES departments(id),
    severity TEXT NOT NULL, action_required TEXT, reason TEXT,
    status TEXT NOT NULL DEFAULT 'NEW', note TEXT,
    created_at REAL, updated_at REAL, updated_by TEXT,
    new_since REAL, escalation_level INTEGER NOT NULL DEFAULT 0, escalated_at REAL,
    UNIQUE (incident_id, department_id)
);
CREATE TABLE IF NOT EXISTS staff (
    user_id TEXT PRIMARY KEY, role TEXT NOT NULL DEFAULT 'agent',
    department_id TEXT REFERENCES departments(id), email TEXT, phone TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS caller_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    dept_key TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, created_at REAL,
    UNIQUE (incident_id, dept_key, kind)
);
CREATE TABLE IF NOT EXISTS demo_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_at REAL NOT NULL, label TEXT, language TEXT, channel TEXT,
    transcript TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', incident_id INTEGER, error TEXT,
    created_by TEXT, created_at REAL DEFAULT (now()), claimed_at REAL, done_at REAL
);
"""

SQLITE_ADDED_COLUMNS = [
    ("departments", "alert_phone TEXT"), ("staff", "phone TEXT"),
    ("incident_assignments", "new_since REAL"), ("incident_assignments", "escalation_level INTEGER NOT NULL DEFAULT 0"),
    ("incident_assignments", "escalated_at REAL"),
    ("reports", "recording_sid TEXT"), ("reports", "call_sid TEXT"),
]


def init():
    """Create SQLite tables locally (Postgres tables come from supabase/schema.sql) and seed departments."""
    if CONFIG_ERROR:
        return
    try:
        with conn() as c:
            if not USE_PG:
                c.executescript(SQLITE_SCHEMA)
                for table, col in SQLITE_ADDED_COLUMNS:
                    if col.split()[0] not in [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            if _x(c, "SELECT count(*) AS n FROM departments").fetchone()["n"] == 0:
                for d in DEFAULT_DEPARTMENTS:
                    _x(c, "INSERT INTO departments (id, name, handles) VALUES (%s,%s,%s) ON CONFLICT (id) DO NOTHING", d)
                log.info("Seeded %d departments", len(DEFAULT_DEPARTMENTS))
    except Exception as e:  # e.g. schema not applied yet: the API reports errors per request instead of crashing
        log.error("Database init failed: %s", type(e).__name__)


# ---------- departments & staff ----------
def list_departments(active_only=True) -> list[dict]:
    with conn() as c:
        q = "SELECT id, name, handles, active, alert_phone FROM departments" + (" WHERE active" if USE_PG and active_only else
                                                                  " WHERE active=1" if active_only else "")
        return [_row(r) for r in _x(c, q + " ORDER BY id").fetchall()]


def add_department(dept_id: str, name: str, handles: str, alert_phone: str | None = None) -> dict:
    with conn() as c:
        _x(c, "INSERT INTO departments (id, name, handles, alert_phone) VALUES (%s,%s,%s,%s)",
           (dept_id, name, handles, alert_phone))
        return _row(_x(c, "SELECT id, name, handles, active, alert_phone FROM departments WHERE id=%s",
                       (dept_id,)).fetchone())


def update_department(dept_id: str, fields: dict) -> dict | None:
    allowed = {k: v for k, v in fields.items() if k in ("name", "handles", "active", "alert_phone")}
    with conn() as c:
        if allowed:
            sets = ", ".join(f"{k}=%s" for k in allowed)
            _x(c, f"UPDATE departments SET {sets} WHERE id=%s", (*allowed.values(), dept_id))
        r = _x(c, "SELECT id, name, handles, active, alert_phone FROM departments WHERE id=%s", (dept_id,)).fetchone()
        return _row(r) if r else None


def get_staff(user_id: str) -> dict | None:
    with conn() as c:
        r = _x(c, """SELECT s.user_id, s.role, s.department_id, d.name AS department_name
                     FROM staff s LEFT JOIN departments d ON d.id = s.department_id
                     WHERE s.user_id = %s""", (str(user_id),)).fetchone()
        return dict(r) if r else None


def list_staff() -> list[dict]:
    """Everyone who can sign in, with their department. On Supabase, also when they last signed in."""
    with conn() as c:
        if USE_PG:
            rows = c.execute("""SELECT s.user_id::text AS user_id, s.role, s.department_id, d.name AS department_name,
                                       coalesce(u.email, s.email) AS email, s.phone, s.created_at,
                                       u.last_sign_in_at,
                                       coalesce((u.raw_user_meta_data->>'must_change_password')::boolean, false)
                                         AS must_change_password
                                FROM staff s LEFT JOIN departments d ON d.id = s.department_id
                                LEFT JOIN auth.users u ON u.id = s.user_id
                                ORDER BY s.role, d.name NULLS FIRST, email""").fetchall()
        else:
            rows = c.execute("""SELECT s.user_id, s.role, s.department_id, d.name AS department_name, s.email, s.phone,
                                       s.created_at, NULL AS last_sign_in_at, 0 AS must_change_password
                                FROM staff s LEFT JOIN departments d ON d.id = s.department_id
                                ORDER BY s.role, d.name, s.email""").fetchall()
        out = []
        for r in rows:
            d = _row(r)
            if isinstance(d.get("last_sign_in_at"), datetime):
                d["last_sign_in_at"] = d["last_sign_in_at"].timestamp()
            d["must_change_password"] = bool(d.get("must_change_password"))
            out.append(d)
        return out


def upsert_staff(user_id: str, role: str, department_id: str | None, email: str, phone: str | None) -> None:
    with conn() as c:
        _x(c, """INSERT INTO staff (user_id, role, department_id, email, phone, created_at)
                 VALUES (%s,%s,%s,%s,%s,""" + ("now()" if USE_PG else "%s") + """)
                 ON CONFLICT (user_id) DO UPDATE SET role=excluded.role, department_id=excluded.department_id,
                   email=excluded.email, phone=excluded.phone""",
           (user_id, role, department_id, email, phone) + (() if USE_PG else (time.time(),)))


def update_staff(user_id: str, fields: dict) -> bool:
    allowed = {k: v for k, v in fields.items() if k in ("role", "department_id", "phone")}
    with conn() as c:
        if allowed:
            sets = ", ".join(f"{k}=%s" for k in allowed)
            _x(c, f"UPDATE staff SET {sets} WHERE user_id=%s", (*allowed.values(), user_id))
        return _x(c, "SELECT 1 FROM staff WHERE user_id=%s", (user_id,)).fetchone() is not None


def delete_staff(user_id: str) -> None:
    with conn() as c:
        _x(c, "DELETE FROM staff WHERE user_id=%s", (user_id,))


def count_admins() -> int:
    with conn() as c:
        r = _x(c, "SELECT count(*) AS n FROM staff WHERE role='admin'").fetchone()
        return int(dict(r)["n"])


# ---------- incidents ----------
def _find_match(c, category, lat, lng):
    if USE_PG:
        # serialize concurrent reports of the same category so 15 simultaneous callers make 1 incident
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (category,))
        return c.execute(
            f"""SELECT {INCIDENT_COLS} FROM incidents
                WHERE status='OPEN' AND category=%s AND updated_at > now() - make_interval(secs => %s)
                  AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
                ORDER BY updated_at DESC LIMIT 1""",
            (category, DEDUP_WINDOW_S, lng, lat, DEDUP_RADIUS_M),
        ).fetchone()
    rows = c.execute(
        "SELECT * FROM incidents WHERE status='OPEN' AND category=? AND updated_at>?",
        (category, time.time() - DEDUP_WINDOW_S),
    ).fetchall()
    return next((r for r in rows if _dist_m(lat, lng, r["lat"], r["lng"]) <= DEDUP_RADIUS_M), None)


def _dist_m(lat1, lng1, lat2, lng2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _upsert_assignment(c, incident_id, a) -> bool:
    """Add a department to an incident, or raise its severity if a new report makes it worse. True if added."""
    cur = _x(c, "SELECT id, severity, status FROM incident_assignments WHERE incident_id=%s AND department_id=%s",
             (incident_id, a["department_id"])).fetchone()
    if cur is None:
        _x(c, """INSERT INTO incident_assignments
                 (incident_id, department_id, severity, action_required, reason, status, created_at, updated_at, new_since)
                 VALUES (%s,%s,%s,%s,%s,'NEW',now(),now(),now())""",
           (incident_id, a["department_id"], a["severity"], a["action_required"], a["reason"]))
        return True
    if SEVERITY_RANK[a["severity"]] > SEVERITY_RANK[cur["severity"]]:
        # escalated: newer, more serious instructions replace the old ones; a closed assignment reopens
        reopen = cur["status"] in ("RESOLVED", "REJECTED")
        _x(c, """UPDATE incident_assignments SET severity=%s, action_required=%s, reason=%s, updated_at=now()
                 WHERE id=%s""", (a["severity"], a["action_required"], a["reason"], cur["id"]))
        if reopen:  # closed work comes back: a fresh escalation clock
            _x(c, """UPDATE incident_assignments SET status='NEW', new_since=now(), escalation_level=0, escalated_at=NULL
                     WHERE id=%s""", (cur["id"],))
        elif cur["status"] == "NEW":  # still unacknowledged: keep the clock, apply the stricter deadlines afresh
            _x(c, "UPDATE incident_assignments SET escalation_level=0, escalated_at=NULL WHERE id=%s", (cur["id"],))
    return False


SPAM_DISMISS_TRUST = 30  # unclear reports at or below this trust are filed away; above it a human must review


def upsert_incident(ticket, assignments, lat, lng, lga, channel, caller, transcript, engine,
                    recording_sid=None, call_sid=None) -> tuple[dict, bool, list]:
    """Record a report. Merges into a nearby open incident of the same category.

    assignments: [{department_id, severity, action_required, reason}] already validated against active departments.
    Returns (incident, is_new, newly_added_department_ids); incident["report_id"] is the report just stored.
    Unclear or unprocessed reports never merge (their location is unknown) and are only filed away
    automatically when clearly a prank (trust <= SPAM_DISMISS_TRUST); otherwise the command centre reviews them.
    """
    unclear = ticket.category == "SPAM_UNCLEAR"
    with conn() as c:
        match = None if unclear else _find_match(c, ticket.category, lat, lng)
        if match:
            urg = max(match["urgency"], ticket.urgency, key=SEVERITY_RANK.get)
            trust = min(100, max(match["trust_score"] or 0, ticket.trust_score) + 10)  # corroboration
            _x(c, "UPDATE incidents SET report_count=report_count+1, urgency=%s, trust_score=%s, updated_at=now() WHERE id=%s",
               (urg, trust, match["id"]))
            inc_id, is_new = match["id"], False
        else:
            status = "DISMISSED" if unclear and ticket.trust_score <= SPAM_DISMISS_TRUST else "OPEN"
            vals = (ticket.category, ticket.urgency, lga, ticket.specific_landmark, ticket.incident_summary,
                    lat, lng, ticket.trust_score, ticket.requires_community_verification, status)
            if USE_PG:
                inc_id = c.execute(
                    """INSERT INTO incidents (category, urgency, lga, landmark, summary, lat, lng,
                       trust_score, needs_verification, status, geom)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography)
                       RETURNING id""", vals + (lng, lat)).fetchone()["id"]
            else:
                inc_id = c.execute(
                    """INSERT INTO incidents (category, urgency, lga, landmark, summary, lat, lng,
                       trust_score, needs_verification, status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,now(),now()) RETURNING id""", vals).fetchone()["id"]
            is_new = True
        added = [a["department_id"] for a in assignments if _upsert_assignment(c, inc_id, a)]
        report_id = _x(c, """INSERT INTO reports (incident_id, created_at, channel, caller, transcript, ticket_json, engine,
                                                  recording_sid, call_sid)
                             VALUES (%s,now(),%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                       (inc_id, channel, caller, transcript, ticket.model_dump_json(), engine, recording_sid,
                        call_sid)).fetchone()["id"]
    inc = get_incident(inc_id, with_reports=False)
    inc["report_id"] = report_id
    return inc, is_new, added


def get_report(report_id: int) -> dict | None:
    with conn() as c:
        r = _x(c, """SELECT id, incident_id, channel, caller, ticket_json, engine, recording_sid, call_sid
                     FROM reports WHERE id=%s""", (report_id,)).fetchone()
    if not r:
        return None
    r = _row(r)
    t = r.pop("ticket_json")
    r["ticket"] = t if isinstance(t, dict) else json.loads(t)
    return r


def report_id_for_call(call_sid: str) -> int | None:
    with conn() as c:
        r = _x(c, "SELECT id FROM reports WHERE call_sid=%s ORDER BY id DESC LIMIT 1", (call_sid,)).fetchone()
        return r["id"] if r else None


def _assignments_for(c, incident_ids) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {i: [] for i in incident_ids}
    if not incident_ids:
        return out
    rows = _x(c, f"""SELECT {ASSIGNMENT_COLS} FROM incident_assignments a JOIN departments d ON d.id = a.department_id
                     WHERE a.incident_id IN ({_in(incident_ids)}) ORDER BY a.id""", tuple(incident_ids)).fetchall()
    for r in rows:
        out[r["incident_id"]].append(_row(r))
    return out


def list_incidents(department_id: str | None = None, include_dismissed=False) -> list[dict]:
    """All incidents (command centre), or only those assigned to one department."""
    where, params = [], []
    if not include_dismissed:
        where.append("status != 'DISMISSED'")
    if department_id:
        where.append("id IN (SELECT incident_id FROM incident_assignments WHERE department_id = %s)")
        params.append(department_id)
    q = f"SELECT {INCIDENT_COLS} FROM incidents" + (" WHERE " + " AND ".join(where) if where else "")
    with conn() as c:
        incs = [_row(r) for r in _x(c, q + " ORDER BY updated_at DESC LIMIT 500", tuple(params)).fetchall()]
        by_id = _assignments_for(c, [i["id"] for i in incs])
    for i in incs:
        i["assignments"] = by_id[i["id"]]
    return incs


def get_incident(inc_id: int, with_reports=True) -> dict | None:
    with conn() as c:
        inc = _x(c, f"SELECT {INCIDENT_COLS} FROM incidents WHERE id=%s", (inc_id,)).fetchone()
        if not inc:
            return None
        d = _row(inc)
        d["assignments"] = _assignments_for(c, [inc_id])[inc_id]
        if with_reports:
            d["reports"] = []
            for r in _x(c, """SELECT id, created_at, channel, caller, transcript, ticket_json, engine, recording_sid
                              FROM reports WHERE incident_id=%s ORDER BY created_at""", (inc_id,)).fetchall():
                r = _row(r)
                r["has_recording"] = bool(r.pop("recording_sid"))
                t = r.pop("ticket_json")
                r["ticket"] = t if isinstance(t, dict) else json.loads(t)
                d["reports"].append(r)
        return d


def set_incident_status(inc_id: int, status: str):
    with conn() as c:
        _x(c, "UPDATE incidents SET status=%s, updated_at=now() WHERE id=%s", (status, inc_id))


# ---------- assignments ----------
def get_assignment(assignment_id: int) -> dict | None:
    with conn() as c:
        r = _x(c, f"""SELECT {ASSIGNMENT_COLS} FROM incident_assignments a JOIN departments d ON d.id = a.department_id
                      WHERE a.id=%s""", (assignment_id,)).fetchone()
        return _row(r) if r else None


def update_assignment(assignment_id: int, status: str, note: str | None, user_id: str) -> int:
    """Change one department's status. Closes the incident when every department is done. Returns incident id."""
    with conn() as c:
        inc_id = _x(c, "SELECT incident_id FROM incident_assignments WHERE id=%s", (assignment_id,)).fetchone()["incident_id"]
        _x(c, """UPDATE incident_assignments SET status=%s, note=COALESCE(%s, note), updated_by=%s, updated_at=now()
                 WHERE id=%s""", (status, note, str(user_id), assignment_id))
        if status == "NEW":  # sent back to the department: start the escalation clock again
            _x(c, """UPDATE incident_assignments SET new_since=now(), escalation_level=0, escalated_at=NULL
                     WHERE id=%s""", (assignment_id,))
        statuses = [r["status"] for r in _x(c, "SELECT status FROM incident_assignments WHERE incident_id=%s",
                                            (inc_id,)).fetchall()]
        done = statuses and all(s in ("RESOLVED", "REJECTED") for s in statuses) and "RESOLVED" in statuses
        cur = _x(c, "SELECT status FROM incidents WHERE id=%s", (inc_id,)).fetchone()["status"]
        if done and cur == "OPEN":
            _x(c, "UPDATE incidents SET status='RESOLVED', updated_at=now() WHERE id=%s", (inc_id,))
        elif not done and cur == "RESOLVED":
            _x(c, "UPDATE incidents SET status='OPEN', updated_at=now() WHERE id=%s", (inc_id,))
        else:
            _x(c, "UPDATE incidents SET updated_at=now() WHERE id=%s", (inc_id,))  # wake Realtime listeners
        return inc_id


def add_assignment(inc_id: int, department_id: str, severity: str, action_required: str, reason: str) -> bool:
    with conn() as c:
        added = _upsert_assignment(c, inc_id, {"department_id": department_id, "severity": severity,
                                               "action_required": action_required, "reason": reason})
        _x(c, "UPDATE incidents SET status=CASE WHEN status='RESOLVED' THEN 'OPEN' ELSE status END, updated_at=now() "
              "WHERE id=%s", (inc_id,))
        return added


def department_has_incident(department_id: str, inc_id: int) -> bool:
    with conn() as c:
        return _x(c, "SELECT 1 FROM incident_assignments WHERE incident_id=%s AND department_id=%s",
                  (inc_id, department_id)).fetchone() is not None


# ---------- caller updates ----------
def claim_caller_update(incident_id: int, dept_key: str, kind: str, cap: int | None) -> bool:
    """Record that callers are being told `kind` (once per incident, department and kind). False if it was
    already sent, or if `cap` progress updates have gone out for this incident already."""
    with conn() as c:
        if cap is not None:
            n = _x(c, "SELECT count(*) AS n FROM caller_updates WHERE incident_id=%s", (incident_id,)).fetchone()["n"]
            if n >= cap:
                return False
        r = _x(c, """INSERT INTO caller_updates (incident_id, dept_key, kind, created_at) VALUES (%s,%s,%s,now())
                     ON CONFLICT (incident_id, dept_key, kind) DO NOTHING RETURNING id""",
               (incident_id, dept_key or "", kind)).fetchone()
        return r is not None


def list_caller_updates(incident_id: int) -> list[dict]:
    with conn() as c:
        return [_row(r) for r in _x(c, """SELECT dept_key, kind, created_at FROM caller_updates
                                          WHERE incident_id=%s ORDER BY id""", (incident_id,)).fetchall()]


PHONE_LIKE = re.compile(r"^\+?\d{7,15}$")


def incident_callers(incident_id: int) -> list[dict]:
    """Everyone who reported this incident from a real phone or WhatsApp number, with their latest language."""
    with conn() as c:
        rows = _x(c, """SELECT channel, caller, ticket_json FROM reports WHERE incident_id=%s ORDER BY id""",
                  (incident_id,)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        caller = (r["caller"] or "").strip()
        if r["channel"] not in ("voice", "sms", "whatsapp") or not PHONE_LIKE.match(caller):
            continue
        t = r["ticket_json"]
        t = t if isinstance(t, dict) else json.loads(t or "{}")
        out[caller] = {"channel": r["channel"], "caller": caller, "language": t.get("detected_language")}
    return list(out.values())


def caller_incident(caller: str, incident_id: int | None = None) -> dict | None:
    """The incident this number reported (that one, or its latest), and the language it last spoke."""
    if not (caller or "").strip():
        return None
    with conn() as c:
        if incident_id is None:
            r = _x(c, "SELECT incident_id, ticket_json FROM reports WHERE caller=%s ORDER BY id DESC LIMIT 1",
                   (caller,)).fetchone()
        else:
            r = _x(c, """SELECT incident_id, ticket_json FROM reports WHERE caller=%s AND incident_id=%s
                         ORDER BY id DESC LIMIT 1""", (caller, incident_id)).fetchone()
    if not r or r["incident_id"] is None:
        return None
    t = r["ticket_json"]
    t = t if isinstance(t, dict) else json.loads(t or "{}")
    inc = get_incident(r["incident_id"], with_reports=False)
    return {"incident": inc, "language": t.get("detected_language")} if inc else None


# ---------- escalation ----------
def due_for_escalation(severity: str, level: int, minutes: float) -> list[dict]:
    """NEW assignments of this severity, on open incidents, unacknowledged for `minutes`, not yet at `level`."""
    age = ("a.new_since < now() - make_interval(secs => %s)" if USE_PG else "a.new_since < now() - %s")
    with conn() as c:
        rows = _x(c, f"""SELECT a.id, a.incident_id, a.department_id, d.name AS department_name, a.severity,
                                a.action_required, i.summary, i.landmark, i.lga
                         FROM incident_assignments a
                         JOIN incidents i ON i.id = a.incident_id
                         JOIN departments d ON d.id = a.department_id
                         WHERE a.status = 'NEW' AND i.status = 'OPEN' AND a.severity = %s
                           AND a.escalation_level < %s AND {age}
                         ORDER BY a.new_since LIMIT 200""", (severity, level, minutes * 60)).fetchall()
        return [_row(r) for r in rows]


def mark_escalated(assignment_id: int, level: int) -> bool:
    """Claim the escalation so overlapping scheduler runs never send the same alert twice."""
    with conn() as c:
        r = _x(c, """UPDATE incident_assignments SET escalation_level=%s, escalated_at=now()
                     WHERE id=%s AND status='NEW' AND escalation_level < %s RETURNING id""",
               (level, assignment_id, level)).fetchone()
        return r is not None


def _split_phones(*values) -> list[str]:
    out = []
    for v in values:
        for p in (v or "").split(","):
            p = p.strip()
            if p and p not in out:
                out.append(p)
    return out


def department_alert_phones(department_id: str) -> list[str]:
    with conn() as c:
        d = _x(c, "SELECT alert_phone FROM departments WHERE id=%s", (department_id,)).fetchone()
        staff = _x(c, "SELECT phone FROM staff WHERE department_id=%s AND phone IS NOT NULL", (department_id,)).fetchall()
        return _split_phones(d["alert_phone"] if d else None, *[s["phone"] for s in staff])


def command_centre_phones() -> list[str]:
    with conn() as c:
        return _split_phones(*[s["phone"] for s in _x(c, "SELECT phone FROM staff WHERE role='admin' AND phone IS NOT NULL").fetchall()])


# ---------- scheduled demo callers (pitches) ----------
DEMO_COLS = "id, run_at, label, language, channel, transcript, status, incident_id, error, created_at, done_at"
DEMO_STUCK_S = 180  # a call claimed but not finished after this long (function killed) is marked failed


def _times(r) -> dict:
    d = dict(r)
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.timestamp()
    return d


def add_demo_calls(items: list[dict], user_id: str) -> int:
    """items: [{run_at (unix seconds), label, language, channel, transcript}]"""
    run_at = "to_timestamp(%s)" if USE_PG else "%s"
    with conn() as c:
        for it in items:
            _x(c, f"""INSERT INTO demo_calls (run_at, label, language, channel, transcript, created_by)
                      VALUES ({run_at},%s,%s,%s,%s,%s)""",
               (it["run_at"], it["label"], it["language"], it["channel"], it["transcript"], str(user_id)))
    return len(items)


def list_demo_calls(limit: int = 80) -> list[dict]:
    with conn() as c:
        rows = _x(c, f"SELECT {DEMO_COLS} FROM demo_calls ORDER BY run_at DESC, id DESC LIMIT %s", (limit,)).fetchall()
        return [_times(r) for r in rows]


def claim_due_demo_calls(limit: int = 5) -> list[dict]:
    """Take due calls for processing. Each is claimed once, even if the cron and a dashboard run at the same time."""
    stuck = "claimed_at < now() - make_interval(secs => %s)" if USE_PG else "claimed_at < now() - %s"
    lock = " FOR UPDATE SKIP LOCKED" if USE_PG else ""
    with conn() as c:
        _x(c, f"""UPDATE demo_calls SET status='FAILED', error='Timed out while processing', done_at=now()
                  WHERE status='RUNNING' AND {stuck}""", (DEMO_STUCK_S,))
        rows = _x(c, f"""UPDATE demo_calls SET status='RUNNING', claimed_at=now()
                         WHERE id IN (SELECT id FROM demo_calls WHERE status='PENDING' AND run_at <= now()
                                      ORDER BY run_at, id LIMIT %s{lock})
                         RETURNING {DEMO_COLS}""", (limit,)).fetchall()
        return sorted((_times(r) for r in rows), key=lambda r: (r["run_at"], r["id"]))


def finish_demo_call(call_id: int, incident_id: int | None, error: str | None = None):
    with conn() as c:
        _x(c, "UPDATE demo_calls SET status=%s, incident_id=%s, error=%s, done_at=now() WHERE id=%s",
           ("FAILED" if error else "DONE", incident_id, error, call_id))


def cancel_demo_calls(call_id: int | None = None) -> int:
    with conn() as c:
        if call_id is None:
            cur = _x(c, "UPDATE demo_calls SET status='CANCELLED', done_at=now() WHERE status='PENDING'")
        else:
            cur = _x(c, "UPDATE demo_calls SET status='CANCELLED', done_at=now() WHERE status='PENDING' AND id=%s",
                     (call_id,))
        return cur.rowcount


def clear_demo(caller: str) -> int:
    """Delete incidents that only demo callers reported (real reports are never touched), and the demo history.
    Assignments and reports go with their incident (ON DELETE CASCADE)."""
    with conn() as c:
        ids = [r["id"] for r in _x(c, """SELECT i.id FROM incidents i
                                          WHERE EXISTS (SELECT 1 FROM reports r WHERE r.incident_id=i.id AND r.caller=%s)
                                            AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.incident_id=i.id
                                                            AND (r.caller IS NULL OR r.caller<>%s))""",
                                       (caller, caller)).fetchall()]
        if ids:
            if not USE_PG:  # SQLite doesn't enforce the cascade unless foreign keys are switched on
                _x(c, f"DELETE FROM incident_assignments WHERE incident_id IN ({_in(ids)})", ids)
                _x(c, f"DELETE FROM reports WHERE incident_id IN ({_in(ids)})", ids)
            _x(c, f"DELETE FROM incidents WHERE id IN ({_in(ids)})", ids)
        _x(c, "DELETE FROM demo_calls WHERE status <> 'PENDING' AND status <> 'RUNNING'")
        return len(ids)
