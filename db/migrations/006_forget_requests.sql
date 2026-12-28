-- Counts how often people ask to be forgotten, without saying who. Safe to run twice.
begin;

create table if not exists forget_requests (
  id uuid primary key default gen_random_uuid(),
  asked_by text not null check (asked_by in ('button','voice')),
  created_at timestamptz not null default now()
);
alter table forget_requests enable row level security;

commit;
