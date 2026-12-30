-- Counts taps on the "coming soon" Track tab. Already applied to the "citable" Supabase project.
create table if not exists public.track_clicks (
  id bigint generated always as identity primary key,
  account_id uuid not null references public.accounts(id) on delete cascade,
  created_at timestamptz not null default now()
);
create index if not exists track_clicks_account on public.track_clicks(account_id);
alter table public.track_clicks enable row level security;
revoke all on public.track_clicks from anon, authenticated;
grant select, insert on public.track_clicks to service_role;

-- Weeks start on Monday, Lagos time.
create or replace function public.track_interest()
returns table(week date, clicks bigint, people bigint) language sql set search_path to '' as $$
  select date_trunc('week', created_at at time zone 'Africa/Lagos')::date, count(*), count(distinct account_id)
    from public.track_clicks group by 1 order by 1 desc limit 12;
$$;
revoke execute on function public.track_interest() from public, anon, authenticated;
grant execute on function public.track_interest() to service_role;
