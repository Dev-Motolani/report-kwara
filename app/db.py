"""Storage with 500 m / 2 h deduplication.

DATABASE_URL set   -> Supabase Postgres + PostGIS (ST_DWithin), used in production / on Vercel.
DATABASE_URL unset -> local SQLite file with a haversine check, for offline demos.
"""
import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
# A non-postgres value (e.g. the https project URL pasted into the wrong field) must not silently fall back
# to SQLite: on Vercel that file is wiped between requests and reports would be lost.
CONFIG_ERROR = "" if (USE_PG or not DATABASE_URL) else (
    "DATABASE_URL must be the postgres connection string (Supabase > Connect > Transaction pooler, "
    "starts with postgresql://), not the project URL or a key.")
DB_PATH = Path(__file__).resolve().parent.parent / "report_kwara.db"
DEDUP_RADIUS_M = 500
DEDUP_WINDOW_S = 2 * 3600
URGENCY_RANK = {"LOW": 0, "MODERATE": 1, "HIGH": 2, "CRITICAL": 3}

INCIDENT_COLS = ("id, created_at, updated_at, category, urgency, lga, landmark, summary, agency, "
                 "lat, lng, report_count, trust_score, status, needs_verification")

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
        try:
            with c:
                yield c
        finally:
            c.close()


def _q(sql: str) -> str:
    return sql if USE_PG else sql.replace("%s", "?")


def _row(r) -> dict:
    d = dict(r)
    for k in ("created_at", "updated_at"):
        if isinstance(d.get(k), datetime):
            d[k] = d[k].timestamp()
    if "needs_verification" in d:
        d["needs_verification"] = bool(d["needs_verification"])
    return d


def init():
    """Create SQLite tables locally. Postgres schema is applied from supabase/schema.sql."""
    if USE_PG or CONFIG_ERROR:
        return
    with conn() as c:
        c.executescript("""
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
            transcript TEXT, ticket_json TEXT, engine TEXT
        );
        """)


def _dist_m(lat1, lng1, lat2, lng2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _find_match(c, category, lat, lng):
    if USE_PG:
        # serialize concurrent reports of the same category so 15 simultaneous callers make 1 incident
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (category,))
        return c.execute(
            f"""SELECT {INCIDENT_COLS} FROM incidents
                WHERE status IN ('OPEN','DISPATCHED') AND category=%s AND updated_at > now() - make_interval(secs => %s)
                  AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
                ORDER BY updated_at DESC LIMIT 1""",
            (category, DEDUP_WINDOW_S, lng, lat, DEDUP_RADIUS_M),
        ).fetchone()
    rows = c.execute(
        "SELECT * FROM incidents WHERE status IN ('OPEN','DISPATCHED') AND category=? AND updated_at>?",
        (category, time.time() - DEDUP_WINDOW_S),
    ).fetchall()
    return next((r for r in rows if _dist_m(lat, lng, r["lat"], r["lng"]) <= DEDUP_RADIUS_M), None)


def upsert_incident(ticket, lat, lng, lga, channel, caller, transcript, engine) -> tuple[dict, bool]:
    """Insert report; merge into a nearby open incident of the same category. Returns (incident, is_new)."""
    now = "now()" if USE_PG else str(time.time())
    with conn() as c:
        match = _find_match(c, ticket.category, lat, lng)
        if match:
            urg = max(match["urgency"], ticket.urgency, key=URGENCY_RANK.get)
            trust = min(100, max(match["trust_score"] or 0, ticket.trust_score) + 10)  # corroboration
            c.execute(
                _q(f"UPDATE incidents SET report_count=report_count+1, urgency=%s, trust_score=%s, updated_at={now} WHERE id=%s"),
                (urg, trust, match["id"]),
            )
            inc_id, is_new = match["id"], False
        else:
            status = "DISMISSED" if ticket.category == "SPAM_UNCLEAR" else "OPEN"
            vals = (ticket.category, ticket.urgency, lga, ticket.specific_landmark, ticket.incident_summary,
                    ticket.assigned_agency, lat, lng, ticket.trust_score,
                    ticket.requires_community_verification, status)
            if USE_PG:
                inc_id = c.execute(
                    """INSERT INTO incidents (category, urgency, lga, landmark, summary, agency, lat, lng,
                       trust_score, needs_verification, status, geom)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography)
                       RETURNING id""",
                    vals + (lng, lat),
                ).fetchone()["id"]
            else:
                inc_id = c.execute(
                    """INSERT INTO incidents (category, urgency, lga, landmark, summary, agency, lat, lng,
                       trust_score, needs_verification, status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    vals + (time.time(), time.time()),
                ).lastrowid
            is_new = True
        c.execute(
            _q(f"INSERT INTO reports (incident_id, created_at, channel, caller, transcript, ticket_json, engine) "
               f"VALUES (%s,{now},%s,%s,%s,%s,%s)"),
            (inc_id, channel, caller, transcript, ticket.model_dump_json(), engine),
        )
        inc = c.execute(_q(f"SELECT {INCIDENT_COLS} FROM incidents WHERE id=%s"), (inc_id,)).fetchone()
        return _row(inc), is_new


def list_incidents(include_dismissed=False):
    q = f"SELECT {INCIDENT_COLS} FROM incidents" + ("" if include_dismissed else " WHERE status!='DISMISSED'")
    with conn() as c:
        return [_row(r) for r in c.execute(q + " ORDER BY updated_at DESC LIMIT 500").fetchall()]


def get_incident(inc_id: int):
    with conn() as c:
        inc = c.execute(_q(f"SELECT {INCIDENT_COLS} FROM incidents WHERE id=%s"), (inc_id,)).fetchone()
        if not inc:
            return None
        reps = c.execute(
            _q("SELECT id, incident_id, created_at, channel, caller, transcript, ticket_json, engine "
               "FROM reports WHERE incident_id=%s ORDER BY created_at"), (inc_id,)
        ).fetchall()
        d = _row(inc)
        d["reports"] = []
        for r in reps:
            r = _row(r)
            t = r.pop("ticket_json")
            r["ticket"] = t if isinstance(t, dict) else json.loads(t)
            d["reports"].append(r)
        return d


def set_status(inc_id: int, status: str):
    now = "now()" if USE_PG else str(time.time())
    with conn() as c:
        c.execute(_q(f"UPDATE incidents SET status=%s, updated_at={now} WHERE id=%s"), (status, inc_id))


def is_staff(user_id: str) -> bool:
    """Staff allowlist lives in Postgres. In local SQLite mode every signed-in user counts as staff."""
    if not USE_PG:
        return True
    with conn() as c:
        return c.execute("SELECT 1 FROM staff WHERE user_id = %s", (user_id,)).fetchone() is not None
