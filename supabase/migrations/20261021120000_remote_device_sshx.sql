-- Remote sshx session slot per device.
-- Clients request a session by writing state = 'requested' with a fresh
-- request_token; the watchdog owns every other state transition. The table is
-- deliberately separate from remote_device_commands: the command slot is
-- latest-wins and self-clearing, while a session lives for minutes and must
-- keep its link readable after it ends.

create table if not exists public.remote_device_sshx (
  device_id text primary key,
  request_token text not null default '',
  state text not null default 'idle',
  link text not null default '',
  status_code integer,
  install_attempts integer not null default 0,
  last_install_error text not null default '',
  requested_at timestamptz,
  started_at timestamptz,
  expires_at timestamptz,
  ended_at timestamptz,
  stop_requested_at timestamptz,
  updated_at timestamptz not null default timezone('utc'::text, now()),
  last_update_source text not null default '',
  constraint remote_device_sshx_device_id_not_empty check (char_length(trim(device_id)) > 0),
  constraint remote_device_sshx_state_valid check (
    state in ('idle', 'requested', 'installing', 'running', 'stopped', 'expired', 'failed')
  )
);

create index if not exists remote_device_sshx_updated_at_idx
  on public.remote_device_sshx (updated_at desc);

create or replace function public.touch_remote_device_sshx_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = timezone('utc'::text, now());
  return new;
end;
$$;

drop trigger if exists remote_device_sshx_touch_updated_at
  on public.remote_device_sshx;
create trigger remote_device_sshx_touch_updated_at
  before update on public.remote_device_sshx
  for each row
  execute function public.touch_remote_device_sshx_updated_at();

grant usage on schema public to anon, authenticated, service_role;
grant select, insert, update on table public.remote_device_sshx to anon, authenticated, service_role;

alter table public.remote_device_sshx enable row level security;

drop policy if exists remote_device_sshx_select_policy on public.remote_device_sshx;
create policy remote_device_sshx_select_policy
  on public.remote_device_sshx
  for select
  using (true);

drop policy if exists remote_device_sshx_insert_policy on public.remote_device_sshx;
create policy remote_device_sshx_insert_policy
  on public.remote_device_sshx
  for insert
  with check (true);

drop policy if exists remote_device_sshx_update_policy on public.remote_device_sshx;
create policy remote_device_sshx_update_policy
  on public.remote_device_sshx
  for update
  using (true)
  with check (true);

alter publication supabase_realtime add table public.remote_device_sshx;
alter table public.remote_device_sshx replica identity full;
