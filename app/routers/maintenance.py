from fastapi import APIRouter, Depends, HTTPException
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime

router = APIRouter(prefix="/maintenance-logs", tags=["maintenance"])

VALID_STATUSES = ("reported", "in_progress", "resolved")


class MaintenanceLogCreate(BaseModel):
    equipment_id: int
    issue_description: str


class MaintenanceLogUpdate(BaseModel):
    status: str
    resolution_notes: Optional[str] = None


def require_staff_or_admin(user: dict):
    if user.get("role") not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")


@router.post("/")
def create_maintenance_log(log: MaintenanceLogCreate, user=Depends(get_current_user)):
    """FR-11: staff or admin files a maintenance/defect report on a piece of equipment."""
    require_staff_or_admin(user)

    equipment = supabase.table("equipment").select("id").eq("id", log.equipment_id).execute()
    if not equipment.data:
        raise HTTPException(status_code=404, detail="Equipment not found")

    result = supabase.table("maintenance_logs").insert({
        "equipment_id": log.equipment_id,
        "reported_by": user["user_id"],
        "issue_description": log.issue_description,
        "status": "reported",
        "reported_at": datetime.utcnow().isoformat(),
    }).execute()

    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create maintenance log")

    return result.data[0]


@router.get("/")
def get_maintenance_logs(user=Depends(get_current_user)):
    """FR-11: list all maintenance logs, newest first, with equipment name attached."""
    require_staff_or_admin(user)

    result = supabase.table("maintenance_logs") \
        .select("*, equipment(name)") \
        .order("reported_at", desc=True) \
        .execute()

    logs = result.data

    reporter_ids = list({l["reported_by"] for l in logs if l.get("reported_by")})
    users_by_id = {}
    if reporter_ids:
        users_result = supabase.table("users").select("id, name").in_("id", reporter_ids).execute()
        users_by_id = {u["id"]: u for u in users_result.data}

    for l in logs:
        reporter = users_by_id.get(l.get("reported_by"))
        l["reported_by_name"] = reporter["name"] if reporter else "Unknown"

    return logs


@router.patch("/{log_id}")
def update_maintenance_log(log_id: int, update: MaintenanceLogUpdate, user=Depends(get_current_user)):
    """FR-11: update a log's status (e.g. move to in_progress, or resolve it).
    Resolving stamps resolved_at and, if the column exists, updates the
    equipment's last_maintained_at as described in the manuscript."""
    require_staff_or_admin(user)

    if update.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {VALID_STATUSES}")

    update_data = {"status": update.status}
    if update.resolution_notes is not None:
        update_data["resolution_notes"] = update.resolution_notes

    if update.status == "resolved":
        update_data["resolved_at"] = datetime.utcnow().isoformat()

    result = supabase.table("maintenance_logs").update(update_data).eq("id", log_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Maintenance log not found")

    updated_log = result.data[0]

    if update.status == "resolved":
        # Best-effort: the manuscript's equipment table includes
        # last_maintained_at, but we haven't independently confirmed that
        # column exists on the live table today. Don't let this fail the
        # whole request if it's missing.
        try:
            supabase.table("equipment").update({
                "last_maintained_at": datetime.utcnow().isoformat()
            }).eq("id", updated_log["equipment_id"]).execute()
        except Exception as e:
            print("Could not update equipment.last_maintained_at:", repr(e))

    return updated_log