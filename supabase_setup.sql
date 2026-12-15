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

commit;
