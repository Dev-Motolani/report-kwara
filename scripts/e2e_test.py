"""End-to-end test of Report Kwara: phone call, SMS, routing, dedup, Google Places, escalation, department scoping
and cron, on a throwaway SQLite database with Twilio, Gemini and Google Places faked (no keys, no cost).

    bash scripts/e2e_test.sh
"""
import base64, hashlib, hmac, re, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import httpx
from fastapi.testclient import TestClient

import app.main as M
from app import auth, channels, db, voice, triage

results = []
def check(name, cond, info=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))

c = TestClient(M.app)
TOKEN = "test-auth-token"

def tw(path, form, sign=True):
    url = "http://testserver" + path
    sig = base64.b64encode(hmac.new(TOKEN.encode(), (url + "".join(k + form[k] for k in sorted(form))).encode(), hashlib.sha1).digest()).decode()
    return c.post(path, data=form, headers={"X-Twilio-Signature": sig} if sign else {})

sms_out = []
async def fake_sms(to, message):
    sms_out.append((list(to), message)); return {"sent": len(to), "failed": []}
channels.send_sms = fake_sms
async def fake_fetch(sid): return b"ID3-fake-mp3"
channels.fetch_recording = fake_fetch
voice.tts = lambda text, style=None, timeout_ms=None: voice._wav(b"\x00\x00" * 800, 8000)

deps = db.list_departments()
def fake_audio(audio, mime, departments, timeout_ms=None):
    text = "Iná ń jó ní ọjà Ipata, Ilorin. Fire at Ipata market, people trapped"
    t = triage.rule_triage(text, departments)
    t.citizen_reply_audio_script = "A ti gbọ́. Àwọn panápaná ń bọ̀. Ẹ jìnnà sí iná náà."
    t.detected_language = "Yoruba"
    t.specific_landmark = "Ipata market"
    return text, t, "gemini"
M.triage_audio = fake_audio

# Google Places: Ipata market resolves to a precise point in Ilorin East
places_q = []
def fake_post(url, json, timeout, headers):
    places_q.append(json["textQuery"])
    return httpx.Response(200, json={"places": [{"displayName": {"text": "Ipata Market"}, "formattedAddress": "Ipata, Ilorin",
        "location": {"latitude": 8.5056, "longitude": 4.5604},
        "addressComponents": [{"longText": "Ilorin East", "types": ["administrative_area_level_2"]},
                              {"longText": "Kwara", "types": ["administrative_area_level_1"]}]}]})
httpx.post = fake_post

print("--- phone call ---")
CA = "CA" + "a" * 32; RE = "RE" + "b" * 32
check("fake (unsigned) call rejected", tw("/voice/incoming", {"CallSid": CA, "From": "+2348030000001"}, sign=False).status_code == 403)
r = tw("/voice/incoming", {"CallSid": CA, "From": "+2348030000001"})
check("call answered with greeting + recording", r.status_code == 200 and "<Record" in r.text and ("<Play>" in r.text or "<Say" in r.text))
r = tw("/voice/recorded", {"CallSid": CA, "RecordingSid": RE, "RecordingDuration": "0"})
check("silent caller told to call again", "did not hear" in r.text)
r = tw("/voice/recorded", {"CallSid": CA, "RecordingSid": RE, "RecordingDuration": "12"})
check("caller asked to hold, then processed", "Please hold" in r.text and f"/voice/process?rec={RE}" in r.text)
r = tw(f"/voice/process?rec={RE}", {"CallSid": CA, "From": "+2348030000001"})
m = re.search(r"<Play>([^<]+)</Play>", r.text)
check("reply played in caller's language (Gemini voice)", r.status_code == 200 and m is not None, r.text[:200])
reply_url = m.group(1).replace("&amp;", "&").replace("http://testserver", "")
a = c.get(reply_url)
check("reply audio served", a.status_code == 200 and a.headers["content-type"] == "audio/wav")
check("tampered audio link refused", c.get(reply_url[:-3] + "zzz").status_code == 403)
inc = c.get("/api/incidents").json()[0]
check("incident created from the call", inc["category"] == "ACCIDENT_MEDICAL" and inc["urgency"] == "CRITICAL", str(inc)[:200])
check("Google Places pin used (Ipata, Ilorin East)", abs(inc["lat"] - 8.5056) < 1e-6 and inc["lga"] == "Ilorin East",
      f"{inc['lat']},{inc['lng']} {inc['lga']}")
check("Places query was the place the caller named", places_q and places_q[0].startswith("Ipata market"), str(places_q))
depts_on = sorted(x["department_id"] for x in inc["assignments"])
check("routed to fire (+ ambulance)", "fire" in depts_on, str(depts_on))
r = tw("/voice/status", {"CallSid": CA, "CallStatus": "completed", "From": "+2348030000001"})
check("SMS of the reply sent at hang-up", r.status_code == 204 and sms_out and sms_out[-1][0] == ["+2348030000001"]
      and "panápaná" in sms_out[-1][1], str(sms_out[-1:]))
detail = c.get(f"/api/incidents/{inc['id']}").json()
rep = detail["reports"][0]
check("recording available to the command centre", rep.get("has_recording") is True)

print("--- SMS ---")
_real_triage = M.triage
def gemini_like(text, departments, timeout_ms=None):  # Gemini extracts the place name; the keyword engine can't
    t, e = _real_triage(text, departments, timeout_ms)
    if "ipata" in text.lower():
        t.specific_landmark = "Ipata market"
    return t, "gemini"
M.triage = gemini_like
r = tw("/sms/incoming", {"From": "+2348030000002", "Body": "Armed robbers at Tanke junction now, they have guns"})
check("SMS report answered in the same reply", r.status_code == 200 and "<Message>" in r.text)
sec = [i for i in c.get("/api/incidents").json() if i["category"] == "SECURITY"]
check("SMS became a police incident", sec and any(a["department_id"] == "police" for a in sec[0]["assignments"]))
before = c.get(f"/api/incidents/{inc['id']}").json()["report_count"]
r = tw("/sms/incoming", {"From": "+2348030000003", "Body": "Fire still burning at Ipata market Ilorin, smoke everywhere"})
after = c.get(f"/api/incidents/{inc['id']}").json()["report_count"]
check("second report of the same fire merged (dedup)", after == before + 1, f"{before}->{after}")

print("--- command centre ---")
r = c.post(f"/api/incidents/{inc['id']}/assign", json={"department_id": "sema", "severity": "HIGH", "action_required": "Relief materials for traders"})
check("command centre routes to another department", r.status_code == 200 and any(a["department_id"] == "sema" for a in r.json()["assignments"]))
check("unknown department refused", c.post(f"/api/incidents/{inc['id']}/assign", json={"department_id": "nasa", "severity": "LOW", "action_required": "xyz"}).status_code == 400)
r = c.patch("/api/departments/fire", json={"alert_phone": "0803 123 4567"})
check("duty phone saved in +234 format", r.status_code == 200 and r.json()["alert_phone"] == "+2348031234567", str(r.json())[:120])
check("invalid duty phone refused", c.patch("/api/departments/fire", json={"alert_phone": "12"}).status_code == 422)

print("--- escalation ---")
with db.conn() as k:
    k.execute("UPDATE incident_assignments SET new_since = now() - 400 WHERE department_id='fire'")
sms_out.clear()
import asyncio
alerts = asyncio.run(M.run_escalations())
fire1 = [x for x in alerts if x["department_id"] == "fire" and x["level"] == 1]
check("fire duty phone texted after 3 min unacknowledged", fire1 and any("+2348031234567" in to for to, _ in sms_out), str(alerts))
check("each alert sent once", not [x for x in asyncio.run(M.run_escalations()) if x["department_id"] == "fire" and x["level"] == 1])
with db.conn() as k:
    k.execute("UPDATE incident_assignments SET new_since = now() - 700 WHERE department_id='fire'")
check("escalated to command centre after 10 min", any(x["department_id"] == "fire" and x["level"] == 2 for x in asyncio.run(M.run_escalations())))

print("--- department view (fire service staff) ---")
fire_staff = {"id": "u-fire", "email": "fire@test", "role": "agent", "department_id": "fire", "department_name": "Fire"}
M.app.dependency_overrides[auth.require_staff] = lambda: fire_staff
mine = c.get("/api/incidents").json()
check("fire sees only incidents assigned to fire", mine and all(any(a["department_id"] == "fire" for a in i["assignments"]) for i in mine))
check("fire cannot open the police-only incident", c.get(f"/api/incidents/{sec[0]['id']}").status_code == 404)
d = c.get(f"/api/incidents/{inc['id']}").json()
others = [a for a in d["assignments"] if a["department_id"] != "fire"]
check("other departments' instructions hidden", others and all("action_required" not in a for a in others))
my_a = next(a for a in d["assignments"] if a["department_id"] == "fire")
check("fire acknowledges its task", c.post(f"/api/assignments/{my_a['id']}/status", json={"status": "ACKNOWLEDGED"}).status_code == 200)
pol = next(a for a in db.get_incident(inc["id"])["assignments"] if a["department_id"] != "fire")
check("fire cannot change another department's task", c.post(f"/api/assignments/{pol['id']}/status", json={"status": "RESOLVED"}).status_code == 404)
check("only command centre can reset to NEW", c.post(f"/api/assignments/{my_a['id']}/status", json={"status": "NEW"}).status_code == 403)
check("duty phones hidden from departments", all("alert_phone" not in x for x in c.get("/api/departments").json()))
M.app.dependency_overrides.clear()

print("--- caller updates ---")
from app import updates
fire_inc = c.get(f"/api/incidents/{inc['id']}").json()
to_caller1 = [m for to, m in sms_out if to == ["+2348030000001"]]
check("caller told help is still being arranged when nobody acknowledges", any(f"KW-{inc['id']}" in m and "112" in m for m in to_caller1),
      str(to_caller1))
check("caller told in Yoruba (language of their call)", any("ewu" in m for m in to_caller1), str(to_caller1))
check("caller told when the Fire Service acknowledged", any("Fire" in m and "gba iroyin" in m for m in to_caller1), str(to_caller1))
check("second caller (SMS, English) told too", any(to == ["+2348030000003"] and "Fire Service has received" in m for to, m in sms_out),
      str([x for x in sms_out if x[0] == ["+2348030000003"]]))
n = len(sms_out)
fa = next(a for a in fire_inc["assignments"] if a["department_id"] == "fire")
c.post(f"/api/assignments/{fa['id']}/status", json={"status": "ACKNOWLEDGED"})
check("the same update is never sent twice", len(sms_out) == n, str(sms_out[n:]))
c.post(f"/api/assignments/{fa['id']}/status", json={"status": "IN_PROGRESS", "note": "Officer Bello en route, gate code 1234"})
new = sms_out[n:]
check("caller told work has started", any("bere ise" in m for to, m in new), str(new))
check("staff notes never reach the caller", not any("Bello" in m or "1234" in m for to, m in sms_out))
count = len(c.get("/api/incidents").json())
r = tw("/sms/incoming", {"From": "+2348030000003", "Body": "STATUS"})
check("STATUS answered with the latest state", "<Message>" in r.text and f"KW-{inc['id']}" in r.text and "started work" in r.text, r.text)
check("STATUS is not filed as a new report", len(c.get("/api/incidents").json()) == count)
r = tw("/sms/incoming", {"From": "+2348030000003", "Body": f"kw-{sec[0]['id']}"})
check("a caller cannot look up someone else's report", "found no report" in r.text, r.text)
r = tw("/sms/incoming", {"From": "+2348039999999", "Body": "status"})
check("unknown number gets how-to-report", "found no report" in r.text, r.text)
r = tw("/sms/incoming", {"From": "+2348030000005", "Body": "Pipe burst flooding the road at Challenge roundabout Ilorin"})
check("first SMS reply carries the reference and STATUS hint", re.search(r"KW-\d+.*STATUS", r.text) is not None, r.text)
check("a long message mentioning status is still a report", not updates.is_status_request("What is the status of the fire at Ipata market, still burning")[0])
for a in c.get(f"/api/incidents/{inc['id']}").json()["assignments"]:
    c.post(f"/api/assignments/{a['id']}/status", json={"status": "RESOLVED"})
check("callers told when the incident is resolved", any(to == ["+2348030000003"] and "resolved" in m for to, m in sms_out[n:]))
r = tw("/sms/incoming", {"From": "+2348030000003", "Body": "Status"})
check("STATUS after resolution says resolved", "resolved" in r.text, r.text)

print("--- cron ---")
check("cron without secret refused", c.post("/api/cron/escalate").status_code == 401)
check("cron with secret works", c.post("/api/cron/escalate", headers={"Authorization": "Bearer test-cron"}).status_code == 200)

print("--- staff accounts (Supabase Auth faked) ---")
import uuid
from app import staff as staff_admin
auth.AUTH_ENABLED, auth.LOCKED = True, False
ADMIN_ID = str(uuid.uuid4())
users = {ADMIN_ID: {"id": ADMIN_ID, "email": "boss@kwara.test", "password": "x", "user_metadata": {}}}
tokens = {"tok-admin": ADMIN_ID}
async def fake_fetch_user(token):
    uid = tokens.get(token); return users.get(uid) if uid else None
auth._fetch_user = fake_fetch_user
class R:
    def __init__(self, code, body=None): self.status_code, self._b = code, body or {}
    def json(self): return self._b
async def fake_admin(method, path, body=None):
    ok, why = staff_admin.can_manage()
    if not ok: raise M.HTTPException(503, why)
    if method == "GET": return R(200, {"users": list(users.values())})
    if method == "POST":
        if any(u["email"] == body["email"] for u in users.values()): return R(422, {"msg": "email_exists"})
        uid = str(uuid.uuid4()); users[uid] = {"id": uid, "email": body["email"], "password": body["password"],
                                               "user_metadata": body["user_metadata"]}; return R(200, users[uid])
    uid = path.split("/")[1]
    if method == "PUT": users[uid].update(password=body["password"], user_metadata=body["user_metadata"]); return R(200, users[uid])
    if method == "DELETE": users.pop(uid, None); return R(200)
staff_admin._admin = fake_admin
db.upsert_staff(ADMIN_ID, "admin", None, "boss@kwara.test", None)
A = {"Authorization": "Bearer tok-admin"}
staff_admin._KEY = ""
r = c.get("/api/staff", headers=A).json()
check("without the secret key: list works, creating is off with a clear reason", r["can_create"] is False and "SUPABASE_SECRET_KEY" in r["reason"])
check("without the secret key: create refused", c.post("/api/staff", headers=A, json={"email": "a@b.ng", "role": "agent", "department_id": "fire"}).status_code == 503)
staff_admin._KEY = "sb_secret_fake"
check("signed-out request refused", c.get("/api/staff").status_code == 401)
r = c.post("/api/staff", headers=A, json={"email": "Officer@Fire.kw.gov.ng", "role": "agent", "department_id": "fire", "phone": "0803 111 2222"})
d = r.json()
pw = d.get("temp_password") or ""
check("officer account created with a temporary password", r.status_code == 200 and len(pw) == 14 and any(ch.isupper() for ch in pw) and any(ch.isdigit() for ch in pw), str(d)[:200])
check("email lower-cased, department and phone saved", d["staff"]["email"] == "officer@fire.kw.gov.ng" and d["staff"]["department_id"] == "fire" and d["staff"]["phone"] == "+2348031112222")
fire_id = d["staff"]["user_id"]
check("new account must change its password", users[fire_id]["user_metadata"].get("must_change_password") is True)
check("adding the same person twice refused", c.post("/api/staff", headers=A, json={"email": "officer@fire.kw.gov.ng", "role": "agent", "department_id": "fire"}).status_code == 409)
check("officer without a department refused", c.post("/api/staff", headers=A, json={"email": "x@y.ng", "role": "agent"}).status_code == 400)
users["pre"] = {"id": str(uuid.uuid4()), "email": "existing@police.ng", "password": "old", "user_metadata": {}}
r = c.post("/api/staff", headers=A, json={"email": "existing@police.ng", "role": "agent", "department_id": "police"}).json()
check("existing Supabase account linked, no password issued", r["existing_account"] and r["temp_password"] is None)
tokens["tok-fire"] = fire_id
me_ = c.get("/api/me", headers={"Authorization": "Bearer tok-fire"}).json()
check("new officer signs in and lands in the fire department", me_.get("department_id") == "fire" and me_.get("role") == "agent", str(me_))
check("officer cannot open the staff panel", c.get("/api/staff", headers={"Authorization": "Bearer tok-fire"}).status_code == 403)
r = c.patch(f"/api/staff/{fire_id}", headers=A, json={"role": "agent", "department_id": "police"})
check("moved to another department", r.status_code == 200 and r.json()["department_id"] == "police")
check("move takes effect at once", c.get("/api/me", headers={"Authorization": "Bearer tok-fire"}).json()["department_id"] == "police")
r = c.post(f"/api/staff/{fire_id}/password", headers=A).json()
check("new temporary password issued", users[fire_id]["password"] == r["temp_password"] and r["temp_password"] != pw)
check("admin cannot demote themselves", c.patch(f"/api/staff/{ADMIN_ID}", headers=A, json={"role": "agent", "department_id": "fire"}).status_code == 400)
check("admin cannot remove themselves", c.delete(f"/api/staff/{ADMIN_ID}", headers=A).status_code == 400)
check("bad id refused", c.delete("/api/staff/not-a-uuid", headers=A).status_code == 422)
r = c.delete(f"/api/staff/{fire_id}", headers=A)
check("removed: sign-in deleted", r.status_code == 200 and fire_id not in users)
check("removed person loses access immediately", c.get("/api/me", headers={"Authorization": "Bearer tok-fire"}).status_code in (401, 403))
auth.AUTH_ENABLED = False

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
