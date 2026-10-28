-- =====================================================================
-- StreamSync - System Revisions migration (October 2026)
-- Run ONCE in Supabase > SQL Editor. Safe to re-run: every statement
-- uses "if not exists", so nothing is dropped or overwritten.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. EQUIPMENT: count unavailable units by reason (quantity-based)
--    available_quantity = units on the shelf right now.
--    Usable stock for bookings = total - damaged - under_repair - lost.
-- ---------------------------------------------------------------------
alter table public.equipment add column if not exists damaged_qty      integer not null default 0;
alter table public.equipment add column if not exists under_repair_qty integer not null default 0;
alter table public.equipment add column if not exists lost_qty         integer not null default 0;

do $$ begin
  alter table public.equipment add constraint equipment_unavailable_qty_check
    check (damaged_qty >= 0 and under_repair_qty >= 0 and lost_qty >= 0
           and damaged_qty + under_repair_qty + lost_qty <= total_quantity);
exception when duplicate_object then null; end $$;

-- How many units a maintenance report covers (moved into under_repair_qty).
alter table public.maintenance_logs add column if not exists quantity integer not null default 1;

-- ---------------------------------------------------------------------
-- 2. LOST / MISSING log
-- ---------------------------------------------------------------------
create table if not exists public.equipment_lost_logs (
  id               bigint generated always as identity primary key,
  equipment_id     bigint not null references public.equipment(id),
  booking_id       bigint references public.bookings(id),
  quantity         integer not null default 1 check (quantity > 0),
  lost_date        date not null default current_date,
  reported_by      uuid references public.users(id),
  remarks          text not null,
  status           text not null default 'missing'
                   check (status in ('missing', 'found', 'written_off')),
  resolved_at      timestamptz,
  resolved_by      uuid references public.users(id),
  resolution_notes text,
  created_at       timestamptz not null default now()
);
create index if not exists equipment_lost_logs_equipment_idx on public.equipment_lost_logs (equipment_id);
alter table public.equipment_lost_logs enable row level security;

-- ---------------------------------------------------------------------
-- 3. CLIENT POLICY: cancellation counter, blacklist, archive
-- ---------------------------------------------------------------------
alter table public.clients add column if not exists cancellation_count integer not null default 0;
alter table public.clients add column if not exists is_blacklisted     boolean not null default false;
alter table public.clients add column if not exists blacklisted_at     timestamptz;
alter table public.clients add column if not exists blacklist_reason   text;
alter table public.clients add column if not exists is_archived        boolean not null default false;
alter table public.clients add column if not exists archived_at        timestamptz;

alter table public.bookings add column if not exists is_archived         boolean not null default false;
alter table public.bookings add column if not exists archived_at         timestamptz;
alter table public.bookings add column if not exists cancelled_at        timestamptz;
alter table public.bookings add column if not exists cancellation_reason text;
-- Map distance from the office to the venue (filled by the booking form).
alter table public.bookings add column if not exists distance_km         numeric(8,2);
alter table public.bookings add column if not exists transport_fee       numeric(12,2) default 0;
-- The pin the client dropped on the booking form's map.
alter table public.bookings add column if not exists venue_lat           numeric(9,6);
alter table public.bookings add column if not exists venue_lng           numeric(9,6);

create index if not exists bookings_is_archived_idx on public.bookings (is_archived);

-- Every cancellation, so the Cancellation Logs tab has real evidence.
create table if not exists public.booking_cancellations (
  id                   bigint generated always as identity primary key,
  booking_id           bigint not null references public.bookings(id),
  client_id            uuid references public.clients(id),
  source               text not null check (source in ('client', 'admin', 'auto_no_downpayment')),
  reason               text,
  cancelled_by         uuid references public.users(id),
  cancelled_at         timestamptz not null default now(),
  event_date           date,
  days_before_event    integer,
  total_amount         numeric(12,2) default 0,
  amount_paid          numeric(12,2) default 0,
  refund_amount        numeric(12,2) default 0,
  refund_status        text not null default 'not_applicable'
                       check (refund_status in ('not_applicable', 'pending', 'processed')),
  counts_toward_policy boolean not null default true,
  refund_processed_at  timestamptz
);
create index if not exists booking_cancellations_client_idx on public.booking_cancellations (client_id);
alter table public.booking_cancellations enable row level security;

-- ---------------------------------------------------------------------
-- 4. CONDITION LOGS: keep staff_name only as a display copy.
--    The backend fills it from the logged-in user; logged_by is the real link.
-- ---------------------------------------------------------------------
alter table public.equipment_condition_logs alter column staff_name drop not null;

-- Done. Check with:
--   select column_name from information_schema.columns
--   where table_name = 'equipment' order by ordinal_position;
