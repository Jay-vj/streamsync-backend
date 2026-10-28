"""
Adds ONE staff account (auth user + users row + staff row + availability).
Edit the values below, then run from the backend root with the venv active:
    python add_staff.py
Use a different EMAIL each time you run it.
"""

from datetime import date, timedelta
from app.config import supabase

NAME = "Joash Marasigan"
EMAIL = "Staff_1 @gmail.com"
PASSWORD = "Gege_111104"
SKILLS = "camera operator, livestr eam technician"
AVAILABLE_FOR_DAYS = 60   # marks the next N days as available


def add_staff():
    auth_result = supabase.auth.admin.create_user({
        "email": EMAIL,
        "password": PASSWORD,
        "email_confirm": True,
        "user_metadata": {"role": "staff", "name": NAME},   # what ProtectedRoute reads today
        "app_metadata": {"role": "staff"},                  # server-only copy, safer long-term
    })
    user_id = auth_result.user.id

    try:
        supabase.table("users").insert({
            "id": user_id,
            "name": NAME,
            "email": EMAIL,
            "role": "staff",
        }).execute()

        supabase.table("staff").insert({
            "id": user_id,
            "skills": SKILLS,
        }).execute()

        today = date.today()
        rows = [
            {
                "staff_id": user_id,
                "available_date": (today + timedelta(days=i)).isoformat(),
                "is_available": True,
            }
            for i in range(AVAILABLE_FOR_DAYS)
        ]
        supabase.table("staff_availability").insert(rows).execute()
    except Exception:
        supabase.auth.admin.delete_user(user_id)   # roll back so you can retry cleanly
        raise

    print(f"Created staff {EMAIL} -> {user_id}")
    print(f"Login with: {EMAIL} / {PASSWORD}")


if __name__ == "__main__":
    add_staff()