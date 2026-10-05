import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.services.arima_forecast import warm_up as warm_up_arima
from app.utils.booking_lifecycle import expire_unpaid_bookings

# Routers
from app.routers import (
    admin_billing,
    admin_users,
    analytics,
    bookings,
    chatbot,
    contact,
    equipment,
    equipment_ai,
    inventory_logs,
    maintenance,
    otp,
    payments,
    qrcode as qrcode_router,
    staff_deployment,
    staff_portal,
)

EXPIRY_INTERVAL_SECONDS = 600  # check for unpaid, expired bookings every 10 minutes


async def _expiry_loop():
    """Releases approved bookings that weren't paid within 48 hours."""
    while True:
        try:
            released = await asyncio.to_thread(expire_unpaid_bookings)
            if released:
                print(f"[expiry] released {released} unpaid booking(s)")
        except Exception as e:
            print(f"[expiry] check failed: {e}")
        await asyncio.sleep(EXPIRY_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs when the server starts...
    task = asyncio.create_task(_expiry_loop())
    # Fit the ARIMA forecast in the background so the admin Analytics page loads fast.
    asyncio.create_task(asyncio.to_thread(warm_up_arima))
    yield
    # ...and when it shuts down.
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="StreamSync API", lifespan=lifespan)

# Base origins for local development
base_origins = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
    "https://surround-kinswoman-anthill.ngrok-free.dev",
]

# Read ALLOWED_ORIGINS from environment variables (comma-separated for live hosting)
allowed_env = os.getenv("ALLOWED_ORIGINS", "")
env_origins = [o.strip() for o in allowed_env.split(",") if o.strip()]

# Combine base origins with environment origins while preserving uniqueness
origins = list(set(base_origins + env_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register Routers
app.include_router(chatbot.router)
app.include_router(admin_billing.router)
app.include_router(equipment.router)
app.include_router(bookings.router)
app.include_router(maintenance.router)
app.include_router(equipment_ai.router)
app.include_router(inventory_logs.router)
app.include_router(payments.router)
app.include_router(qrcode_router.router)
app.include_router(staff_deployment.router)
app.include_router(staff_portal.router)
app.include_router(otp.router)
app.include_router(admin_users.router)
app.include_router(analytics.router)
app.include_router(contact.router)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/whoami")
def whoami(user: dict = Depends(get_current_user)):
    return user