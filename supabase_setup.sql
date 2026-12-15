/* ============================================================
   SOM — hapësira për skanimet (fatura/kuponat PDF dhe foto)
   Projekt: hxqojwvegkdrhhvpyhlc
   Si të drejtohet: Supabase Dashboard → SQL Editor → New query
   → paste këtë → Run. SHTESË PA FSHIRJE TË DHËNASH: krijon strukturën
   e re, ruan të dhënat ekzistuese dhe heq vetëm politikat e pasigurta.
   Mund të rregullohet sa herë do.
   ============================================================ */
begin;

/* 1) Konfigurimi qendror i kompanisë.
   Është një rresht i versionuar për këtë instalim të SOM-it. Cilësimet
   ruhen si JSONB që fushat e reja të mos humbin gjatë migrimeve. */
create table if not exists public.som_settings (
  scope text primary key default 'default' check (scope = 'default'),
  settings jsonb not null default '{"currency":"EUR","euroLek":98.5,"vat":20,"leaveDays":20,"company":{"name":"SOM","nui":"","addr":""},"supervisor":{"enabled":true,"lastRun":null,"runs":0},"stock":{}}'::jsonb,
  revision bigint not null default 0 check (revision >= 0),
  updated_at timestamptz not null default now(),
  updated_by uuid references auth.users(id)
);
alter table public.som_settings add column if not exists settings jsonb not null default '{}'::jsonb;
alter table public.som_settings add column if not exists revision bigint not null default 0;
alter table public.som_settings add column if not exists updated_at timestamptz not null default now();
alter table public.som_settings add column if not exists updated_by uuid references auth.users(id);

insert into public.som_settings (scope, settings, revision)
values ('default', '{"currency":"EUR","euroLek":98.5,"vat":20,"leaveDays":20,"company":{"name":"SOM","nui":"","addr":""},"supervisor":{"enabled":true,"lastRun":null,"runs":0},"stock":{}}'::jsonb, 0)
on conflict (scope) do nothing;

/* Historik i konflikteve: një version i vjetër nuk mbishkruan kurrë
   pa u regjistruar së pari. Vetëm koordinatori/administratori e lexon. */
create table if not exists public.som_settings_conflicts (
  id uuid primary key default gen_random_uuid(),
  scope text not null references public.som_settings(scope) on delete cascade,
  expected_revision bigint not null,
  current_revision bigint not null,
  local_settings jsonb not null,
  remote_settings jsonb not null,
  created_by uuid not null references auth.users(id),
  created_at timestamptz not null default now()
);

create or replace function public.som_is_settings_admin()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select exists (
    select 1 from public.profiles
    where id = auth.uid() and role in ('coordinator', 'admin')
  );
$$;

revoke all on function public.som_is_settings_admin() from public;
grant execute on function public.som_is_settings_admin() to authenticated;

alter table public.som_settings enable row level security;
alter table public.som_settings_conflicts enable row level security;
grant select, insert, update on public.som_settings to authenticated;
grant select on public.som_settings_conflicts to authenticated;

drop policy if exists "som_settings_read" on public.som_settings;
create policy "som_settings_read" on public.som_settings
  for select to authenticated using (true);
drop policy if exists "som_settings_write" on public.som_settings;
create policy "som_settings_write" on public.som_settings
  for all to authenticated
  using (public.som_is_settings_admin())
  with check (public.som_is_settings_admin());

drop policy if exists "som_settings_conflicts_read" on public.som_settings_conflicts;
create policy "som_settings_conflicts_read" on public.som_settings_conflicts
  for select to authenticated using (public.som_is_settings_admin());

/* Optimistic locking: versioni i pritshëm duhet të përputhet. Në rast
   konflikti kthehet versioni aktual dhe ruhet kopja lokale për auditim. */
create or replace function public.som_save_settings(
  p_scope text,
  p_settings jsonb,
  p_expected_revision bigint
)
returns table (
  ok boolean,
  conflict boolean,
  scope text,
  settings jsonb,
  revision bigint,
  updated_at timestamptz,
  updated_by uuid
)
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_remote public.som_settings%rowtype;
  v_saved public.som_settings%rowtype;
begin
  if not public.som_is_settings_admin() then
    raise exception 'Vetëm koordinatori ose administratori mund të ruajë konfigurimin';
  end if;
  if p_scope is distinct from 'default' then
    raise exception 'scope i konfigurimit nuk është i vlefshëm';
  end if;
  if p_settings is null or jsonb_typeof(p_settings) <> 'object' then
    raise exception 'konfigurimi duhet të jetë objekt JSON';
  end if;

  update public.som_settings as s
     set settings = p_settings,
         revision = s.revision + 1,
         updated_at = now(),
         updated_by = auth.uid()
   where s.scope = p_scope
     and s.revision = coalesce(p_expected_revision, 0)
   returning s.* into v_saved;

  if found then
    return query select true, false, v_saved.scope, v_saved.settings,
      v_saved.revision, v_saved.updated_at, v_saved.updated_by;
    return;
  end if;

  select s.* into v_remote
    from public.som_settings as s
   where s.scope = p_scope
   for share;

  if not found then
    if coalesce(p_expected_revision, 0) <> 0 then
      raise exception 'konfigurimi nuk ekziston dhe versioni i pritshëm nuk është zero';
    end if;
    insert into public.som_settings(scope, settings, revision, updated_by)
    values (p_scope, p_settings, 1, auth.uid())
    returning * into v_saved;
    return query select true, false, v_saved.scope, v_saved.settings,
      v_saved.revision, v_saved.updated_at, v_saved.updated_by;
    return;
  end if;

  insert into public.som_settings_conflicts(
    scope, expected_revision, current_revision,
    local_settings, remote_settings, created_by
  ) values (
    p_scope, coalesce(p_expected_revision, 0), v_remote.revision,
    p_settings, v_remote.settings, auth.uid()
  );

  return query select false, true, v_remote.scope, v_remote.settings,
    v_remote.revision, v_remote.updated_at, v_remote.updated_by;
end;
$$;

revoke all on function public.som_save_settings(text, jsonb, bigint) from public;
grant execute on function public.som_save_settings(text, jsonb, bigint) to authenticated;

/* 2) Regjistri i blerjeve (nëse mungon ose i mungon ndonjë fushë) */
create table if not exists public.purchases (
  id uuid primary key,
  by_id uuid,
  vendor text,
  buyer text,
  buyer_nuis text,
  date date,
  total numeric,
  currency text default 'EUR',
  invoice_total numeric,
  status text default 'pending_review',
  items jsonb default '[]'::jsonb,
  invoice_items jsonb default '[]'::jsonb,
  receipt_url text,
  ocr_text text,
  created_at timestamptz default now()
);
alter table public.purchases add column if not exists by_id uuid;
alter table public.purchases add column if not exists vendor text;
alter table public.purchases add column if not exists buyer text;
alter table public.purchases add column if not exists buyer_nuis text;
alter table public.purchases add column if not exists date date;
alter table public.purchases add column if not exists total numeric;
alter table public.purchases add column if not exists currency text default 'EUR';
alter table public.purchases add column if not exists invoice_total numeric;
alter table public.purchases add column if not exists status text default 'pending_review';
alter table public.purchases add column if not exists items jsonb default '[]'::jsonb;
alter table public.purchases add column if not exists invoice_items jsonb default '[]'::jsonb;
alter table public.purchases add column if not exists receipt_url text;
alter table public.purchases add column if not exists ocr_text text;

/* 3) Kuponat e karburantit */
create table if not exists public.fuel_receipts (
  id uuid primary key,
  vehicle_id uuid,
  driver_id uuid,
  date date,
  liters numeric default 0,
  amount numeric default 0,
  currency text default 'EUR',
  invoice_amount numeric,
  invoice_price_per_l numeric,
  price_per_l numeric default 0,
  odometer numeric,
  station text,
  status text default 'pending_review',
  receipt_url text,
  created_at timestamptz default now()
);
alter table public.fuel_receipts add column if not exists vehicle_id uuid;
alter table public.fuel_receipts add column if not exists driver_id uuid;
alter table public.fuel_receipts add column if not exists date date;
alter table public.fuel_receipts add column if not exists liters numeric default 0;
alter table public.fuel_receipts add column if not exists amount numeric default 0;
alter table public.fuel_receipts add column if not exists currency text default 'EUR';
alter table public.fuel_receipts add column if not exists invoice_amount numeric;
alter table public.fuel_receipts add column if not exists invoice_price_per_l numeric;
alter table public.fuel_receipts add column if not exists price_per_l numeric default 0;
alter table public.fuel_receipts add column if not exists odometer numeric;
alter table public.fuel_receipts add column if not exists station text;
alter table public.fuel_receipts add column if not exists status text default 'pending_review';
alter table public.fuel_receipts add column if not exists receipt_url text;

/* 4) Siguria: hiq politikat e vjetra permissive dhe përdor RLS
   sipas identitetit/rolit. Kjo nuk fshin asnjë rresht. */
alter table public.purchases enable row level security;
alter table public.fuel_receipts enable row level security;
grant select, insert, update, delete on public.purchases to authenticated;
grant select, insert, update, delete on public.fuel_receipts to authenticated;

create or replace function public.som_is_manager_or_admin()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select exists (
    select 1 from public.profiles
    where id = auth.uid()
      and role in ('manager', 'coordinator', 'admin')
  );
$$;

revoke all on function public.som_is_manager_or_admin() from public;
grant execute on function public.som_is_manager_or_admin() to authenticated;

drop policy if exists "som_purchases_all" on public.purchases;
drop policy if exists "p_pur_select" on public.purchases;
drop policy if exists "p_pur_insert" on public.purchases;
drop policy if exists "p_pur_admin" on public.purchases;
drop policy if exists "som_purchases_select" on public.purchases;
drop policy if exists "som_purchases_insert" on public.purchases;
drop policy if exists "som_purchases_modify" on public.purchases;

create policy "som_purchases_select" on public.purchases
  for select to authenticated
  using (by_id = auth.uid() or public.som_is_manager_or_admin());

create policy "som_purchases_insert" on public.purchases
  for insert to authenticated
  with check (by_id = auth.uid());

create policy "som_purchases_modify" on public.purchases
  for update to authenticated
  using (public.som_is_manager_or_admin())
  with check (public.som_is_manager_or_admin());

create policy "som_purchases_delete" on public.purchases
  for delete to authenticated
  using (public.som_is_manager_or_admin());

drop policy if exists "som_fuel_all" on public.fuel_receipts;
drop policy if exists "p_fuel_select" on public.fuel_receipts;
drop policy if exists "p_fuel_insert" on public.fuel_receipts;
drop policy if exists "p_fuel_admin" on public.fuel_receipts;
drop policy if exists "som_fuel_select" on public.fuel_receipts;
drop policy if exists "som_fuel_insert" on public.fuel_receipts;
drop policy if exists "som_fuel_modify" on public.fuel_receipts;
drop policy if exists "som_fuel_delete" on public.fuel_receipts;

create policy "som_fuel_select" on public.fuel_receipts
  for select to authenticated
  using (driver_id = auth.uid() or public.som_is_manager_or_admin());

create policy "som_fuel_insert" on public.fuel_receipts
  for insert to authenticated
  with check (driver_id = auth.uid());

create policy "som_fuel_modify" on public.fuel_receipts
  for update to authenticated
  using (public.som_is_manager_or_admin())
  with check (public.som_is_manager_or_admin());

create policy "som_fuel_delete" on public.fuel_receipts
  for delete to authenticated
  using (public.som_is_manager_or_admin());

/* 5) Bucket-i i skedarëve origjinalë: foto + PDF (maks. 20 MB, publik me lidhje të padëshifrueshme) */
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('kupona', 'kupona', true, 20971520,
        array['image/jpeg', 'image/png', 'image/webp', 'application/pdf'])
on conflict (id) do nothing;

drop policy if exists "som_kupona_insert" on storage.objects;
create policy "som_kupona_insert" on storage.objects
  for insert to authenticated with check (bucket_id = 'kupona');

drop policy if exists "som_kupona_select" on storage.objects;
create policy "som_kupona_select" on storage.objects
  for select using (bucket_id = 'kupona');


/*
  SOM — Eprori i Chat Boot në server
  Ky migration e bën kërkesën e llogarisë të pavarur nga shfletuesi:
  pg_cron kontrollon Chat Boot çdo orë, edhe kur askush nuk e ka hapur
  aplikacionin. Nuk fshin të dhëna ekzistuese.
*/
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
