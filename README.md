# Report Kwara

One public phone line for all of Kwara State. A citizen calls or sends a WhatsApp message in their own language. The AI works out what happened and where, then routes it to **every department that must act**, each with its own severity and instructions. Each ministry or agency signs in and sees **only** its own incidents. The State Command Centre oversees everything.

```
Feature phone ──► Africa's Talking Voice ──► /voice/callback (records the call)
WhatsApp voice/text ──► /whatsapp/webhook             │
                                                       ▼
                              Whisper speech-to-text ──► Claude triage (JSON ticket)
                                                       ▼
             500 m / 2 h dedup + trust scoring (Supabase Postgres + PostGIS)
                                       ▼
          AI routes to departments (e.g. FRSC + Health)  ──►  each department's dashboard (Supabase Realtime)
                                                          ──►  State Command Centre sees all, re-routes
                Caller gets an SMS / WhatsApp confirmation
```

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # add ANTHROPIC_API_KEY at minimum
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000. Use **Sample calls**, or **Demo: 5 callers** to show 5 calls merging into one incident.

Without `DATABASE_URL`, data is stored in a local SQLite file, which is handy for offline demos. If `ANTHROPIC_API_KEY` isn't set, or Claude can't be reached, an offline keyword engine takes over so reports are never lost. The dashboard shows which engine handled each report.

## Deploy (Vercel + Supabase)

1. **Supabase**: create a project. Run `.venv/bin/python scripts/set_database_url.py` and paste the **Connect → Transaction pooler** string (port 6543). The script URL-encodes your password and sets `DATABASE_URL`. The direct `db.<ref>` host is IPv6-only and won't work from Vercel. Then and copy the Project URL and anon key into `SUPABASE_URL` and `SUPABASE_ANON_KEY`. Then apply the schema:
   ```bash
   set -a; . ./.env; set +a; psql "$DATABASE_URL" -f supabase/schema.sql
   ```
2. **Vercel**: on vercel.com, choose **Add New → Project**, import this GitHub repo, add the variables from `.env` under **Environment Variables**, then deploy. Each push to `main` redeploys. The entrypoint is `index:app`, set in `pyproject.toml`.
3. Set `PUBLIC_URL` to the Vercel URL. Use it for the Africa's Talking and WhatsApp webhooks below.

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
If a department hasn't acknowledged a **CRITICAL** assignment within **3 minutes**, its duty phone(s) get an SMS. After **10 minutes**, the command centre gets one too. For **HIGH** assignments the deadlines are 15 and 45 minutes. You can change them with `ESCALATE_CRITICAL_MIN` / `ESCALATE_HIGH_MIN`. Each alert is sent at most once per level, even if several checks run at the same time.
- **Duty phones**: in **Departments**, enter each department's on-call number(s). Staff can also get alerts if a phone is added to their `staff.phone`. These numbers are internal; citizens only ever use the one public line.
- **On the dashboard**: overdue work shows a flashing ⏰ badge. Click **🔔 Turn on alerts** to get a sound and a desktop notification whenever new critical work arrives.
- **Scheduler**: locally, the app checks every 30 s by itself. On Vercel, something must call `/api/cron/escalate` every minute with `Authorization: Bearer <CRON_SECRET>`. The free option is Supabase pg_cron: fill in and run [`supabase/escalation_cron.sql`](supabase/escalation_cron.sql). Vercel Cron also works, but only on the Pro plan; Hobby runs cron jobs once a day.

### Adding staff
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
- Reports hold caller phone numbers. Only the departments assigned to an incident, and the command centre, can see them, and only through the API.
- **WhatsApp webhook**: the `X-Hub-Signature-256` signature is checked with `WHATSAPP_APP_SECRET`.
- **Africa's Talking**: it doesn't sign requests, so its callback URL carries a secret: `PUBLIC_URL/voice/callback?key=<AT_WEBHOOK_SECRET>`.
- **Fails closed**: on Vercel, missing or misplaced Supabase settings or webhook secrets return 503 instead of leaving the app open. A secret key is never sent to browsers.
- Locally, with no Supabase settings, you are the command centre with no sign-in, which is handy for offline demos.

## Connect real phones (hackathon setup)

1. Use the Vercel URL. For local testing, run `ngrok http 8000` and set `PUBLIC_URL` to the ngrok URL.
2. **Africa's Talking**: get a voice number and set its callback URL to `PUBLIC_URL/voice/callback?key=<AT_WEBHOOK_SECRET>`. Add `AT_USERNAME`, `AT_API_KEY` and `AT_WEBHOOK_SECRET`. This one number is the only line citizens need.
3. **WhatsApp Cloud API**: set the webhook to `PUBLIC_URL/whatsapp/webhook` with verify token `WHATSAPP_VERIFY_TOKEN`, subscribe to `messages`, and set `WHATSAPP_APP_SECRET`.
4. **Whisper**: set `OPENAI_API_KEY` so voice recordings get transcribed.

## API

All `/api/*` routes except `/api/config` need `Authorization: Bearer <Supabase access token>` from a staff user.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/me` | Your role and department |
| POST | `/api/report` | Command centre: `{"transcript": "...", "caller": "+234..."}` runs the full pipeline |
| GET | `/api/departments` / POST `/api/departments` | List departments / onboard one (command centre) |
| GET | `/api/incidents` | Your department's incidents; everything for the command centre (`?department=` filter) |
| GET | `/api/incidents/{id}` | Incident, its departments and every merged call |
| PATCH | `/api/departments/{id}` | Command centre: edit a department (description, duty phones, active) |
| GET/POST | `/api/cron/escalate` | Scheduler only (`Authorization: Bearer <CRON_SECRET>`): send overdue alerts |
| POST | `/api/assignments/{id}/status` | `{"status": "ACKNOWLEDGED", "note": "..."}`: a department updates its own part |
| POST | `/api/incidents/{id}/assign` | Command centre: route to another department |
| POST | `/api/incidents/{id}/status?status=DISMISSED` | Command centre: OPEN, RESOLVED or DISMISSED for the whole incident |
| GET | `/api/config` | Public Supabase URL and anon key for sign-in and Realtime (no auth) |

## Files

- `app/triage.py`: Claude prompt and multi-department routing (only existing departments are allowed), offline fallback
- `app/db.py`: incidents, department assignments, staff, seeded departments, deduplication (Supabase/PostGIS or SQLite)
- `supabase/schema.sql`: tables, department-scoped row-level security and Realtime
- `index.py` + `pyproject.toml`: Vercel entrypoint and dependencies
- `app/channels.py`: Whisper, Africa's Talking SMS (caller confirmations), WhatsApp
- `app/auth.py`: staff sign-in checks and webhook verification
- `app/kwara.py`: the 16 LGAs and landmark coordinates
- `app/dashboard.html`: command dashboard

## Production next steps

- Ignore repeated WhatsApp webhook deliveries by tracking message IDs.
- Use YarnGPT or pre-recorded native audio for spoken replies in Yoruba, Nupe and Hausa.
- Let callers hold a back-and-forth voice conversation (follow-up questions in their language) instead of one recording.
