#!/usr/bin/env bash
# Runs scripts/e2e_test.py against a throwaway database. Blank values override .env so nothing real is touched.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
env DATABASE_URL= SUPABASE_URL= SUPABASE_ANON_KEY= GEMINI_API_KEY= GOOGLE_API_KEY= \
    TWILIO_ACCOUNT_SID= TWILIO_PHONE_NUMBER= TWILIO_AUTH_TOKEN=test-auth-token CRON_SECRET=test-cron PUBLIC_URL= \
    GOOGLE_PLACE_API=test-key ESCALATION_LOOP=0 SQLITE_PATH="$tmp/e2e.db" \
    .venv/bin/python scripts/e2e_test.py
