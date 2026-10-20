import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import supabase
from app.dependencies.auth import get_current_user

router = APIRouter(prefix="/admin/users", tags=["admin-users"])

VALID_ROLES = {"admin", "staff", "client"}
INACTIVE_BAN = "876000h"  # ~100 years: a deactivated account cannot sign in
NOT_A_BOOKING = {"cancelled", "canceled", "declined", "rejected", "expired"}


# ---------------------------------------------------------------- helpers

def require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _run(query, label: str):
    """Run a Supabase query; turn failures into a readable HTTP error."""
    try:
        return query.execute().data or []
    except Exception as e:  # noqa: BLE001
        print(f"[admin_users] {label} failed: {e}")
        raise HTTPException(status_code=500, detail=f"{label} failed: {e}")


def _to_dt(value):
    if not value:
        return None
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    try:
        ts = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)


def _iso(value):
    d = _to_dt(value)
    return d.isoformat() if d else None


def _auth_info() -> dict:
    """Supabase Auth data the users table does not have: last sign-in and ban state."""
    info = {}
    now = dt.datetime.now(dt.timezone.utc)
    page, per_page = 1, 1000
    try:
        while True:
            res = supabase.auth.admin.list_users(page=page, per_page=per_page)
            batch = res if isinstance(res, list) else getattr(res, "users", [])
            for u in batch:
                banned_until = _to_dt(getattr(u, "banned_until", None))
                info[str(u.id)] = {
                    "last_login": _iso(getattr(u, "last_sign_in_at", None)),
                    "banned": bool(banned_until and banned_until > now),
                }
            if len(batch) < per_page:
                break
            page += 1
    except Exception as e:  # noqa: BLE001
        # The list still works without it; last login / status just stay blank.
        print(f"[admin_users] could not read Supabase Auth users: {e}")
    return info


def _ensure_role_profile(user_id: str, role: str) -> None:
    """Keep the clients / staff extension rows in step with the user's role."""
    table = {"client": "clients", "staff": "staff"}.get(role)
    if not table:
        return
    try:
        supabase.table(table).upsert({"id": user_id}, on_conflict="id").execute()
    except Exception as e:  # noqa: BLE001
        print(f"[admin_users] could not create {table} profile for {user_id}: {e}")


def _admin_count() -> int:
    rows = _run(supabase.table("users").select("id").eq("role", "admin"), "Count admins")
    return len(rows)


# ---------------------------------------------------------------- list

@router.get("")
def list_users(archived: bool = False, user=Depends(get_current_user)):
    """Archived clients are hidden unless ?archived=true."""
    require_admin(user)

    rows = _run(
        supabase.table("users")
        .select("id, name, email, phone, role, created_at")
        .order("created_at", desc=True),
        "Load users",
    )
    auth_info = _auth_info()

    booking_rows = _run(supabase.table("bookings").select("client_id, status"), "Load bookings")
    booking_counts = {}
    for b in booking_rows:
        if str(b.get("status") or "").lower() in NOT_A_BOOKING:
            continue
        cid = b.get("client_id")
        if cid:
            booking_counts[cid] = booking_counts.get(cid, 0) + 1

    # Client policy standing (cancellations / blacklist / archive).
    policy = {
        c["id"]: c
        for c in _run(
            supabase.table("clients").select("id, cancellation_count, is_blacklisted, blacklist_reason, is_archived"),
            "Load client policy",
        )
    }

    out = []
    for u in rows:
        role = str(u.get("role") or "client").lower()
        info = auth_info.get(str(u["id"]), {})
        p = policy.get(u["id"], {})
        if bool(p.get("is_archived")) != archived:
            continue
        out.append({
            "id": u["id"],
            "name": u.get("name") or (u.get("email") or "User").split("@")[0],
            "email": u.get("email") or "",
            "phone": u.get("phone") or "",
            "role": role.upper(),
            "status": "INACTIVE" if info.get("banned") else "ACTIVE",
            "joinedAt": _iso(u.get("created_at")),
            "lastLoginAt": info.get("last_login"),
            "bookings": booking_counts.get(u["id"], 0) if role == "client" else None,
            "isSelf": str(u["id"]) == str(user.get("user_id")),
            "cancellations": int(p.get("cancellation_count") or 0) if role == "client" else None,
            "blacklisted": bool(p.get("is_blacklisted")),
            "blacklistReason": p.get("blacklist_reason"),
            "archived": bool(p.get("is_archived")),
        })
    return out


# ---------------------------------------------------------------- client policy

class ArchiveBody(BaseModel):
    archived: bool = True


@router.patch("/{user_id}/archive")
def archive_client(user_id: str, body: ArchiveBody, user=Depends(get_current_user)):
    """Clients are never deleted: archiving hides them from the active list and
    blocks new bookings, but keeps their bookings, payments and logs."""
    require_admin(user)
    rows = _run(supabase.table("clients").select("id").eq("id", user_id), "Load client")
    if not rows:
        raise HTTPException(status_code=404, detail="Only client accounts can be archived")
    if body.archived:
        active = _run(
            supabase.table("bookings").select("id").eq("client_id", user_id).in_("status", ["pending", "approved"]),
            "Check active bookings",
        )
        if active:
            raise HTTPException(status_code=409, detail="This client still has pending or approved bookings")
    _run(
        supabase.table("clients").update({
            "is_archived": body.archived,
            "archived_at": dt.datetime.now(dt.timezone.utc).isoformat() if body.archived else None,
        }).eq("id", user_id),
        "Archive client",
    )
    return {"updated": True, "archived": body.archived}


@router.post("/{user_id}/unblacklist")
def unblacklist_client(user_id: str, user=Depends(get_current_user)):
    """Admin review: lift the blacklist and reset the cancellation counter.
    The Cancellation Logs keep every past cancellation."""
    require_admin(user)
    res = _run(
        supabase.table("clients").update({
            "is_blacklisted": False,
            "blacklisted_at": None,
            "blacklist_reason": None,
            "cancellation_count": 0,
        }).eq("id", user_id),
        "Lift blacklist",
    )
    if not res:
        raise HTTPException(status_code=404, detail="Client not found")
    return {"updated": True}


# ---------------------------------------------------------------- update

class UpdateUser(BaseModel):
    role: Optional[str] = None
    active: Optional[bool] = None


@router.patch("/{user_id}")
def update_user(user_id: str, body: UpdateUser, user=Depends(get_current_user)):
    require_admin(user)

    if user_id == str(user.get("user_id")):
        raise HTTPException(status_code=400, detail="You cannot change your own role or status")

    rows = _run(supabase.table("users").select("id, role").eq("id", user_id), "Load user")
    if not rows:
        raise HTTPException(status_code=404, detail="User not found")
    current_role = str(rows[0].get("role") or "").lower()

    new_role = None
    if body.role is not None:
        new_role = body.role.strip().lower()
        if new_role not in VALID_ROLES:
            raise HTTPException(status_code=400, detail="Role must be admin, staff or client")
        if current_role == "admin" and new_role != "admin" and _admin_count() <= 1:
            raise HTTPException(status_code=400, detail="You cannot remove the last admin")

    if body.active is False and current_role == "admin" and _admin_count() <= 1:
        raise HTTPException(status_code=400, detail="You cannot deactivate the last admin")

    if new_role and new_role != current_role:
        _run(supabase.table("users").update({"role": new_role}).eq("id", user_id), "Update role")
        _ensure_role_profile(user_id, new_role)

    if body.active is not None:
        try:
            supabase.auth.admin.update_user_by_id(
                user_id, {"ban_duration": "none" if body.active else INACTIVE_BAN}
            )
        except Exception as e:  # noqa: BLE001
            print(f"[admin_users] changing account status failed: {e}")
            raise HTTPException(status_code=500, detail=f"Could not change the account status: {e}")

    return {"updated": True}


# ---------------------------------------------------------------- create

class NewUser(BaseModel):
    name: str = ""
    email: str
    role: str = "client"
    password: str


@router.post("")
def create_user(body: NewUser, user=Depends(get_current_user)):
    require_admin(user)

    email = body.email.strip().lower()
    role = body.role.strip().lower()
    name = body.name.strip() or email.split("@")[0]

    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Enter a valid email address")
    if role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail="Role must be admin, staff or client")
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="The password must be at least 8 characters")

    # 1) the login (Supabase Auth)
    try:
        res = supabase.auth.admin.create_user({
            "email": email,
            "password": body.password,
            "email_confirm": True,
            "user_metadata": {"name": name, "role": role},
        })
    except Exception as e:  # noqa: BLE001
        print(f"[admin_users] create auth user failed: {e}")
        raise HTTPException(status_code=400, detail=f"Could not create the login: {e}")

    new_id = str((getattr(res, "user", None) or res).id)

    # 2) the users row (+ clients / staff profile). Roll the login back if this fails.
    try:
        supabase.table("users").upsert(
            {"id": new_id, "name": name, "email": email, "role": role}, on_conflict="id"
        ).execute()
        _ensure_role_profile(new_id, role)
    except Exception as e:  # noqa: BLE001
        print(f"[admin_users] saving users row failed, rolling back login: {e}")
        try:
            supabase.auth.admin.delete_user(new_id)
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=500, detail=f"Could not save the account ({e}). The login was rolled back.")

    return {"id": new_id, "email": email, "role": role.upper()}