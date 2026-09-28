-- Allow firmware to remove one stale game from remote configuration.
-- The reserved `removed` status is a deletion marker, not a persisted game status.

create or replace function public.merge_games_array_by_id(
  p_existing jsonb,
  p_incoming jsonb
)
returns jsonb
language plpgsql
immutable
as $$
declare
  v_existing jsonb := coalesce(p_existing, '[]'::jsonb);
  v_incoming jsonb := coalesce(p_incoming, '[]'::jsonb);
  v_result jsonb := '[]'::jsonb;
  v_item jsonb;
  v_existing_item jsonb;
  v_id text;
  v_patch jsonb;
  v_remove boolean;
  v_i int;
begin
  if jsonb_typeof(v_existing) <> 'array' then
    v_existing := '[]'::jsonb;
  end if;
  if jsonb_typeof(v_incoming) <> 'array' or jsonb_array_length(v_incoming) = 0 then
    return v_existing;
  end if;

  for v_i in 0 .. jsonb_array_length(v_existing) - 1 loop
    v_existing_item := v_existing -> v_i;
    v_id := nullif(trim(both from coalesce(v_existing_item ->> 'id', '')), '');
    v_patch := null;
    v_remove := false;

    if v_id is not null then
      for v_item in select * from jsonb_array_elements(v_incoming) loop
        if coalesce(v_item ->> 'id', '') = v_id then
          v_remove := lower(coalesce(v_item ->> 'status', '')) = 'removed';
          if not v_remove then
            v_patch := '{}'::jsonb;
            if v_item ? 'status' then
              v_patch := v_patch || jsonb_build_object('status', v_item -> 'status');
            end if;
            if v_item ? 'version' then
              v_patch := v_patch || jsonb_build_object('version', v_item -> 'version');
            end if;
          end if;
          exit;
        end if;
      end loop;
    end if;

    if not v_remove then
      v_result := v_result || jsonb_build_array(v_existing_item || coalesce(v_patch, '{}'::jsonb));
    end if;
  end loop;

  return v_result;
end;
$$;

grant execute on function public.merge_games_array_by_id(jsonb, jsonb) to anon, authenticated, service_role;
