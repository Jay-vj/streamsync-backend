"""
One-off seed script for FR-04 testing.
Creates 5 real Supabase Auth users, matching public.users rows (role='staff'),
matching staff rows (with skills), and availability entries.

Run once from your backend project root (with venv activated):
    python seed_staff.py

Safe to re-run only if you delete the previous rows first — running twice
will fail on duplicate emails.
"""

from app.config import supabase
from datetime import date

STAFF_SKILLS = [
    "camera operator, livestream technician",
    "audio technician, sound engineer",
    "lighting technician, stage crew",
    "projector technician, av support",
    "camera operator, editor",
]

AVAILABILITY_DATES = [
    date(2026, 10, 1),
    date(2026, 10, 5),
    date(2026, 10, 10),
    date(2026, 10, 15),
]


def seed_staff():
    created_ids = []

    for i, skills in enumerate(STAFF_SKILLS, start=1):
        email = f"teststaff{i}@streamsync.test"
        password = "TestPassword123!"

        # 1. Create a real Supabase Auth user
        auth_result = supabase.auth.admin.create_user({
            "email": email,
            "password": password,
            "email_confirm": True,  # skip email verification for test accounts
        })
        user_id = auth_result.user.id
        print(f"Created auth user {email} -> {user_id}")

        # 2. Create matching public.users row
        supabase.table("users").insert({
            "id": user_id,
            "name": f"Test Staff {i}",
            "email": email,
            "role": "staff",
        }).execute()

        # 3. Create matching staff row with skills
        supabase.table("staff").insert({
            "id": user_id,
            "skills": skills,
        }).execute()

        created_ids.append(user_id)

    # 4. Seed availability for all created staff across the same date set
    availability_rows = [
        {"staff_id": sid, "available_date": d.isoformat(), "is_available": True}
        for sid in created_ids
        for d in AVAILABILITY_DATES
    ]
    supabase.table("staff_availability").insert(availability_rows).execute()

    print(f"\nDone. Created {len(created_ids)} staff with {len(availability_rows)} availability rows.")


if __name__ == "__main__":
    seed_staff()