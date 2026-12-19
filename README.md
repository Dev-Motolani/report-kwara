# Report Kwara

One public phone number for all of Kwara State. A citizen **calls or texts in any language** (Yoruba, Hausa, Igbo, Pidgin, Nupe, English and more). Gemini listens, works out what happened and where, routes it to **every department that must act**, and **answers the caller in their own language** before they hang up. Each ministry or agency signs in and sees **only** its own incidents. The State Command Centre oversees everything.

```
Caller ──► Twilio number ──► /voice/incoming   greeting in English, Yoruba, Hausa, Igbo (Gemini voice) + record
                         ──► /voice/recorded   "please hold"
                         ──► /voice/process    Gemini listens to the audio: transcript + language + routing
                         ──► <Play> reply      Gemini speaks the reply in the caller's language
                         ──► /voice/status     at hang-up: the same reply by SMS
SMS ──► /sms/incoming ──► instant SMS reply in the same language        WhatsApp ──► /whatsapp/webhook
                                   ▼
        500 m / 2 h duplicate merging + trust scoring (Supabase Postgres + PostGIS)
                                   ▼
   departments' dashboards (Supabase Realtime) ── State Command Centre sees all, re-routes, plays back calls
                                   ▼
   Supabase Cron every 30 s ──► /api/cron/escalate ──► SMS to duty phones if CRITICAL work isn't acknowledged
```

## Set it up (step by step)

Do these in order. Steps marked **(done)** are already finished on the `report_kwara` Supabase project.

### 1. Supabase database (done)
Tables, row-level security, Realtime, PostGIS, the 13 departments and the Supabase Cron job are applied (`supabase/schema.sql`, then `supabase/cron.sql`).

### 2. Database connection string
```bash
.venv/bin/python scripts/set_database_url.py
```
Paste the string from Supabase **Connect → Transaction pooler** (port 6543) when asked, then type your database password (hidden). It tests the connection and saves `DATABASE_URL` in `.env`. If you forgot the password: **Project Settings → Database → Reset database password**.

### 3. Supabase sign-in settings (Authentication menu)
1. **Sign In / Providers → Email**: turn **off** "Allow new users to sign up". Only accounts you create can sign in.
2. **URL Configuration**: set **Site URL** to your Vercel address (step 5) and add `https://<your-app>.vercel.app/**` to **Redirect URLs**. Invite and password-reset links go there.
3. **Emails → SMTP Settings**: Supabase's built-in email only delivers to your own team's addresses and a few per hour. To invite ministry staff by email, add an SMTP provider (Resend, Brevo, Gmail). Without one, use **Add user → Create new user** with a password and **Auto Confirm User** ticked, and give the password to the person.

### 4. Keys (you paste these)
| Name | Where to get it |
|---|---|
| `GEMINI_API_KEY` | aistudio.google.com/apikey |
| `SUPABASE_SECRET_KEY` (recommended) | Supabase **Settings → API Keys → Secret key** (`sb_secret_…`). Lets admins create and remove staff sign-ins from **👥 Staff** in the dashboard. Server-only: never put it in `SUPABASE_ANON_KEY` |
| `GOOGLE_PLACE_API` (optional) | Google Cloud console: enable **Places API (New)**, create an API key restricted to it. Gives exact map pins for places callers name; without it the built-in Kwara landmark list is used |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio Console home page, "Account Info" |
| `TWILIO_PHONE_NUMBER` | your Twilio number, e.g. `+15551234567` |
| `CRON_SECRET` | Supabase **Integrations → Vault** → `report_kwara_cron_secret` → reveal → copy |
| `DATABASE_URL` | step 2 |
| `SUPABASE_URL`, `SUPABASE_ANON_KEY` | already in `.env` (the publishable key, never the secret key) |

### 5. Vercel
On vercel.com: **Add New → Project**, import `Dev-Motolani/report-kwara`. Under **Environment Variables** add every key from step 4 (plus `PUBLIC_URL` = the address Vercel gives you, e.g. `https://report-kwara.vercel.app`). Deploy. Every push to `main` redeploys. If you add or change a variable later, redeploy so it takes effect.

### 6. Tell Supabase Cron where the app is
Supabase **Integrations → Vault** → edit `report_kwara_app_url` → set it to your Vercel address (no trailing slash). Escalation checks start within 30 s. Check: **Integrations → Cron → report-kwara-escalate → History**, or in the SQL editor
`select status_code, left(content, 120) from net._http_response order by created desc limit 3;` (200 = working, 401 = `CRON_SECRET` in Vercel doesn't match Vault).

### 7. Twilio number
Twilio Console → **Phone Numbers → Manage → Active numbers** → your number:
- **Voice → A call comes in**: Webhook, `https://<your-app>.vercel.app/voice/incoming`, HTTP POST
- **Voice → Call status changes**: `https://<your-app>.vercel.app/voice/status`, HTTP POST
- **Messaging → A message comes in**: Webhook, `https://<your-app>.vercel.app/sms/incoming`, HTTP POST

Every Twilio request is signature-checked with your auth token against `PUBLIC_URL`, so it must be exactly the address above.

### 8. Staff accounts
Create yourself as `admin` first (see "Adding staff" below). After that, add everyone else from the dashboard: **👥 Staff → Add a person** (needs `SUPABASE_SECRET_KEY`). It creates the sign-in and shows a temporary password once; give it to the person privately, and they choose their own password when they first sign in. The same panel moves people between departments, issues a new temporary password, and removes access.

### 9. Try it
Call the number, speak in Yoruba/Hausa/Igbo/Pidgin, and watch the incident appear on the dashboard. You should hear the reply in your language and get the same text by SMS.

### Things to know (hackathon)
- **Twilio trial accounts** can only call/SMS **verified** numbers (Console → Verified Caller IDs), and messages start with "Sent from your Twilio trial account". Upgrade to remove both.
- Twilio doesn't sell Nigerian (+234) numbers; callers in Nigeria dial an international number. SMS to Nigerian networks may need a registered sender ID for reliable delivery.
- Gemini **understands** Yoruba, Hausa, Igbo and Pidgin well. Its **spoken** replies in Yoruba, Hausa and Igbo are less polished than in English: try a few calls, and change `GEMINI_TTS_VOICE` if you like another voice better. The SMS reply is always in the caller's language.
- If Gemini is down, calls are still saved with the recording and shown to the command centre as "not processed: listen", never dropped. Typed reports fall back to a keyword engine.
- Supabase's free plan pauses projects after a period of inactivity. For a real emergency line, use a paid plan.

## Test it

```bash
bash scripts/e2e_test.sh
```

Runs a phone call, SMS, routing, duplicate merging, Google Places, escalation, department access rules and the cron on a throwaway database with Twilio, Gemini and Google faked: no keys, no cost.

## Run it locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000. Without `DATABASE_URL` the data goes to a local SQLite file; without Supabase settings sign-in is off and you are the command centre. To receive real calls locally, run `ngrok http 8000`, set `PUBLIC_URL` to the ngrok address and point the Twilio webhooks at it.

## Departments and roles

- **Departments**: 13 are seeded on first start: police, community security, FRSC, fire, emergency health, PHC, SEMA, water, works, power, communications, education and environment. Each has a "handles" description, and the AI routes using those descriptions. To **onboard a ministry**, a command centre user opens **Departments → Onboard a department**. The AI routes to it from the next report onward, with no code change.
- **Routing**: one report can go to several departments, for example a crash with injuries goes to FRSC and Emergency Health. Each assignment has its own severity, instructions and status: New → Acknowledged → In progress → Resolved, or **Not ours**. The incident closes when every department is done. If every department rejects it, it shows as **Needs routing** for the command centre.
- **Who sees what**:

  | Role | Sees | Can do |
  |---|---|---|
  | `agent` (one department) | Only incidents assigned to its department; for co-assigned departments, only their name and status | Update its own assignment and add notes |
  | `admin` (State Command Centre) | Everything | Log reports, route or re-route, dismiss, onboard departments |

  This is enforced twice: in the API, and in database row-level security, which also covers Realtime.

### Escalation alerts (nothing critical sits unseen)
If a department hasn't acknowledged a **CRITICAL** assignment within **3 minutes**, its duty phone(s) get an SMS. After **10 minutes**, the command centre gets one too. For **HIGH** assignments the deadlines are 15 and 45 minutes (`ESCALATE_CRITICAL_MIN` / `ESCALATE_HIGH_MIN`). Each alert is sent at most once per level, even if checks overlap.
- **Duty phones**: in **Departments**, enter each department's on-call number(s), e.g. `0803 123 4567` (saved as `+2348031234567`). Staff can also get alerts via `staff.phone`. These numbers are internal; citizens only use the one public number.
- **On the dashboard**: overdue work shows a flashing ⏰ badge. Click **🔔 Turn on alerts** for a sound and a desktop notification when new critical work arrives.
- **Clock**: Supabase Cron calls `/api/cron/escalate` every 30 seconds (`supabase/cron.sql`). Locally the app checks every 30 s by itself.

### Adding staff by hand (first admin, or without `SUPABASE_SECRET_KEY`)
1. In Supabase, go to **Authentication → Providers → Email** and turn **off** "Allow new users to sign up".
2. Under **Authentication → Users → Add user**, create the person's account.
3. In the SQL Editor, link them to a department:
   ```sql
   -- a department officer (department ids are listed under Departments in the dashboard)
   insert into public.staff (user_id, role, department_id, email)
   select id, 'agent', 'frsc', email from auth.users where email = 'officer@frsc.example';

   -- a State Command Centre user
   insert into public.staff (user_id, role, email)
   select id, 'admin', email from auth.users where email = 'you@example.com';

   -- optional: a personal number for escalation SMS
   update public.staff set phone = '+2348031234567' where email = 'you@example.com';
   ```

### Security
- Caller phone numbers and call recordings are only visible to the command centre and the departments assigned to that incident, and only through the API. Browsers can never read the `reports` or `staff` tables, or departments' duty phones.
- **Twilio webhooks**: every request's `X-Twilio-Signature` is checked with `TWILIO_AUTH_TOKEN`. Audio URLs given to Twilio are signed too.
- **WhatsApp webhook**: `X-Hub-Signature-256` is checked with `WHATSAPP_APP_SECRET`.
- **Cron**: `/api/cron/escalate` needs `Authorization: Bearer <CRON_SECRET>`; the secret lives in Supabase Vault and Vercel only.
- **Fails closed**: on Vercel, missing sign-in settings or webhook secrets return 503 instead of leaving the app open. A secret Supabase key is never sent to browsers.

## API

All `/api/*` routes except `/api/config` need `Authorization: Bearer <Supabase access token>` from a staff user.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/me` | Your role and department |
| POST | `/api/report` | Command centre: `{"transcript": "...", "caller": "+234..."}` runs the full pipeline |
| GET | `/api/departments` / POST `/api/departments` | List departments / onboard one (command centre) |
| GET | `/api/incidents` | Your department's incidents; everything for the command centre (`?department=` filter) |
| GET | `/api/incidents/{id}` | Incident, its departments and every merged report |
| GET | `/api/reports/{id}/recording` | Play back the original call (MP3) |
| PATCH | `/api/departments/{id}` | Command centre: edit a department (description, duty phones, active) |
| GET/POST | `/api/cron/escalate` | Scheduler only (`Authorization: Bearer <CRON_SECRET>`): send overdue alerts |
| POST | `/api/assignments/{id}/status` | `{"status": "ACKNOWLEDGED", "note": "..."}`: a department updates its own part |
| POST | `/api/incidents/{id}/assign` | Command centre: route to another department |
| POST | `/api/incidents/{id}/status?status=DISMISSED` | Command centre: OPEN, RESOLVED or DISMISSED for the whole incident |
| GET | `/api/config` | Public Supabase URL and anon key for sign-in and Realtime (no auth) |

Twilio webhooks (signature-checked): `POST /voice/incoming`, `/voice/recorded`, `/voice/process`, `/voice/status`, `/sms/incoming`; `GET /voice/audio/{greeting|reply-N}?sig=` serves Gemini speech for `<Play>`.

## Files

- `app/triage.py`: Gemini prompt, multi-department routing from text or call audio (only existing departments allowed), keyword fallback
- `app/staff.py`: creates and removes staff sign-ins through the Supabase Auth admin API (👥 Staff)
- `app/geocode.py`: Google Places lookup of the place a caller named, limited to Kwara State
- `app/demo.py`: scripted demo callers for pitches (🎬 Demo in the command centre)
- `app/voice.py`: Gemini text-to-speech for the greeting and replies, signed audio URLs
- `app/channels.py`: Twilio SMS and recordings, WhatsApp, phone number normalisation
- `app/main.py`: API, Twilio call/SMS flow, WhatsApp, escalation
- `app/db.py`: incidents, department assignments, staff, deduplication (Supabase/PostGIS or SQLite)
- `app/auth.py`: staff sign-in checks and webhook verification
- `app/kwara.py`: the 16 LGAs and landmark coordinates
- `app/dashboard.html`: department and command-centre dashboard
- `supabase/schema.sql`, `supabase/cron.sql`: database, security rules, Realtime, Supabase Cron
- `index.py` + `pyproject.toml`: Vercel entrypoint and dependencies

## Next steps after the hackathon

- Live two-way voice conversation with Gemini Live (follow-up questions such as "is anyone trapped?"). It needs a WebSocket server (Twilio Media Streams), which Vercel functions can't host.
- Native-speaker recorded prompts for the greeting in Nupe, Bariba and Fulfulde.
- Staff management screen instead of SQL.
- Ignore repeated WhatsApp webhook deliveries by tracking message IDs.
