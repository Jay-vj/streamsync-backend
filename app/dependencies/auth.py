from fastapi import Depends, HTTPException, Header
from app.config import supabase


def get_current_user(authorization: str = Header(...)):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid token")

    token = authorization.replace("Bearer ", "")

    try:
        response = supabase.auth.get_user(token)
    except Exception as e:
        print("AUTH VERIFY ERROR:", repr(e))
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    user = response.user
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return {
        "user_id": user.id,
        "email": user.email,
        "role": (user.user_metadata or {}).get("role", "client"),
    }