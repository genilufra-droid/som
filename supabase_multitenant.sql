/* ============================================================
   SOM — multi-tenant SaaS + subscription foundation
   Shared Supabase project, one company (tenant) per user.

   This migration is additive and preserves the existing installation:
   - creates tenant/membership/billing tables;
   - moves all existing rows into the first SOM tenant;
   - adds tenant_id to every business table;
   - replaces permissive RLS with tenant-scoped RLS;
   - adds onboarding, invitations, usage and subscription context RPCs;
   - keeps Chat Boot idempotent inside the tenant;
   - makes supervisor/cron writes tenant-aware.

   NOTE: this file is a replay/design draft. Production was applied through
   named Supabase migrations; see supabase/README.md and live migration history
   for the authoritative order and final hardening/storage/billing patches.
   ============================================================ */
begin;

/* ------------------------------------------------------------------
   1. Tenant catalogue and billing state
   ------------------------------------------------------------------ */
create table if not exists public.som_tenants (
  id uuid primary key default gen_random_uuid(),
  slug text not null unique,
  name text not null,
  status text not null default 'active' check (status in ('active','suspended','cancelled')),
  settings jsonb not null default '{}'::jsonb,
  created_by uuid references auth.users(id),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.som_plans (
  code text primary key,
  name text not null,
  price_monthly_cents integer not null default 0 check (price_monthly_cents >= 0),
  max_users integer check (max_users is null or max_users > 0),
  max_storage_mb integer check (max_storage_mb is null or max_storage_mb > 0),
  features jsonb not null default '{}'::jsonb,
  active boolean not null default true,
  created_at timestamptz not null default now()
);

insert into public.som_plans(code, name, price_monthly_cents, max_users, max_storage_mb, features)
values
  ('free', 'Free', 0, 3, 250, '{"ocr":true,"chat_boot":true,"reports":true}'::jsonb),
  ('starter', 'Starter', 1900, 10, 5000, '{"ocr":true,"chat_boot":true,"reports":true,"supervisor":true}'::jsonb),
  ('team', 'Team', 4900, 50, 25000, '{"ocr":true,"chat_boot":true,"reports":true,"supervisor":true,"priority_support":true}'::jsonb),
  ('business', 'Business', 12900, null, 100000, '{"ocr":true,"chat_boot":true,"reports":true,"supervisor":true,"priority_support":true,"custom_policy":true}'::jsonb)
on conflict (code) do update set
  name = excluded.name,
  price_monthly_cents = excluded.price_monthly_cents,
  max_users = excluded.max_users,
  max_storage_mb = excluded.max_storage_mb,
  features = excluded.features,
  active = true;

create table if not exists public.som_subscriptions (
  tenant_id uuid primary key references public.som_tenants(id) on delete cascade,
  plan_code text not null references public.som_plans(code),
  status text not null default 'trialing' check (status in ('trialing','active','past_due','paused','cancelled')),
  provider text not null default 'internal',
  provider_customer_id text,
  provider_subscription_id text,
  trial_ends_at timestamptz,
  current_period_start timestamptz,
  current_period_end timestamptz,
  cancel_at_period_end boolean not null default false,
  limits_snapshot jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.som_tenant_memberships (
  tenant_id uuid not null references public.som_tenants(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  role text not null default 'employee' check (role in ('owner','admin','coordinator','manager','employee')),
  status text not null default 'active' check (status in ('active','suspended','removed')),
  invited_by uuid references auth.users(id),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (tenant_id, user_id),
  unique (user_id)
);

create table if not exists public.som_tenant_invites (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references public.som_tenants(id) on delete cascade,
  email text not null,
  role text not null default 'employee' check (role in ('coordinator','manager','employee')),
  dept text,
  token_hash text not null unique,
  expires_at timestamptz not null default (now() + interval '7 days'),
  accepted_at timestamptz,
  accepted_by uuid references auth.users(id),
  created_by uuid not null references auth.users(id),
  created_at timestamptz not null default now()
);

create table if not exists public.som_billing_events (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references public.som_tenants(id) on delete cascade,
  provider text not null,
  provider_event_id text not null,
  event_type text not null,
  payload jsonb not null default '{}'::jsonb,
  processed_at timestamptz,
  created_at timestamptz not null default now(),
  unique (provider, provider_event_id)
);

create index if not exists som_memberships_tenant_idx
  on public.som_tenant_memberships(tenant_id, status);
create index if not exists som_invites_tenant_idx
  on public.som_tenant_invites(tenant_id, created_at desc);
create unique index if not exists som_invites_pending_email_uniq
  on public.som_tenant_invites(tenant_id, email)
  where accepted_at is null;

/* ------------------------------------------------------------------
   2. Add tenant_id to every existing business table
   ------------------------------------------------------------------ */
do $add_columns$
declare
  v_table text;
begin
  foreach v_table in array array[
    'profiles','departments','documents','equipment','fuel_receipts',
    'inspection_templates','inspections','leave_requests','notifications',
    'purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq',
    'som_settings','som_settings_conflicts','som_chat_boot_requests'
  ] loop
    execute format('alter table public.%I add column if not exists tenant_id uuid', v_table);
  end loop;
end
$add_columns$;

/* There was one installation before SaaS mode. Keep every existing row in it. */
do $backfill$
declare
  v_tenant uuid;
  v_admin uuid;
  v_name text;
  v_slug text;
  v_table text;
begin
  select id into v_tenant from public.som_tenants order by created_at, id limit 1;
  select p.id into v_admin from public.profiles p order by p.created_at, p.id limit 1;
  select coalesce(nullif(s.settings->'company'->>'name',''), 'SOM')
    into v_name from public.som_settings s where s.scope = 'default' limit 1;
  v_name := coalesce(v_name, 'SOM');

  if v_tenant is null then
    v_slug := lower(regexp_replace(trim(v_name), '[^a-zA-Z0-9]+', '-', 'g'));
    v_slug := trim(both '-' from v_slug);
    if v_slug = '' then v_slug := 'som'; end if;
    if exists (select 1 from public.som_tenants where slug = v_slug) then
      v_slug := v_slug || '-' || substr(gen_random_uuid()::text, 1, 8);
    end if;
    insert into public.som_tenants(slug, name, created_by)
    values (v_slug, v_name, v_admin)
    returning id into v_tenant;
  end if;

  /* audit_log is append-only; temporarily disable its immutable trigger for
     this one-time tenant backfill, without deleting or rewriting the payload. */
  alter table public.audit_log disable trigger user;
  foreach v_table in array array[
    'departments','documents','equipment','fuel_receipts',
    'inspection_templates','inspections','leave_requests','notifications',
    'purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq',
    'som_settings','som_settings_conflicts','som_chat_boot_requests'
  ] loop
    execute format('update public.%I set tenant_id = $1 where tenant_id is null', v_table)
      using v_tenant;
  end loop;
  alter table public.audit_log enable trigger user;

  update public.profiles set tenant_id = v_tenant where tenant_id is null;

  insert into public.som_tenant_memberships(tenant_id, user_id, role, status)
  select p.tenant_id,
         p.id,
         case when p.role = 'admin' then 'admin' else p.role end,
         case when coalesce(p.active, true) then 'active' else 'suspended' end
    from public.profiles p
   where p.tenant_id is not null
  on conflict (user_id) do update set
    tenant_id = excluded.tenant_id,
    role = excluded.role,
    status = excluded.status,
    updated_at = now();

  insert into public.som_subscriptions(
    tenant_id, plan_code, status, provider, trial_ends_at,
    current_period_start, current_period_end, limits_snapshot
  )
  select t.id, 'business', 'active', 'internal', null,
         now(), null, jsonb_build_object('legacy_installation', true)
    from public.som_tenants t
  on conflict (tenant_id) do nothing;
end
$backfill$;

/* Composite keys are required for rows such as settings and yearly counters. */
alter table public.som_settings_conflicts drop constraint if exists som_settings_conflicts_scope_fkey;
alter table public.som_settings drop constraint if exists som_settings_pkey;
alter table public.som_settings add constraint som_settings_pkey primary key (tenant_id, scope);

alter table public.settings drop constraint if exists settings_pkey;
alter table public.settings add constraint settings_pkey primary key (tenant_id, key);

alter table public.protocol_seq drop constraint if exists protocol_seq_pkey;
alter table public.protocol_seq add constraint protocol_seq_pkey primary key (tenant_id, year);

alter table public.som_chat_boot_requests drop constraint if exists som_chat_boot_requests_pkey;
alter table public.som_chat_boot_requests add constraint som_chat_boot_requests_pkey primary key (tenant_id, request_key);

alter table public.som_settings_conflicts
  add constraint som_settings_conflicts_scope_fkey
  foreign key (tenant_id, scope) references public.som_settings(tenant_id, scope) on delete cascade;

/* All business rows must have a tenant. profiles stays nullable for a newly
   signed-up user until that user creates a company or accepts an invitation. */
do $not_null$
declare
  v_table text;
begin
  foreach v_table in array array[
    'departments','documents','equipment','fuel_receipts',
    'inspection_templates','inspections','leave_requests','notifications',
    'purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq',
    'som_settings','som_settings_conflicts','som_chat_boot_requests'
  ] loop
    execute format('alter table public.%I alter column tenant_id set not null', v_table);
  end loop;
end
$not_null$;

/* Foreign keys are added after the backfill so existing data is never lost. */
do $tenant_fks$
declare
  v_table text;
  v_name text;
begin
  foreach v_table in array array[
    'profiles','departments','documents','equipment','fuel_receipts',
    'inspection_templates','inspections','leave_requests','notifications',
    'purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq',
    'som_settings','som_settings_conflicts','som_chat_boot_requests'
  ] loop
    v_name := v_table || '_tenant_id_fkey';
    if not exists (select 1 from pg_constraint where conname = v_name) then
      execute format(
        'alter table public.%I add constraint %I foreign key (tenant_id) references public.som_tenants(id)',
        v_table, v_name
      );
    end if;
  end loop;
end
$tenant_fks$;

/* Chat Boot request uniqueness is tenant-local. */
drop index if exists public.sys_orders_chat_boot_request_uniq;
create unique index if not exists sys_orders_chat_boot_request_uniq
  on public.sys_orders (tenant_id, source_request_id)
  where source_request_id is not null;
drop index if exists public.notifications_chat_boot_request_uniq;
create unique index if not exists notifications_chat_boot_request_uniq
  on public.notifications (tenant_id, source_request_id, user_id)
  where source_request_id is not null;
create index if not exists som_tasks_tenant_open_idx
  on public.tasks (tenant_id, status, due_date);
create index if not exists som_orders_tenant_open_idx
  on public.sys_orders (tenant_id, status, due_at);
create index if not exists som_notifications_tenant_user_idx
  on public.notifications (tenant_id, user_id, read);

/* Every ordinary browser insert receives the current tenant automatically. */
create or replace function public.som_current_tenant_id()
returns uuid
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select m.tenant_id
    from public.som_tenant_memberships m
   where m.user_id = auth.uid()
     and m.status = 'active'
   limit 1;
$$;

create or replace function public.som_current_profile_role()
returns text
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select p.role
    from public.profiles p
   where p.id = auth.uid()
     and p.tenant_id = public.som_current_tenant_id();
$$;

create or replace function public.som_current_profile_dept()
returns text
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select p.dept
    from public.profiles p
   where p.id = auth.uid()
     and p.tenant_id = public.som_current_tenant_id();
$$;

create or replace function public.som_is_tenant_member(p_tenant_id uuid)
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select p_tenant_id is not null and exists (
    select 1 from public.som_tenant_memberships m
     where m.tenant_id = p_tenant_id
       and m.user_id = auth.uid()
       and m.status = 'active'
  );
$$;

create or replace function public.som_is_tenant_admin()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select exists (
    select 1
      from public.som_tenant_memberships m
     where m.tenant_id = public.som_current_tenant_id()
       and m.user_id = auth.uid()
       and m.status = 'active'
       and m.role in ('owner','admin','coordinator')
  ) or public.som_current_profile_role() in ('admin','coordinator');
$$;

create or replace function public.som_is_tenant_manager()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select public.som_current_profile_role() = 'manager';
$$;

create or replace function public.som_can_manage_members()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select public.som_is_tenant_admin();
$$;

create or replace function public.som_user_in_current_tenant(p_user_id uuid)
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select p_user_id is not null and exists (
    select 1 from public.som_tenant_memberships m
     where m.tenant_id = public.som_current_tenant_id()
       and m.user_id = p_user_id
       and m.status = 'active'
  );
$$;

revoke all on function public.som_current_tenant_id() from public;
grant execute on function public.som_current_tenant_id() to authenticated;
revoke all on function public.som_current_profile_role() from public;
grant execute on function public.som_current_profile_role() to authenticated;
revoke all on function public.som_current_profile_dept() from public;
grant execute on function public.som_current_profile_dept() to authenticated;
revoke all on function public.som_is_tenant_member(uuid) from public;
grant execute on function public.som_is_tenant_member(uuid) to authenticated;
revoke all on function public.som_is_tenant_admin() from public;
grant execute on function public.som_is_tenant_admin() to authenticated;
revoke all on function public.som_is_tenant_manager() from public;
grant execute on function public.som_is_tenant_manager() to authenticated;
revoke all on function public.som_can_manage_members() from public;
grant execute on function public.som_can_manage_members() to authenticated;
revoke all on function public.som_user_in_current_tenant(uuid) from public;
grant execute on function public.som_user_in_current_tenant(uuid) to authenticated;

do $defaults$
declare
  v_table text;
begin
  foreach v_table in array array[
    'departments','documents','equipment','fuel_receipts',
    'inspection_templates','inspections','leave_requests','notifications',
    'purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq',
    'som_settings','som_settings_conflicts','som_chat_boot_requests'
  ] loop
    execute format('alter table public.%I alter column tenant_id set default public.som_current_tenant_id()', v_table);
  end loop;
end
$defaults$;

/* ------------------------------------------------------------------
   3. Tenant-aware audit and counters
   ------------------------------------------------------------------ */
create or replace function public.log_audit()
returns trigger
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_actor uuid := auth.uid();
  v_name text;
  v_id text;
  v_det jsonb;
  v_tenant uuid;
begin
  if tg_op = 'DELETE' then
    v_id := old.id::text;
    v_det := to_jsonb(old);
    v_tenant := old.tenant_id;
  else
    v_id := new.id::text;
    v_det := to_jsonb(new);
    v_tenant := new.tenant_id;
  end if;
  /* A just-created auth profile is intentionally tenantless until onboarding. */
  if v_tenant is null then return coalesce(new, old); end if;
  select full_name into v_name from profiles where id = v_actor;
  insert into audit_log(tenant_id, actor, actor_name, action, entity, entity_id, detail)
  values (v_tenant, v_actor, coalesce(v_name,'sistem'), tg_op, tg_table_name, v_id, v_det);
  return coalesce(new, old);
end
$function$;

create or replace function public.next_protocol()
returns text
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_tenant uuid := public.som_current_tenant_id();
  v_year int := extract(year from current_date)::int;
  v_next int;
begin
  if v_tenant is null then raise exception 'Llogaria nuk i përket ende një kompanie'; end if;
  insert into public.protocol_seq(tenant_id, year, last)
  values (v_tenant, v_year, 1)
  on conflict (tenant_id, year) do update set last = public.protocol_seq.last + 1
  returning last into v_next;
  return 'SOM-' || v_year || '-' || lpad(v_next::text, 6, '0');
end
$function$;

revoke all on function public.next_protocol() from public;
grant execute on function public.next_protocol() to authenticated;

/* ------------------------------------------------------------------
   4. Onboarding, invite flow, context and billing usage
   ------------------------------------------------------------------ */
create or replace function public.som_get_usage()
returns jsonb
language sql
stable
security definer
set search_path = public
as $$
  select jsonb_build_object(
    'users', (select count(*) from public.som_tenant_memberships m where m.tenant_id = public.som_current_tenant_id() and m.status = 'active'),
    'tasks', (select count(*) from public.tasks t where t.tenant_id = public.som_current_tenant_id()),
    'documents', (select count(*) from public.documents d where d.tenant_id = public.som_current_tenant_id()),
    'purchases', (select count(*) from public.purchases p where p.tenant_id = public.som_current_tenant_id()),
    'storage_mb', 0
  );
$$;

create or replace function public.som_get_context()
returns jsonb
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_tenant uuid := public.som_current_tenant_id();
  v_uid uuid := auth.uid();
  v_tenant_row jsonb;
  v_membership jsonb;
  v_subscription jsonb;
  v_usage jsonb;
begin
  if v_tenant is null then
    return jsonb_build_object(
      'tenant', null,
      'membership', null,
      'subscription', null,
      'usage', jsonb_build_object('users', 0, 'tasks', 0, 'documents', 0, 'purchases', 0, 'storage_mb', 0),
      'can_create_tenant', exists (select 1 from profiles p where p.id = v_uid and p.tenant_id is null)
    );
  end if;
  select to_jsonb(t) - 'created_by' into v_tenant_row from public.som_tenants t where t.id = v_tenant;
  select jsonb_build_object('user_id', m.user_id, 'role', m.role, 'status', m.status)
    into v_membership from public.som_tenant_memberships m
   where m.tenant_id = v_tenant and m.user_id = v_uid;
  select to_jsonb(s) into v_subscription from public.som_subscriptions s where s.tenant_id = v_tenant;
  v_usage := public.som_get_usage();
  return jsonb_build_object(
    'tenant', v_tenant_row,
    'membership', v_membership,
    'subscription', v_subscription,
    'usage', v_usage,
    'can_create_tenant', false
  );
end
$function$;

create or replace function public.som_create_tenant(
  p_name text,
  p_slug text,
  p_plan_code text default 'starter'
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_uid uuid := auth.uid();
  v_slug text;
  v_tenant uuid;
  v_plan text := coalesce(nullif(p_plan_code,''), 'starter');
  v_name text := left(trim(coalesce(p_name,'')), 160);
  v_profile public.profiles%rowtype;
begin
  if v_uid is null then raise exception 'Kërkohet hyrja në llogari'; end if;
  select * into v_profile from public.profiles p where p.id = v_uid for update;
  if not found then
    insert into public.profiles(id, full_name, role, email, active)
    values (v_uid, coalesce(auth.jwt()->>'email','Përdorues'), 'employee', auth.jwt()->>'email', true)
    returning * into v_profile;
  end if;
  if v_profile.tenant_id is not null or exists (select 1 from public.som_tenant_memberships m where m.user_id = v_uid and m.status = 'active') then
    raise exception 'Kjo llogari është tashmë e lidhur me një kompani';
  end if;
  if v_name = '' then raise exception 'Emri i kompanisë mungon'; end if;
  if not exists (select 1 from public.som_plans where code = v_plan and active) then
    raise exception 'Plani i zgjedhur nuk është i vlefshëm';
  end if;
  v_slug := lower(regexp_replace(trim(coalesce(p_slug,'')), '[^a-zA-Z0-9]+', '-', 'g'));
  v_slug := trim(both '-' from v_slug);
  if v_slug = '' or char_length(v_slug) < 3 or char_length(v_slug) > 63 then
    raise exception 'Slug-u duhet të ketë 3 deri në 63 karaktere';
  end if;
  if exists (select 1 from public.som_tenants where slug = v_slug) then
    raise exception 'Ky identifikues kompanie është i zënë';
  end if;

  insert into public.som_tenants(slug, name, created_by)
  values (v_slug, v_name, v_uid)
  returning id into v_tenant;
  insert into public.som_tenant_memberships(tenant_id, user_id, role, status, invited_by)
  values (v_tenant, v_uid, 'owner', 'active', v_uid);
  update public.profiles
     set tenant_id = v_tenant, role = 'admin', active = true
   where id = v_uid;
  insert into public.som_subscriptions(
    tenant_id, plan_code, status, provider, trial_ends_at,
    current_period_start, current_period_end, limits_snapshot
  )
  select v_tenant, v_plan, 'trialing', 'internal', now() + interval '14 days',
         now(), now() + interval '14 days',
         jsonb_build_object('max_users', p.max_users, 'max_storage_mb', p.max_storage_mb)
    from public.som_plans p where p.code = v_plan;
  insert into public.som_settings(tenant_id, scope, settings, revision, updated_by)
  values (
    v_tenant, 'default',
    jsonb_build_object(
      'currency','EUR','euroLek',98.5,'vat',20,'leaveDays',20,
      'company',jsonb_build_object('name',v_name,'nui','','addr',''),
      'supervisor',jsonb_build_object('enabled',true,'lastRun',null,'runs',0),
      'stock',{}
    ), 0, v_uid
  );
  return public.som_get_context();
end
$function$;

create or replace function public.som_create_invite(
  p_email text,
  p_role text default 'employee',
  p_dept text default null
)
returns table(invite_id uuid, email text, role text, dept text, token text, expires_at timestamptz)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_tenant uuid := public.som_current_tenant_id();
  v_email text := lower(trim(coalesce(p_email,'')));
  v_token text := encode(gen_random_bytes(24), 'hex');
  v_hash text := encode(digest(v_token, 'sha256'), 'hex');
  v_max integer;
  v_users integer;
  v_id uuid;
  v_exp timestamptz := now() + interval '7 days';
begin
  if v_tenant is null or not public.som_can_manage_members() then raise exception 'Nuk ke të drejtë të ftosh përdorues'; end if;
  if v_email !~ '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$' then raise exception 'Emaili nuk është i vlefshëm'; end if;
  if p_role not in ('coordinator','manager','employee') then raise exception 'Roli i ftesës nuk është i vlefshëm'; end if;
  select p.max_users into v_max from public.som_subscriptions s join public.som_plans p on p.code=s.plan_code where s.tenant_id=v_tenant and s.status in ('trialing','active','past_due');
  select count(*)::integer into v_users from public.som_tenant_memberships m where m.tenant_id=v_tenant and m.status='active';
  if v_max is not null and v_users >= v_max then raise exception 'Plani juaj ka arritur numrin maksimal të përdoruesve'; end if;
  update public.som_tenant_invites set accepted_at = now()
   where tenant_id=v_tenant and email=v_email and accepted_at is null;
  insert into public.som_tenant_invites(tenant_id,email,role,dept,token_hash,expires_at,created_by)
  values (v_tenant,v_email,p_role,nullif(trim(p_dept),''),v_hash,v_exp,auth.uid())
  returning id into v_id;
  return query select v_id,v_email,p_role,nullif(trim(p_dept),''),v_token,v_exp;
end
$function$;

create or replace function public.som_accept_invite(
  p_token text,
  p_full_name text default null,
  p_dept text default null
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_uid uuid := auth.uid();
  v_email text := lower(coalesce(auth.jwt()->>'email',''));
  v_inv public.som_tenant_invites%rowtype;
  v_profile public.profiles%rowtype;
  v_tenant uuid;
  v_name text := nullif(trim(coalesce(p_full_name,'')), '');
  v_dept text;
begin
  if v_uid is null then raise exception 'Kërkohet hyrja në llogari'; end if;
  if nullif(trim(coalesce(p_token,'')), '') is null then raise exception 'Token-i i ftesës mungon'; end if;
  select * into v_inv from public.som_tenant_invites i
   where i.token_hash = encode(digest(trim(p_token), 'sha256'), 'hex')
     and i.accepted_at is null and i.expires_at > now()
   for update;
  if not found then raise exception 'Ftesa nuk ekziston ose ka skaduar'; end if;
  if lower(v_inv.email) <> v_email then raise exception 'Ftesa është dërguar për një email tjetër'; end if;
  select * into v_profile from public.profiles p where p.id=v_uid for update;
  if found and v_profile.tenant_id is not null then raise exception 'Kjo llogari është tashmë në një kompani'; end if;
  v_tenant := v_inv.tenant_id;
  v_dept := coalesce(nullif(trim(p_dept),''), v_inv.dept);
  if not found then
    insert into public.profiles(id,full_name,role,dept,email,active,tenant_id)
    values (v_uid,coalesce(v_name,split_part(v_email,'@',1)),v_inv.role,v_dept,v_email,true,v_tenant);
  else
    update public.profiles set tenant_id=v_tenant, role=v_inv.role, dept=v_dept,
      full_name=coalesce(v_name,full_name), email=coalesce(email,v_email), active=true
     where id=v_uid;
  end if;
  insert into public.som_tenant_memberships(tenant_id,user_id,role,status,invited_by)
  values (v_tenant,v_uid,v_inv.role,'active',v_inv.created_by);
  update public.som_tenant_invites set accepted_at=now(), accepted_by=v_uid where id=v_inv.id;
  return public.som_get_context();
end
$function$;

revoke all on function public.som_get_usage() from public;
grant execute on function public.som_get_usage() to authenticated;
revoke all on function public.som_get_context() from public;
grant execute on function public.som_get_context() to authenticated;
revoke all on function public.som_create_tenant(text,text,text) from public;
grant execute on function public.som_create_tenant(text,text,text) to authenticated;
revoke all on function public.som_create_invite(text,text,text) from public;
grant execute on function public.som_create_invite(text,text,text) to authenticated;
revoke all on function public.som_accept_invite(text,text,text) from public;
grant execute on function public.som_accept_invite(text,text,text) to authenticated;

/* Provider webhooks are intentionally service-role only. The same provider
   event cannot be processed twice. */
create or replace function public.som_apply_billing_event(
  p_tenant_id uuid,
  p_provider text,
  p_provider_event_id text,
  p_event_type text,
  p_payload jsonb,
  p_plan_code text,
  p_status text,
  p_period_start timestamptz default null,
  p_period_end timestamptz default null,
  p_cancel_at_period_end boolean default false
)
returns boolean
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_inserted boolean;
  v_plan public.som_plans%rowtype;
begin
  if p_tenant_id is null or p_provider_event_id is null then raise exception 'Billing event i pavlefshëm'; end if;
  if not exists (select 1 from public.som_tenants where id=p_tenant_id) then raise exception 'Tenant-i nuk ekziston'; end if;
  if p_plan_code is not null then select * into v_plan from public.som_plans where code=p_plan_code and active; if not found then raise exception 'Plani nuk ekziston'; end if; end if;
  insert into public.som_billing_events(tenant_id,provider,provider_event_id,event_type,payload,processed_at)
  values (p_tenant_id,p_provider,p_provider_event_id,p_event_type,coalesce(p_payload,'{}'::jsonb),now())
  on conflict (provider,provider_event_id) do nothing;
  v_inserted := found;
  if not v_inserted then return false; end if;
  update public.som_subscriptions
     set plan_code=coalesce(p_plan_code,plan_code), status=coalesce(p_status,status),
         current_period_start=coalesce(p_period_start,current_period_start),
         current_period_end=coalesce(p_period_end,current_period_end),
         cancel_at_period_end=coalesce(p_cancel_at_period_end,cancel_at_period_end),
         limits_snapshot=case when p_plan_code is null then limits_snapshot else jsonb_build_object('max_users',v_plan.max_users,'max_storage_mb',v_plan.max_storage_mb) end,
         updated_at=now()
   where tenant_id=p_tenant_id;
  return true;
end
$function$;
revoke all on function public.som_apply_billing_event(uuid,text,text,text,jsonb,text,text,timestamptz,timestamptz,boolean) from public, anon, authenticated;
grant execute on function public.som_apply_billing_event(uuid,text,text,text,jsonb,text,text,timestamptz,timestamptz,boolean) to service_role;

/* ------------------------------------------------------------------
   5. Tenant-aware settings and Chat Boot RPCs
   ------------------------------------------------------------------ */
create or replace function public.som_is_settings_admin()
returns boolean
language sql
stable
security definer
set search_path = pg_catalog, public
as $$ select public.som_is_tenant_admin(); $$;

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
set search_path = public
as $function$
declare
  v_tenant uuid := public.som_current_tenant_id();
  v_remote public.som_settings%rowtype;
  v_saved public.som_settings%rowtype;
begin
  if v_tenant is null then raise exception 'Llogaria nuk i përket një kompanie'; end if;
  if not public.som_is_settings_admin() then raise exception 'Vetëm administrata mund të ruajë konfigurimin'; end if;
  if p_scope is distinct from 'default' then raise exception 'scope i konfigurimit nuk është i vlefshëm'; end if;
  if p_settings is null or jsonb_typeof(p_settings) <> 'object' then raise exception 'Konfigurimi duhet të jetë objekt JSON'; end if;
  update public.som_settings s set settings=p_settings, revision=s.revision+1, updated_at=now(), updated_by=auth.uid()
   where s.tenant_id=v_tenant and s.scope=p_scope and s.revision=coalesce(p_expected_revision,0)
   returning s.* into v_saved;
  if found then return query select true,false,v_saved.scope,v_saved.settings,v_saved.revision,v_saved.updated_at,v_saved.updated_by; return; end if;
  select s.* into v_remote from public.som_settings s where s.tenant_id=v_tenant and s.scope=p_scope for share;
  if not found then
    if coalesce(p_expected_revision,0)<>0 then raise exception 'Konfigurimi mungon dhe versioni i pritshëm nuk është zero'; end if;
    insert into public.som_settings(tenant_id,scope,settings,revision,updated_by)
    values(v_tenant,p_scope,p_settings,1,auth.uid()) returning * into v_saved;
    return query select true,false,v_saved.scope,v_saved.settings,v_saved.revision,v_saved.updated_at,v_saved.updated_by; return;
  end if;
  insert into public.som_settings_conflicts(tenant_id,scope,expected_revision,current_revision,local_settings,remote_settings,created_by)
  values(v_tenant,p_scope,coalesce(p_expected_revision,0),v_remote.revision,p_settings,v_remote.settings,auth.uid());
  return query select false,true,v_remote.scope,v_remote.settings,v_remote.revision,v_remote.updated_at,v_remote.updated_by;
end
$function$;

create or replace function public.som_chat_boot_create(p_kind text, p_payload jsonb)
returns table(object_id uuid, kind text, order_id uuid, notification_id uuid, owner_id uuid)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_actor uuid := auth.uid();
  v_tenant uuid := public.som_current_tenant_id();
  v_owner uuid;
  v_role text;
  v_actor_dept text;
  v_owner_dept text;
  v_request_key text;
  v_existing_actor uuid;
  v_existing_kind text;
  v_existing_object uuid;
  v_existing_order uuid;
  v_existing_notification uuid;
  v_existing_owner uuid;
  v_object uuid := gen_random_uuid();
  v_order uuid := gen_random_uuid();
  v_notification uuid := gen_random_uuid();
  v_title text;
  v_detail text;
  v_due date;
  v_priority text;
  v_plan text;
  v_equipment uuid;
  v_items jsonb;
  v_eq_name text;
begin
  if v_actor is null or v_tenant is null then raise exception 'Kërkohet llogaria dhe kompania'; end if;
  if p_kind not in ('task','inspection') then raise exception 'Lloji i Chat Boot nuk është i vlefshëm'; end if;
  if p_payload is null or jsonb_typeof(p_payload) <> 'object' then raise exception 'Të dhënat e Chat Boot nuk janë të vlefshme'; end if;
  v_request_key := nullif(trim(p_payload->>'request_id'),'');
  if v_request_key is null or char_length(v_request_key)>200 then raise exception 'Çelësi i idempotencës mungon ose nuk është i vlefshëm'; end if;
  select p.role,p.dept into v_role,v_actor_dept from profiles p where p.id=v_actor and p.tenant_id=v_tenant;
  if v_role is null then raise exception 'Profili i përdoruesit nuk u gjet në këtë kompani'; end if;
  v_owner := coalesce(nullif(p_payload->>'owner_id','')::uuid,v_actor);
  select p.dept into v_owner_dept from profiles p join som_tenant_memberships m on m.user_id=p.id and m.tenant_id=v_tenant and m.status='active' where p.id=v_owner and p.tenant_id=v_tenant;
  if v_owner_dept is null then raise exception 'Përgjegjësi nuk u gjet në këtë kompani'; end if;
  if v_owner<>v_actor and p_kind='task' and v_role not in ('manager','coordinator','admin') then raise exception 'Nuk mund të delegosh detyra te një përdorues tjetër'; end if;
  if v_role='manager' and p_kind='task' and v_owner_dept is distinct from v_actor_dept then raise exception 'Menaxheri mund të delegojë vetëm brenda departamentit'; end if;

  select r.actor_id,r.kind,r.object_id,r.order_id,r.notification_id,r.owner_id
    into v_existing_actor,v_existing_kind,v_existing_object,v_existing_order,v_existing_notification,v_existing_owner
    from som_chat_boot_requests r where r.tenant_id=v_tenant and r.request_key=v_request_key;
  if found then
    if v_existing_actor<>v_actor or v_existing_kind<>p_kind then raise exception 'Ky çelës Chat Boot është përdorur për kërkesë tjetër'; end if;
    return query select v_existing_object,v_existing_kind,v_existing_order,v_existing_notification,v_existing_owner; return;
  end if;

  v_title := left(nullif(trim(p_payload->>'title'),''),180);
  if v_title is null then raise exception 'Titulli mungon'; end if;
  v_due := coalesce(nullif(p_payload->>'due_date','')::date,current_date);
  v_priority := case when p_payload->>'priority' in ('low','normal','high','critical') then p_payload->>'priority' else 'normal' end;
  v_plan := case when p_payload->>'plan_type' in ('one_off','daily','weekly','monthly') then p_payload->>'plan_type' else 'one_off' end;
  if p_kind='inspection' then
    v_equipment := nullif(p_payload->>'equipment_id','')::uuid;
    if v_equipment is null or not exists(select 1 from equipment e where e.id=v_equipment and e.tenant_id=v_tenant) then raise exception 'Pajisja e inspektimit nuk u gjet'; end if;
    select e.name into v_eq_name from equipment e where e.id=v_equipment and e.tenant_id=v_tenant;
    v_items := case when jsonb_typeof(p_payload->'items')='array' then p_payload->'items' else '[]'::jsonb end;
    if jsonb_array_length(v_items)=0 then raise exception 'Inspektimi duhet të ketë të paktën një zë kontrolli'; end if;
  end if;

  insert into som_chat_boot_requests(tenant_id,request_key,actor_id,kind,payload,object_id,order_id,notification_id,owner_id)
  values(v_tenant,v_request_key,v_actor,p_kind,p_payload,v_object,v_order,v_notification,v_owner)
  on conflict (tenant_id,request_key) do nothing;
  if not found then
    select r.actor_id,r.kind,r.object_id,r.order_id,r.notification_id,r.owner_id into v_existing_actor,v_existing_kind,v_existing_object,v_existing_order,v_existing_notification,v_existing_owner
      from som_chat_boot_requests r where r.tenant_id=v_tenant and r.request_key=v_request_key;
    if v_existing_actor<>v_actor or v_existing_kind<>p_kind then raise exception 'Ky çelës Chat Boot është përdorur për kërkesë tjetër'; end if;
    return query select v_existing_object,v_existing_kind,v_existing_order,v_existing_notification,v_existing_owner; return;
  end if;

  if p_kind='task' then
    v_detail := coalesce(nullif(p_payload->>'description',''),nullif(p_payload->>'source_text',''),v_title);
    insert into tasks(id,tenant_id,title,description,owner_id,created_by,dept,priority,status,plan_type,due_date,progress,locked,delay_reason,delay_reviewed,completed_at,source,source_text,source_request_id)
    values(v_object,v_tenant,v_title,v_detail,v_owner,v_actor,v_owner_dept,v_priority,'open',v_plan,v_due,0,false,null,false,null,'chat_boot',coalesce(p_payload->>'source_text',v_title),v_request_key);
    v_title := format('Kërkohet llogari për detyrën: "%s"',v_title);
    v_detail := format('Detyra u krijua nga Chat Boot. Merre përsipër, përditëso progresin dhe mbylle deri më %s.',to_char(v_due,'DD.MM.YYYY'));
  else
    insert into inspections(id,tenant_id,equipment_id,template_id,inspector_id,scheduled_at,performed_at,status,overall,items,source,source_text,source_request_id)
    values(v_object,v_tenant,v_equipment,null,v_owner,v_due,null,'scheduled',null,v_items,'chat_boot',coalesce(p_payload->>'source_text',v_title),v_request_key);
    v_title := format('Kërkohet llogari për inspektimin: %s',coalesce(v_eq_name,'pajisja'));
    v_detail := format('Inspektimi u krijua nga Chat Boot. Kryeje dhe dorëzo çdo zë kontrolli deri më %s.',to_char(v_due,'DD.MM.YYYY'));
  end if;
  insert into sys_orders(id,tenant_id,type,ref_id,user_id,title,detail,sev,due_at,status,escalated,level,source_request_id)
  values(v_order,v_tenant,case when p_kind='task' then 'chat_boot_task' else 'chat_boot_inspection' end,v_object::text,v_owner,v_title,v_detail,case when p_kind='task' and v_priority in ('critical','high') then 'high' else 'normal' end,v_due,'new',false,1,v_request_key);
  insert into notifications(id,tenant_id,user_id,type,title,body,read,source_request_id)
  values(v_notification,v_tenant,v_owner,'sys_order','📌 Urdhër nga sistemi: kërkohet llogari',v_detail,false,v_request_key);
  return query select v_object,p_kind,v_order,v_notification,v_owner;
end
$function$;

revoke all on function public.som_save_settings(text,jsonb,bigint) from public;
grant execute on function public.som_save_settings(text,jsonb,bigint) to authenticated;
revoke all on function public.som_chat_boot_create(text,jsonb) from public;
grant execute on function public.som_chat_boot_create(text,jsonb) to authenticated;

/* ------------------------------------------------------------------
   6. Tenant-aware supervisor and Chat Boot cron
   ------------------------------------------------------------------ */
create or replace function public.som_insert_order_once(
  p_tenant uuid, p_type text, p_ref text, p_user uuid, p_title text,
  p_detail text, p_sev text, p_due date
)
returns boolean
language plpgsql
security definer
set search_path = public
as $function$
begin
  if p_tenant is null or p_user is null then return false; end if;
  insert into sys_orders(tenant_id,type,ref_id,user_id,title,detail,sev,due_at)
  select p_tenant,p_type,p_ref,p_user,p_title,p_detail,p_sev,p_due
   where not exists (
     select 1 from sys_orders o
      where o.tenant_id=p_tenant and o.type=p_type and coalesce(o.ref_id,'')=coalesce(p_ref,'')
        and o.user_id=p_user and o.status<>'done'
   );
  return found;
end
$function$;
revoke all on function public.som_insert_order_once(uuid,text,text,uuid,text,text,text,date) from public;

create or replace function public.som_supervisor_tick()
returns table(created integer, escalated integer, closed_auto integer, total_open integer)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_current uuid := public.som_current_tenant_id();
  v_tenant uuid;
  v_created integer := 0;
  v_escalated integer := 0;
  v_closed integer := 0;
  v_count integer;
  v_sum numeric := 0;
  v_target uuid;
  r record;
  p record;
begin
  for v_tenant in select t.id from som_tenants t where t.status='active' and (v_current is null or t.id=v_current) loop
    for r in select t.id,t.owner_id,t.title,t.due_date,(current_date-t.due_date) as late from tasks t where t.tenant_id=v_tenant and t.status not in ('completed','cancelled') and t.due_date<current_date and coalesce(t.delay_reason,'')='' loop
      if som_insert_order_once(v_tenant,'overdue_reason',r.id::text,r.owner_id,format('Dorëzo arsyen e vonesës: "%s"',r.title),format('Afati kaloi më %s (%s ditë). Detyra bllokohet derisa të dorëzosh arsyen dhe provën.',to_char(r.due_date,'DD.MM.YYYY'),r.late),'high',current_date) then v_created:=v_created+1; end if;
      update tasks set locked=true,status='overdue',updated_at=now() where id=r.id and tenant_id=v_tenant and status<>'overdue';
    end loop;
    for r in select t.id,t.owner_id,t.title from tasks t where t.tenant_id=v_tenant and t.due_date=current_date and t.status not in ('completed','cancelled') and coalesce(t.progress,0)=0 loop
      if som_insert_order_once(v_tenant,'start_today',r.id::text,r.owner_id,format('Nis sot detyrën: "%s"',r.title),'Detyra skadon sot dhe progresi është 0%. Nis punën dhe përditëso progresin.','normal',current_date) then v_created:=v_created+1; end if;
    end loop;
    for r in select t.id,t.owner_id,t.title,t.due_date,t.plan_type from tasks t where t.tenant_id=v_tenant and t.plan_type<>'one_off' and t.status not in ('completed','cancelled') and t.due_date<current_date loop
      if som_insert_order_once(v_tenant,'routine_missed',r.id::text,r.owner_id,format('Detyra e përsëritur mbeti pa bërë: "%s"',r.title),format('Është plan %s dhe afati kaloi më %s.',r.plan_type,to_char(r.due_date,'DD.MM.YYYY')),'normal',current_date) then v_created:=v_created+1; end if;
    end loop;
    for r in select t.id,t.owner_id,t.title from tasks t left join (select task_id,max(at) last_at from task_updates where tenant_id=v_tenant group by task_id) u on u.task_id=t.id where t.tenant_id=v_tenant and t.status not in ('completed','cancelled') and t.due_date<current_date and coalesce(t.delay_reason,'')='' and (u.last_at is null or u.last_at<now()-interval '48 hours') loop
      if som_insert_order_once(v_tenant,'no_movement',r.id::text,r.owner_id,format('Pa lëvizje 2 ditë: "%s"',r.title),'Detyra është e vonuar dhe progresi nuk ka ndryshuar prej më shumë se 48 orësh.','high',current_date) then v_created:=v_created+1; end if;
    end loop;
    for r in select i.id,i.inspector_id,e.name,i.scheduled_at,e.code from inspections i left join equipment e on e.id=i.equipment_id and e.tenant_id=v_tenant where i.tenant_id=v_tenant and i.status='scheduled' and i.scheduled_at<current_date loop
      v_target := r.inspector_id;
      if v_target is null then select p.id into v_target from profiles p where p.tenant_id=v_tenant and p.tech and p.active limit 1; end if;
      if som_insert_order_once(v_tenant,'late_inspection',r.id::text,v_target,format('Kryej inspektimin e vonuar: %s',coalesce(r.name,'')),format('Inspektimi ishte planifikuar më %s. Pajisja %s nuk mund të qëndrojë pa kontroll.',to_char(r.scheduled_at,'DD.MM.YYYY'),coalesce(r.code,'')),'high',current_date+1) then v_created:=v_created+1; end if;
    end loop;
    for r in select e.id,e.name,e.next_due,p.id as coordinator_id from equipment e left join profiles p on p.tenant_id=v_tenant and p.role in ('admin','coordinator') where e.tenant_id=v_tenant and e.next_due<current_date loop
      if som_insert_order_once(v_tenant,'equipment_due',r.id::text,r.coordinator_id,format('Cakto inspektim për: %s',r.name),format('Afati i inspektimit kaloi më %s. Cakto datë dhe përgjegjës.',to_char(r.next_due,'DD.MM.YYYY')),'high',current_date+1) then v_created:=v_created+1; end if;
    end loop;
    for r in select w.id,w.assigned_to,w.title from work_orders w where w.tenant_id=v_tenant and w.status not in ('completed','verified','cancelled') and w.created_at<now()-interval '48 hours' loop
      if som_insert_order_once(v_tenant,'wo_stale',r.id::text,r.assigned_to,format('Mbyll urdhrin e punës: "%s"',r.title),'I hapur prej më shumë se 2 ditësh. Nis kohëmatësin ose raporto pengesën.','normal',current_date+1) then v_created:=v_created+1; end if;
    end loop;
    if exists(select 1 from purchases where tenant_id=v_tenant and status='pending_review') then
      select count(*)::int,coalesce(sum(total),0) into v_count,v_sum from purchases where tenant_id=v_tenant and status='pending_review';
      select p.id into v_target from profiles p where p.tenant_id=v_tenant and p.role in ('admin','coordinator') limit 1;
      if som_insert_order_once(v_tenant,'receipt_pending','batch',v_target,format('Verifiko %s kupon(a) në pritje',v_count),format('Totali %s. Asgjë nuk hyn në shpenzime pa verifikim.',v_sum),'normal',current_date) then v_created:=v_created+1; end if;
    end if;
    for r in select l.id,p.full_name,p.dept,l.days,l.from_date,l.to_date,m.id as manager_id from leave_requests l join profiles p on p.id=l.user_id and p.tenant_id=v_tenant left join profiles m on m.tenant_id=v_tenant and m.role='manager' and m.dept=p.dept where l.tenant_id=v_tenant and l.status='pending' loop
      if som_insert_order_once(v_tenant,'leave_pending',r.id::text,r.manager_id,format('Vendos për pushimin e %s',r.full_name),format('%s ditë · %s – %s. Kërkesa pret menaxherin e %s.',r.days,to_char(r.from_date,'DD.MM.YYYY'),to_char(r.to_date,'DD.MM.YYYY'),r.dept),'normal',current_date+1) then v_created:=v_created+1; end if;
    end loop;
    for r in select d.id,d.title,d.expires_at,d.uploaded_by from documents d where d.tenant_id=v_tenant and d.expires_at is not null and d.expires_at<=current_date+30 loop
      select coalesce(r.uploaded_by,p.id) into r.uploaded_by from profiles p where p.tenant_id=v_tenant and p.role in ('admin','coordinator') limit 1;
      if som_insert_order_once(v_tenant,'doc_expiry',r.id::text,r.uploaded_by,format('%s: %s',case when r.expires_at<current_date then 'Dokument i skaduar' else 'Dokument që skadon së shpejti' end,r.title),format('Skadenca: %s. Përditëso ose arkivo dokumentin.',to_char(r.expires_at,'DD.MM.YYYY')),case when r.expires_at<current_date then 'high' else 'normal' end,case when r.expires_at<current_date then current_date+1 else current_date+7 end) then v_created:=v_created+1; end if;
    end loop;
    for r in update sys_orders o set escalated=true,level=2 where o.tenant_id=v_tenant and o.status<>'done' and not o.escalated and o.due_at<current_date returning o.* loop
      v_escalated:=v_escalated+1;
      for p in select p.id from profiles p where p.tenant_id=v_tenant and (p.role in ('admin','coordinator') or (p.role='manager' and p.dept=(select q.dept from profiles q where q.id=r.user_id and q.tenant_id=v_tenant))) loop
        insert into notifications(tenant_id,user_id,type,title,body,read,source_request_id)
        select v_tenant,p.id,'sys_escalation','⛔ Eskalim: urdhri kaloi afatin','Urdhri nuk u mbyll brenda afatit. Përgjegjësia kalon te ju.',false,'escalation:'||r.id::text||':'||p.id::text
         where not exists(select 1 from notifications n where n.tenant_id=v_tenant and n.user_id=p.id and n.type='sys_escalation' and n.source_request_id='escalation:'||r.id::text||':'||p.id::text);
      end loop;
    end loop;
    update som_settings s set settings=jsonb_set(jsonb_set(s.settings,'{supervisor,lastRun}',to_jsonb(now()),true),'{supervisor,runs}',to_jsonb(coalesce((s.settings->'supervisor'->>'runs')::int,0)+1),true),revision=s.revision+1,updated_at=now()
     where s.tenant_id=v_tenant and s.scope='default';
  end loop;
  select count(*)::int into v_count from sys_orders o where o.status<>'done' and (v_current is null or o.tenant_id=v_current);
  return query select v_created,v_escalated,v_closed,v_count;
end
$function$;

/* Chat Boot tick is split into a tenant helper so the hourly cron can process
   every customer while a browser call processes only its current customer. */
create or replace function public.som_chat_boot_tick_for_tenant(p_tenant uuid)
returns table(created integer, escalated integer, closed_auto integer, total_open integer)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_created integer:=0;
  v_closed integer:=0;
  v_target uuid;
  v_closed_step integer:=0;
  r record;
begin
  if p_tenant is null then raise exception 'Tenant mungon'; end if;
  if not coalesce((select (s.settings->'supervisor'->>'enabled')::boolean from som_settings s where s.tenant_id=p_tenant and s.scope='default'),true) then
    return query select 0,0,0,(select count(*)::integer from sys_orders where tenant_id=p_tenant and status<>'done' and type in ('chat_boot_task','chat_boot_inspection')); return;
  end if;
  for r in select t.id,t.owner_id,t.title,t.due_date,t.priority,t.source_request_id from tasks t where t.tenant_id=p_tenant and t.source='chat_boot' and t.status not in ('completed','cancelled') and not exists(select 1 from sys_orders o where o.tenant_id=p_tenant and o.type='chat_boot_task' and o.ref_id=t.id::text) loop
    insert into sys_orders(tenant_id,type,ref_id,user_id,title,detail,sev,due_at,source_request_id) values(p_tenant,'chat_boot_task',r.id::text,r.owner_id,format('Kërkohet llogari për detyrën: "%s"',r.title),format('Detyra u krijua nga Chat Boot. Mbylle deri më %s.',to_char(coalesce(r.due_date,current_date),'DD.MM.YYYY')),case when r.priority in ('critical','high') then 'high' else 'normal' end,coalesce(r.due_date,current_date),r.source_request_id) on conflict do nothing;
    if found then v_created:=v_created+1; insert into notifications(tenant_id,user_id,type,title,body,read,source_request_id) values(p_tenant,r.owner_id,'sys_order','📌 Urdhër nga sistemi: kërkohet llogari',format('Detyra "%s" u krijua nga Chat Boot.',r.title),false,r.source_request_id) on conflict do nothing; end if;
  end loop;
  for r in select i.id,i.inspector_id,e.name,i.scheduled_at,i.source_request_id from inspections i left join equipment e on e.id=i.equipment_id and e.tenant_id=p_tenant where i.tenant_id=p_tenant and i.source='chat_boot' and i.status='scheduled' and not exists(select 1 from sys_orders o where o.tenant_id=p_tenant and o.type='chat_boot_inspection' and o.ref_id=i.id::text) loop
    v_target:=r.inspector_id;
    if v_target is null then select p.id into v_target from profiles p where p.tenant_id=p_tenant and p.tech and coalesce(p.active,true) order by p.created_at nulls last limit 1; end if;
    insert into sys_orders(tenant_id,type,ref_id,user_id,title,detail,sev,due_at,source_request_id) values(p_tenant,'chat_boot_inspection',r.id::text,v_target,format('Kërkohet llogari për inspektimin: %s',coalesce(r.name,'pajisja')),format('Inspektimi u krijua nga Chat Boot. Kryeje deri më %s.',to_char(coalesce(r.scheduled_at,current_date),'DD.MM.YYYY')),'normal',coalesce(r.scheduled_at,current_date),r.source_request_id) on conflict do nothing;
    if found and v_target is not null then v_created:=v_created+1; insert into notifications(tenant_id,user_id,type,title,body,read,source_request_id) values(p_tenant,v_target,'sys_order','📌 Urdhër nga sistemi: kërkohet llogari',format('Inspektimi i "%s" u krijua nga Chat Boot.',coalesce(r.name,'pajisjes')),false,r.source_request_id) on conflict do nothing; end if;
  end loop;
  update sys_orders o set status='done',done_at=now(),auto_closed=true where o.tenant_id=p_tenant and o.status<>'done' and o.type='chat_boot_task' and not exists(select 1 from tasks t where t.tenant_id=p_tenant and t.id::text=o.ref_id and t.status not in ('completed','cancelled'));
  get diagnostics v_closed=row_count;
  update sys_orders o set status='done',done_at=now(),auto_closed=true where o.tenant_id=p_tenant and o.status<>'done' and o.type='chat_boot_inspection' and not exists(select 1 from inspections i where i.tenant_id=p_tenant and i.id::text=o.ref_id and i.status<>'completed');
  get diagnostics v_closed_step=row_count;
  v_closed:=v_closed+v_closed_step;
  return query select v_created,0,v_closed,(select count(*)::integer from sys_orders where tenant_id=p_tenant and status<>'done' and type in ('chat_boot_task','chat_boot_inspection'));
end
$function$;

create or replace function public.som_chat_boot_tick()
returns table(created integer, escalated integer, closed_auto integer, total_open integer)
language plpgsql
security definer
set search_path = public
as $function$
declare
  v_current uuid:=public.som_current_tenant_id();
  v_tenant uuid;
  r record;
  v_created integer:=0; v_escalated integer:=0; v_closed integer:=0; v_open integer:=0;
begin
  for v_tenant in select t.id from som_tenants t where t.status='active' and (v_current is null or t.id=v_current) loop
    select * into r from public.som_chat_boot_tick_for_tenant(v_tenant);
    v_created:=v_created+coalesce(r.created,0); v_escalated:=v_escalated+coalesce(r.escalated,0); v_closed:=v_closed+coalesce(r.closed_auto,0); v_open:=v_open+coalesce(r.total_open,0);
  end loop;
  return query select v_created,v_escalated,v_closed,v_open;
end
$function$;

revoke all on function public.som_supervisor_tick() from public;
grant execute on function public.som_supervisor_tick() to authenticated;
revoke all on function public.som_chat_boot_tick_for_tenant(uuid) from public,anon,authenticated;
revoke all on function public.som_chat_boot_tick() from public,anon,authenticated;
grant execute on function public.som_chat_boot_tick() to authenticated;

/* Keep the existing cron name if it exists; otherwise install the tenant-safe
   jobs. */
do $cron$
begin
  if not exists (select 1 from cron.job where jobname='som_supervisor_hourly') then
    perform cron.schedule('som_supervisor_hourly','0 * * * *','select public.som_supervisor_tick();');
  end if;
  if not exists (select 1 from cron.job where jobname='som_chat_boot_hourly') then
    perform cron.schedule('som_chat_boot_hourly','10 * * * *','select public.som_chat_boot_tick();');
  end if;
end
$cron$;

/* ------------------------------------------------------------------
   7. RLS: no tenant may read another tenant's rows
   ------------------------------------------------------------------ */
do $drop_policies$
declare
  r record;
begin
  for r in select schemaname,tablename,policyname from pg_policies where schemaname='public' and tablename = any(array[
    'som_tenants','som_tenant_memberships','som_tenant_invites','som_billing_events','som_subscriptions',
    'profiles','departments','documents','equipment','fuel_receipts','inspection_templates','inspections',
    'leave_requests','notifications','purchases','settings','sys_orders','task_defenses','task_updates',
    'tasks','vehicles','work_orders','audit_log','protocol_seq','som_settings','som_settings_conflicts',
    'som_chat_boot_requests'
  ]) loop
    execute format('drop policy if exists %I on %I.%I',r.policyname,r.schemaname,r.tablename);
  end loop;
end
$drop_policies$;

alter table public.som_tenants enable row level security;
alter table public.som_tenant_memberships enable row level security;
alter table public.som_tenant_invites enable row level security;
alter table public.som_billing_events enable row level security;
alter table public.som_subscriptions enable row level security;
alter table public.profiles enable row level security;
alter table public.departments enable row level security;
alter table public.documents enable row level security;
alter table public.equipment enable row level security;
alter table public.fuel_receipts enable row level security;
alter table public.inspection_templates enable row level security;
alter table public.inspections enable row level security;
alter table public.leave_requests enable row level security;
alter table public.notifications enable row level security;
alter table public.purchases enable row level security;
alter table public.settings enable row level security;
alter table public.sys_orders enable row level security;
alter table public.task_defenses enable row level security;
alter table public.task_updates enable row level security;
alter table public.tasks enable row level security;
alter table public.vehicles enable row level security;
alter table public.work_orders enable row level security;
alter table public.audit_log enable row level security;
alter table public.protocol_seq enable row level security;
alter table public.som_settings enable row level security;
alter table public.som_settings_conflicts enable row level security;
alter table public.som_chat_boot_requests enable row level security;

grant select,insert,update,delete on all tables in schema public to authenticated;

create policy som_mt_tenants_select on som_tenants for select to authenticated using (id=public.som_current_tenant_id());
create policy som_mt_tenants_update on som_tenants for update to authenticated using (id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (id=public.som_current_tenant_id());
create policy som_mt_memberships_select on som_tenant_memberships for select to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_invites_select on som_tenant_invites for select to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_can_manage_members());
create policy som_mt_billing_select on som_billing_events for select to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_subscriptions_select on som_subscriptions for select to authenticated using (tenant_id=public.som_current_tenant_id());

create policy som_mt_profiles_select on profiles for select to authenticated using (id=auth.uid() or (tenant_id=public.som_current_tenant_id() and (public.som_is_tenant_admin() or (public.som_is_tenant_manager() and dept=public.som_current_profile_dept()))));
create policy som_mt_profiles_insert on profiles for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_profiles_update_self on profiles for update to authenticated using (id=auth.uid() and tenant_id=public.som_current_tenant_id()) with check (id=auth.uid() and tenant_id=public.som_current_tenant_id());
create policy som_mt_profiles_admin on profiles for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_departments_select on departments for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_departments_admin on departments for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_documents_select on documents for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_documents_insert on documents for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and (uploaded_by=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_documents_admin on documents for update to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_documents_delete on documents for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_equipment_select on equipment for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_equipment_admin on equipment for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_templates_select on inspection_templates for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_templates_admin on inspection_templates for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_vehicles_select on vehicles for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_vehicles_admin on vehicles for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_inspections_select on inspections for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_inspections_insert on inspections for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and (inspector_id=auth.uid() or inspector_id is null or public.som_is_tenant_admin()));
create policy som_mt_inspections_update on inspections for update to authenticated using (tenant_id=public.som_current_tenant_id() and (inspector_id=auth.uid() or public.som_is_tenant_admin())) with check (tenant_id=public.som_current_tenant_id() and (inspector_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_inspections_delete on inspections for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_leave_select on leave_requests for select to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin() or (public.som_is_tenant_manager() and exists(select 1 from profiles p where p.id=leave_requests.user_id and p.tenant_id=public.som_current_tenant_id() and p.dept=public.som_current_profile_dept()))));
create policy som_mt_leave_insert on leave_requests for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and user_id=auth.uid());
create policy som_mt_leave_update on leave_requests for update to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin() or (public.som_is_tenant_manager() and exists(select 1 from profiles p where p.id=leave_requests.user_id and p.dept=public.som_current_profile_dept())))) with check (tenant_id=public.som_current_tenant_id());
create policy som_mt_leave_delete on leave_requests for delete to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin()));

create policy som_mt_notifications_select on notifications for select to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_notifications_insert on notifications for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and public.som_user_in_current_tenant(user_id));
create policy som_mt_notifications_update on notifications for update to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin())) with check (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_notifications_delete on notifications for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_purchases_select on purchases for select to authenticated using (tenant_id=public.som_current_tenant_id() and (by_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_purchases_insert on purchases for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and by_id=auth.uid());
create policy som_mt_purchases_update on purchases for update to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_purchases_delete on purchases for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_fuel_select on fuel_receipts for select to authenticated using (tenant_id=public.som_current_tenant_id() and (driver_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_fuel_insert on fuel_receipts for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and driver_id=auth.uid());
create policy som_mt_fuel_update on fuel_receipts for update to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_fuel_delete on fuel_receipts for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_orders_select on sys_orders for select to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin() or public.som_is_tenant_manager()));
create policy som_mt_orders_ack on sys_orders for update to authenticated using (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin())) with check (tenant_id=public.som_current_tenant_id() and (user_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_orders_admin on sys_orders for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_tasks_select on tasks for select to authenticated using (tenant_id=public.som_current_tenant_id() and (owner_id=auth.uid() or created_by=auth.uid() or public.som_is_tenant_admin() or (public.som_is_tenant_manager() and dept=public.som_current_profile_dept())));
create policy som_mt_tasks_insert_own on tasks for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and owner_id=auth.uid() and created_by=auth.uid());
create policy som_mt_tasks_insert_manager on tasks for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_manager() and dept=public.som_current_profile_dept() and created_by=auth.uid());
create policy som_mt_tasks_admin on tasks for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_tasks_owner_update on tasks for update to authenticated using (tenant_id=public.som_current_tenant_id() and owner_id=auth.uid()) with check (tenant_id=public.som_current_tenant_id() and owner_id=auth.uid());

create policy som_mt_workorders_select on work_orders for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_workorders_insert on work_orders for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and (created_by=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_workorders_update on work_orders for update to authenticated using (tenant_id=public.som_current_tenant_id() and (assigned_to=auth.uid() or public.som_is_tenant_admin())) with check (tenant_id=public.som_current_tenant_id());
create policy som_mt_workorders_delete on work_orders for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_updates_select on task_updates for select to authenticated using (tenant_id=public.som_current_tenant_id() and exists(select 1 from tasks t where t.id=task_updates.task_id and t.tenant_id=public.som_current_tenant_id()));
create policy som_mt_updates_insert on task_updates for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and by_id=auth.uid() and exists(select 1 from tasks t where t.id=task_updates.task_id and t.tenant_id=public.som_current_tenant_id() and (t.owner_id=auth.uid() or public.som_is_tenant_admin())));
create policy som_mt_updates_delete on task_updates for delete to authenticated using (tenant_id=public.som_current_tenant_id() and (by_id=auth.uid() or public.som_is_tenant_admin()));
create policy som_mt_defenses_select on task_defenses for select to authenticated using (tenant_id=public.som_current_tenant_id() and (by_id=auth.uid() or public.som_is_tenant_admin() or public.som_is_tenant_manager()));
create policy som_mt_defenses_insert on task_defenses for insert to authenticated with check (tenant_id=public.som_current_tenant_id() and by_id=auth.uid());
create policy som_mt_defenses_update on task_defenses for update to authenticated using (tenant_id=public.som_current_tenant_id() and (public.som_is_tenant_admin() or public.som_is_tenant_manager())) with check (tenant_id=public.som_current_tenant_id());
create policy som_mt_defenses_delete on task_defenses for delete to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());

create policy som_mt_settings_select on settings for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_settings_admin on settings for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_seq_select on protocol_seq for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_audit_select on audit_log for select to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_tenant_admin());
create policy som_mt_som_settings_select on som_settings for select to authenticated using (tenant_id=public.som_current_tenant_id());
create policy som_mt_som_settings_admin on som_settings for all to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_settings_admin()) with check (tenant_id=public.som_current_tenant_id() and public.som_is_settings_admin());
create policy som_mt_conflicts_select on som_settings_conflicts for select to authenticated using (tenant_id=public.som_current_tenant_id() and public.som_is_settings_admin());
/* Internal request payloads never go through PostgREST. */

/* Auth signup creates a tenantless profile. The user must then create a tenant
   or accept an invite before any tenant rows become visible. */
create or replace function public.som_handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $function$
begin
  insert into public.profiles(id,full_name,role,email,active)
  values(new.id,coalesce(nullif(new.raw_user_meta_data->>'full_name',''),split_part(coalesce(new.email,''),'@',1),'Përdorues'),'employee',new.email,true)
  on conflict (id) do update set email=coalesce(public.profiles.email,excluded.email);
  return new;
end
$function$;

drop trigger if exists som_on_auth_user_created on auth.users;
create trigger som_on_auth_user_created
after insert on auth.users
for each row execute function public.som_handle_new_user();

commit;
