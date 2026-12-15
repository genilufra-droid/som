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

create index if not exists tasks_source_open_idx
  on public.tasks (source, status, due_date);
create index if not exists inspections_source_open_idx
  on public.inspections (source, status, scheduled_at);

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
    select t.id, t.owner_id, t.title, t.due_date, t.priority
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
    insert into public.sys_orders(type, ref_id, user_id, title, detail, sev, due_at)
    values (
      'chat_boot_task', r.id::text, r.owner_id,
      format('Kërkohet llogari për detyrën: "%s"', r.title),
      format('Detyra u krijua nga Chat Boot. Merre përsipër, përditëso progresin dhe mbylle deri më %s.',
             to_char(coalesce(r.due_date, current_date), 'DD.MM.YYYY')),
      case when r.priority in ('critical', 'high') then 'high' else 'normal' end,
      coalesce(r.due_date, current_date)
    ) on conflict do nothing;

    if found then
      v_created := v_created + 1;
      if r.owner_id is not null then
        insert into public.notifications(user_id, type, title, body, read)
        values (
          r.owner_id, 'sys_order', '📌 Urdhër nga sistemi: kërkohet llogari',
          format('Detyra "%s" u krijua nga Chat Boot. Hap Eprorin dhe merre përsipër deri më %s.',
                 r.title, to_char(coalesce(r.due_date, current_date), 'DD.MM.YYYY')),
          false
        );
      end if;
    end if;
  end loop;

  /* Inspektimet e krijuara nga shënimi. */
  for r in
    select i.id, i.inspector_id, e.name, e.code, i.scheduled_at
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

    insert into public.sys_orders(type, ref_id, user_id, title, detail, sev, due_at)
    values (
      'chat_boot_inspection', r.id::text, v_target,
      format('Kërkohet llogari për inspektimin: %s', coalesce(r.name, 'pajisja')),
      format('Inspektimi u krijua nga Chat Boot. Kryeje dhe dorëzo çdo zë kontrolli deri më %s.',
             to_char(coalesce(r.scheduled_at, current_date), 'DD.MM.YYYY')),
      'normal', coalesce(r.scheduled_at, current_date)
    ) on conflict do nothing;

    if found then
      v_created := v_created + 1;
      if v_target is not null then
        insert into public.notifications(user_id, type, title, body, read)
        values (
          v_target, 'sys_order', '📌 Urdhër nga sistemi: kërkohet llogari',
          format('Inspektimi i "%s" u krijua nga Chat Boot. Hap Eprorin dhe kryeje deri më %s.',
                 coalesce(r.name, 'pajisjes'), to_char(coalesce(r.scheduled_at, current_date), 'DD.MM.YYYY')),
          false
        );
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

revoke all on function public.som_chat_boot_tick() from public;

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
