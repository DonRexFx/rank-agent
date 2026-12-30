-- A report that is running (or finished but not yet delivered) keeps a heartbeat. If the server restarts,
-- the heartbeat stops and the credit is given back. Already applied to the "citable" Supabase project.
alter table public.usage add column if not exists heartbeat timestamptz;

create or replace function public.track_usage(p_usage bigint, p_running boolean)
returns void language sql set search_path to '' as $$
  update public.usage set heartbeat = case when p_running then now() end where id = p_usage and not refunded;
$$;

create or replace function public.reclaim_lost(p_account uuid)
returns integer language plpgsql set search_path to '' as $$
declare n integer;
begin
  update public.usage set refunded = true, heartbeat = null
   where account_id = p_account and not refunded and heartbeat < now() - interval '3 minutes';
  get diagnostics n = row_count;
  if n > 0 then update public.accounts set credits = credits + n where id = p_account; end if;
  return n;
end $$;

revoke execute on function public.track_usage(bigint, boolean), public.reclaim_lost(uuid) from public, anon, authenticated;
grant execute on function public.track_usage(bigint, boolean), public.reclaim_lost(uuid) to service_role;
