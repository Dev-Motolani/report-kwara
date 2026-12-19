"""Creating and removing staff sign-ins from the dashboard, through the Supabase Auth admin API.

Needs SUPABASE_SECRET_KEY (Supabase > Settings > API Keys > Secret key, `sb_secret_...`). It stays on the server: it is
never sent to browsers and is only used for these admin calls. Without it the Staff panel still lists staff, and new
accounts are added in the Supabase dashboard as before.

New accounts get a temporary password that the command centre hands over (Supabase's built-in email is limited to a
few messages an hour). `must_change_password` in the user's metadata makes the dashboard ask for a new password at
first sign-in.
"""
import logging
import os
import secrets

import httpx
from fastapi import HTTPException

from . import auth

log = logging.getLogger("staff")

_KEY = (os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
KEY_ERROR = ""
if _KEY and not auth._is_secret_key(_KEY):
    KEY_ERROR = ("SUPABASE_SECRET_KEY is not a secret key. Copy the Secret key (sb_secret_...) from "
                 "Supabase > Settings > API Keys.")
    log.error(KEY_ERROR)
    _KEY = ""


def can_manage() -> tuple[bool, str]:
    """Whether accounts can be created from the dashboard, and if not, what to do about it."""
    if not auth.AUTH_ENABLED:
        return False, "Sign-in is off (local demo mode), so there are no accounts to create."
    if KEY_ERROR:
        return False, KEY_ERROR
    if not _KEY:
        return False, ("To create accounts here, add SUPABASE_SECRET_KEY in Vercel (Supabase > Settings > API Keys > "
                       "Secret key) and redeploy. Until then, add people in Supabase > Authentication > Users.")
    return True, ""


def temp_password() -> str:
    """Readable, e.g. 'Kw7m-Rp4x-Tz9q': upper, lower, digit and symbol, no look-alike characters."""
    upper, lower, digits = "ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnpqrstuvwxyz", "23456789"
    groups = []
    for _ in range(3):
        g = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits), secrets.choice(lower)]
        groups.append("".join(g))
    return "-".join(groups)


async def _admin(method: str, path: str, body: dict | None = None) -> httpx.Response:
    ok, why = can_manage()
    if not ok:
        raise HTTPException(503, why)
    try:
        async with httpx.AsyncClient(timeout=15) as h:
            return await h.request(method, f"{auth.SUPABASE_URL}/auth/v1/admin/{path}", json=body,
                                   headers={"apikey": _KEY, "Authorization": f"Bearer {_KEY}"})
    except httpx.HTTPError as e:
        log.error("Supabase Auth admin API unreachable: %s", type(e).__name__)
        raise HTTPException(503, "Could not reach Supabase Auth. Try again.")


def _fail(r: httpx.Response, doing: str):
    try:
        j = r.json()
        msg = j.get("msg") or j.get("message") or j.get("error_description") or j.get("error") or ""
    except ValueError:
        msg = ""
    log.error("Supabase Auth refused to %s: HTTP %s %s", doing, r.status_code, str(msg)[:200])
    if r.status_code in (401, 403):
        raise HTTPException(503, "Supabase rejected SUPABASE_SECRET_KEY. Check it is this project's Secret key.")
    raise HTTPException(400, f"Supabase could not {doing}: {msg or 'HTTP ' + str(r.status_code)}")


async def find_user(email: str) -> dict | None:
    email = email.strip().lower()
    for page in range(1, 21):  # 20 x 200 accounts is far beyond a state's staff list
        r = await _admin("GET", f"users?page={page}&per_page=200")
        if r.status_code != 200:
            _fail(r, "look up accounts")
        users = r.json().get("users", [])
        for u in users:
            if (u.get("email") or "").lower() == email:
                return u
        if len(users) < 200:
            return None
    return None


async def create_user(email: str, password: str) -> dict:
    r = await _admin("POST", "users", {"email": email.strip().lower(), "password": password, "email_confirm": True,
                                       "user_metadata": {"must_change_password": True}})
    if r.status_code not in (200, 201):
        _fail(r, "create the account")
    return r.json()


async def set_password(user_id: str, password: str):
    r = await _admin("PUT", f"users/{user_id}", {"password": password, "user_metadata": {"must_change_password": True}})
    if r.status_code != 200:
        _fail(r, "set a new password")


async def delete_user(user_id: str):
    r = await _admin("DELETE", f"users/{user_id}")
    if r.status_code not in (200, 204, 404):
        _fail(r, "delete the account")
