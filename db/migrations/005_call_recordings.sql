-- A private place for call recordings. Safe to run twice.
begin;

-- Only Supabase has file storage. Without policies, only the backend can open the files.
do $$
begin
  if to_regclass('storage.buckets') is not null then
    insert into storage.buckets (id, name, public) values ('call-recordings', 'call-recordings', false)
    on conflict (id) do update set public = false;
  end if;
end $$;

commit;
