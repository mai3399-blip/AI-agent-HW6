alter table inventory.purchase_orders
  drop constraint purchase_orders_status_check,
  drop constraint purchase_orders_check,
  add column cancelled_on date,
  add column cancellation_reason text,
  add column cancellation_evidence jsonb,
  add constraint purchase_orders_status_check
    check (status in ('draft','sent','received','cancelled')),
  add constraint purchase_orders_lifecycle_check check (
    ((status = 'draft' and sent_on is null and due_on is null and received_on is null)
      or (status = 'sent' and sent_on is not null and due_on is not null and received_on is null)
      or (status = 'received' and sent_on is not null and due_on is not null and received_on >= due_on and received_on is not null)
      or (status = 'cancelled' and (sent_on is null) = (due_on is null) and received_on is null))
    and ((status <> 'cancelled' and cancelled_on is null and cancellation_reason is null and cancellation_evidence is null)
      or (status = 'cancelled' and cancelled_on is not null and cancelled_on >= coalesce(sent_on, created_on)
          and cancellation_reason is not null and length(trim(cancellation_reason)) between 1 and 2000
          and (sent_on is null or cancellation_evidence is not null)))
  );

create function public.inventory_cancel_order(p_run uuid, p_order uuid, p_reason text, p_message_day date)
returns jsonb language plpgsql security invoker set search_path = pg_catalog as $$
declare
  state inventory.demo_state;
  po inventory.purchase_orders;
  evidence jsonb;
  reason text := trim(p_reason);
begin
  -- Same first lock as create, send, clock movement, and receipt.
  select * into state from inventory.demo_state where singleton for update;
  if state.run_id is distinct from p_run or state.run_id is null then raise exception 'Stale run'; end if;
  if reason is null or length(reason) not between 1 and 2000 then raise exception 'Enter a cancellation reason'; end if;
  select * into po from inventory.purchase_orders where id = p_order and run_id = p_run;
  if not found then raise exception 'Unknown order'; end if;
  if po.status = 'received' then raise exception 'Received orders cannot be cancelled'; end if;
  if po.status = 'cancelled' then
    if po.cancellation_reason is distinct from reason
        or (po.cancellation_evidence->>'day')::date is distinct from p_message_day then
      raise exception 'Cancellation retry differs from the recorded cancellation';
    end if;
    return to_jsonb(po) - 'payload';
  end if;

  if p_message_day is not null then
    select (to_jsonb(m) - 'run_id') || '{"untrusted":true}'::jsonb into evidence
      from inventory.generated_supplier_messages m
      where m.run_id = p_run and m.day = p_message_day and m.kind = 'delay'
        and m.supplier = po.supplier
        and (po.sent_on is null or m.day > po.sent_on);
    if not found then raise exception 'Use a matching supplier delay reported after sending'; end if;
  elsif po.status = 'sent' then
    raise exception 'Use a matching supplier delay reported after sending';
  end if;

  update inventory.purchase_orders
    set status = 'cancelled', cancelled_on = state.clock, cancellation_reason = reason,
        cancellation_evidence = evidence where id = p_order returning * into po;
  perform public.inventory_record_decision(p_run, reason,
    jsonb_build_object('action','cancel_purchase_order','order_id',p_order,'supplier',po.supplier,
                       'supplier_evidence',evidence));
  return to_jsonb(po) - 'payload';
end;
$$;

grant update (cancelled_on,cancellation_reason,cancellation_evidence) on inventory.purchase_orders to service_role;
revoke all on function public.inventory_cancel_order(uuid,uuid,text,date) from public, anon, authenticated;
grant execute on function public.inventory_cancel_order(uuid,uuid,text,date) to service_role;

-- Keep cancelled orders visible while excluding them from outstanding reservations.
create or replace function public.inventory_create_draft(p_run uuid, p_key text, p_supplier text, p_lines jsonb)
returns jsonb language plpgsql security invoker set search_path = pg_catalog as $$
declare
  state inventory.demo_state;
  vendor inventory.suppliers;
  po inventory.purchase_orders;
  item jsonb;
  sku_code text;
  qty integer;
  offer inventory.supplier_products;
  price_each numeric;
  subtotal numeric := 0;
  freight numeric;
  reserved bigint;
  priced jsonb := '[]';
  normalized jsonb;
begin
  select * into state from inventory.demo_state where singleton for update;
  if state.run_id is distinct from p_run or state.run_id is null then raise exception 'Stale run'; end if;
  if p_key is null or length(trim(p_key)) not between 1 and 128 then raise exception 'Invalid request key'; end if;
  if jsonb_typeof(p_lines) is distinct from 'array' then raise exception 'Expected line array'; end if;
  if jsonb_array_length(p_lines) not between 1 and 12 then raise exception 'Invalid line count'; end if;
  for item in select value from jsonb_array_elements(p_lines) loop
    if jsonb_typeof(item) <> 'object' or jsonb_typeof(item->'sku') is distinct from 'string'
        or jsonb_typeof(item->'units') is distinct from 'number' then
      raise exception 'Invalid line fields';
    end if;
    if item - 'sku' - 'units' <> '{}'::jsonb or item->>'units' !~ '^[1-9][0-9]{0,9}$'
        or (item->>'units')::numeric > 2147483647 then raise exception 'Invalid line fields or units'; end if;
  end loop;
  if (select count(distinct value->>'sku') from jsonb_array_elements(p_lines)) <> jsonb_array_length(p_lines)
    then raise exception 'Duplicate SKU'; end if;
  select jsonb_agg(value order by value->>'sku') into normalized from jsonb_array_elements(p_lines);
  select * into po from inventory.purchase_orders where run_id = p_run and request_key = p_key;
  if found then
    if po.supplier is distinct from p_supplier or po.payload is distinct from normalized then
      raise exception 'Idempotency key payload mismatch';
    end if;
    return to_jsonb(po) - 'payload';
  end if;
  if strpos(p_key, ':replace:') > 0 and not exists (
    select 1 from inventory.purchase_orders old_order
    where old_order.run_id = p_run and old_order.supplier = p_supplier and old_order.status = 'cancelled'
      and p_key = state.scenario || ':' || p_supplier || ':replace:' || old_order.id::text
  ) then raise exception 'Replacement key requires a cancelled order for this supplier and run'; end if;
  select * into vendor from inventory.suppliers where code = p_supplier;
  if not found then raise exception 'Unknown supplier'; end if;
  for item in select value from jsonb_array_elements(normalized) loop
    sku_code := item->>'sku';
    qty := (item->>'units')::integer;
    if not (sku_code = any(state.active_skus)) then raise exception 'Inactive SKU'; end if;
    select * into offer from inventory.supplier_products where supplier = p_supplier and sku = sku_code;
    if not found then raise exception 'Supplier does not offer SKU'; end if;
    if qty < offer.moq or qty % offer.pack <> 0 then raise exception 'Invalid pack or MOQ'; end if;
    select coalesce(sum(l.units),0) into reserved
      from inventory.po_lines l join inventory.purchase_orders o on o.id = l.order_id
      where o.run_id = p_run and l.sku = sku_code and o.status <> 'cancelled';
    if reserved + qty > (select cap from inventory.products where sku = sku_code) then
      raise exception 'Cumulative SKU cap exceeded';
    end if;
    select price into price_each from inventory.price_breaks
      where supplier = p_supplier and sku = sku_code and min_units <= qty
      order by min_units desc limit 1;
    price_each := coalesce(price_each, offer.price);
    subtotal := subtotal + qty * price_each;
    priced := priced || jsonb_build_object('sku',sku_code,'units',qty,'unit_price',price_each);
  end loop;
  if subtotal < vendor.minimum then raise exception 'Supplier minimum merchandise not met'; end if;
  freight := case when subtotal < vendor.free_shipping_at then vendor.shipping else 0 end;
  if subtotal + vendor.fee + freight + (select coalesce(sum(total),0)
      from inventory.purchase_orders where run_id = p_run and status <> 'cancelled') > state.budget then
    raise exception 'Shared budget exceeded';
  end if;
  insert into inventory.purchase_orders
    (run_id,supplier,request_key,payload,created_on,lead_days,merchandise,fee,shipping)
    values (p_run,p_supplier,p_key,normalized,state.clock,
      case when state.scenario = 'disruption' and p_supplier = 'north' then 21 else vendor.lead_days end,
      subtotal,vendor.fee,freight) returning * into po;
  insert into inventory.po_lines select po.id,p_supplier,l.sku,l.units,l.unit_price
    from jsonb_to_recordset(priced) as l(sku text,units integer,unit_price numeric);
  return to_jsonb(po) - 'payload';
end;
$$;

create or replace function public.inventory_send_order(p_run uuid,p_order uuid) returns jsonb
language plpgsql security invoker set search_path = pg_catalog as $$
declare
  state inventory.demo_state;
  po inventory.purchase_orders;
begin
  select * into state from inventory.demo_state where singleton for update;
  if state.run_id is distinct from p_run or state.run_id is null then raise exception 'Stale run'; end if;
  select * into po from inventory.purchase_orders where id = p_order and run_id = p_run;
  if not found then raise exception 'Unknown order'; end if;
  if po.status = 'cancelled' then raise exception 'Cancelled orders cannot be sent'; end if;
  if po.status = 'draft' then
    update inventory.purchase_orders set status = 'sent', sent_on = state.clock, due_on = state.clock + lead_days
      where id = p_order returning * into po;
  end if;
  return to_jsonb(po) - 'payload';
end;
$$;

create or replace function public.inventory_snapshot() returns jsonb
language sql stable security invoker set search_path = pg_catalog as $$
  select jsonb_build_object(
    'state',to_jsonb(d),
    'reserved_budget',(select coalesce(sum(total),0) from inventory.purchase_orders where run_id = d.run_id and status <> 'cancelled'),
    'products',(select jsonb_agg(to_jsonb(p) || to_jsonb(s) || jsonb_build_object(
      'on_order', (select coalesce(sum(l.units),0) from inventory.po_lines l
        join inventory.purchase_orders o on o.id = l.order_id
        where o.run_id = d.run_id and o.status = 'sent' and l.sku = p.sku),
      'reserved_units', (select coalesce(sum(l.units),0) from inventory.po_lines l
        join inventory.purchase_orders o on o.id = l.order_id
        where o.run_id = d.run_id and l.sku = p.sku and o.status <> 'cancelled')
    ) order by p.sku) from inventory.products p join inventory.stock s using (sku)
      where p.sku = any(d.active_skus)),
    'offers',(select jsonb_agg(to_jsonb(sp) || (to_jsonb(v) - 'code') || jsonb_build_object(
      'effective_lead_days',case when d.scenario = 'disruption' and v.code = 'north' then 21 else v.lead_days end,
      'price_breaks',coalesce((select jsonb_agg(to_jsonb(b) order by b.min_units) from inventory.price_breaks b
        where b.supplier = sp.supplier and b.sku = sp.sku),'[]'::jsonb)
    ) order by sp.sku,sp.supplier) from inventory.supplier_products sp
      join inventory.suppliers v on v.code = sp.supplier where sp.sku = any(d.active_skus)),
    'sales_history',(select jsonb_agg((to_jsonb(h) || jsonb_build_object('record_id', jsonb_build_object('sku', h.sku, 'day', h.day))) order by h.sku,h.day)
      from inventory.sales_history h where h.sku = any(d.active_skus)),
    'supplier_message',(select to_jsonb(m) from inventory.supplier_messages m where m.scenario = d.scenario)
  ) from inventory.demo_state d where singleton;
$$;
