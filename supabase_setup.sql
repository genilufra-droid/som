/* ============================================================
   SOM — hapësira për skanimet (fatura/kuponat PDF dhe foto)
   Projekt: hxqojwvegkdrhhvpyhlc
   Si të drejtohet: Supabase Dashboard → SQL Editor → New query
   → paste këtë → Run. 100% SHTESË: nuk ndryshon dhe nuk fshin
   asnjë të dhënë ekzistuese. Mund të rregullohet sa herë do.
   ============================================================ */
begin;

/* 1) Regjistri i blerjeve (nëse mungon ose i mungon ndonjë fushë) */
create table if not exists public.purchases (
  id uuid primary key,
  by_id uuid,
  vendor text,
  date date,
  total numeric,
  currency text default 'EUR',
  status text default 'pending_review',
  items jsonb default '[]'::jsonb,
  receipt_url text,
  ocr_text text,
  created_at timestamptz default now()
);
alter table public.purchases add column if not exists by_id uuid;
alter table public.purchases add column if not exists vendor text;
alter table public.purchases add column if not exists date date;
alter table public.purchases add column if not exists total numeric;
alter table public.purchases add column if not exists currency text default 'EUR';
alter table public.purchases add column if not exists status text default 'pending_review';
alter table public.purchases add column if not exists items jsonb default '[]'::jsonb;
alter table public.purchases add column if not exists receipt_url text;
alter table public.purchases add column if not exists ocr_text text;

/* 2) Kuponat e karburantit */
create table if not exists public.fuel_receipts (
  id uuid primary key,
  vehicle_id uuid,
  driver_id uuid,
  date date,
  liters numeric default 0,
  amount numeric default 0,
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
alter table public.fuel_receipts add column if not exists price_per_l numeric default 0;
alter table public.fuel_receipts add column if not exists odometer numeric;
alter table public.fuel_receipts add column if not exists station text;
alter table public.fuel_receipts add column if not exists status text default 'pending_review';
alter table public.fuel_receipts add column if not exists receipt_url text;

/* 3) Siguria: vetëm përdoruesit e identifikuar lexojnë/shkruajnë */
alter table public.purchases enable row level security;
alter table public.fuel_receipts enable row level security;

drop policy if exists "som_purchases_all" on public.purchases;
create policy "som_purchases_all" on public.purchases
  for all to authenticated using (true) with check (true);

drop policy if exists "som_fuel_all" on public.fuel_receipts;
create policy "som_fuel_all" on public.fuel_receipts
  for all to authenticated using (true) with check (true);

/* 4) Bucket-i i skedarëve origjinalë: foto + PDF (maks. 20 MB, publik me lidhje të padëshifrueshme) */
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
