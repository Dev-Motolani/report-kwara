"""Staff authentication (Supabase Auth) and webhook verification.

Auth is enforced whenever SUPABASE_URL is set. With no Supabase config it is off for local offline demos,
but on Vercel (VERCEL env var present) missing config fails closed instead of leaving the API open.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time

import httpx
from fastapi import Header, HTTPException, Request

from . import db

log = logging.getLogger("auth")

def _is_secret_key(key: str) -> bool:
    """True for keys that bypass RLS: new-style sb_secret_ keys and legacy service_role JWTs."""
    if key.startswith("sb_secret_"):
        return True
    parts = key.split(".")
    if len(parts) == 3:
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            return payload.get("role") == "service_role"
        except ValueError:
            return False
    return False


SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
ON_VERCEL = bool(os.getenv("VERCEL"))
_errors: list[str] = []

# Both values are sent to every browser, so anything that isn't the public URL and public key is withheld.
_LOCAL_URL = re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", SUPABASE_URL)  # supabase start / tests
if SUPABASE_URL and not (SUPABASE_URL.startswith("https://") or _LOCAL_URL):
    SUPABASE_URL = ""
    _errors.append("SUPABASE_URL must be the project URL (https://<ref>.supabase.co); "
                   "it currently holds something else, possibly a key in the wrong field.")
if _is_secret_key(SUPABASE_ANON_KEY):
    SUPABASE_ANON_KEY = ""
    _errors.append("SUPABASE_ANON_KEY holds a SECRET key: use the publishable (anon) key, "
                   "and rotate the secret key in Supabase if it was ever deployed.")
if not _errors and bool(SUPABASE_URL) != bool(SUPABASE_ANON_KEY):
    _errors.append("Set both SUPABASE_URL and SUPABASE_ANON_KEY.")
if db.CONFIG_ERROR:
    _errors.append(db.CONFIG_ERROR)

CONFIG_ERROR = " ".join(_errors)
for e in _errors:
    log.error(e)

AUTH_ENABLED = bool(SUPABASE_URL and SUPABASE_ANON_KEY) and not CONFIG_ERROR
# Fail closed when Supabase is half-configured or misconfigured, and always on Vercel without auth.
LOCKED = bool(CONFIG_ERROR) or (ON_VERCEL and not AUTH_ENABLED)

if not AUTH_ENABLED and not LOCKED:
    log.warning("SUPABASE_URL/SUPABASE_ANON_KEY not set: dashboard auth is OFF (local demo mode)")

_cache: dict[str, tuple[float, dict]] = {}  # token -> (expires_at, user)
CACHE_S = 60


async def _fetch_user(token: str) -> dict | None:
    hit = _cache.get(token)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=10) as h:
            r = await h.get(f"{SUPABASE_URL}/auth/v1/user",
                            headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON_KEY})
    except httpx.HTTPError:
        log.exception("Supabase Auth unreachable")
        raise HTTPException(503, "Auth service unreachable")
    if r.status_code != 200:
        return None
    user = r.json()
    if len(_cache) > 1000:
        _cache.clear()
    _cache[token] = (time.time() + CACHE_S, user)
    return user


LOCAL_ADMIN = {"id": "local", "email": "local-demo", "role": "admin", "department_id": None,
               "department_name": "State Command Centre (local demo)"}


async def require_staff(authorization: str = Header("")) -> dict:
    """FastAPI dependency: a signed-in user on the staff list.

    Returns {id, email, role ('admin' | 'agent'), department_id, department_name}. Agents only ever see and act on
    their own department's assignments; admins are the State Command Centre and see everything.
    """
    if LOCKED:
        raise HTTPException(503, CONFIG_ERROR or "Server auth is not configured (set SUPABASE_URL and SUPABASE_ANON_KEY)")
    if not AUTH_ENABLED:
        return LOCAL_ADMIN
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Sign in required")
    user = await _fetch_user(token)
    if not user:
        raise HTTPException(401, "Session expired, sign in again")
    staff = db.get_staff(user["id"])
    if not staff:
        raise HTTPException(403, "This account is not on the staff list")
    if staff["role"] != "admin" and not staff["department_id"]:
        raise HTTPException(403, "This account has no department. Ask the command centre to assign one.")
    return {"id": user["id"], "email": user.get("email", ""), "role": staff["role"],
            "department_id": staff["department_id"],
            "department_name": staff["department_name"] or "State Command Centre"}


async def require_admin(authorization: str = Header("")) -> dict:
    staff = await require_staff(authorization)
    if staff["role"] != "admin":
        raise HTTPException(403, "Only the State Command Centre can do this")
    return staff


# ---------- webhooks ----------
async def verify_whatsapp(request: Request) -> bytes:
    """Check Meta's X-Hub-Signature-256 (HMAC-SHA256 of the raw body with the app secret). Returns the body."""
    body = await request.body()
    secret = os.getenv("WHATSAPP_APP_SECRET", "")
    if not secret:
        if ON_VERCEL:
            raise HTTPException(503, "WHATSAPP_APP_SECRET not configured")
        return body
    sent = request.headers.get("x-hub-signature-256", "")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sent, expected):
        raise HTTPException(401, "Bad signature")
    return body


def _public_base(request: Request) -> str:
    """The base URL Twilio called. PUBLIC_URL if it is set to an https address, else what the proxy reports
    (Vercel sets x-forwarded-proto / x-forwarded-host)."""
    configured = os.getenv("PUBLIC_URL", "").rstrip("/")
    if configured.startswith("https://"):
        return configured
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}"


async def verify_twilio(request: Request) -> dict:
    """Check X-Twilio-Signature: base64(HMAC-SHA1(auth token, full URL + every POST field sorted by name)).
    Returns the form fields. Fails closed on Vercel when TWILIO_AUTH_TOKEN is missing."""
    form = {k: str(v) for k, v in (await request.form()).multi_items()}
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not token:
        if ON_VERCEL:
            raise HTTPException(503, "TWILIO_AUTH_TOKEN not configured")
        return form
    url = _public_base(request) + request.url.path + (f"?{request.url.query}" if request.url.query else "")
    payload = url + "".join(k + form[k] for k in sorted(form))
    expected = base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    if not hmac.compare_digest(request.headers.get("x-twilio-signature", ""), expected):
        log.warning("Rejected a Twilio webhook with a bad signature for %s. If every call fails, set PUBLIC_URL "
                    "to the exact https address configured in Twilio.", request.url.path)
        raise HTTPException(403, "Bad Twilio signature")
    return form


def verify_cron(authorization: str):
    """Scheduler calls carry `Authorization: Bearer <CRON_SECRET>` (Vercel Cron sends this automatically)."""
    secret = os.getenv("CRON_SECRET", "")
    if not secret:
        if ON_VERCEL:
            raise HTTPException(503, "CRON_SECRET not configured")
        return
    if not hmac.compare_digest(authorization, f"Bearer {secret}"):
        raise HTTPException(401, "Bad cron secret")
