-- Report Kwara schema for Supabase (Postgres + PostGIS). Safe to re-run.
create extension if not exists postgis with schema extensions;

create table if not exists public.incidents (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  category text not null,
  urgency text not null,
  lga text,
  landmark text,
  summary text,
  agency text,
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

-- Row Level Security: the backend connects as the postgres role (bypasses RLS).
-- The public dashboard (anon key) may only READ incidents. Reports hold caller numbers: no anon access.
alter table public.incidents enable row level security;
alter table public.reports enable row level security;
drop policy if exists "anon can read incidents" on public.incidents;
create policy "anon can read incidents" on public.incidents for select to anon, authenticated using (true);

-- Live map updates
do $$ begin
  alter publication supabase_realtime add table public.incidents;
exception when duplicate_object then null; end $$;
