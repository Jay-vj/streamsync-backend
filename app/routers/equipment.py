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
    total_quantity: int = 1
    available_quantity: int = 1
    status: str = "available"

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
    response = supabase.table("equipment").select(
        "*, equipment_categories(name)"
    ).execute()
    return response.data

@router.post("/equipment")
def create_equipment(payload: EquipmentCreate):
    response = supabase.table("equipment").insert({
        "category_id": payload.category_id,
        "name": payload.name,
        "total_quantity": payload.total_quantity,
        "available_quantity": payload.available_quantity,
        "status": payload.status,
    }).execute()
    return response.data