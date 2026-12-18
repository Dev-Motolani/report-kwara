-- Report Kwara: call the escalation check every minute from Supabase (free, no Vercel Pro needed).
-- Run once in the Supabase SQL Editor AFTER the app is deployed. Replace the two placeholders first:
--   <YOUR-APP-URL>   e.g. https://report-kwara.vercel.app
--   <CRON_SECRET>    the same long random string you set as CRON_SECRET in Vercel
-- The secret is kept in Supabase Vault, not in the job definition.
create extension if not exists pg_cron;
create extension if not exists pg_net;

select vault.create_secret('<CRON_SECRET>', 'report_kwara_cron_secret');

select cron.unschedule('report-kwara-escalate') where exists (select 1 from cron.job where jobname = 'report-kwara-escalate');
select cron.schedule(
  'report-kwara-escalate',
  '* * * * *',
  $$
  select net.http_post(
    url := '<YOUR-APP-URL>/api/cron/escalate',
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || (select decrypted_secret from vault.decrypted_secrets where name = 'report_kwara_cron_secret'),
      'Content-Type', 'application/json'),
    body := '{}'::jsonb,
    timeout_milliseconds := 20000
  );
  $$
);

-- Check it is running:   select * from cron.job_run_details order by start_time desc limit 5;
-- See responses:         select status_code, content from net._http_response order by created desc limit 5;
-- Stop it:               select cron.unschedule('report-kwara-escalate');
