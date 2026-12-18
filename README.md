# Report Kwara

A voice-first emergency and civic reporting system for Kwara State. A caller speaks in any language. Claude triages the report, nearby duplicate reports merge into one incident, the right agency gets an SMS, and the incident appears on a live map.

```
Feature phone ──► Africa's Talking Voice ──► /voice/callback (records the call)
WhatsApp voice/text ──► /whatsapp/webhook             │
                                                       ▼
                              Whisper speech-to-text ──► Claude triage (JSON ticket)
                                                       ▼
             500 m / 2 h dedup + trust scoring (Supabase Postgres + PostGIS)
                                       ▼                          ▼
                Africa's Talking SMS to responders    Supabase Realtime ──► live Leaflet dashboard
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

## Staff accounts and security

- **Dashboard and API** need a signed-in Supabase Auth user who is listed in the `staff` table. This applies to viewing incidents, changing status and submitting test reports.
  1. In Supabase, go to **Authentication → Providers → Email** and turn **off** "Allow new users to sign up".
  2. Under **Authentication → Users → Add user**, create each officer with an email and password.
  3. In the SQL Editor, add them to the staff list:
     ```sql
     insert into public.staff (user_id) select id from auth.users where email = 'officer@example.com';
     ```
- **Row-level security**: in the browser, only staff can read incidents, which also covers Realtime. Nobody can read reports, which hold caller phone numbers, or the staff table directly.
- **WhatsApp webhook**: the `X-Hub-Signature-256` signature is checked with `WHATSAPP_APP_SECRET`.
- **Africa's Talking**: it doesn't sign requests, so its callback URL carries a secret: `PUBLIC_URL/voice/callback?key=<AT_WEBHOOK_SECRET>`.
- **Fails closed**: on Vercel, a missing Supabase key or webhook secret returns 503 instead of leaving the app open. If `SUPABASE_ANON_KEY` holds a secret key, the app refuses to send it to browsers and locks the API.
- Locally, with no Supabase config, auth is off so the offline demo still works.

## Connect real phones (hackathon setup)

1. Use the Vercel URL. For local testing, run `ngrok http 8000` and set `PUBLIC_URL` to the ngrok URL.
2. **Africa's Talking**: get a voice number and set its callback URL to `PUBLIC_URL/voice/callback?key=<AT_WEBHOOK_SECRET>`. Add `AT_USERNAME`, `AT_API_KEY` and the responder numbers.
3. **WhatsApp Cloud API**: set the webhook to `PUBLIC_URL/whatsapp/webhook` with verify token `WHATSAPP_VERIFY_TOKEN`, subscribe to `messages`, and set `WHATSAPP_APP_SECRET`.
4. **Whisper**: set `OPENAI_API_KEY` so voice recordings get transcribed.

## API

All `/api/*` routes except `/api/config` need `Authorization: Bearer <Supabase access token>` from a staff user.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/report` | `{"transcript": "...", "caller": "+234..."}`: run the full pipeline |
| GET | `/api/incidents` | List active incidents |
| GET | `/api/incidents/{id}` | Incident with all of its merged reports |
| POST | `/api/incidents/{id}/status?status=DISPATCHED` | OPEN, DISPATCHED, RESOLVED or DISMISSED |
| GET | `/api/config` | Public Supabase URL and anon key for sign-in and Realtime (no auth) |

## Files

- `app/triage.py`: Claude system prompt, structured output schema, offline fallback
- `app/db.py`: storage (Supabase/PostGIS or SQLite), deduplication and trust scoring
- `supabase/schema.sql`: tables, PostGIS index, row-level security and Realtime
- `index.py` + `pyproject.toml`: Vercel entrypoint and dependencies
- `app/channels.py`: Whisper, Africa's Talking SMS, WhatsApp
- `app/auth.py`: staff sign-in checks and webhook verification
- `app/kwara.py`: the 16 LGAs and landmark coordinates
- `app/dashboard.html`: command dashboard

## Production next steps

- Ignore repeated WhatsApp webhook deliveries by tracking message IDs.
- Use YarnGPT or pre-recorded native audio for spoken replies in Yoruba, Nupe and Hausa.
- Add roles so agencies see only their own incidents (the `staff.role` column is ready for it).
