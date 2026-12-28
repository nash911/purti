-- Purti: the complete, current database schema.
--
-- Run this once to set up a new database:
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/schema.sql
-- or paste it into the Supabase SQL editor.
--
-- Every migration in db/migrations must also be folded in here.
-- scripts/check_schema.sh verifies that the two match.

begin;

-- ---------- Tables ----------

create extension if not exists "pgcrypto";

create table if not exists elders (
  id uuid primary key default gen_random_uuid(),
  full_name text not null,
  phone_e164 text unique,
  preferred_language text not null default 'kn-IN',   -- kn-IN, hi-IN, ...
  city text,
  medications jsonb not null default '[]'::jsonb,     -- [{"name":"...", "schedule":"..."}]
  notes text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists family_contacts (
  id uuid primary key default gen_random_uuid(),
  elder_id uuid not null references elders(id) on delete cascade,
  name text not null,
  relation text,
  phone_e164 text,
  whatsapp_e164 text,
  preferred_language text,
  is_emergency_contact boolean not null default false,
  notify_on_emergency boolean not null default true,
  created_at timestamptz not null default now()
);
create index if not exists idx_family_elder on family_contacts(elder_id);

create table if not exists memory_notes (
  id uuid primary key default gen_random_uuid(),
  elder_id uuid not null references elders(id) on delete cascade,
  kind text not null check (kind in ('fact','preference','question_answer','task','relationship','health','other')),
  content text not null,
  language text,
  importance smallint not null default 3,
  source_call_id uuid,
  created_at timestamptz not null default now(),
  last_referenced_at timestamptz
);
create index if not exists idx_memory_elder_created on memory_notes(elder_id, created_at desc);

create table if not exists calls (
  id uuid primary key default gen_random_uuid(),
  elder_id uuid references elders(id) on delete set null,
  session_id text,                        -- browser/demo session id (not unique: one session can have browser, callback and outbound calls)
  channel text not null check (channel in ('browser','phone_inbound','callback','outbound_third_party','whatsapp')),
  direction text not null default 'inbound' check (direction in ('inbound','outbound')),
  parent_call_id uuid references calls(id) on delete set null,  -- outbound leg -> judge/elder call
  caller_number text,
  callee_number text,
  external_attempt_id text,               -- telephony provider call id (Twilio CallSid)
  external_interaction_id text,           -- telephony media stream id (Twilio StreamSid)
  languages_used text[] not null default '{}',
  status text not null default 'active' check (status in ('active','completed','failed','no_answer','busy')),
  started_at timestamptz not null default now(),
  ended_at timestamptz,
  transcript jsonb not null default '[]'::jsonb,   -- [{"role":"elder|agent|third_party","text":"...","lang":"kn-IN","t":...}]
  summary text,
  tasks_completed jsonb not null default '[]'::jsonb,
  created_at timestamptz not null default now(),
  outbound_target_label text,             -- e.g. "City Hospital reception"
  outbound_display_number text            -- masked number shown to judges
);
create index if not exists idx_calls_elder_started on calls(elder_id, started_at desc);
create index if not exists idx_calls_session on calls(session_id);

create table if not exists call_events (
  id bigserial primary key,
  event_uid uuid not null unique default gen_random_uuid(),  -- set by the writer, so retries cannot duplicate events
  call_id uuid references calls(id) on delete cascade,
  session_id text not null,               -- judge session that should see this event
  seq integer,
  event_type text not null check (event_type in (
    'call_started','call_ended','user_transcript','agent_transcript','language_switch',
    'tool_call','tool_result','memory_loaded','memory_written',
    'outbound_dialing','outbound_connected','ivr_prompt','third_party_speech','agent_to_third_party',
    'outbound_result','translation','document_received','emergency_flag','fallback','error','system')),
  speaker text,                           -- elder | agent | third_party | ivr | system
  text text,
  language text,
  payload jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index if not exists idx_events_session_id on call_events(session_id, id);
create index if not exists idx_events_call on call_events(call_id, id);

create table if not exists emergency_flags (
  id uuid primary key default gen_random_uuid(),
  elder_id uuid references elders(id) on delete set null,
  call_id uuid references calls(id) on delete set null,
  severity text not null default 'medium' check (severity in ('low','medium','high','critical')),
  category text check (category in ('distress','confusion','disorientation','health_scare','other')),
  evidence text,                          -- quoted utterance / context
  family_contact_id uuid references family_contacts(id) on delete set null,
  notified_at timestamptz,
  notification_status text not null default 'pending'
    check (notification_status in ('pending','sms_sent','sms_failed','panel_shown','undeliverable')),
  resolved boolean not null default false,
  created_at timestamptz not null default now()
);
create index if not exists idx_emergency_elder on emergency_flags(elder_id, created_at desc);

create table if not exists documents (
  id uuid primary key default gen_random_uuid(),
  elder_id uuid references elders(id) on delete set null,
  call_id uuid references calls(id) on delete set null,
  source text not null check (source in ('read_aloud','whatsapp_photo','upload','url','sample')),
  media_url text,
  raw_text text,                          -- STT transcript or OCR text (English notice)
  translated_text text,                   -- Mayura / Sarvam Translate output
  plain_summary text,                     -- 105B plain-language rewrite
  action_required text,                   -- "what it asks for"
  deadline_text text,                     -- "by when"
  target_language text,
  status text not null default 'received',
  created_at timestamptz not null default now()
);
create index if not exists idx_documents_elder on documents(elder_id, created_at desc);

create table if not exists tool_calls (
  id uuid primary key default gen_random_uuid(),
  call_id uuid references calls(id) on delete cascade,
  tool_name text not null,
  arguments jsonb not null default '{}'::jsonb,
  result jsonb,
  ok boolean,
  latency_ms integer,
  created_at timestamptz not null default now()
);
create index if not exists idx_tool_calls_call on tool_calls(call_id, created_at);

-- How often people ask to be forgotten. Never add who asked.
create table if not exists forget_requests (
  id uuid primary key default gen_random_uuid(),
  asked_by text not null check (asked_by in ('button','voice')),
  created_at timestamptz not null default now()
);

-- ---------- Security, realtime and permissions ----------

alter table elders enable row level security;
alter table family_contacts enable row level security;
alter table memory_notes enable row level security;
alter table calls enable row level security;
alter table call_events enable row level security;
alter table emergency_flags enable row level security;
alter table documents enable row level security;
alter table tool_calls enable row level security;
alter table forget_requests enable row level security;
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

-- ---------- Call recordings ----------

-- Only Supabase has file storage. Without policies, only the backend can open the files.
do $$
begin
  if to_regclass('storage.buckets') is not null then
    insert into storage.buckets (id, name, public) values ('call-recordings', 'call-recordings', false)
    on conflict (id) do update set public = false;
  end if;
end $$;

-- ---------- Demo data ----------

-- Fictional demo persona. No real personal data, no Aadhaar/pension IDs.
insert into elders (id, full_name, phone_e164, preferred_language, city, medications, notes)
values ('00000000-0000-0000-0000-00000000de30'::uuid, 'Lakshmamma', null, 'kn-IN', 'Bengaluru',
        '[{"name":"demo BP tablet","schedule":"morning"}]'::jsonb,
        'Demo persona for hackathon judges')
on conflict (id) do nothing;

insert into family_contacts (elder_id, name, relation, preferred_language, is_emergency_contact)
select '00000000-0000-0000-0000-00000000de30'::uuid, 'Demo Daughter', 'daughter', 'hi-IN', true
where not exists (select 1 from family_contacts where elder_id = '00000000-0000-0000-0000-00000000de30'::uuid);

insert into memory_notes (id, elder_id, kind, content, language) values
  ('00000000-0000-0000-0000-0000000de301'::uuid, '00000000-0000-0000-0000-00000000de30'::uuid,
   'question_answer', 'Last time she asked what her pension letter meant. It asked for a life certificate.', 'en-IN'),
  ('00000000-0000-0000-0000-0000000de302'::uuid, '00000000-0000-0000-0000-00000000de30'::uuid,
   'preference', 'Prefers short answers, spoken slowly.', 'en-IN')
on conflict (id) do nothing;

commit;
