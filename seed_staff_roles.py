"""
Adds 22 staff accounts, covering every role Livestream Manila deploys for an event.

Run ONCE from the backend folder with the venv active:
    python seed_staff_roles.py

Safe to run again: existing accounts are repaired instead of duplicated
(password reset to the one below, email confirmed, staff role, missing rows added).
Each staff member gets:
  - a login (Supabase Auth, email already confirmed, role = staff)
  - a users row + staff row (skills = their role first, so AI staff suggestions match)
  - availability for the next 90 days (each person has one regular day off)
It also adds a pay rate for each role in staff_pay_rates (only roles that have none yet),
so payroll in Billing & Payments has a rate for everyone.

All accounts use the same password (change it in the Supabase dashboard if needed):
    StreamSync@2026
"""
from datetime import date, timedelta

from app.config import supabase

PASSWORD = "StreamSync@2026"
EMAIL_DOMAIN = "livestreammanila.test"   # .test = not a real inbox; nobody gets emailed
AVAILABLE_FOR_DAYS = 90

# Role -> daily pay rate (PHP) used by payroll. Placeholder rates: adjust in
# Billing & Payments > Staff Payroll > Rates if the client gives real ones.
ROLE_RATES = {
    "Technical Director": 8000,
    "Camera Operator": 4500,
    "Video Switcher Operator": 5000,
    "Livestream Technician": 5000,
    "Audio Engineer": 4500,
    "Lighting Technician": 4000,
    "Projector / AV Technician": 3500,
    "Stage Manager": 4500,
    "Production Assistant": 2500,
    "Logistics & Equipment Handler": 2500,
}

# name, role (first skill = main role), other skills, weekday off (0 = Monday ... 6 = Sunday)
STAFF = [
    ("Ramon Villanueva", "Technical Director", "show calling, TriCaster TC1 operation, multicam direction, crew lead", 0),
    ("Katrina Dela Rosa", "Technical Director", "vMix and OBS production, live graphics, hybrid event direction", 3),

    ("Paolo Mendoza", "Camera Operator", "PTZ camera control, Sony PXW-Z90, framing and focus pulling", 1),
    ("Angelica Bautista", "Camera Operator", "handheld and gimbal shooting, wedding coverage, Obsbot tracking", 2),
    ("Jerome Castillo", "Camera Operator", "tripod and jib operation, concert coverage, camera rigging", 4),
    ("Bianca Soriano", "Camera Operator", "roaming camera, interviews, corporate events", 6),

    ("Miguel Navarro", "Video Switcher Operator", "Roland V-1HD and XS-1HD switching, Blackmagic ATEM, lower thirds", 5),
    ("Trisha Gonzales", "Video Switcher Operator", "TriCaster NC1 IO, replays, graphics playout, recording", 0),

    ("Carlo Ramos", "Livestream Technician", "streaming encoders, Facebook Live and YouTube Live setup, bonded internet, NDI", 2),
    ("Denise Aquino", "Livestream Technician", "Zoom and webinar hosting, stream monitoring, network troubleshooting", 4),

    ("Mark Anthony Reyes", "Audio Engineer", "Yamaha DM3 mixing, front-of-house sound, QSC speaker setup", 1),
    ("Jasmine Tolentino", "Audio Engineer", "wireless mic coordination, livestream audio feed, recording", 3),
    ("Renz Manalo", "Audio Engineer", "monitor mixing, band and concert sound, audio troubleshooting", 6),

    ("Dennis Pascual", "Lighting Technician", "Tiger Touch lighting console, DMX programming, stage lighting design", 2),
    ("Kristine Ocampo", "Lighting Technician", "LED par and bar light setup, event ambience lighting, truss rigging", 5),
    ("Arnel Santiago", "Lighting Technician", "follow spots, power distribution, lighting maintenance", 0),

    ("Lorenzo Cruz", "Projector / AV Technician", "Epson projector setup, screen alignment, presentation switching", 1),
    ("Abigail Fernandez", "Projector / AV Technician", "LED wall and TV display setup, clicker and confidence monitors", 4),

    ("Patricia Lim", "Stage Manager", "event flow and cue coordination, client liaison, program timing", 3),

    ("John Paul Garcia", "Production Assistant", "cable management, setup and teardown, crew support", 5),
    ("Nicole Valdez", "Production Assistant", "client coordination, equipment checklists, QR check-in support", 6),

    ("Rodel Mercado", "Logistics & Equipment Handler", "equipment loading, vehicle deployment, inventory checkout and return", 0),
]


def _email(name: str) -> str:
    return name.lower().replace(" ", ".").replace("-", "") + "@" + EMAIL_DOMAIN


def _add_pay_rates() -> None:
    try:
        existing = {
            (r["role"] or "").strip().lower()
            for r in (supabase.table("staff_pay_rates").select("role").execute().data or [])
        }
        missing = [{"role": role.lower(), "rate": rate} for role, rate in ROLE_RATES.items()
                   if role.lower() not in existing]
        if missing:
            supabase.table("staff_pay_rates").insert(missing).execute()
        print(f"Pay rates: added {len(missing)}, kept {len(existing)} existing.")
    except Exception as e:  # noqa: BLE001
        print(f"(Skipped pay rates - staff_pay_rates table not found: {e})")


def _availability_rows(staff_id: str, day_off: int) -> list:
    today = date.today()
    rows = []
    for i in range(AVAILABLE_FOR_DAYS):
        d = today + timedelta(days=i)
        free = d.weekday() != day_off
        rows.append({
            "staff_id": staff_id,
            "available_date": d.isoformat(),
            "is_available": free,
            "morning": free,
            "afternoon": free,
            "evening": free,
        })
    return rows


def _insert_availability(rows: list) -> None:
    try:
        supabase.table("staff_availability").insert(rows).execute()
    except Exception:
        # Older databases without the morning/afternoon/evening columns
        simple = [{k: r[k] for k in ("staff_id", "available_date", "is_available")} for r in rows]
        supabase.table("staff_availability").insert(simple).execute()


def _find_auth_user(email: str):
    """The existing login (Supabase Auth user) with this email, or None."""
    page = 1
    while True:
        res = supabase.auth.admin.list_users(page=page, per_page=1000)
        batch = res if isinstance(res, list) else getattr(res, "users", [])
        for u in batch:
            if (u.email or "").lower() == email:
                return u
        if len(batch) < 1000:
            return None
        page += 1


def _ensure_login(name: str, email: str) -> str:
    """Create the login, or repair an existing one (same password, email confirmed,
    staff role). Returns the user id."""
    attrs = {
        "email": email,
        "password": PASSWORD,
        "email_confirm": True,
        "user_metadata": {"role": "staff", "name": name},
        "app_metadata": {"role": "staff"},
    }
    existing = _find_auth_user(email)
    if existing:
        supabase.auth.admin.update_user_by_id(str(existing.id), {k: v for k, v in attrs.items() if k != "email"})
        return str(existing.id)
    res = supabase.auth.admin.create_user(attrs)
    return str((getattr(res, "user", None) or res).id)


def seed() -> None:
    created = repaired = 0

    for name, role, extra_skills, day_off in STAFF:
        email = _email(name)
        had_login = _find_auth_user(email) is not None
        user_id = _ensure_login(name, email)

        # users + staff rows (upsert = add if missing, fix if already there)
        supabase.table("users").upsert(
            {"id": user_id, "name": name, "email": email, "role": "staff"}, on_conflict="id"
        ).execute()
        supabase.table("staff").upsert(
            {"id": user_id, "skills": f"{role.lower()}, {extra_skills}"}, on_conflict="id"
        ).execute()

        has_availability = (
            supabase.table("staff_availability").select("staff_id").eq("staff_id", user_id).limit(1).execute().data
        )
        if not has_availability:
            _insert_availability(_availability_rows(user_id, day_off))

        if had_login:
            repaired += 1
            print(f"ok    {role:<30} {name:<22} {email}  (password reset)")
        else:
            created += 1
            print(f"added {role:<30} {name:<22} {email}")

    _add_pay_rates()
    print(f"\nDone: {created} new, {repaired} existing accounts checked and fixed.")
    print(f"Log in with any of the emails above and the password: {PASSWORD}")


if __name__ == "__main__":
    seed()