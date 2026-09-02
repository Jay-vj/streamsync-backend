from fastapi import FastAPI
from app.config import supabase

app = FastAPI(title="StreamSync API")

@app.get("/health")
def health_check():
    return {"status": "ok"}

@app.get("/equipment-categories")
def get_equipment_categories():
    response = supabase.table("equipment_categories").select("*").execute()
    return response.data
    