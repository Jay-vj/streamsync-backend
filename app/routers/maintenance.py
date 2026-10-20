from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.utils.inventory import move_units

router = APIRouter(prefix="/maintenance-logs", tags=["maintenance"])

VALID_STATUSES = ("reported", "in_progress", "resolved")

# How the database statuses read in the UI.
UI_STATUS = {"reported": "Ongoing", "in_progress": "Ongoing", "resolved": "Completed"}


class MaintenanceLogCreate(BaseModel):
    equipment_id: int
    issue_description: str                 # the remarks - required
    quantity: int = Field(1, ge=1)         # how many units go into repair
    # Optional columns used by the Staff Maintenance page (only sent if given).
    priority: Optional[str] = None
    source: Optional[str] = None


class MaintenanceLogUpdate(BaseModel):
    status: str
    resolution_notes: Optional[str] = None
    new_condition: Optional[str] = None


def require_staff_or_admin(user: dict):
    if (user.get("role") or "").lower() not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")


OPTIONAL_COLUMNS = ("priority", "source", "resolved_by", "new_condition")


def _without_optional(data: dict) -> dict:
    return {k: v for k, v in data.items() if k not in OPTIONAL_COLUMNS}


def _write(build, data: dict):
    """Run an insert/update; if the database lacks one of the optional columns,
    retry without them so older databases keep working."""
    try:
        return build(data).execute()
    except Exception as e:  # noqa: BLE001
        if "column" in str(e).lower() and any(k in data for k in OPTIONAL_COLUMNS):
            print(f"[maintenance] retrying without optional columns: {e}")
            return build(_without_optional(data)).execute()
        raise


def _shape(log: dict, names: dict) -> dict:
    return {
        **log,
        "quantity": int(log.get("quantity") or 1),
        "ui_status": UI_STATUS.get(log.get("status"), "Ongoing"),
        "reported_by_name": names.get(log.get("reported_by"), "Unknown"),
    }


@router.post("/")
def create_maintenance_log(log: MaintenanceLogCreate, user=Depends(get_current_user)):
    """FR-11: report a defect. The units move from the shelf into under_repair_qty."""
    require_staff_or_admin(user)

    remarks = (log.issue_description or "").strip()
    if len(remarks) < 3:
        raise HTTPException(status_code=400, detail="Remarks are required: describe the issue")

    # Raises 404 if the equipment doesn't exist and 409 if not enough units are on hand.
    move_units(log.equipment_id, to_field="under_repair_qty", qty=log.quantity)

    try:
        row = {
            "equipment_id": log.equipment_id,
            "reported_by": user["user_id"],
            "issue_description": remarks,
            "quantity": log.quantity,
            "status": "reported",
            "reported_at": datetime.utcnow().isoformat(),
        }
        if log.priority:
            row["priority"] = log.priority
        if log.source:
            row["source"] = log.source
        result = _write(lambda d: supabase.table("maintenance_logs").insert(d), row)
    except Exception:
        move_units(log.equipment_id, from_field="under_repair_qty", qty=log.quantity)  # undo the count
        raise

    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create maintenance log")
    return _shape(result.data[0], {})


@router.get("/")
def get_maintenance_logs(user=Depends(get_current_user)):
    """FR-11: all maintenance logs, newest first, with equipment and reporter names."""
    require_staff_or_admin(user)

    logs = (
        supabase.table("maintenance_logs")
        .select("*, equipment(name)")
        .order("reported_at", desc=True)
        .execute()
        .data
        or []
    )
    reporter_ids = list({l["reported_by"] for l in logs if l.get("reported_by")})
    names = {}
    if reporter_ids:
        rows = supabase.table("users").select("id, name").in_("id", reporter_ids).execute().data or []
        names = {u["id"]: u["name"] for u in rows}
    return [_shape(l, names) for l in logs]


@router.patch("/{log_id}")
def update_maintenance_log(log_id: int, update: MaintenanceLogUpdate, user=Depends(get_current_user)):
    """Move a log along reported -> in_progress -> resolved.
    Resolving puts the units back on the shelf (available) and stamps last_maintained_at."""
    require_staff_or_admin(user)

    if update.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {VALID_STATUSES}")

    current = supabase.table("maintenance_logs").select("*").eq("id", log_id).execute().data
    if not current:
        raise HTTPException(status_code=404, detail="Maintenance log not found")
    log = current[0]
    if log["status"] == "resolved":
        raise HTTPException(status_code=409, detail="This maintenance log is already completed")

    update_data = {"status": update.status}
    if update.resolution_notes is not None:
        update_data["resolution_notes"] = update.resolution_notes.strip()
    if update.status == "resolved":
        if not (update.resolution_notes or "").strip():
            raise HTTPException(status_code=400, detail="Add remarks on what was fixed before completing")
        update_data["resolved_at"] = datetime.utcnow().isoformat()
        update_data["resolved_by"] = user["user_id"]
        if update.new_condition:
            update_data["new_condition"] = update.new_condition

    # .neq("status", "resolved") makes resolving happen only once, even on a double click.
    result = _write(
        lambda d: supabase.table("maintenance_logs").update(d).eq("id", log_id).neq("status", "resolved"),
        update_data,
    )
    if not result.data:
        raise HTTPException(status_code=409, detail="This maintenance log is already completed")
    updated_log = result.data[0]

    if update.status == "resolved":
        qty = int(log.get("quantity") or 1)
        try:
            move_units(log["equipment_id"], from_field="under_repair_qty", qty=qty)
        except HTTPException as e:
            # Older logs (before quantities were tracked) never moved units into repair.
            print(f"[maintenance] could not return units for log {log_id}: {e.detail}")
        try:
            supabase.table("equipment").update({
                "last_maintained_at": datetime.utcnow().isoformat()
            }).eq("id", updated_log["equipment_id"]).execute()
        except Exception as e:  # noqa: BLE001
            print("Could not update equipment.last_maintained_at:", repr(e))

    return _shape(updated_log, {})
