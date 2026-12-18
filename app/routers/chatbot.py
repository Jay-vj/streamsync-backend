import concurrent.futures
import logging
import os
import re
import threading
import time
import uuid

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from google import genai
from google.genai import types
from pydantic import BaseModel

from app.config import supabase
from app.utils.cache import cached

logger = logging.getLogger(__name__)

router = APIRouter()
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

SETTINGS_ID = 1

DEFAULT_SETTINGS = {
    "enable_chatbot": True,
    "business_hours_mode": True,
    "auto_response": True,
    "language": "English (US)",
    "conversation_tone": "Professional & Friendly",
    "response_delay": 1000,
    "welcome_message": "Hello! Welcome to Livestream Manila. How can I help you today?",
}

LANGUAGE_RULES = {
    "English (US)": "Always reply in English.",
    "Tagalog": "Always reply in Tagalog.",
    "English & Tagalog": "Reply in the language the user writes in (English or Tagalog). Mix both naturally if the user does.",
}

TONE_RULES = {
    "Professional & Friendly": "Keep a professional but warm and friendly tone.",
    "Casual": "Keep a relaxed, casual tone, like chatting with a friend.",
    "Formal": "Keep a formal, polished tone.",
}

DISABLED_REPLY = "Our chatbot is currently unavailable. Please contact the Livestream Manila team directly."
HANDOFF_REPLY = "Thanks for your message! A member of the Livestream Manila team will get back to you shortly."

BASE_INSTRUCTION = """\
You are StreamSync's customer support assistant for Livestream Manila.
Answer naturally and conversationally, using ONLY the facts below.
Users may phrase questions differently than the examples. Match the
underlying intent, not the exact wording, and answer accordingly.
If a question is outside this scope, politely say you don't have that
information and suggest contacting the Livestream Manila team directly.

Respond in plain, natural text only. Do NOT use markdown formatting:
no asterisks, no bold, no italics, no bullet symbols, no headers. Write
the way you'd type a normal chat message.
"""


class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str
    user_id: str | None = None  # legacy fallback; real identity comes from the JWT


class ChatResponse(BaseModel):
    session_id: str
    reply: str


class ChatbotPublicConfig(BaseModel):
    enabled: bool
    welcome_message: str
    business_hours_mode: bool
    response_delay: int


# ---------------------------------------------------------------------------
# Data loading (admin-editable content lives in Supabase)
# ---------------------------------------------------------------------------
def get_settings() -> dict:
    try:
        result = (
            supabase.table("chatbot_settings")
            .select("*")
            .eq("id", SETTINGS_ID)
            .limit(1)
            .execute()
        )
        if result.data:
            return {**DEFAULT_SETTINGS, **result.data[0]}
    except Exception:
        logger.exception("Could not load chatbot_settings; using defaults")
    return DEFAULT_SETTINGS


def get_active_faqs() -> list[dict]:
    try:
        result = (
            supabase.table("chatbot_faqs")
            .select("question, answer")
            .eq("is_active", True)
            .order("created_at")
            .execute()
        )
        return result.data or []
    except Exception:
        logger.exception("Could not load chatbot_faqs")
        return []


def get_optional_user(authorization: str | None):
    """Never raises: the chatbot must keep working for anonymous visitors."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.replace("Bearer ", "")
    try:
        user = supabase.auth.get_user(token).user
        if not user:
            return None
        return {"user_id": user.id, "email": user.email}
    except Exception:
        return None


def build_booking_context(user_id: str) -> str:
    """Summarize the client's recent real bookings so Gemini can answer status questions."""
    result = (
        supabase.table("bookings")
        .select("event_name, status, event_date, venue, notes")
        .eq("client_id", user_id)
        .order("created_at", desc=True)
        .limit(5)
        .execute()
    )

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


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------
def build_system_instruction(settings: dict, faqs: list[dict], user: dict | None) -> str:
    language_rule = LANGUAGE_RULES.get(settings["language"], LANGUAGE_RULES["English (US)"])
    tone_rule = TONE_RULES.get(settings["conversation_tone"], TONE_RULES["Professional & Friendly"])

    faq_lines = ["\n--- FAQ ---"]
    for faq in faqs:
        faq_lines.append(f"Q: {faq['question']}\nA: {faq['answer']}\n")

    instruction = f"{BASE_INSTRUCTION}\n{language_rule}\n{tone_rule}\n" + "\n".join(faq_lines)
    if user:
        instruction += build_booking_context(user["user_id"])
    return instruction


def strip_markdown(text: str) -> str:
    """Safety net in case Gemini emits markdown despite the system instruction."""
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"\*(.*?)\*", r"\1", text)
    text = re.sub(r"^[-*]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^#+\s+", "", text, flags=re.MULTILINE)
    return text.strip()


def log_exchange(user_id, session_id, message, reply, response_ms=None):
    """Logging must never break the reply the user is waiting for."""
    payload = {
        "user_id": user_id,
        "session_id": session_id,
        "user_message": message,
        "bot_response": reply,
        "response_ms": response_ms,
    }
    try:
        supabase.table("chatbot_logs").insert(payload).execute()
    except Exception as exc:
        if user_id is not None and "23503" in str(exc):
            try:
                supabase.table("chatbot_logs").insert({**payload, "user_id": None}).execute()
                return
            except Exception:
                pass
        logger.warning("Could not write chatbot_logs: %r", exc)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@router.get("/chatbot/config", response_model=ChatbotPublicConfig)
def chatbot_config():
    """Lets the client-facing widget show/hide itself and use the admin's welcome message and delay."""
    settings = cached("chatbot:settings", 60, get_settings)
    return ChatbotPublicConfig(
        enabled=settings["enable_chatbot"],
        welcome_message=settings["welcome_message"],
        business_hours_mode=settings["business_hours_mode"],
        response_delay=int(settings["response_delay"]),
    )


def _faq_fallback(message: str, faqs: list[dict]) -> str:
    """Deterministic grounded fallback when the external Gemini API is unavailable or rate-limited."""
    stop = {"what", "when", "where", "which", "who", "whom", "whose", "why", "how", "this", "that", "these", "those", "with", "your", "yours", "have", "has", "had", "from", "they", "them", "their", "will", "would", "could", "should", "about", "there", "here", "just", "mean", "does", "doing", "account", "name"}
    tokens = {w for w in re.findall(r"[a-z0-9]{3,}", (message or "").lower()) if w not in stop}
    best_faq, best_score = None, 0
    for faq in faqs:
        hay = f"{faq.get('question', '')} {faq.get('category', '')}".lower()
        score = sum(1 for t in tokens if t in hay)
        if score > best_score:
            best_faq, best_score = faq, score
    if best_faq and best_score >= 1:
        return strip_markdown(best_faq.get("answer") or "")

    text = (message or "").lower()
    if any(k in text for k in ("book", "reserve", "schedule", "appointment")):
        return (
            "To book an event, sign in to your Client Portal, click Book Event, choose your service package "
            "(Livestream, Lights & Sounds, or Projector), enter your event date and venue, and submit your request."
        )
    if any(k in text for k in ("pay", "gcash", "maya", "qr", "downpayment", "receipt")):
        return (
            "Once your booking is approved, you have 48 hours to pay the 50% downpayment via GCash or Maya QR "
            "and upload your payment proof under Billing & Payments."
        )
    if any(k in text for k in ("cancel", "refund", "resched")):
        return (
            "You can review your refund eligibility and cancel an active booking from My Bookings. "
            "Cancellations are subject to Livestream Manila's cancellation policy."
        )
    return (
        "Our AI assistant is temporarily busy, but you can book events under Book Event, track approvals in "
        "My Bookings, or upload payment proofs in Billing & Payments. You can also reach our team via the Contact form."
    )


CHATBOT_RATE_LIMIT, CHATBOT_RATE_WINDOW = 20, 60
_chat_hits: dict[str, list[float]] = {}
_chat_hits_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(request: Request) -> None:
    ip = _client_ip(request)
    now = time.time()
    with _chat_hits_lock:
        hits = [t for t in _chat_hits.get(ip, []) if now - t < CHATBOT_RATE_WINDOW]
        if len(hits) >= CHATBOT_RATE_LIMIT:
            _chat_hits[ip] = hits
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please wait a minute before sending more messages.",
            )
        hits.append(now)
        _chat_hits[ip] = hits


@router.post("/chatbot", response_model=ChatResponse)
def chat(
    req: ChatRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(None),
):
    _enforce_rate_limit(request)
    session_id = req.session_id or str(uuid.uuid4())
    settings = get_settings()

    if not settings["enable_chatbot"]:
        return ChatResponse(session_id=session_id, reply=DISABLED_REPLY)

    user = get_optional_user(authorization)
    # Prefer the verified JWT identity over the client-supplied user_id, which can't be trusted.
    logged_user_id = user["user_id"] if user else req.user_id

    if not settings["auto_response"]:
        log_exchange(logged_user_id, session_id, req.message, HANDOFF_REPLY)
        return ChatResponse(session_id=session_id, reply=HANDOFF_REPLY)

    faqs = cached("chatbot:faqs", 60, get_active_faqs)
    system_instruction = build_system_instruction(settings, faqs, user)

    started = time.perf_counter()
    def _ask_gemini():
        return client.models.generate_content(
            model="gemini-flash-latest",
            contents=req.message,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                max_output_tokens=220,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )

    reply_text = ""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_ask_gemini)
    try:
        response = future.result(timeout=15.0)
        if response and getattr(response, "text", None):
            reply_text = strip_markdown(response.text)
    except Exception as exc:
        logger.warning("Chatbot Gemini call failed or timed out: %r", exc)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if not reply_text:
        reply_text = _faq_fallback(req.message, faqs)

    response_ms = int((time.perf_counter() - started) * 1000)
    background_tasks.add_task(log_exchange, logged_user_id, session_id, req.message, reply_text, response_ms)

    return ChatResponse(session_id=session_id, reply=reply_text)
