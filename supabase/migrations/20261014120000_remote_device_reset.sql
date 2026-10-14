-- Remote device reset as a single server-side operation.
--
-- This is deliberately NOT a variant of public.apply_remote_device_patch_v2/v3.
-- It takes only a device id: callers cannot supply games, pages, a source, or a
-- full-state flag. Reset is the one operation whose stated intent is authoritative
-- replacement, and it has to bypass three pieces of the generic patch path:
--
--   1. It writes deltas onto the existing state instead of replacing the row, so
--      every key it does not name (device identity, firmware, bluetooth, time
--      zone, brightness, volume, dim window, latency, rssi) survives untouched.
--   2. It replaces games wholesale. merge_games_array_by_id preserves entries the
--      payload does not name, which is exactly why "these twelve and nothing else"
--      is unachievable through the patch path.
--   3. It does not call sanitize_firmware_device_patch. That sanitizer and its
--      Python mirror exist to stop firmware writing the user key; widening their
--      allow-list would weaken the boundary for every other caller. The bypass is
--      scoped to this one function instead.

-- The standard twelve, with pinned versions. Changing which games ship as the
-- default is a migration, not a firmware release.
create or replace function public.remote_device_reset_state()
returns jsonb
language sql
immutable
set search_path = public, pg_catalog
as $$
  select jsonb_build_object(
    'pages', '[]'::jsonb,
    'games', jsonb_build_array(
      jsonb_build_object('id', '01dartgame', 'version', '1.0.6', 'status', 'downloading'),
      jsonb_build_object('id', 'colorbuster', 'version', '1.0.3', 'status', 'downloading'),
      jsonb_build_object('id', 'aroundtheworld', 'version', '0.4.3', 'status', 'downloading'),
      jsonb_build_object('id', 'savingthehostage', 'version', '1.0.4', 'status', 'downloading'),
      jsonb_build_object('id', 'flipdarts', 'version', '0.1.3', 'status', 'downloading'),
      jsonb_build_object('id', 'cricket', 'version', '1.0.4', 'status', 'downloading'),
      jsonb_build_object('id', 'toydarts', 'version', '1.0.2', 'status', 'downloading'),
      jsonb_build_object('id', 'tictactoe', 'version', '0.4.3', 'status', 'downloading'),
      jsonb_build_object('id', 'cubecrush', 'version', '1.0.3', 'status', 'downloading'),
      jsonb_build_object('id', 'minigolf', 'version', '0.1.2', 'status', 'downloading'),
      jsonb_build_object('id', '12draw', 'version', '0.4.4', 'status', 'downloading'),
      jsonb_build_object('id', 'splashgame', 'version', '1.0.1', 'status', 'downloading')
    ),
    -- An object whose token is null, never a bare JSON null. The device's token
    -- cache updater (runtime/sync/engine.py -> preserve_remote_user_token) only
    -- acts when the incoming value is a dict containing a token key; a bare JSON
    -- null is ignored and the cached token file would survive the reset.
    -- Written as a literal so the JSON null is a *value*, not a SQL NULL that
    -- jsonb_build_object would silently drop, which would produce '{}'.
    'user', '{"token": null}'::jsonb
  );
$$;

revoke all on function public.remote_device_reset_state()
  from public, anon, authenticated, service_role;

create or replace function public.reset_remote_device(
  p_device_id text
)
returns public.remote_devices
language plpgsql
security definer
set search_path = public, pg_catalog
as $$
declare
  v_row public.remote_devices;
  v_existing_state jsonb;
  v_reset_state jsonb := public.remote_device_reset_state();
  v_now timestamptz := now();
begin
  -- Same source tag the firmware's boot-time initial state uses. It is the one
  -- source the bridge's echo filter (should_filter_bridge_echo) passes through
  -- unconditionally, and it keeps presence and playtime recording active.
  if nullif(trim(p_device_id), '') is null then
    raise exception 'device_id must not be empty';
  end if;

  select state
    into v_existing_state
    from public.remote_devices
   where device_id = p_device_id;

  -- No existing row: behave like the other bridge RPCs and do nothing. A reset
  -- cannot invent a device, and creating a partial row would leave the backend
  -- with a half-provisioned device that the next boot-time identity patch could
  -- never reconcile. The call is still accounted as presence below, because a
  -- successful RPC does prove the device is reachable.
  if v_existing_state is null then
    perform public.record_device_presence(p_device_id, v_now);
    return null;
  end if;

  -- Deltas onto the existing row: '||' merges at the top level, so only the three
  -- named keys are overwritten and every other key survives verbatim.
  update public.remote_devices
     set state = coalesce(v_existing_state, '{}'::jsonb) || v_reset_state,
         updated_at = timezone('utc'::text, now()),
         last_update_source = 'supabase_bridge_init'
   where device_id = p_device_id
  returning * into v_row;

  perform public.record_device_presence(p_device_id, v_now);
  -- Playtime written by a reset is deliberately unattributed: the reset endpoint's
  -- one-argument contract carries no user id, and the user id on the request frame
  -- cannot reach here. So games the reset leaves not-playing settle any active
  -- row per attribution, and a game the reset marks playing starts a zero-second
  -- row under NULL user_id instead of the real one the patch path would name.
  perform public.record_game_presence(p_device_id, v_row.state -> 'games', null, v_now);

  return v_row;
end;
$$;

-- Reset is an internal bridge operation, not a public write API.
revoke all on function public.reset_remote_device(text)
  from public;
grant execute on function public.reset_remote_device(text)
  to anon, authenticated, service_role;
