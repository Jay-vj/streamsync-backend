from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.config import supabase
from app.routers import chatbot, equipment

app = FastAPI(title="StreamSync API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(chatbot.router)
app.include_router(equipment.router)

@app.get("/health")
def health_check():
    return {"status": "ok"}