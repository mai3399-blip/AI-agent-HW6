alter table inventory.sales_history
  add column unmet_units integer not null default 0 check (unmet_units >= 0);

create function inventory.advance_simulation(p_run uuid, p_from date, p_days integer)
returns jsonb language plpgsql security invoker set search_path = pg_catalog as $$
declare
  state inventory.demo_state;
  sold bigint := 0;
  unmet bigint := 0;
  day_sold bigint;
  day_unmet bigint;
  received integer := 0;
  current_day date;
begin
  if p_days is null or p_days not between 1 and 366 then raise exception 'Advance by 1 to 366 whole days'; end if;
  select * into state from inventory.demo_state where singleton for update;
  if state.run_id is distinct from p_run or state.run_id is null then raise exception 'Stale run'; end if;
  if state.clock is distinct from p_from then raise exception 'Stale clock'; end if;

  for day_offset in 0..p_days - 1 loop
    current_day := p_from + day_offset;
    received := received + public.inventory_receive_due(p_run);
    with requested as (
      select s.sku, s.on_hand, greatest(0, case
        when s.sku = 'paper' then p.daily_units
          * (array[110,100,100,110,120,60,100])[extract(isodow from current_day)::integer] / 100
        when s.sku = 'chairs' then (array[2,3,3,3,2,1,0])[extract(isodow from current_day)::integer]
        else p.daily_units + (array[-2,1,2,3,1,-2,-3])[extract(isodow from current_day)::integer]
      end) as units
      from inventory.stock s join inventory.products p using (sku)
      where s.sku = any(state.active_skus)
    ), sales as (
      insert into inventory.sales_history(sku, day, units, unmet_units)
      select sku, current_day, least(on_hand, units), greatest(0, units - on_hand)
      from requested returning sku, units, unmet_units
    ), stocked as (
      update inventory.stock s set on_hand = s.on_hand - sales.units
      from sales where s.sku = sales.sku
    )
    select sum(units), sum(unmet_units) into day_sold, day_unmet from sales;
    sold := sold + coalesce(day_sold, 0);
    unmet := unmet + coalesce(day_unmet, 0);
    update inventory.demo_state set clock = current_day + 1 where singleton;
  end loop;

  received := received + public.inventory_receive_due(p_run);
  return jsonb_build_object('from_date', p_from, 'to_date', p_from + p_days,
    'elapsed_days', p_days, 'units_sold', sold, 'unmet_units', unmet, 'deliveries_received', received);
end;
$$;

-- Keep the original operator signature for clients that still expect a date.
create or replace function inventory.advance_clock(p_run uuid, p_days integer) returns date
language plpgsql security invoker set search_path = pg_catalog as $$
declare starting_date date;
begin
  select clock into starting_date from inventory.demo_state where singleton;
  return (inventory.advance_simulation(p_run, starting_date, p_days)->>'to_date')::date;
end;
$$;

revoke all on function inventory.advance_simulation(uuid,date,integer)
  from public, anon, authenticated, service_role;
