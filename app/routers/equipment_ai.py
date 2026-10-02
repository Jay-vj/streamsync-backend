import os
import json
import re
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional, List
from google import genai
from app.config import supabase

router = APIRouter(prefix="/equipment-ai", tags=["equipment-ai"])

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

EVENT_TYPE_MAP = {
    "Webinar": "other",
    "Corporate Conference": "corporate",
    "Wedding Livestream": "wedding",
    "Concert / Music Festival": "concert",
    "Sports / Esports Broadcast": "other",
    "Product Launch": "corporate",
}


class EquipmentSuggestionRequest(BaseModel):
    event_type: str
    estimated_guests: Optional[int] = None
    venue: Optional[str] = None


class EquipmentSuggestionResponse(BaseModel):
    recommended_equipment: List[str]
    reasoning: str
    based_on_history: bool


def get_historical_popular_equipment(mapped_event_type: str) -> List[str]:
    """
    FR-03: 'drawing from historical data of past events' — look at real past
    bookings of the same event type that were approved/completed, and see
    which equipment was actually used most often.
    """
    past_bookings = supabase.table("bookings") \
        .select("id") \
        .eq("event_type", mapped_event_type) \
        .in_("status", ["approved", "completed"]) \
        .execute()

    booking_ids = [b["id"] for b in past_bookings.data]
    if not booking_ids:
        return []

    usage = supabase.table("booking_equipment") \
        .select("equipment_id, equipment(name)") \
        .in_("booking_id", booking_ids) \
        .execute()

    counts = {}
    for row in usage.data:
        name = row.get("equipment", {}).get("name") if row.get("equipment") else None
        if name:
            counts[name] = counts.get(name, 0) + 1

    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return [name for name, _ in ranked[:8]]


def extract_json(text: str) -> dict:
    """Gemini sometimes wraps JSON in ```json fences — strip those before parsing."""
    cleaned = re.sub(r"^```json\s*|\s*```$", "", text.strip(), flags=re.MULTILINE)
    return json.loads(cleaned)


@router.post("/suggest", response_model=EquipmentSuggestionResponse)
def suggest_equipment(req: EquipmentSuggestionRequest):
    mapped_event_type = EVENT_TYPE_MAP.get(req.event_type, "other")

    catalog = supabase.table("equipment").select("name").execute()
    catalog_names = [row["name"] for row in catalog.data]
    if not catalog_names:
        raise HTTPException(status_code=500, detail="No equipment catalog available")

    historical = get_historical_popular_equipment(mapped_event_type)

    prompt = f"""A client is planning a "{req.event_type}" event.
Estimated guests: {req.estimated_guests or "not specified"}.
Venue: {req.venue or "not specified"}.

Available equipment catalog (you may ONLY choose from this exact list):
{", ".join(catalog_names)}

{"Equipment most frequently used for this event type in past bookings: " + ", ".join(historical) if historical else "No historical booking data is available yet for this event type."}

Choose the equipment items best suited for this event. Prefer items from the
historical list when they fit, but you may include other catalog items if
clearly needed for this event type. Respond ONLY with raw JSON in this exact
shape, no markdown, no code fences:

{{"recommended_equipment": ["Item Name", "Item Name"], "reasoning": "one short paragraph explaining the picks"}}
"""

    response = client.models.generate_content(
        model="gemini-3.6-flash",
        contents=prompt,
    )

    try:
        parsed = extract_json(response.text)
        recommended = [name for name in parsed.get("recommended_equipment", []) if name in catalog_names]
        reasoning = parsed.get("reasoning", "")
    except (json.JSONDecodeError, AttributeError):
        # Fallback if the model didn't return clean JSON: just hand back the
        # historically popular items so the endpoint still returns something usable.
        recommended = historical[:5]
        reasoning = "Based on equipment most commonly used for similar past events."

    return EquipmentSuggestionResponse(
        recommended_equipment=recommended,
        reasoning=reasoning,
        based_on_history=len(historical) > 0,
    )