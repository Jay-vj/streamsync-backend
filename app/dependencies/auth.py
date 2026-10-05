import threading
import time

import httpx
from fastapi import HTTPException, Header

from app.config import supabase

# Supabase's shared HTTP/2 client isn't safe for simultaneous use from several threads
# (on Windows this shows up as "ReadError: [WinError 10035]"). Token checks run one at a
# time and brief network errors are retried, so they no longer turn into false 401s.
_AUTH_LOCK = threading.Lock()
_RETRYABLE = (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.ConnectError)


def get_current_user(authorization: str = Header(...)):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid token")

    token = authorization.replace("Bearer ", "")

    response = None
    for attempt in range(3):
        try:
            with _AUTH_LOCK:
                response = supabase.auth.get_user(token)
            break
        except _RETRYABLE as e:
            if attempt == 2:
                print("AUTH VERIFY ERROR (network):", repr(e))
                raise HTTPException(status_code=503, detail="Could not reach the login service. Please try again.")
            time.sleep(0.3 * (attempt + 1))
        except Exception as e:
            print("AUTH VERIFY ERROR:", repr(e))
            raise HTTPException(status_code=401, detail="Invalid or expired token")

    user = response.user if response else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return {
        "user_id": user.id,
        "email": user.email,
        "role": (user.user_metadata or {}).get("role", "client"),
    }