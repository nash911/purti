alter table elders enable row level security;
alter table family_contacts enable row level security;
alter table memory_notes enable row level security;
alter table calls enable row level security;
alter table call_events enable row level security;
alter table emergency_flags enable row level security;
alter table documents enable row level security;
-- No policies for anon/authenticated: only the service role (backend) can access.

-- Expose call_events to Supabase Realtime for server-side listeners. Safe to run twice.
do $$
begin
  if exists (select 1 from pg_publication where pubname = 'supabase_realtime')
     and not exists (
       select 1 from pg_publication_tables
       where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'call_events'
     ) then
    alter publication supabase_realtime add table call_events;
  end if;
end $$;

-- Let the backend's service role use every table, including ones added later.
-- Some Supabase projects do not grant this automatically.
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant usage on schema public to service_role;
    grant all on all tables in schema public to service_role;
    grant all on all sequences in schema public to service_role;
    alter default privileges in schema public grant all on tables to service_role;
    alter default privileges in schema public grant all on sequences to service_role;
  end if;
end $$;
