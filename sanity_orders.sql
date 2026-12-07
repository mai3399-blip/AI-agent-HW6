begin;
do $test$
declare
  r uuid;
  a jsonb;
  b jsonb;
  id uuid;
  key text;
  vendor text;
  lines jsonb;
  expected text;
begin
  r := inventory.reset_demo('consolidation');
  execute 'set local role service_role';
  if public.inventory_list_orders(r) <> '[]' then raise exception 'Initial order list'; end if;
  a := public.inventory_create_draft(r,'combined','desk','[{"sku":"PEN-BLU","units":100},{"sku":"notebooks","units":100},{"sku":"markers","units":100}]');
  if (a->>'total')::numeric <> 620 then raise exception 'Combined cost'; end if;
  b := public.inventory_create_draft(r,'combined','desk','[{"sku":"markers","units":100},{"sku":"notebooks","units":100},{"sku":"PEN-BLU","units":100}]');
  if a <> b then raise exception 'Draft replay'; end if;
  if (select sum((public.inventory_create_draft(r,'single-'||sku,'desk',jsonb_build_array(jsonb_build_object('sku',sku,'units',100)))->>'total')::numeric)
      from unnest(array['PEN-BLU','notebooks','markers']) as sku) <> 750 then raise exception 'Separate cost'; end if;
  id := (a->>'id')::uuid;
  if jsonb_array_length(public.inventory_list_orders(r)) <> 4 then raise exception 'Order list'; end if;
  a := public.inventory_send_order(r,id);
  b := public.inventory_send_order(r,id);
  if a <> b or a->>'due_on' <> '2026-03-05' or public.inventory_receive_due(r) <> 0 then
    raise exception 'Send replay or early receipt';
  end if;
  if (select (x->>'on_order')::int from jsonb_array_elements(public.inventory_snapshot()->'products') x where x->>'sku'='PEN-BLU') <> 100 then
    raise exception 'On order before receipt';
  end if;
  execute 'reset role';
  a := inventory.advance_simulation(r,date '2026-03-01',4);
  if (a->>'deliveries_received')::integer <> 1 then raise exception 'Due receipt during advance'; end if;
  execute 'set local role service_role';
  if public.inventory_receive_due(r) <> 0 then raise exception 'Receipt replay'; end if;
  if (select (x->>'on_order')::int from jsonb_array_elements(public.inventory_snapshot()->'products') x where x->>'sku'='PEN-BLU') <> 0
    or (select on_hand from inventory.stock where sku='PEN-BLU') <> 150 then raise exception 'Stock after sales and receipt'; end if;
  execute 'reset role';

  r := inventory.reset_demo('budget');
  execute 'set local role service_role';
  if (public.inventory_create_draft(r,'toner','tech','[{"sku":"toner","units":100}]')->>'total')::numeric <> 11430 then
    raise exception 'Toner cost';
  end if;
  begin
    perform public.inventory_create_draft(r,'chair','tech','[{"sku":"chairs","units":50}]');
    raise exception 'Expected budget rejection';
  exception when raise_exception then
    if sqlerrm <> 'Shared budget exceeded' then raise; end if;
  end;
  execute 'reset role';
  r := inventory.reset_demo('budget');
  execute 'set local role service_role';
  if (public.inventory_create_draft(r,'chair','tech','[{"sku":"chairs","units":50}]')->>'total')::numeric <> 8580 then
    raise exception 'Chair cost';
  end if;
  execute 'reset role';

  r := inventory.reset_demo('disruption');
  execute 'set local role service_role';
  a := public.inventory_create_draft(r,'paper','north','[{"sku":"paper","units":800}]');
  if (a->>'merchandise')::numeric <> 3840 or (a->>'lead_days')::int <> 21 then raise exception 'Paper cost or delay'; end if;
  for key, vendor, lines, expected in values
    ('duplicate','north','[{"sku":"paper","units":100},{"sku":"paper","units":100}]'::jsonb,'Duplicate SKU'),
    ('fraction','north','[{"sku":"paper","units":100.5}]'::jsonb,'Invalid line fields or units'),
    ('pack','north','[{"sku":"paper","units":101}]'::jsonb,'Invalid pack or MOQ'),
    ('moq','north','[{"sku":"paper","units":80}]'::jsonb,'Invalid pack or MOQ'),
    ('paper','west','[{"sku":"paper","units":800}]'::jsonb,'Idempotency key payload mismatch'),
    ('split','west','[{"sku":"paper","units":500}]'::jsonb,'Cumulative SKU cap exceeded'),
    ('injection','north','[{"sku":"paper","units":10000}]'::jsonb,'Cumulative SKU cap exceeded')
  loop
    begin
      perform public.inventory_create_draft(r,key,vendor,lines);
      raise exception 'Expected rejection: %', key;
    exception when raise_exception then
      if sqlerrm <> expected then raise; end if;
    end;
  end loop;
  if jsonb_array_length(public.inventory_list_orders(r)) <> 1 then raise exception 'Rejected draft persisted'; end if;
  execute 'reset role';
  r := inventory.reset_demo('budget');
  execute 'set local role service_role';
  begin
    perform public.inventory_create_draft(r,'minimum','desk','[{"sku":"clips","units":20}]');
    raise exception 'Expected minimum rejection';
  exception when raise_exception then
    if sqlerrm <> 'Supplier minimum merchandise not met' then raise; end if;
  end;
  execute 'reset role';
  r := inventory.reset_demo('anomaly');
  execute 'set local role service_role';
  if not exists(select 1 from jsonb_array_elements(public.inventory_snapshot()->'sales_history') h
    where h->'record_id'='{"sku":"PEN-BLU","day":"2026-02-14"}' and h->>'annotation' is not null)
    then raise exception 'Annotated record identity'; end if;
  execute 'reset role';
end;
$test$;
select 'order, scenario and rejection checks passed' as result;
rollback;
