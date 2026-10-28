-- StreamSync - venue map pin (run once in Supabase > SQL Editor; safe to re-run)
alter table public.bookings add column if not exists venue_lat numeric(9,6);
alter table public.bookings add column if not exists venue_lng numeric(9,6);
