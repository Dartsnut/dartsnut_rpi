-- Store per-device/game/user playtime, accrued by bridge presence writes.
create table if not exists public.game_playtime (
  device_id text not null,
  game_id text not null,
  user_id text,
  total_seconds bigint not null default 0,
  is_playing boolean not null default false,
  last_seen_at timestamptz,
  updated_at timestamptz not null default timezone('utc'::text, now()),
  constraint game_playtime_device_id_not_empty check (char_length(trim(device_id)) > 0),
  constraint game_playtime_game_id_not_empty check (char_length(trim(game_id)) > 0),
  constraint game_playtime_total_seconds_nonnegative check (total_seconds >= 0)
);

create unique index if not exists game_playtime_identity_idx
  on public.game_playtime (device_id, game_id, user_id)
  where user_id is not null;
create unique index if not exists game_playtime_anonymous_idx
  on public.game_playtime (device_id, game_id)
  where user_id is null;

grant usage on schema public to anon, authenticated, service_role;
grant select on table public.game_playtime to anon, authenticated, service_role;
revoke insert, update, delete, truncate, references, trigger
  on table public.game_playtime from public, anon, authenticated, service_role;
alter table public.game_playtime enable row level security;
drop policy if exists game_playtime_select_policy on public.game_playtime;
create policy game_playtime_select_policy on public.game_playtime for select using (true);

create or replace function public.record_game_presence(
  p_device_id text,
  p_games jsonb,
  p_user_id text,
  p_seen_at timestamptz
) returns void
language plpgsql security definer
set search_path = public, pg_catalog
as $$
declare
  v_now timestamptz := coalesce(p_seen_at, now());
  v_game jsonb;
  v_game_id text;
  v_status text;
  v_user_id text := nullif(trim(p_user_id), '');
  v_delta bigint;
begin
  if nullif(trim(p_device_id), '') is null then
    raise exception 'device_id must not be empty';
  end if;

  -- Close games no longer reported as playing, charging only the bounded
  -- presence interval so outages are not counted.
  update public.game_playtime gp
     set total_seconds = gp.total_seconds + case
           when gp.last_seen_at is not null and v_now > gp.last_seen_at
             and v_now - gp.last_seen_at <= interval '90 seconds'
           then round(extract(epoch from (v_now - gp.last_seen_at)))::bigint
           else 0 end,
         is_playing = false, last_seen_at = v_now, updated_at = v_now
   where gp.device_id = p_device_id and gp.is_playing
     and not exists (
       select 1 from jsonb_array_elements(case when jsonb_typeof(coalesce(p_games, '[]'::jsonb)) = 'array' then coalesce(p_games, '[]'::jsonb) else '[]'::jsonb end) g
        where nullif(trim(g ->> 'id'), '') = gp.game_id
          and lower(coalesce(g ->> 'status', '')) = 'playing'
     );

  for v_game in select value from jsonb_array_elements(
    case when jsonb_typeof(coalesce(p_games, '[]'::jsonb)) = 'array' then coalesce(p_games, '[]'::jsonb) else '[]'::jsonb end
  ) loop
    v_game_id := nullif(trim(v_game ->> 'id'), '');
    v_status := lower(coalesce(v_game ->> 'status', ''));
    if v_game_id is null or v_status <> 'playing' then continue; end if;

    -- An identity change closes old active attribution before starting the new one.
    update public.game_playtime gp
       set total_seconds = gp.total_seconds + case
             when gp.last_seen_at is not null and v_now > gp.last_seen_at
               and v_now - gp.last_seen_at <= interval '90 seconds'
             then round(extract(epoch from (v_now - gp.last_seen_at)))::bigint
             else 0 end,
           is_playing = false, last_seen_at = v_now, updated_at = v_now
     where gp.device_id = p_device_id and gp.game_id = v_game_id
       and gp.is_playing and gp.user_id is distinct from v_user_id;

    select case
      when gp.last_seen_at is not null and v_now > gp.last_seen_at
        and v_now - gp.last_seen_at <= interval '90 seconds'
      then round(extract(epoch from (v_now - gp.last_seen_at)))::bigint else 0 end
      into v_delta
      from public.game_playtime gp
     where gp.device_id = p_device_id and gp.game_id = v_game_id
       and gp.user_id is not distinct from v_user_id and gp.is_playing
     limit 1;

    update public.game_playtime gp
       set total_seconds = gp.total_seconds + coalesce(v_delta, 0),
           is_playing = true, last_seen_at = v_now, updated_at = v_now
     where gp.device_id = p_device_id and gp.game_id = v_game_id
       and gp.user_id is not distinct from v_user_id;
    if not found then
      insert into public.game_playtime(device_id, game_id, user_id, total_seconds, is_playing, last_seen_at, updated_at)
      values (p_device_id, v_game_id, v_user_id, 0, true, v_now, v_now);
    end if;
  end loop;
end;
$$;
revoke all on function public.record_game_presence(text, jsonb, text, timestamptz)
  from public, anon, authenticated, service_role;

create or replace function public.apply_remote_device_patch_v3(
  p_device_id text, p_patch jsonb, p_full boolean default false,
  p_source text default 'bridge', p_user_id text default null
) returns public.remote_devices
language plpgsql security definer
set search_path = public, pg_catalog
as $$
declare
  v_row public.remote_devices;
  v_existing_state jsonb;
  v_merged_state jsonb;
  v_patch jsonb := coalesce(p_patch, '{}'::jsonb);
  v_sanitized_patch jsonb;
  v_source text := coalesce(nullif(trim(p_source), ''), 'bridge');
  v_now timestamptz := now();
  v_bridge boolean := v_source in ('supabase_bridge','supabase_bridge_init','supabase_bridge_heartbeat');
begin
  select state into v_existing_state from public.remote_devices where device_id = p_device_id;
  if p_full then
    v_merged_state := v_patch;
  elsif v_existing_state is null then
    if v_bridge then
      perform public.record_game_presence(p_device_id, '[]'::jsonb, p_user_id, v_now);
      perform public.record_device_presence(p_device_id, v_now);
    end if;
    return null;
  else
    v_sanitized_patch := public.sanitize_firmware_device_patch(v_patch, v_source);
    v_merged_state := coalesce(v_existing_state, '{}'::jsonb) || v_sanitized_patch;
    if v_sanitized_patch ? 'device_info' then
      v_merged_state := jsonb_set(v_merged_state, '{device_info}',
        coalesce(v_existing_state -> 'device_info', '{}'::jsonb) || (v_sanitized_patch -> 'device_info'), true);
    end if;
    if v_sanitized_patch ? 'firmware' then
      v_merged_state := jsonb_set(v_merged_state, '{firmware}',
        coalesce(v_existing_state -> 'firmware', '{}'::jsonb) || (v_sanitized_patch -> 'firmware'), true);
    end if;
    if v_patch ? 'games' then
      v_merged_state := jsonb_set(v_merged_state, '{games}', public.merge_games_array_by_id(
        coalesce(v_existing_state -> 'games', '[]'::jsonb), v_patch -> 'games'), true);
    end if;
  end if;

  insert into public.remote_devices(device_id, state, last_update_source)
  values (p_device_id, v_merged_state, v_source)
  on conflict (device_id) do update set state = excluded.state,
    updated_at = timezone('utc'::text, now()), last_update_source = excluded.last_update_source
  where excluded.state is distinct from public.remote_devices.state
     or excluded.last_update_source is distinct from public.remote_devices.last_update_source
  returning * into v_row;
  if v_row is null then select * into v_row from public.remote_devices where device_id = p_device_id; end if;
  if v_bridge then
    perform public.record_device_presence(p_device_id, v_now);
    perform public.record_game_presence(p_device_id, v_merged_state -> 'games', p_user_id, v_now);
  end if;
  return v_row;
end;
$$;

-- Preserve old bridge ABI; old calls intentionally have anonymous attribution.
create or replace function public.apply_remote_device_patch_v2(
  p_device_id text, p_patch jsonb, p_full boolean default false, p_source text default 'bridge'
) returns public.remote_devices
language sql security definer set search_path = public, pg_catalog
as $$ select public.apply_remote_device_patch_v3($1, $2, $3, $4, null); $$;

grant execute on function public.apply_remote_device_patch_v3(text, jsonb, boolean, text, text)
  to anon, authenticated, service_role;
grant execute on function public.apply_remote_device_patch_v2(text, jsonb, boolean, text)
  to anon, authenticated, service_role;
