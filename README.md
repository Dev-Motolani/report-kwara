# Report Kwara

**One phone number for every emergency in Kwara State. Speak any language. AI sends help.**

🔗 **Live dashboard:** https://reportkwara.vercel.app &nbsp;·&nbsp; 👤 Built solo by **Faloyo Motolani**

---

## Contents

1. [The problem](#the-problem)
2. [What Report Kwara does](#what-report-kwara-does)
3. [How it works](#how-it-works)
4. [Features](#features)
5. [Tech stack](#tech-stack)
6. [Run it locally](#run-it-locally)
7. [Tests](#tests)
8. [Deploy your own (step by step)](#deploy-your-own-step-by-step)
9. [Departments, roles and escalation](#departments-roles-and-escalation)
10. [Security](#security)
11. [API reference](#api-reference)
12. [Project layout](#project-layout)
13. [Known limits and next steps](#known-limits-and-next-steps)

---

## The problem

When something goes wrong in Kwara (a crash on the Jebba road, a market fire in Ilorin, a robbery at night), people don't know **which number to call**: police, FRSC, fire service, ambulance? Many are more comfortable in Yoruba, Hausa, Nupe or Pidgin than English. Ten people may report the same fire to ten different places, and nobody knows whether help is coming.

- **3.5M+** people live across Kwara's 16 LGAs.
- **1,901** people were caught in 247 road crashes in Kwara, Jan–Oct 2025; 138 died (FRSC Kwara Sector Command).
- **₦817M** of property was lost to fire in Kwara, Jun–Sep 2024 (Kwara State Government briefing).
- Nigeria's emergency line, **112**, suffers from low public awareness (NCC).

## What Report Kwara does

1. A citizen **calls or texts one number** and describes the emergency **in any language**.
2. **Gemini** listens, works out what happened and where, and routes it to **every agency that must act**, each with its own task.
3. The caller **hears a reply in their own language** before hanging up, and gets it by SMS with a reference number.
4. Each agency sees **only its own incidents** on a live dashboard. The **State Command Centre** sees everything.
5. If an agency ignores critical work, its **duty phone is texted**, then the command centre.
6. The caller is **kept informed**: they get a text when an agency acknowledges, starts work and resolves, and can text **STATUS** at any time.

## How it works

```
Caller ──► Twilio number ──► /voice/incoming   greeting (English, Yoruba, Hausa, Igbo) + record
                         ──► /voice/recorded   "please hold"
                         ──► /voice/process    Gemini listens: transcript + language + routing
                         ──► <Play> reply      Gemini speaks the reply in the caller's language
                         ──► /voice/status     at hang-up: the same reply by SMS, with a KW-reference
SMS ──► /sms/incoming ──► instant reply in the same language (or the latest state, for "STATUS")
WhatsApp ──► /whatsapp/webhook
                                   ▼
        Google Places pin · 500 m / 2 h duplicate merging · trust scoring  (Supabase Postgres + PostGIS)
                                   ▼
   agency dashboards (Supabase Realtime) ── Command Centre sees all, re-routes, plays back calls
                                   ▼
   agency presses Acknowledge / Start work / Resolved ──► callers texted in their language
                                   ▼
   Supabase Cron every 30 s ──► /api/cron/escalate ──► SMS to duty phones if critical work is ignored
```

## Features

| | |
|---|---|
| 🗣️ **Any language** | Yoruba, Hausa, Igbo, Pidgin, Nupe, Bariba, Fulfulde, Ebira, English, French, Arabic, mixed speech |
| 🧭 **Multi-agency routing** | One report can go to several agencies (e.g. a crash → FRSC + Emergency Health), each with its own severity, task and status |
| 📍 **Exact location** | Google Places finds the place the caller named, limited to Kwara; a built-in landmark list is the fallback |
| 🔁 **Duplicate merging** | Reports of the same event within 500 m and 2 h become one incident, raising its trust score |
| 🚫 **Prank filtering** | Obvious pranks and pocket dials are filed away; unclear but possibly real reports go to a human |
| ⏰ **Escalation** | Critical work not acknowledged in 3 min → agency duty phone texted; 10 min → command centre too |
| 📩 **Caller updates** | Texts in the caller's language when an agency acknowledges, starts work or resolves; `STATUS` / `KW-123` for the latest state |
| 🔒 **Agency isolation** | Each agency sees only its own incidents, enforced in the API and in database row-level security |
| 👥 **Staff panel** | The command centre adds, moves and removes agency logins from the dashboard |
| 🏢 **Onboarding** | A new agency added in the dashboard starts receiving reports immediately, with no code change |
| 🎧 **Call playback** | The command centre and assigned agencies can listen to the original call |
| 🎬 **Demo mode** | Scheduled demo callers for pitches, cleared with one click |
| 📱 **Phone layout** | The dashboard works on officers' phones |
| 🛟 **Never drops a call** | If the AI is down, the call is saved with its recording and flagged "not processed: listen" |

## Tech stack

| Part | Used for |
|---|---|
| **Twilio** | The phone number: voice calls, recordings, SMS |
| **Google Gemini** | Understanding audio and text in any language, routing, replies, spoken voice (TTS) |
| **Google Places API (New)** | Precise map pins for named places |
| **Supabase** | Postgres + PostGIS, Auth (staff sign-in), Realtime (live dashboards), Cron (escalation), Vault (secrets) |
| **FastAPI** on **Vercel** | The backend and dashboard |
| **Leaflet** | The map on the dashboard |

## Run it locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # then fill in the keys you have (all optional locally)
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000.

- Without `DATABASE_URL`, data goes to a local SQLite file.
- Without Supabase settings, sign-in is off and you are the command centre.
- Without Twilio, messages are written to the log instead of being sent.
- Without Gemini, typed reports use a keyword engine.
- To receive real calls locally, run `ngrok http 8000`, set `PUBLIC_URL` to the ngrok address and point the Twilio webhooks at it.

## Tests

```bash
bash scripts/e2e_test.sh
```

**66 end-to-end checks** on a throwaway database, with Twilio, Gemini and Google faked (no keys, no cost): phone call, SMS, routing, duplicate merging, Google Places, escalation, caller updates and `STATUS`, department access rules, staff accounts and the cron.

## Deploy your own (step by step)

Do these in order.

### 1. Supabase database
Create a Supabase project, then in the **SQL Editor** run `supabase/schema.sql`, then `supabase/cron.sql`. This creates the tables, row-level security, Realtime and the escalation cron job. Departments are seeded by the app on first start.

### 2. Database connection string
```bash
.venv/bin/python scripts/set_database_url.py
```
Paste the string from Supabase **Connect → Transaction pooler** (port 6543), then type your database password (hidden). It tests the connection and saves `DATABASE_URL` in `.env`. Forgot the password? **Project Settings → Database → Reset database password**.

### 3. Supabase sign-in settings (Authentication menu)
1. **Sign In / Providers → Email**: turn **off** "Allow new users to sign up", so only accounts you create can sign in.
2. **URL Configuration**: set **Site URL** to your Vercel address (step 5) and add `https://<your-app>.vercel.app/**` to **Redirect URLs**.
3. **Emails → SMTP Settings** (optional): Supabase's built-in email only reaches your own team. Add an SMTP provider (Resend, Brevo, Gmail) to email invites; otherwise use the dashboard's Staff panel, which gives you a temporary password to pass on.

### 4. Keys

| Name | Where to get it |
|---|---|
| `GEMINI_API_KEY` | aistudio.google.com/apikey |
| `SUPABASE_URL`, `SUPABASE_ANON_KEY` | Supabase **Settings → API Keys** (the publishable key) |
| `SUPABASE_SECRET_KEY` | Supabase **Settings → API Keys → Secret key** (`sb_secret_…`). Lets admins manage staff from the dashboard. Server-only |
| `DATABASE_URL` | step 2 |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio Console home page, "Account Info" |
| `TWILIO_PHONE_NUMBER` | your Twilio number, e.g. `+15551234567` |
| `CRON_SECRET` | Supabase **Integrations → Vault** → `report_kwara_cron_secret` |
| `GOOGLE_PLACE_API` (optional) | Google Cloud: enable **Places API (New)**, create a key restricted to it |
| `PUBLIC_URL` | your Vercel address, e.g. `https://reportkwara.vercel.app` |

Never commit `.env`. Only `.env.example` is in the repository.

### 5. Vercel
**Add New → Project**, import this repository, add every key from step 4 under **Environment Variables**, and deploy. Every push to `main` redeploys. After changing a variable, redeploy.

### 6. Point Supabase Cron at the app
Supabase **Integrations → Vault** → set `report_kwara_app_url` to your Vercel address (no trailing slash). Check it under **Integrations → Cron → report-kwara-escalate → History** (200 = working, 401 = `CRON_SECRET` mismatch).

### 7. Twilio number
Twilio Console → **Phone Numbers → Manage → Active numbers** → your number:

| Setting | Webhook (HTTP POST) |
|---|---|
| Voice → A call comes in | `https://<your-app>.vercel.app/voice/incoming` |
| Voice → Call status changes | `https://<your-app>.vercel.app/voice/status` |
| Messaging → A message comes in | `https://<your-app>.vercel.app/sms/incoming` |

Every Twilio request is signature-checked against `PUBLIC_URL`, so it must match exactly.

### 8. Staff accounts
Create yourself as the first `admin` by hand (see [Adding the first admin](#adding-the-first-admin)). Then add everyone else from the dashboard: **👥 Staff → Add a person**. It shows a temporary password once; the person chooses their own at first sign-in.

### 9. Try it
Call the number, speak in Yoruba, Hausa, Igbo or Pidgin, and watch the incident appear. You should hear the reply in your language and get it by SMS. Acknowledge it from a department login and you'll get another text. Text `STATUS` to see the latest state.

## Departments, roles and escalation

**Departments.** 13 are seeded: police, community security, FRSC, fire, emergency health, PHC, SEMA, water, works, power, communications, education and environment. Each has a "handles" description that the AI routes by. Add a new one under **Departments → Onboard a department**.

**Assignment lifecycle.** New → Acknowledged → In progress → Resolved, or **Not ours** (sends it back to the command centre). The incident closes when every agency is done.

**Who sees what.**

| Role | Sees | Can do |
|---|---|---|
| `agent` (one department) | Only incidents assigned to it; for other agencies on the same incident, only their name and status | Update its own task and add notes |
| `admin` (State Command Centre) | Everything | Log reports, route and re-route, dismiss, onboard agencies, manage staff |

**Escalation.**

| Severity | Agency duty phone texted | Command centre texted (and caller told help is still being arranged) |
|---|---|---|
| CRITICAL | 3 min | 10 min |
| HIGH | 15 min | 45 min |

Change these with `ESCALATE_CRITICAL_MIN` / `ESCALATE_HIGH_MIN`. Each alert is sent once per level. Duty phones are set per department in the dashboard (`0803 123 4567` is saved as `+2348031234567`). Overdue work shows a flashing ⏰ badge; **🔔 Turn on alerts** adds sound and desktop notifications.

**Caller updates.** Everyone who reported an incident is texted (or messaged on WhatsApp) in their language when an agency acknowledges, starts work or resolves, or when the command centre closes it. Each update goes out once. Officers' names and notes are never included. A caller can text `STATUS` or their reference (`KW-123`), and can only look up incidents their own number reported. Message templates are in `app/updates.py`.

### Adding the first admin
1. Supabase **Authentication → Users → Add user**: create the account (tick **Auto Confirm User**).
2. In the SQL Editor:
   ```sql
   insert into public.staff (user_id, role, email)
   select id, 'admin', email from auth.users where email = 'you@example.com';
   ```

## Security

- **Caller data**: phone numbers and recordings are visible only to the command centre and the agencies assigned to that incident, and only through the API. Browsers can never read the `reports`, `staff` or `caller_updates` tables, or duty phones.
- **Row-level security**: an agency's browser only receives its own incidents over Realtime.
- **Twilio webhooks**: every request's `X-Twilio-Signature` is verified; audio links given to Twilio are signed.
- **WhatsApp webhook**: `X-Hub-Signature-256` is verified with `WHATSAPP_APP_SECRET`.
- **Cron**: needs `Authorization: Bearer <CRON_SECRET>`, stored only in Supabase Vault and Vercel.
- **Fails closed**: on Vercel, missing sign-in or webhook secrets return 503 rather than leaving the app open. The secret Supabase key never reaches a browser.

## API reference

All `/api/*` routes except `/api/config` need `Authorization: Bearer <Supabase access token>` from a staff user.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/config` | Public Supabase URL and anon key (no auth) |
| GET | `/api/me` | Your role and department |
| POST | `/api/report` | Command centre: `{"transcript": "...", "caller": "+234..."}` runs the full pipeline |
| GET / POST | `/api/departments` | List departments / onboard one |
| PATCH | `/api/departments/{id}` | Edit a department (description, duty phones, active) |
| GET | `/api/incidents` | Your department's incidents, or everything for the command centre |
| GET | `/api/incidents/{id}` | Incident, its agencies, every merged report, and updates sent to callers |
| POST | `/api/assignments/{id}/status` | `{"status": "ACKNOWLEDGED", "note": "..."}`: an agency updates its task (callers are texted) |
| POST | `/api/incidents/{id}/assign` | Command centre: route to another agency |
| POST | `/api/incidents/{id}/status?status=RESOLVED` | Command centre: OPEN, RESOLVED or DISMISSED |
| GET | `/api/reports/{id}/recording` | Play back the original call (MP3) |
| GET / POST / PATCH / DELETE | `/api/staff…` | Command centre: manage staff sign-ins |
| GET / POST | `/api/cron/escalate` | Scheduler only: send overdue alerts |

Twilio webhooks (signature-checked): `POST /voice/incoming`, `/voice/recorded`, `/voice/process`, `/voice/status`, `/sms/incoming`. `GET /voice/audio/{greeting|reply-N}?sig=` serves Gemini speech for `<Play>`.

## Project layout

```
app/
  main.py         API, Twilio call/SMS flow, WhatsApp, escalation
  triage.py       Gemini prompt and multi-agency routing; keyword fallback
  updates.py      Caller updates in five languages, references, STATUS replies
  db.py           Incidents, assignments, staff, duplicate merging (Postgres/PostGIS or SQLite)
  voice.py        Gemini speech for the greeting and replies; signed audio links
  channels.py     Twilio SMS and recordings, WhatsApp, phone number formatting
  geocode.py      Google Places lookup, limited to Kwara
  staff.py        Staff sign-ins via the Supabase Auth admin API
  auth.py         Staff sign-in checks, webhook verification
  kwara.py        The 16 LGAs and landmark coordinates
  demo.py         Scripted demo callers for pitches
  dashboard.html  Agency and command-centre dashboard
supabase/
  schema.sql      Tables, row-level security, Realtime
  cron.sql        Escalation schedule (Supabase Cron)
scripts/
  e2e_test.sh     End-to-end tests (no keys needed)
  set_database_url.py
index.py, pyproject.toml   Vercel entrypoint and dependencies
```

## Known limits and next steps

**Known limits (hackathon setup)**
- **Twilio trial accounts** can only call and text **verified** numbers, and add "Sent from your Twilio trial account". Upgrading removes both.
- Twilio doesn't sell Nigerian (+234) numbers, so callers dial an international number for now. A local number or short code would come from a Nigerian telecom partner.
- Gemini **understands** Yoruba, Hausa, Igbo and Pidgin well; its **spoken** replies in those languages are less polished than in English. The SMS is always in the caller's language.
- The caller-update templates in Yoruba, Hausa, Igbo and Pidgin should be reviewed by native speakers.
- Supabase's free plan pauses inactive projects. A real emergency line needs a paid plan.

**Next steps**
- Live two-way voice with Gemini Live, so the AI can ask follow-up questions ("is anyone trapped?").
- Recorded greetings in Nupe, Bariba and Fulfulde by native speakers.
- Caller "false alarm" withdrawals that alert a human to confirm, never cancel help automatically.
- A local Kwara short code with telecom partners, linked to 112.
