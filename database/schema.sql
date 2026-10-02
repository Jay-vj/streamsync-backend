-- ============================================
-- ENUM TYPES
-- ============================================
create type user_role as enum ('admin', 'staff', 'client');
create type booking_status as enum ('pending', 'approved', 'declined', 'completed', 'cancelled');
create type event_type as enum ('wedding', 'corporate', 'concert', 'birthday', 'conference', 'other');
create type equipment_status as enum ('available', 'in_use', 'under_maintenance', 'retired');
create type assignment_status as enum ('assigned', 'confirmed', 'completed', 'cancelled');
create type maintenance_status as enum ('reported', 'in_progress', 'resolved');
create type inventory_action as enum ('checked_out', 'checked_in', 'damaged', 'lost');
create type item_condition as enum ('good', 'minor_damage', 'major_damage', 'unusable');
create type payment_method as enum ('gcash', 'bank_transfer', 'cash', 'card');
create type payment_status as enum ('pending', 'verified', 'rejected');
create type notification_type as enum ('booking', 'payment', 'assignment', 'system');

-- ============================================
-- 1. USERS
-- ============================================
create table users (
  id uuid primary key references auth.users(id) on delete cascade,
  name varchar(150) not null,
  email varchar(150) not null unique,
  role user_role not null,
  phone varchar(20),
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);

-- ============================================
-- 2. CLIENTS / STAFF
-- ============================================
create table clients (
  id uuid primary key references users(id) on delete cascade,
  total_bookings int default 0,
  loyalty_discount_pct numeric(5,2) default 0,
  created_at timestamptz default now()
);

create table staff (
  id uuid primary key references users(id) on delete cascade,
  skills text,
  created_at timestamptz default now()
);

-- ============================================
-- 3. EQUIPMENT CATEGORIES + EQUIPMENT
-- ============================================
create table equipment_categories (
  id bigint generated always as identity primary key,
  name varchar(100) not null,
  description text
);

create table equipment (
  id bigint generated always as identity primary key,
  category_id bigint references equipment_categories(id),
  name varchar(150) not null,
  qr_code varchar(100) unique,
  status equipment_status not null default 'available',
  purchase_price numeric(10,2),
  purchase_date date,
  last_maintained_at timestamptz,
  notes text,
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);

-- ============================================
-- 4. BOOKINGS
-- ============================================
create table bookings (
  id bigint generated always as identity primary key,
  client_id uuid not null references clients(id),
  event_name varchar(200) not null,
  event_type event_type not null,
  status booking_status not null default 'pending',
  event_date date not null,
  start_time time,
  end_time time,
  venue varchar(300),
  notes text,
  subtotal numeric(12,2) default 0,
  discount_applied numeric(12,2) default 0,
  total_amount numeric(12,2) default 0,
  approved_by uuid references users(id),
  approved_at timestamptz,
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);

-- ============================================
-- 5. JUNCTION / DEPENDENT TABLES
-- ============================================
create table booking_equipment (
  id bigint generated always as identity primary key,
  booking_id bigint not null references bookings(id) on delete cascade,
  equipment_id bigint not null references equipment(id),
  quantity smallint not null default 1
);

create table staff_assignments (
  id bigint generated always as identity primary key,
  booking_id bigint not null references bookings(id) on delete cascade,
  staff_id uuid not null references staff(id),
  role_assigned varchar(100),
  status assignment_status not null default 'assigned',
  assigned_at timestamptz default now()
);

create table staff_availability (
  id bigint generated always as identity primary key,
  staff_id uuid not null references staff(id) on delete cascade,
  available_date date not null,
  is_available boolean not null default true
);

create table payments (
  id bigint generated always as identity primary key,
  booking_id bigint not null unique references bookings(id) on delete cascade,
  amount_paid numeric(12,2) not null,
  method payment_method,
  status payment_status not null default 'pending',
  transaction_ref varchar(100),
  receipt_url varchar(500),
  paid_at timestamptz,
  created_at timestamptz default now()
);

-- ============================================
-- 6. LOGS
-- ============================================
create table maintenance_logs (
  id bigint generated always as identity primary key,
  equipment_id bigint not null references equipment(id),
  reported_by uuid references users(id),
  issue_description text not null,
  status maintenance_status not null default 'reported',
  reported_at timestamptz default now(),
  resolved_at timestamptz,
  resolution_notes text
);

create table inventory_logs (
  id bigint generated always as identity primary key,
  equipment_id bigint not null references equipment(id),
  booking_id bigint references bookings(id),
  action inventory_action not null,
  condition_after item_condition,
  notes text,
  logged_by uuid references users(id),
  logged_at timestamptz default now()
);

-- ============================================
-- 7. AI / ANALYTICS TABLES
-- ============================================
create table demand_forecasts (
  id bigint generated always as identity primary key,
  forecast_month date not null,
  event_type event_type,
  predicted_bookings int,
  confidence_score numeric(5,2),
  model_params jsonb,
  generated_at timestamptz default now()
);

create table chatbot_logs (
  id bigint generated always as identity primary key,
  user_id uuid references users(id),
  session_id varchar(100) not null,
  user_message text not null,
  bot_response text,
  intent varchar(100),
  created_at timestamptz default now()
);

create table notifications (
  id bigint generated always as identity primary key,
  user_id uuid not null references users(id),
  subject varchar(255),
  message text not null,
  type notification_type not null default 'system',
  is_sent boolean default false,
  sent_at timestamptz,
  created_at timestamptz default now()
);