-- Tool-call log, outbound call labels, and a past for the demo persona. Safe to run twice.
begin;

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
alter table tool_calls enable row level security;

alter table calls add column if not exists outbound_target_label text;    -- e.g. "City Hospital reception"
alter table calls add column if not exists outbound_display_number text;  -- masked number shown to judges

update elders set full_name = 'Lakshmamma'
where id = '00000000-0000-0000-0000-00000000de30'::uuid and full_name = 'Lakshmi (demo)';

insert into memory_notes (id, elder_id, kind, content, language) values
  ('00000000-0000-0000-0000-0000000de301'::uuid, '00000000-0000-0000-0000-00000000de30'::uuid,
   'question_answer', 'Last time she asked what her pension letter meant. It asked for a life certificate.', 'en-IN'),
  ('00000000-0000-0000-0000-0000000de302'::uuid, '00000000-0000-0000-0000-00000000de30'::uuid,
   'preference', 'Prefers short answers, spoken slowly.', 'en-IN')
on conflict (id) do nothing;

commit;
