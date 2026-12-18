-- Report Kwara: Supabase Cron drives escalation alerts. Safe to re-run. Already applied to the project.
--
-- Every 30 seconds Supabase calls the app's /api/cron/escalate endpoint, which SMSes departments (via Twilio)
-- about CRITICAL/HIGH work nobody has acknowledged. The escalation logic itself lives in the app (one tested
-- implementation, Twilio keys only in Vercel); the database is the clock.
--
-- It needs two Vault secrets (Supabase dashboard > Integrations > Vault):
--   report_kwara_app_url      your deployed address, e.g. https://report-kwara.vercel.app   (you set this)
--   report_kwara_cron_secret  generated here; copy it into Vercel as CRON_SECRET
-- Until report_kwara_app_url holds a real https address the job does nothing.
create extension if not exists pg_cron;
create extension if not exists pg_net with schema extensions;  -- its functions live in the "net" schema

-- generate the shared secret inside the database (nobody has to invent or paste one)
do $$ begin
  if not exists (select 1 from vault.secrets where name = 'report_kwara_cron_secret') then
    perform vault.create_secret(encode(extensions.gen_random_bytes(32), 'hex'), 'report_kwara_cron_secret',
                                'Bearer token Supabase Cron sends to /api/cron/escalate. Must equal CRON_SECRET in Vercel.');
  end if;
  if not exists (select 1 from vault.secrets where name = 'report_kwara_app_url') then
    perform vault.create_secret('https://SET-ME-after-deploying', 'report_kwara_app_url',
                                'Deployed Report Kwara address, no trailing slash, e.g. https://report-kwara.vercel.app');
  end if;
end $$;

-- private schema: not exposed through the Data API, not callable by browsers
create schema if not exists private;
revoke all on schema private from public, anon, authenticated;

create or replace function private.trigger_escalations() returns bigint
language plpgsql security definer set search_path = '' as $$
declare
  app_url text := (select rtrim(decrypted_secret, '/') from vault.decrypted_secrets where name = 'report_kwara_app_url');
  secret  text := (select decrypted_secret from vault.decrypted_secrets where name = 'report_kwara_cron_secret');
begin
  if app_url is null or app_url !~ '^https://[^/]+\.[^/]+' or app_url ~ 'SET-ME' or coalesce(secret, '') = '' then
    return null;  -- not deployed yet
  end if;
  return net.http_post(
    url := app_url || '/api/cron/escalate',
    headers := jsonb_build_object('Content-Type', 'application/json', 'Authorization', 'Bearer ' || secret),
    body := '{}'::jsonb,
    timeout_milliseconds := 25000  -- room for a cold start plus sending the SMS
  );
end $$;
revoke all on function private.trigger_escalations() from public, anon, authenticated;

select cron.schedule('report-kwara-escalate', '30 seconds', 'select private.trigger_escalations()');
-- run history grows by ~2,900 rows a day: keep 3 days
select cron.schedule('report-kwara-cron-cleanup', '17 3 * * *',
  $$delete from cron.job_run_details where end_time < now() - interval '3 days'$$);

-- Check:   select jobname, schedule, active from cron.job;
--          select status, return_message, start_time from cron.job_run_details order by start_time desc limit 5;
--          select status_code, left(content, 200), error_msg, created from net._http_response order by created desc limit 5;
-- Pause:   select cron.alter_job((select jobid from cron.job where jobname = 'report-kwara-escalate'), active := false);
