"""
Quantity-based equipment status (put this file in app/utils/).

Each equipment row is one KIND of item with several units:
  total_quantity      every unit the company owns
  available_quantity  units on the shelf right now (not out at an event, not unavailable)
  damaged_qty         units reported damaged, not yet sent for repair
  under_repair_qty    units in maintenance (moved here by a maintenance report)
  lost_qty            units reported lost / missing

Usable stock for bookings = total - damaged - under_repair - lost.
"""
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import HTTPException

from app.config import supabase

UNAVAILABLE_FIELDS = ("damaged_qty", "under_repair_qty", "lost_qty")
REASON_LABELS = {"damaged_qty": "Damaged", "under_repair_qty": "Under repair", "lost_qty": "Lost"}

# A unit is "frequently damaged" when it has this many damage reports
# (maintenance "reported" entries) within the last FREQUENT_DAMAGE_WINDOW_DAYS.
FREQUENT_DAMAGE_THRESHOLD = 3
FREQUENT_DAMAGE_WINDOW_DAYS = 365

# Count changes read-then-write, so do them one at a time inside this server.
_COUNT_LOCK = threading.Lock()


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def unavailable_units(row: dict) -> int:
    return sum(_int(row.get(f)) for f in UNAVAILABLE_FIELDS)


def usable_capacity(row: dict) -> int:
    """Units that can be promised to bookings."""
    return max(0, _int(row.get("total_quantity")) - unavailable_units(row))


def availability_info(row: dict) -> dict:
    """Available / Unavailable summary with the reasons, for the Inventory UI."""
    reasons = [
        {"reason": REASON_LABELS[f], "key": f.replace("_qty", ""), "qty": _int(row.get(f))}
        for f in UNAVAILABLE_FIELDS
        if _int(row.get(f)) > 0
    ]
    total = _int(row.get("total_quantity"))
    usable = usable_capacity(row)
    return {
        "usable_quantity": usable,
        "unavailable_quantity": unavailable_units(row),
        "unavailable_reasons": reasons,
        "availability_status": "Unavailable" if total > 0 and usable == 0 else "Available",
    }


def _status_for(row: dict) -> str:
    """Keep the old status enum in step, for screens that still read it."""
    total = _int(row.get("total_quantity"))
    if total == 0:
        return "available"
    if usable_capacity(row) == 0:
        return "retired" if _int(row.get("lost_qty")) >= total else "under_maintenance"
    if _int(row.get("available_quantity")) < usable_capacity(row):
        return "in_use"
    return "available"


def load_equipment(equipment_id: int) -> dict:
    rows = (
        supabase.table("equipment")
        .select("id, name, total_quantity, available_quantity, damaged_qty, under_repair_qty, lost_qty")
        .eq("id", equipment_id)
        .execute()
        .data
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Equipment not found")
    return rows[0]


def move_units(equipment_id: int, *, to_field: Optional[str] = None,
               from_field: Optional[str] = None, qty: int = 1,
               shrink_total: bool = False) -> dict:
    """
    Move `qty` units between the shelf and an unavailable bucket.

      move_units(id, to_field="under_repair_qty")    shelf -> repair    (maintenance report)
      move_units(id, from_field="under_repair_qty")  repair -> shelf    (maintenance resolved)
      move_units(id, to_field="lost_qty")            shelf -> lost      (lost report)
      move_units(id, from_field="lost_qty", shrink_total=True)   written off: the unit is gone for good
      move_units(id, from_field="damaged_qty", to_field="under_repair_qty")  damaged -> repair
    """
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be at least 1")
    for f in (to_field, from_field):
        if f and f not in UNAVAILABLE_FIELDS:
            raise HTTPException(status_code=400, detail=f"Unknown field {f}")

    with _COUNT_LOCK:
        row = load_equipment(equipment_id)
        update: Dict[str, int] = {}
        available = _int(row.get("available_quantity"))
        total = _int(row.get("total_quantity"))

        if from_field:
            have = _int(row.get(from_field))
            if have < qty:
                raise HTTPException(
                    status_code=409,
                    detail=f"'{row['name']}' only has {have} unit(s) marked {REASON_LABELS[from_field].lower()}",
                )
            update[from_field] = have - qty
        else:
            # Units come off the shelf.
            if available < qty:
                raise HTTPException(
                    status_code=409,
                    detail=f"'{row['name']}' only has {available} unit(s) on hand right now",
                )
            available -= qty

        if to_field:
            update[to_field] = _int(row.get(to_field)) + qty
        elif shrink_total:
            total = max(0, total - qty)
            update["total_quantity"] = total
        else:
            # Units go back on the shelf.
            available += qty

        merged = {**row, **update, "available_quantity": min(available, total), "total_quantity": total}
        update["available_quantity"] = merged["available_quantity"]
        update["status"] = _status_for(merged)
        supabase.table("equipment").update(update).eq("id", equipment_id).execute()
        return {**merged, "status": update["status"]}


def set_unavailable_counts(equipment_id: int, counts: Dict[str, int]) -> dict:
    """Admin correction: set damaged / under repair / lost directly.
    The difference is taken from (or returned to) the shelf."""
    with _COUNT_LOCK:
        row = load_equipment(equipment_id)
        total = _int(row.get("total_quantity"))
        new = {f: max(0, _int(counts.get(f, row.get(f)))) for f in UNAVAILABLE_FIELDS}
        if sum(new.values()) > total:
            raise HTTPException(status_code=400, detail=f"'{row['name']}' only has {total} unit(s) in total")

        delta = sum(new.values()) - unavailable_units(row)
        available = _int(row.get("available_quantity")) - delta
        if available < 0:
            raise HTTPException(
                status_code=409,
                detail=f"Not enough units on hand: {row['name']} has units out at events. "
                       f"Check them in first, then mark them unavailable.",
            )
        update = {**new, "available_quantity": min(available, total - sum(new.values()))}
        merged = {**row, **update}
        update["status"] = _status_for(merged)
        supabase.table("equipment").update(update).eq("id", equipment_id).execute()
        return {**merged, "status": update["status"]}


# ------------------------------------------------------------------ damage frequency

def damage_counts(since: Optional[datetime] = None, until: Optional[datetime] = None) -> Dict[int, int]:
    """Damage reports per equipment_id (every maintenance log is one damage record)."""
    q = supabase.table("maintenance_logs").select("equipment_id, quantity, reported_at")
    if since:
        q = q.gte("reported_at", since.isoformat())
    if until:
        q = q.lt("reported_at", until.isoformat())
    counts: Dict[int, int] = {}
    for r in q.execute().data or []:
        eid = r.get("equipment_id")
        if eid is not None:
            counts[eid] = counts.get(eid, 0) + max(1, _int(r.get("quantity")) or 1)
    return counts


def recent_damage_counts() -> Dict[int, int]:
    since = datetime.now(timezone.utc) - timedelta(days=FREQUENT_DAMAGE_WINDOW_DAYS)
    try:
        return damage_counts(since=since)
    except Exception as e:  # noqa: BLE001  (never break a page over the badge)
        print(f"[inventory] damage count failed: {e}")
        return {}


def is_frequently_damaged(count: int) -> bool:
    return count >= FREQUENT_DAMAGE_THRESHOLD


# ------------------------------------------------------------------ booking checks

def booking_equipment_warnings(booking_id: int) -> List[str]:
    """Readable warnings for a booking's equipment: unavailable units and
    frequently damaged items. Used when approving bookings and assigning staff."""
    items = (
        supabase.table("booking_equipment")
        .select("quantity, equipment(id, name, total_quantity, available_quantity, damaged_qty, under_repair_qty, lost_qty)")
        .eq("booking_id", booking_id)
        .execute()
        .data
        or []
    )
    damage = recent_damage_counts()
    warnings: List[str] = []
    for it in items:
        e = it.get("equipment") or {}
        if not e:
            continue
        need = _int(it.get("quantity")) or 1
        usable = usable_capacity(e)
        if usable < need:
            reasons = ", ".join(f"{r['qty']} {r['reason'].lower()}" for r in availability_info(e)["unavailable_reasons"])
            warnings.append(
                f"{e['name']}: needs {need}, only {usable} usable unit(s)"
                + (f" ({reasons})" if reasons else "")
            )
        if is_frequently_damaged(damage.get(e["id"], 0)):
            warnings.append(
                f"{e['name']} is frequently damaged ({damage[e['id']]} reports in the last 12 months) - inspect before deployment"
            )
    return warnings
