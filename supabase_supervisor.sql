/*
  SOM — Eprori i Chat Boot në server
  Ky migration e bën kërkesën e llogarisë të pavarur nga shfletuesi:
  pg_cron kontrollon Chat Boot çdo orë, edhe kur askush nuk e ka hapur
  aplikacionin. Nuk fshin të dhëna ekzistuese.
*/
begin;

/* Burimi ruhet që serveri ta dallojë një shënim Chat Boot nga një detyrë
   ose inspektim i krijuar nga formularët e vjetër. */
alter table public.tasks
  add column if not exists source text not null default 'manual';
alter table public.inspections
  add column if not exists source text not null default 'manual';
alter table public.tasks
  add column if not exists source_text text;
alter table public.inspections
  add column if not exists source_text text;
alter table public.tasks
  add column if not exists source_request_id text;
alter table public.inspections
  add column if not exists source_request_id text;
alter table public.sys_orders
  add column if not exists source_request_id text;
alter table public.notifications
  add column if not exists source_request_id text;

create index if not exists tasks_source_open_idx
  on public.tasks (source, status, due_date);
create index if not exists inspections_source_open_idx
  on public.inspections (source, status, scheduled_at);
create unique index if not exists sys_orders_chat_boot_request_uniq
  on public.sys_orders (source_request_id)
  where source_request_id is not null;
create unique index if not exists notifications_chat_boot_request_uniq
  on public.notifications (source_request_id)
  where source_request_id is not null;

/* Një çelës i vetëm për çdo konfirmim të Chat Boot. Nëse kërkesa përsëritet
   pas një timeout-i, RPC-ja kthen të njëjtat ID dhe nuk krijon rreshta të rinj. */
create table if not exists public.som_chat_boot_requests (
  request_key text primary key,
  actor_id uuid not null references public.profiles(id),
  kind text not null check (kind in ('task', 'inspection')),
  payload jsonb not null,
  object_id uuid not null,
  order_id uuid not null,
  notification_id uuid not null,
  owner_id uuid not null references public.profiles(id),
  created_at timestamptz not null default now()
);
create index if not exists som_chat_boot_requests_actor_idx
  on public.som_chat_boot_requests (actor_id, created_at desc);
revoke all on table public.som_chat_boot_requests from public, anon, authenticated;

/* Funksioni i vjetër i Eprorit i mbyll automatikisht urdhrat që nuk i
   gjen në listën e vet. Chat Boot ka një funksion serveri të veçantë, ndaj
   urdhrat e tij përjashtohen nga mbyllja e përgjithshme dhe mbyllen vetëm
   kur objekti real përfundon. Patch-i është idempotent. */
do $patch$
declare
  v_def text;
  v_next text;
  v_old text := $needle$  where o.status <> 'done' and (o.type || '||' || coalesce(o.ref_id,'')) <> all (v_keys);$needle$;
  v_new text := $replacement$  where o.status <> 'done'
    and o.type not in ('chat_boot_task', 'chat_boot_inspection')
    and (o.type || '||' || coalesce(o.ref_id,'')) <> all (v_keys);$replacement$;
begin
  if to_regprocedure('public.som_supervisor_tick()') is null then
    return;
  end if;
  v_def := pg_get_functiondef('public.som_supervisor_tick()'::regprocedure);
  if position('o.type not in (''chat_boot_task'', ''chat_boot_inspection'')' in v_def) > 0 then
    return;
  end if;
  v_next := replace(v_def, v_old, v_new);
  if v_next = v_def then
    raise exception 'Nuk u gjet pika e mbylljes së som_supervisor_tick';
  end if;
  execute v_next;
end
$patch$;

/* Eskalimi duhet të njoftojë vetëm urdhrat që sapo kaluan në nivelin 2;
   ndryshe cron-i i orës do të prodhonte të njëjtin njoftim çdo herë. */
do $patch_escalation$
declare
  v_def text;
  v_next text;
  v_old text := $needle$  update sys_orders o set escalated = true, level = 2
  where o.status <> 'done' and not o.escalated and o.due_at < current_date;
  get diagnostics v_escal = row_count;

  insert into notifications(user_id, type, title, body)
  select p.id, 'sys_escalation', '⛔ Eskalim: urdhri kaloi afatin',
         'Urdhri nuk u mbyll brenda afatit. Përgjegjësia kalon te ju.'
  from profiles p join sys_orders o on true
  where o.status <> 'done' and o.escalated and o.level = 2
    and (p.role in ('coordinator','admin') or (p.role = 'manager' and p.dept = (select dept from profiles where id = o.user_id)));$needle$;
  v_new text := $replacement$  for r in
    update sys_orders o set escalated = true, level = 2
     where o.status <> 'done' and not o.escalated and o.due_at < current_date
     returning o.user_id, o.title, o.due_at
  loop
    v_escal := v_escal + 1;
    insert into notifications(user_id, type, title, body)
    select p.id, 'sys_escalation', '⛔ Eskalim: urdhri kaloi afatin',
           'Urdhri nuk u mbyll brenda afatit. Përgjegjësia kalon te ju.'
      from profiles p
     where p.role in ('coordinator','admin')
        or (p.role = 'manager' and p.dept = (select dept from profiles where id = r.user_id));
  end loop;$replacement$;
begin
  if to_regprocedure('public.som_supervisor_tick()') is null then
    return;
  end if;
  v_def := pg_get_functiondef('public.som_supervisor_tick()'::regprocedure);
  if position('for r in' || chr(10) || '    update sys_orders o set escalated = true' in v_def) > 0 then
    return;
  end if;
  v_next := replace(v_def, v_old, v_new);
  if v_next = v_def then
    raise exception 'Nuk u gjet pika e eskalimit të som_supervisor_tick';
  end if;
  execute v_next;
end
$patch_escalation$;

/* Kontrolli i Chat Boot: krijon urdhrin nëse sinkronizimi i klientit nuk e
   ka bërë ende, dërgon njoftimin, ruan urdhrat e vjetër të hapur, dhe i mbyll
   automatikisht vetëm pasi detyra/inspektimi real është përfunduar. Eskalimi
   i përgjithshëm vazhdon të kryhet nga som_supervisor_tick. */
create or replace function public.som_chat_boot_tick()
returns table(created integer, escalated integer, closed_auto integer, total_open integer)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_created integer := 0;
  v_closed integer := 0;
  v_enabled boolean := true;
  v_target uuid;
  v_closed_step integer := 0;
  r record;
begin
  select coalesce((s.settings->'supervisor'->>'enabled')::boolean, true)
    into v_enabled
    from public.som_settings s
   where s.scope = 'default';

  if not coalesce(v_enabled, true) then
    return query
      select 0, 0, 0,
        (select count(*)::integer from public.sys_orders
          where status <> 'done' and type in ('chat_boot_task', 'chat_boot_inspection'));
    return;
  end if;

  /* Detyrat e krijuara nga një shënim i thjeshtë. */
  for r in
    select t.id, t.owner_id, t.title, t.due_date, t.priority, t.source_request_id
      from public.tasks t
     where t.source = 'chat_boot'
       and t.status not in ('completed', 'cancelled')
       and not exists (
         select 1 from public.sys_orders o
          where o.type = 'chat_boot_task'
            and o.ref_id = t.id::text
            and o.status <> 'done'
       )
       and not exists (
         select 1 from public.sys_orders o
          where o.type = 'chat_boot_task'
            and o.ref_id = t.id::text
            and o.status = 'done'
       )
  loop
    insert into public.sys_orders(type, ref_id, user_id, title, detail, sev, due_at, source_request_id)
    values (
      'chat_boot_task', r.id::text, r.owner_id,
      format('Kërkohet llogari për detyrën: "%s"', r.title),
      format('Detyra u krijua nga Chat Boot. Merre përsipër, përditëso progresin dhe mbylle deri më %s.',
             to_char(coalesce(r.due_date, current_date), 'DD.MM.YYYY')),
      case when r.priority in ('critical', 'high') then 'high' else 'normal' end,
      coalesce(r.due_date, current_date), r.source_request_id
    ) on conflict do nothing;

    if found then
      v_created := v_created + 1;
      if r.owner_id is not null then
        insert into public.notifications(user_id, type, title, body, read, source_request_id)
        values (
          r.owner_id, 'sys_order', '📌 Urdhër nga sistemi: kërkohet llogari',
          format('Detyra "%s" u krijua nga Chat Boot. Hap Eprorin dhe merre përsipër deri më %s.',
                 r.title, to_char(coalesce(r.due_date, current_date), 'DD.MM.YYYY')),
          false, r.source_request_id
        ) on conflict do nothing;
      end if;
    end if;
  end loop;

  /* Inspektimet e krijuara nga shënimi. */
  for r in
    select i.id, i.inspector_id, e.name, e.code, i.scheduled_at, i.source_request_id
      from public.inspections i
      left join public.equipment e on e.id = i.equipment_id
     where i.source = 'chat_boot'
       and i.status = 'scheduled'
       and not exists (
         select 1 from public.sys_orders o
          where o.type = 'chat_boot_inspection'
            and o.ref_id = i.id::text
            and o.status <> 'done'
       )
       and not exists (
         select 1 from public.sys_orders o
          where o.type = 'chat_boot_inspection'
            and o.ref_id = i.id::text
            and o.status = 'done'
       )
  loop
    v_target := r.inspector_id;
    if v_target is null then
      select p.id into v_target
        from public.profiles p
       where p.tech = true and coalesce(p.active, true)
       order by p.created_at nulls last
       limit 1;
    end if;

    insert into public.sys_orders(type, ref_id, user_id, title, detail, sev, due_at, source_request_id)
    values (
      'chat_boot_inspection', r.id::text, v_target,
      format('Kërkohet llogari për inspektimin: %s', coalesce(r.name, 'pajisja')),
      format('Inspektimi u krijua nga Chat Boot. Kryeje dhe dorëzo çdo zë kontrolli deri më %s.',
             to_char(coalesce(r.scheduled_at, current_date), 'DD.MM.YYYY')),
      'normal', coalesce(r.scheduled_at, current_date), r.source_request_id
    ) on conflict do nothing;

    if found then
      v_created := v_created + 1;
      if v_target is not null then
        insert into public.notifications(user_id, type, title, body, read, source_request_id)
        values (
          v_target, 'sys_order', '📌 Urdhër nga sistemi: kërkohet llogari',
          format('Inspektimi i "%s" u krijua nga Chat Boot. Hap Eprorin dhe kryeje deri më %s.',
                 coalesce(r.name, 'pajisjes'), to_char(coalesce(r.scheduled_at, current_date), 'DD.MM.YYYY')),
          false, r.source_request_id
        ) on conflict do nothing;
      end if;
    end if;
  end loop;

  /* Mban gjallë urdhrat e vjetër edhe nëse fusha source nuk ishte ruajtur
     nga një version i mëparshëm i frontend-it. */
  /* Nuk krijojmë urdhër të dytë për këto rreshta; vetë sys_order është prova
     që objekti ka ardhur nga Chat Boot. */

  update public.sys_orders o
     set status = 'done', done_at = now(), auto_closed = true
   where o.status <> 'done'
     and o.type = 'chat_boot_task'
     and not exists (
       select 1 from public.tasks t
        where t.id::text = o.ref_id
          and t.status not in ('completed', 'cancelled')
     );
  get diagnostics v_closed = row_count;

  update public.sys_orders o
     set status = 'done', done_at = now(), auto_closed = true
   where o.status <> 'done'
     and o.type = 'chat_boot_inspection'
     and not exists (
       select 1 from public.inspections i
        where i.id::text = o.ref_id
          and i.status <> 'completed'
     );
  get diagnostics v_closed_step = row_count;
  v_closed := v_closed + v_closed_step;

  return query
    select v_created, 0, v_closed,
      (select count(*)::integer from public.sys_orders
        where status <> 'done' and type in ('chat_boot_task', 'chat_boot_inspection'));
end
$function$;

/* Krijim transactional nga Chat Boot. Ky RPC përdoret kur aplikacioni është
   online; rrjedha lokale/sinkronizimi mbetet fallback për offline. */
create or replace function public.som_chat_boot_create(
  p_kind text,
  p_payload jsonb
)
returns table(
  object_id uuid,
  kind text,
  order_id uuid,
  notification_id uuid,
  owner_id uuid
)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_actor uuid := auth.uid();
  v_owner uuid;
  v_role text;
  v_actor_dept text;
  v_owner_dept text;
  v_request_key text;
  v_existing_actor uuid;
  v_existing_kind text;
  v_existing_payload jsonb;
  v_existing_object uuid;
  v_existing_order uuid;
  v_existing_notification uuid;
  v_existing_owner uuid;
  v_object uuid := gen_random_uuid();
  v_order uuid := gen_random_uuid();
  v_notification uuid;
  v_title text;
  v_detail text;
  v_due date;
  v_priority text;
  v_plan text;
  v_equipment uuid;
  v_items jsonb;
  v_eq_name text;
begin
  if v_actor is null then
    raise exception 'Kërkohet hyrja në llogari';
  end if;
  if p_kind not in ('task', 'inspection') then
    raise exception 'Lloji i Chat Boot nuk është i vlefshëm';
  end if;
  if p_payload is null or jsonb_typeof(p_payload) <> 'object' then
    raise exception 'Të dhënat e Chat Boot nuk janë të vlefshme';
  end if;
  v_request_key := nullif(trim(p_payload->>'request_id'), '');
  if v_request_key is null or char_length(v_request_key) > 200 then
    raise exception 'Çelësi i idempotencës mungon ose nuk është i vlefshëm';
  end if;

  select p.role, p.dept into v_role, v_actor_dept
    from public.profiles p where p.id = v_actor;
  if v_role is null then
    raise exception 'Profili i përdoruesit nuk u gjet';
  end if;

  v_owner := coalesce(nullif(p_payload->>'owner_id', '')::uuid, v_actor);
  select p.dept into v_owner_dept from public.profiles p where p.id = v_owner;
  if v_owner_dept is null then
    raise exception 'Përgjegjësi nuk u gjet';
  end if;
  if v_owner <> v_actor and p_kind = 'task' and v_role not in ('manager', 'coordinator', 'admin') then
    raise exception 'Nuk mund të delegosh detyra te një përdorues tjetër';
  end if;
  if v_role = 'manager' and p_kind = 'task' and v_owner_dept is distinct from v_actor_dept then
    raise exception 'Menaxheri mund të delegojë detyra vetëm brenda departamentit të vet';
  end if;

  select r.actor_id, r.kind, r.payload, r.object_id, r.order_id, r.notification_id, r.owner_id
    into v_existing_actor, v_existing_kind, v_existing_payload,
         v_existing_object, v_existing_order, v_existing_notification, v_existing_owner
    from public.som_chat_boot_requests r
   where r.request_key = v_request_key;
  if found then
    if v_existing_actor <> v_actor or v_existing_kind <> p_kind then
      raise exception 'Ky çelës Chat Boot është përdorur për një kërkesë tjetër';
    end if;
    return query select v_existing_object, v_existing_kind, v_existing_order,
                         v_existing_notification, v_existing_owner;
    return;
  end if;

  v_title := left(nullif(trim(p_payload->>'title'), ''), 180);
  if v_title is null then raise exception 'Titulli mungon'; end if;
  v_due := coalesce(nullif(p_payload->>'due_date', '')::date, current_date);
  v_priority := case when p_payload->>'priority' in ('low','normal','high','critical') then p_payload->>'priority' else 'normal' end;
  v_plan := case when p_payload->>'plan_type' in ('one_off','daily','weekly','monthly') then p_payload->>'plan_type' else 'one_off' end;

  if p_kind = 'inspection' then
    v_equipment := nullif(p_payload->>'equipment_id', '')::uuid;
    if v_equipment is null or not exists (select 1 from public.equipment e where e.id = v_equipment) then
      raise exception 'Pajisja e inspektimit nuk u gjet';
    end if;
    select e.name into v_eq_name from public.equipment e where e.id = v_equipment;
    v_items := case when jsonb_typeof(p_payload->'items') = 'array' then p_payload->'items' else '[]'::jsonb end;
    if jsonb_array_length(v_items) = 0 then raise exception 'Inspektimi duhet të ketë të paktën një zë kontrolli'; end if;
  end if;

  /* Rezervo çelësin para se të shkruhet objekti. Në një garë paralele vetëm
     një thirrje e fiton INSERT-in; tjetra kthen ID-të e së parës. */
  insert into public.som_chat_boot_requests(
    request_key, actor_id, kind, payload, object_id, order_id, owner_id, notification_id
  ) values (
    v_request_key, v_actor, p_kind, p_payload, v_object, v_order, v_owner, gen_random_uuid()
  ) on conflict (request_key) do nothing;
  if not found then
    select r.actor_id, r.kind, r.payload, r.object_id, r.order_id, r.notification_id, r.owner_id
      into v_existing_actor, v_existing_kind, v_existing_payload,
           v_existing_object, v_existing_order, v_existing_notification, v_existing_owner
      from public.som_chat_boot_requests r
     where r.request_key = v_request_key;
    if v_existing_actor <> v_actor or v_existing_kind <> p_kind then
      raise exception 'Ky çelës Chat Boot është përdorur për një kërkesë tjetër';
    end if;
    return query select v_existing_object, v_existing_kind, v_existing_order,
                         v_existing_notification, v_existing_owner;
    return;
  end if;
  select r.notification_id into v_notification
    from public.som_chat_boot_requests r
   where r.request_key = v_request_key;

  if p_kind = 'task' then
    v_detail := coalesce(nullif(p_payload->>'description', ''), nullif(p_payload->>'source_text', ''), v_title);
    insert into public.tasks(
      id, title, description, owner_id, created_by, dept, priority, status, plan_type,
      due_date, progress, locked, delay_reason, delay_reviewed, completed_at, source, source_text, source_request_id
    ) values (
      v_object, v_title, v_detail, v_owner, v_actor, v_owner_dept, v_priority, 'open', v_plan,
      v_due, 0, false, null, false, null, 'chat_boot', coalesce(p_payload->>'source_text', v_title), v_request_key
    );
    v_title := format('Kërkohet llogari për detyrën: "%s"', v_title);
    v_detail := format('Detyra u krijua nga Chat Boot. Merre përsipër, përditëso progresin dhe mbylle deri më %s.', to_char(v_due, 'DD.MM.YYYY'));
  else
    insert into public.inspections(
      id, equipment_id, template_id, inspector_id, scheduled_at, performed_at,
      status, overall, items, source, source_text, source_request_id
    ) values (
      v_object, v_equipment, null, v_owner, v_due, null,
      'scheduled', null, v_items, 'chat_boot', coalesce(p_payload->>'source_text', v_title), v_request_key
    );
    v_title := format('Kërkohet llogari për inspektimin: %s', coalesce(v_eq_name, 'pajisja'));
    v_detail := format('Inspektimi u krijua nga Chat Boot. Kryeje dhe dorëzo çdo zë kontrolli deri më %s.', to_char(v_due, 'DD.MM.YYYY'));
  end if;

  insert into public.sys_orders(id, type, ref_id, user_id, title, detail, sev, due_at, status, escalated, level, source_request_id)
  values (
    v_order, case when p_kind = 'task' then 'chat_boot_task' else 'chat_boot_inspection' end,
    v_object::text, v_owner, v_title, v_detail,
    case when p_kind = 'task' and v_priority in ('critical','high') then 'high' else 'normal' end,
    v_due, 'new', false, 1, v_request_key
  );

  insert into public.notifications(id, user_id, type, title, body, read, source_request_id)
  values (v_notification, v_owner, 'sys_order', '📌 Urdhër nga sistemi: kërkohet llogari', v_detail, false, v_request_key)
  returning id into v_notification;

  return query select v_object, p_kind, v_order, v_notification, v_owner;
end
$function$;

revoke all on function public.som_chat_boot_tick() from public, anon, authenticated;
grant execute on function public.som_chat_boot_tick() to authenticated;
revoke all on function public.som_chat_boot_create(text, jsonb) from public, anon, authenticated;
grant execute on function public.som_chat_boot_create(text, jsonb) to authenticated;

/* Një minutë pas kontrollit të përgjithshëm: ai krijon/eskalon rregullat
   standarde, ky kontroll mban të plotë rrjedhën Chat Boot. */
do $cron$
begin
  if not exists (select 1 from cron.job where jobname = 'som_chat_boot_hourly') then
    perform cron.schedule('som_chat_boot_hourly', '10 * * * *',
      'select public.som_chat_boot_tick();');
  end if;
end
$cron$;

commit;
