import asyncio
from contextlib import asynccontextmanager
from app.routers import staff_portal
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from app.config import supabase
from app.dependencies.auth import get_current_user
from app.routers import analytics
from app.routers import contact
from app.services.arima_forecast import warm_up as warm_up_arima
from app.routers import bookings, payments, admin_billing, admin_users
from app.routers import (
    chatbot,
    equipment,
    bookings,
    maintenance,
    equipment_ai,
    inventory_logs,
    payments,
    staff_deployment,
)
from app.routers import qrcode as qrcode_router
from app.routers import admin_billing
from app.routers import otp
from app.utils.booking_lifecycle import expire_unpaid_bookings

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

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:3000",
        "https://surround-kinswoman-anthill.ngrok-free.dev",  # frontend ngrok tunnel — update if it changes
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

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