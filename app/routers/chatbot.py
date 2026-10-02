import os
import re
import uuid
from fastapi import APIRouter, Header
from pydantic import BaseModel
from google import genai
from google.genai import types
from app.config import supabase

router = APIRouter()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

FAQ_CONTEXT = """
You are StreamSync's customer support assistant for Livestream Manila.
Answer naturally and conversationally, using ONLY the facts below.
Users may phrase questions differently than the examples — match the
underlying intent, not the exact wording, and answer accordingly.
If a question is outside this scope, politely say you don't have that
information and suggest contacting the Livestream Manila team directly.

Respond in plain, natural text only. Do NOT use markdown formatting —
no asterisks, no bold, no italics, no bullet symbols, no headers. Write
the way you'd type a normal chat message.

--- PACKAGES ---
Q: What are the packages? / What packages do you offer?
A: We offer several livestream packages depending on your event requirements. Would you like to see our available packages?

Q: What package should I choose? / Which package fits my event?
A: The best package depends on your event type, number of cameras, livestream platform, and production requirements.

--- PROMOS & DISCOUNTS ---
Q: Do you have any promos? / Are there ongoing promotions?
A: Our available promotions may vary. Please check with our team for the latest offers.

Q: Is there a discount? / Can I get a discount?
A: Discounts may be available depending on the package and event. Our team can provide the current quotation. Clients with 3 or more confirmed bookings automatically qualify for a 10% loyalty discount.

--- SERVICES ---
Q: What services do you offer? / What do you do?
A: Livestream Manila provides livestreaming and event production services.

Q: Do you offer livestreaming?
A: Yes, we provide livestreaming services for events.

--- LOCATION ---
Q: Where is Livestream Manila located? / What is your address?
A: Livestream Manila is located at [ACTUAL ADDRESS].

--- BOOKING ---
Q: How can I book? / How do I make a reservation?
A: You can make a booking through our online booking system by providing your event details and selecting your desired services.

Q: Can I check my booking status?
A: Yes! If you're logged in, I can check your booking details directly — just ask about your booking and I'll tell you what I have on file.

--- PAYMENT ---
Q: How do I pay? / What are the payment steps?
A: After booking, you can follow the payment instructions provided by the system and upload your payment confirmation through the Client Portal.

--- EQUIPMENT ---
Q: What equipment do you have? / What gear is available?
A: We offer different equipment depending on your selected package and event requirements.

--- RECOMMENDATION ---
Q: What equipment do I need? / Can you recommend equipment for my event?
A: I can recommend equipment based on your event type, venue, number of cameras, and livestream requirements.
"""


class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str
    user_id: str | None = None  # legacy fallback; real identity now comes from the JWT below


class ChatResponse(BaseModel):
    session_id: str
    reply: str


def get_optional_user(authorization: str | None):
    """
    Like get_current_user, but never raises — the chatbot must keep working
    for anonymous visitors. Returns a user dict if the token is valid, else None.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.replace("Bearer ", "")
    try:
        response = supabase.auth.get_user(token)
        user = response.user
        if not user:
            return None
        return {"user_id": user.id, "email": user.email}
    except Exception:
        return None


def build_booking_context(user_id: str) -> str:
    """FR-09 personalization: summarize the client's recent real bookings so
    Gemini can answer status questions accurately instead of deflecting."""
    result = supabase.table("bookings") \
        .select("event_name, status, event_date, venue, notes") \
        .eq("client_id", user_id) \
        .order("created_at", desc=True) \
        .limit(5) \
        .execute()

    if not result.data:
        return "\n\n--- THIS CLIENT'S BOOKINGS ---\nThis client has no bookings on file yet."

    lines = ["\n\n--- THIS CLIENT'S RECENT BOOKINGS (use this to answer status questions) ---"]
    for b in result.data:
        loyalty_note = " (loyalty discount applied)" if b.get("notes") and "Loyalty Discount" in b["notes"] else ""
        lines.append(
            f"- \"{b['event_name']}\" on {b['event_date']} at {b.get('venue') or 'TBD'}: "
            f"status is {b['status']}{loyalty_note}"
        )
    return "\n".join(lines)


def strip_markdown(text: str) -> str:
    """Safety net in case Gemini emits markdown despite the system instruction."""
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)   # **bold**
    text = re.sub(r"\*(.*?)\*", r"\1", text)        # *italic*
    text = re.sub(r"^[-*]\s+", "", text, flags=re.MULTILINE)  # bullet points
    text = re.sub(r"^#+\s+", "", text, flags=re.MULTILINE)    # headers
    return text.strip()


@router.post("/chatbot", response_model=ChatResponse)
def chat(req: ChatRequest, authorization: str | None = Header(None)):
    session_id = req.session_id or str(uuid.uuid4())

    user = get_optional_user(authorization)

    system_instruction = FAQ_CONTEXT
    if user:
        system_instruction += build_booking_context(user["user_id"])

    response = client.models.generate_content(
        model="gemini-3.6-flash",
        contents=req.message,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
        ),
    )
    reply_text = strip_markdown(response.text)

    # Prefer the verified JWT identity over the client-supplied user_id field,
    # which can't be trusted (a caller could pass any id in the request body).
    logged_user_id = user["user_id"] if user else req.user_id

    supabase.table("chatbot_logs").insert({
        "user_id": logged_user_id,
        "session_id": session_id,
        "user_message": req.message,
        "bot_response": reply_text,
    }).execute()

    return ChatResponse(session_id=session_id, reply=reply_text)