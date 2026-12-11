from fastapi import APIRouter, Depends, HTTPException
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel
from datetime import datetime
import qrcode
import io
import base64

from app.utils.inventory import usable_capacity

router = APIRouter(prefix="/equipment", tags=["qrcode"])


class ScanRequest(BaseModel):
    equipment_id: int
    action: str  # "checkout" or "checkin"


@router.get("/{equipment_id}/qrcode")
def get_equipment_qrcode(equipment_id: int, user=Depends(get_current_user)):
    """Generates a QR code image (base64 PNG) encoding this equipment's ID.
    Staff/admin print or display this to attach to the physical item."""
    if user.get("role") not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")
    equipment = supabase.table("equipment").select("id, name").eq("id", equipment_id).execute()
    if not equipment.data:
        raise HTTPException(status_code=404, detail="Equipment not found")

    # Payload is just the equipment_id as a string; scanner reads this back directly.
    qr_payload = str(equipment_id)

    img = qrcode.make(qr_payload)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")

    return {
        "equipment_id": equipment_id,
        "equipment_name": equipment.data[0]["name"],
        "qrcode_base64": f"data:image/png;base64,{encoded}",
    }


@router.post("/scan")
def scan_equipment(scan: ScanRequest, user=Depends(get_current_user)):
    """Staff/admin scans a QR code to check equipment out or back in.
    Updates available_quantity and writes an audit log row."""
    if user.get("role") not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")

    if scan.action not in ("checkout", "checkin"):
        raise HTTPException(status_code=400, detail="action must be 'checkout' or 'checkin'")

    equipment = supabase.table("equipment").select("id, name, total_quantity, available_quantity, damaged_qty, under_repair_qty, lost_qty").eq("id", scan.equipment_id).execute()
    if not equipment.data:
        raise HTTPException(status_code=404, detail="Equipment not found")

    item = equipment.data[0]
    current_available = item["available_quantity"]

    if scan.action == "checkout":
        if current_available <= 0:
            raise HTTPException(status_code=409, detail=f"'{item['name']}' has none available to check out")
        new_available = current_available - 1
    else:  # checkin
        # Units that are damaged / under repair / lost can't be "checked in" to the shelf.
        if current_available >= usable_capacity(item):
            raise HTTPException(status_code=409, detail=f"'{item['name']}' is already fully checked in")
        new_available = current_available + 1

    supabase.table("equipment").update({"available_quantity": new_available}).eq("id", scan.equipment_id).execute()

    log_result = supabase.table("equipment_scan_logs").insert({
        "equipment_id": scan.equipment_id,
        "action": scan.action,
        "scanned_by": user["user_id"],
        "scanned_at": datetime.utcnow().isoformat(),
    }).execute()

    return {
        "equipment_id": scan.equipment_id,
        "equipment_name": item["name"],
        "action": scan.action,
        "new_available_quantity": new_available,
        "log": log_result.data[0] if log_result.data else None,
    }


@router.get("/scan-logs")
def get_scan_logs(user=Depends(get_current_user)):
    """Admin-only: view full scan history."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    result = (
        supabase.table("equipment_scan_logs")
        .select("*, equipment(name)")
        .order("scanned_at", desc=True)
        .execute()
    )
    return result.data