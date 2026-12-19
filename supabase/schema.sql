-- Report Kwara schema for Supabase (Postgres + PostGIS). Safe to re-run. Then run cron.sql.
-- Departments are seeded by the app on first start if the table is empty (app/db.py DEFAULT_DEPARTMENTS).
create extension if not exists postgis with schema extensions;

-- ---------- departments: every agency/ministry onboarded onto the platform ----------
-- "handles" is read by the AI when routing, so a new department starts receiving reports as soon as it is added.
create table if not exists public.departments (
  id text primary key check (id ~ '^[a-z][a-z0-9_]{1,40}$'),
  name text not null,
  handles text not null,
  active boolean not null default true,
  created_at timestamptz not null default now()
);
-- internal duty/on-call number(s) for escalation SMS (comma-separated). Not a public line.
alter table public.departments add column if not exists alert_phone text;

-- ---------- incidents: one per real-world event (duplicate calls merge into it) ----------
create table if not exists public.incidents (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  category text not null,
  urgency text not null,
  lga text,
  landmark text,
  summary text,
  agency text,  -- legacy, unused
  lat double precision not null,
  lng double precision not null,
  geom extensions.geography(Point, 4326) not null,
  report_count int not null default 1,
  trust_score int,
  status text not null default 'OPEN',
  needs_verification boolean default false
);
create index if not exists incidents_geom_idx on public.incidents using gist (geom);
create index if not exists incidents_open_idx on public.incidents (status, category, updated_at);

-- ---------- reports: every individual call / message ----------
create table if not exists public.reports (
  id bigint generated always as identity primary key,
  incident_id bigint references public.incidents(id) on delete cascade,
  created_at timestamptz not null default now(),
  channel text,
  caller text,
  transcript text,
  ticket_json jsonb,
  engine text
);
create index if not exists reports_incident_idx on public.reports (incident_id);
-- Twilio ids: play back the original call; text the caller when the call ends
alter table public.reports add column if not exists recording_sid text;
alter table public.reports add column if not exists call_sid text;
create index if not exists reports_call_idx on public.reports (call_sid) where call_sid is not null;

-- ---------- assignments: which departments must act on an incident, with their own severity and status ----------
create table if not exists public.incident_assignments (
  id bigint generated always as identity primary key,
  incident_id bigint not null references public.incidents(id) on delete cascade,
  department_id text not null references public.departments(id),
  severity text not null check (severity in ('CRITICAL','HIGH','MODERATE','LOW')),
  action_required text,
  reason text,
  status text not null default 'NEW'
    check (status in ('NEW','ACKNOWLEDGED','IN_PROGRESS','RESOLVED','REJECTED')),
  note text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  updated_by text,
  unique (incident_id, department_id)
);
create index if not exists assignments_dept_idx on public.incident_assignments (department_id, status);
-- escalation: timer starts when an assignment becomes NEW; level 1 = department alerted, 2 = command centre too
alter table public.incident_assignments add column if not exists new_since timestamptz not null default now();
alter table public.incident_assignments add column if not exists escalation_level int not null default 0;
alter table public.incident_assignments add column if not exists escalated_at timestamptz;
create index if not exists assignments_escalation_idx on public.incident_assignments (status, severity, escalation_level, new_since);

-- ---------- staff: who may sign in, and which department they belong to ----------
-- role 'admin' = State Command Centre (sees everything, re-routes). role 'agent' = one department only.
create table if not exists public.staff (
  user_id uuid primary key references auth.users(id) on delete cascade,
  role text not null default 'agent',
  created_at timestamptz not null default now()
);
alter table public.staff add column if not exists department_id text references public.departments(id);
alter table public.staff add column if not exists email text;
alter table public.staff add column if not exists phone text;  -- optional: receives escalation SMS
update public.staff set role = 'admin' where role not in ('admin', 'agent');  -- earlier 'dispatcher' rows
alter table public.staff drop constraint if exists staff_role_check;
alter table public.staff add constraint staff_role_check check (role in ('admin', 'agent'));
alter table public.staff drop constraint if exists staff_agent_has_department;
alter table public.staff add constraint staff_agent_has_department check (role = 'admin' or department_id is not null);
create index if not exists staff_department_idx on public.staff (department_id);  -- escalation looks staff up by department

-- ---------- helper functions used by RLS ----------
create or replace function public.is_staff() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from public.staff where user_id = auth.uid());
$$;
create or replace function public.is_admin() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from public.staff where user_id = auth.uid() and role = 'admin');
$$;
create or replace function public.my_department() returns text
language sql stable security definer set search_path = public as $$
  select department_id from public.staff where user_id = auth.uid();
$$;

-- only signed-in users need these (inside RLS policies); not callable anonymously
revoke execute on function public.is_staff(), public.is_admin(), public.my_department() from public, anon;
grant execute on function public.is_staff(), public.is_admin(), public.my_department() to authenticated;

-- ---------- Row Level Security ----------
-- The backend connects as the postgres role (bypasses RLS) and enforces the same rules in the API.
-- In the browser (Realtime), a department only receives its own assignments and the incidents behind them.
alter table public.departments enable row level security;
alter table public.incidents enable row level security;
alter table public.reports enable row level security;
alter table public.incident_assignments enable row level security;
alter table public.staff enable row level security;

drop policy if exists "anon can read incidents" on public.incidents;
drop policy if exists "staff can read incidents" on public.incidents;
drop policy if exists "department reads assigned incidents" on public.incidents;
create policy "department reads assigned incidents" on public.incidents for select to authenticated using (
  public.is_admin() or exists (
    select 1 from public.incident_assignments a
    where a.incident_id = incidents.id and a.department_id = public.my_department()
  )
);

drop policy if exists "department reads own assignments" on public.incident_assignments;
create policy "department reads own assignments" on public.incident_assignments for select to authenticated using (
  public.is_admin() or department_id = public.my_department()
);

drop policy if exists "staff read departments" on public.departments;
create policy "staff read departments" on public.departments for select to authenticated using (public.is_staff());

-- ---------- browser privileges (explicit, so old and new Supabase projects end up identical) ----------
-- Browsers only ever read, and only through the policies above. Signed-in staff need SELECT on incidents and
-- incident_assignments for Realtime to deliver changes. Duty phone numbers (departments.alert_phone),
-- reports (caller phone numbers) and staff are never readable from a browser; the API serves them.
revoke all on public.departments, public.incidents, public.reports, public.incident_assignments, public.staff
  from anon, authenticated;
grant select on public.incidents, public.incident_assignments to authenticated;
grant select (id, name, handles, active, created_at) on public.departments to authenticated;

-- ---------- Realtime ----------
do $$ begin
  alter publication supabase_realtime add table public.incidents;
exception when duplicate_object then null; end $$;
do $$ begin
  alter publication supabase_realtime add table public.incident_assignments;
exception when duplicate_object then null; end $$;

-- Scheduled demo callers (pitches). Server-only, like reports and staff: RLS on, no policies, no browser grants.
create table if not exists public.demo_calls (
  id bigint generated always as identity primary key,
  run_at timestamptz not null,
  label text, language text, channel text,
  transcript text not null,
  status text not null default 'PENDING' check (status in ('PENDING','RUNNING','DONE','FAILED','CANCELLED')),
  incident_id bigint references public.incidents(id) on delete set null,
  error text, created_by text,
  created_at timestamptz not null default now(), claimed_at timestamptz, done_at timestamptz
);
create index if not exists demo_calls_due_idx on public.demo_calls (run_at) where status = 'PENDING';
create index if not exists demo_calls_incident_idx on public.demo_calls (incident_id);
alter table public.demo_calls enable row level security;
revoke all on public.demo_calls from anon, authenticated;

-- Updates sent to the people who reported an incident (agency acknowledged / started / resolved / closed / delay).
-- One row per incident, department and kind, so each message goes out once. Server-only, like reports.
create table if not exists public.caller_updates (
  id bigint generated always as identity primary key,
  incident_id bigint not null references public.incidents(id) on delete cascade,
  dept_key text not null default '',
  kind text not null,
  created_at timestamptz not null default now(),
  unique (incident_id, dept_key, kind)
);
alter table public.caller_updates enable row level security;
revoke all on public.caller_updates from anon, authenticated;
create index if not exists reports_caller_idx on public.reports (caller, id desc);
