from fastapi import APIRouter, Depends, HTTPException
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
import os
from google import genai

from app.utils.inventory import booking_equipment_warnings

router = APIRouter(tags=["staff-deployment"])

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


KNOWN_ROLES = (
    "Technical Director", "Camera Operator", "Video Switcher Operator", "Livestream Technician",
    "Audio Engineer", "Lighting Technician", "Projector / AV Technician", "Stage Manager",
    "Production Assistant", "Logistics & Equipment Handler",
)


def _main_role(skills) -> str:
    """'camera operator, gimbal shooting' -> 'Camera Operator'."""
    first = (skills or "").split(",")[0].strip()
    for role in KNOWN_ROLES:
        if role.lower() == first.lower():
            return role
    return first.title() if first else "Event Crew"


class AssignStaffRequest(BaseModel):
    staff_ids: List[str]  # one or more staff uuids to assign
    role_assigned: Optional[str] = None  # e.g. "camera operator" — optional label


@router.get("/bookings/{booking_id}/staff-suggestions")
def get_staff_suggestions(booking_id: int, user=Depends(get_current_user)):
    """FR-04: suggests staff to deploy for a booking, grounded in real
    availability and skills data. Admin-only."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    booking = supabase.table("bookings").select("*").eq("id", booking_id).execute()
    if not booking.data:
        raise HTTPException(status_code=404, detail="Booking not found")

    booking_data = booking.data[0]
    event_date = booking_data["event_date"]
    event_type = booking_data["event_type"]

    # Staff available on this date
    available = (
        supabase.table("staff_availability")
        .select("staff_id")
        .eq("available_date", event_date)
        .eq("is_available", True)
        .execute()
    )
    available_ids = [row["staff_id"] for row in available.data]

    if not available_ids:
        return {
            "booking_id": booking_id,
            "event_date": event_date,
            "event_type": event_type,
            "suggestions": [],
            "note": "No staff marked available on this date.",
        }

    # Exclude staff already assigned to another booking on the same date
    already_assigned = (
        supabase.table("staff_assignments")
        .select("staff_id, bookings!inner(event_date)")
        .eq("bookings.event_date", event_date)
        .in_("status", ["assigned", "confirmed"])
        .execute()
    )
    busy_ids = {row["staff_id"] for row in already_assigned.data}
    free_ids = [sid for sid in available_ids if sid not in busy_ids]

    if not free_ids:
        return {
            "booking_id": booking_id,
            "event_date": event_date,
            "event_type": event_type,
            "suggestions": [],
            "note": "All available staff are already assigned elsewhere on this date.",
        }

    # Pull skills + names for the free staff
    staff_rows = supabase.table("staff").select("id, skills").in_("id", free_ids).execute()
    users_rows = supabase.table("users").select("id, name").in_("id", free_ids).execute()
    names_by_id = {u["id"]: u["name"] for u in users_rows.data}

    candidates = [
        {
            "staff_id": s["id"],
            "name": names_by_id.get(s["id"], "Unknown"),
            "skills": s["skills"],
            "role": _main_role(s["skills"]),
        }
        for s in staff_rows.data
    ]

    # Grounded Gemini suggestion — pick the best fits from real candidates only
    if gemini_client:
        prompt = f"""You are helping assign event staff for a booking.

Event type: {event_type}
Event date: {event_date}

Available staff (choose only from this list, do not invent staff):
{chr(10).join(f"- {c['name']} (id: {c['staff_id']}): {c['skills']}" for c in candidates)}

Recommend which staff member(s) best fit this event, based on their skills matching
the event type. Respond ONLY with a JSON array of staff_ids you recommend, most relevant first.
Example: ["uuid1", "uuid2"]
No other text, no markdown formatting."""

        try:
            response = gemini_client.models.generate_content(
                model="gemini-3.6-flash",
                contents=prompt,
            )
            import json
            raw = response.text.strip().replace("```json", "").replace("```", "").strip()
            recommended_ids = json.loads(raw)
        except Exception as e:
            print(f"Gemini suggestion failed, falling back to full candidate list: {e}")
            recommended_ids = [c["staff_id"] for c in candidates]
    else:
        recommended_ids = [c["staff_id"] for c in candidates]

    # Order candidates by Gemini's recommendation, keeping only valid ids
    candidates_by_id = {c["staff_id"]: c for c in candidates}
    ordered_suggestions = [candidates_by_id[rid] for rid in recommended_ids if rid in candidates_by_id]
    # append any candidates Gemini didn't mention, so nothing valid gets dropped
    for c in candidates:
        if c["staff_id"] not in recommended_ids:
            ordered_suggestions.append(c)

    return {
        "booking_id": booking_id,
        "event_date": event_date,
        "event_type": event_type,
        "suggestions": ordered_suggestions,
    }


@router.post("/bookings/{booking_id}/assign-staff")
def assign_staff(booking_id: int, assignment: AssignStaffRequest, user=Depends(get_current_user)):
    """FR-04: admin confirms staff assignment(s) for a booking."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    booking = supabase.table("bookings").select("id, status").eq("id", booking_id).execute()
    if not booking.data:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.data[0]["status"] in ("cancelled", "declined"):
        raise HTTPException(status_code=409, detail="You can't assign staff to a cancelled or declined booking")

    # With no role typed in, each person is assigned their main role (the first
    # item in their skills), so payroll uses the right rate for them.
    main_roles = {}
    if not assignment.role_assigned and assignment.staff_ids:
        for row in supabase.table("staff").select("id, skills").in_("id", assignment.staff_ids).execute().data or []:
            main_roles[row["id"]] = _main_role(row.get("skills"))

    rows = [
        {
            "booking_id": booking_id,
            "staff_id": sid,
            "role_assigned": assignment.role_assigned or main_roles.get(sid),
            "status": "assigned",
            "assigned_at": datetime.utcnow().isoformat(),
        }
        for sid in assignment.staff_ids
    ]

    result = supabase.table("staff_assignments").insert(rows).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to assign staff")

    # Warn the admin when the event's equipment has unavailable or frequently damaged units.
    try:
        warnings = booking_equipment_warnings(booking_id)
    except Exception as e:  # noqa: BLE001
        print(f"[staff_deployment] equipment warning check failed: {e}")
        warnings = []

    return {"booking_id": booking_id, "assigned": result.data, "equipment_warnings": warnings}


@router.get("/bookings/{booking_id}/equipment-warnings")
def get_equipment_warnings(booking_id: int, user=Depends(get_current_user)):
    """Shown in the assign-staff modal before the admin confirms."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return {"booking_id": booking_id, "warnings": booking_equipment_warnings(booking_id)}


@router.get("/staff")
def get_all_staff(user=Depends(get_current_user)):
    """Admin-only: list all staff with their name (from users) and skills."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    staff_rows = supabase.table("staff").select("id, skills").execute()
    if not staff_rows.data:
        return []

    staff_ids = [s["id"] for s in staff_rows.data]
    users_rows = supabase.table("users").select("id, name").in_("id", staff_ids).execute()
    names_by_id = {u["id"]: u["name"] for u in users_rows.data}

    return [
        {"id": s["id"], "name": names_by_id.get(s["id"], "Unknown"), "skills": s["skills"],
         "role": _main_role(s["skills"])}
        for s in staff_rows.data
    ]


@router.get("/staff-assignments")
def get_all_assignments(user=Depends(get_current_user)):
    """Admin-only: view all staff assignments across bookings."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = (
        supabase.table("staff_assignments")
        .select("*, bookings(event_name, event_date)")
        .order("assigned_at", desc=True)
        .execute()
    )
    return result.data


@router.get("/bookings/{booking_id}/staff-assignments")
def get_booking_assignments(booking_id: int, user=Depends(get_current_user)):
    """Admin-only: view staff currently assigned to one specific booking,
    enriched with each staff member's name (from users) and skills."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    assignments = (
        supabase.table("staff_assignments")
        .select("*")
        .eq("booking_id", booking_id)
        .execute()
    )

    if not assignments.data:
        return []

    staff_ids = [a["staff_id"] for a in assignments.data]
    staff_rows = supabase.table("staff").select("id, skills").in_("id", staff_ids).execute()
    users_rows = supabase.table("users").select("id, name").in_("id", staff_ids).execute()

    skills_by_id = {s["id"]: s["skills"] for s in staff_rows.data}
    names_by_id = {u["id"]: u["name"] for u in users_rows.data}

    return [
        {
            **a,
            "name": names_by_id.get(a["staff_id"], "Unknown"),
            "skills": skills_by_id.get(a["staff_id"], ""),
        }
        for a in assignments.data
    ]
