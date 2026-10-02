import resend
import os

resend.api_key = os.environ.get("RESEND_API_KEY")


def send_email(to: str, subject: str, html: str):
    """Fire-and-forget email send. Never raises — a failed email shouldn't break the request."""
    try:
        result = resend.Emails.send({
            "from": "StreamSync <onboarding@resend.dev>",
            "to": [to],
            "subject": subject,
            "html": html,
        })
        print(f"Email sent successfully to {to}: {result}")
    except Exception as e:
        print(f"Email send failed: {e}")