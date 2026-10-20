from fastapi import APIRouter, Depends, HTTPException
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel
from typing import Optional
from datetime import date, datetime

from app.utils.inventory import move_units

router = APIRouter(prefix="/inventory-logs", tags=["inventory"])

VALID_ACTIONS = ("checked_out", "checked_in", "damaged", "lost")
# NOTE: "minor_damage"/"major_damage" are our best read of the real enum —
# the SQL Editor column display truncated them. If the first scan with one
# of these values fails with a Postgres enum error, that confirms the real
# spelling is different; the error message will show the exact accepted list.
VALID_CONDITIONS = ("good", "minor_damage", "major_damage", "unusable")



def require_staff_or_admin(user: dict):
    if user.get("role") not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")


class ScanRequest(BaseModel):
    qr_code: str
    action: str
    condition_after: Optional[str] = None
    notes: Optional[str] = None
    booking_id: Optional[int] = None


@router.post("/scan")
def scan_equipment(req: ScanRequest, user=Depends(get_current_user)):
    """FR-10: staff scans a QR code to check equipment in/out, report damage,
    or report it lost — updates equipment status and logs the event."""
    require_staff_or_admin(user)

    if req.action not in VALID_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid action. Must be one of {VALID_ACTIONS}")
    if req.condition_after and req.condition_after not in VALID_CONDITIONS:
        raise HTTPException(status_code=400, detail=f"Invalid condition. Must be one of {VALID_CONDITIONS}")

    equipment = supabase.table("equipment").select("id, name, status").eq("qr_code", req.qr_code).execute()
    if not equipment.data:
        raise HTTPException(status_code=404, detail="No equipment found for this QR code")

    equipment_row = equipment.data[0]

    log_result = supabase.table("inventory_logs").insert({
        "equipment_id": equipment_row["id"],
        "booking_id": req.booking_id,
        "action": req.action,
        "condition_after": req.condition_after,
        "notes": req.notes,
        "logged_by": user["user_id"],
        "logged_at": datetime.utcnow().isoformat(),
    }).execute()

    if not log_result.data:
        raise HTTPException(status_code=500, detail="Failed to create inventory log")

    # Quantity-based status: one scanned unit moves between the shelf and a bucket.
    new_status = None
    if req.action == "damaged":
        # Also creates a real maintenance log, so it shows up in the Maintenance module.
        new_status = move_units(equipment_row["id"], to_field="under_repair_qty", qty=1)["status"]
        supabase.table("maintenance_logs").insert({
            "equipment_id": equipment_row["id"],
            "reported_by": user["user_id"],
            "issue_description": req.notes or f"Damage reported via QR scan (condition: {req.condition_after or 'unspecified'})",
            "quantity": 1,
            "status": "reported",
            "reported_at": datetime.utcnow().isoformat(),
        }).execute()
    elif req.action == "lost":
        new_status = move_units(equipment_row["id"], to_field="lost_qty", qty=1)["status"]
        supabase.table("equipment_lost_logs").insert({
            "equipment_id": equipment_row["id"],
            "booking_id": req.booking_id,
            "quantity": 1,
            "lost_date": date.today().isoformat(),
            "reported_by": user["user_id"],
            "remarks": req.notes or "Reported lost via QR scan",
            "status": "missing",
        }).execute()

    result = log_result.data[0]
    result["equipment_name"] = equipment_row["name"]
    result["new_equipment_status"] = new_status
    return result


@router.get("/{equipment_id}")
def get_equipment_history(equipment_id: int, user=Depends(get_current_user)):
    """FR-10: scan/check-in-out history for one piece of equipment."""
    require_staff_or_admin(user)

    result = supabase.table("inventory_logs") \
        .select("*") \
        .eq("equipment_id", equipment_id) \
        .order("logged_at", desc=True) \
        .execute()

    log_ids_users = list({l["logged_by"] for l in result.data if l.get("logged_by")})
    users_by_id = {}
    if log_ids_users:
        users_result = supabase.table("users").select("id, name").in_("id", log_ids_users).execute()
        users_by_id = {u["id"]: u for u in users_result.data}

    for l in result.data:
        logger = users_by_id.get(l.get("logged_by"))
        l["logged_by_name"] = logger["name"] if logger else "Unknown"

    return result.data