from fastapi import APIRouter
from pydantic import BaseModel
from app.config import supabase

router = APIRouter()

class EquipmentCategoryCreate(BaseModel):
    name: str
    description: str | None = None

class EquipmentCreate(BaseModel):
    category_id: int
    name: str
    qr_code: str | None = None
    status: str = "available"
    purchase_price: float | None = None
    purchase_date: str | None = None
    notes: str | None = None

@router.get("/equipment-categories")
def get_equipment_categories():
    response = supabase.table("equipment_categories").select("*").execute()
    return response.data

@router.post("/equipment-categories")
def create_equipment_category(payload: EquipmentCategoryCreate):
    response = supabase.table("equipment_categories").insert({
        "name": payload.name,
        "description": payload.description,
    }).execute()
    return response.data

@router.get("/equipment")
def get_equipment():
    response = supabase.table("equipment").select("*").execute()
    return response.data

@router.post("/equipment")
def create_equipment(payload: EquipmentCreate):
    response = supabase.table("equipment").insert({
        "category_id": payload.category_id,
        "name": payload.name,
        "qr_code": payload.qr_code,
        "status": payload.status,
        "purchase_price": payload.purchase_price,
        "purchase_date": payload.purchase_date,
        "notes": payload.notes,
    }).execute()
    return response.data