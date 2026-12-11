"""Phase 1 intervention verification tests (IDOR/RBAC, Admin MFA, Chatbot fallback, Cache)."""

from unittest.mock import patch

from fastapi.testclient import TestClient

from app.dependencies.auth import get_current_user
from app.main import app
from app.utils.cache import cached, invalidate

client = TestClient(app)


def _as_role(role: str, user_id: str = "user-123"):
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": user_id,
        "email": f"{role}@streamsync.test",
        "role": role,
    }


def teardown_function():
    app.dependency_overrides.clear()


def test_health_check():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_client_blocked_from_internal_equipment_qrcode():
    _as_role("client")
    res = client.get("/equipment/1/qrcode")
    assert res.status_code == 403


def test_client_blocked_from_admin_mfa_and_analytics():
    _as_role("client")
    assert client.post("/otp/admin-mfa/send").status_code == 403
    assert client.get("/analytics/forecast").status_code == 403
    assert client.get("/reports").status_code == 403


def test_admin_mfa_rejects_non_6_digit_code():
    _as_role("admin", "admin-1")
    res = client.post("/otp/admin-mfa/verify", json={"code": "12ab"})
    assert res.status_code == 400


def test_chatbot_falls_back_gracefully_when_gemini_fails():
    with (
        patch("app.routers.chatbot.get_settings", return_value={
            "enable_chatbot": True,
            "business_hours_mode": True,
            "auto_response": True,
            "language": "English (US)",
            "conversation_tone": "Professional & Friendly",
            "response_delay": 1000,
            "welcome_message": "Hi",
        }),
        patch("app.routers.chatbot.get_active_faqs", return_value=[
            {"question": "How do I pay downpayment?", "category": "payment", "answer": "Pay 50% via GCash or Maya QR."}
        ]),
        patch("app.routers.chatbot.log_exchange"),
        patch("app.routers.chatbot.client.models.generate_content", side_effect=RuntimeError("429 quota exceeded")),
    ):
        invalidate("chatbot:")
        res = client.post("/chatbot", json={"message": "How do I pay my downpayment?"})
        assert res.status_code == 200
        assert "GCash" in res.json()["reply"] or "50%" in res.json()["reply"]


def test_ttl_cache_hits_and_invalidates():
    invalidate("test:")
    calls = {"n": 0}

    def _load():
        calls["n"] += 1
        return {"count": calls["n"]}

    assert cached("test:k", 60, _load) == {"count": 1}
    assert cached("test:k", 60, _load) == {"count": 1}
    invalidate("test:")
    assert cached("test:k", 60, _load) == {"count": 2}
