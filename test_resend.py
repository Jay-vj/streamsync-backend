import resend
import os
from dotenv import load_dotenv

load_dotenv()  # loads .env from the current directory

resend.api_key = os.environ.get("RESEND_API_KEY")

print(f"Using API key: {resend.api_key[:10]}..." if resend.api_key else "NO API KEY FOUND IN .env")

try:
    result = resend.Emails.send({
        "from": "StreamSync <onboarding@resend.dev>",
        "to": ["deiriogeneth@gmail.com"],
        "subject": "Test email from StreamSync",
        "html": "<p>If you see this, Resend is working correctly.</p>",
    })
    print("SUCCESS:", result)
except Exception as e:
    print("FAILED:", e)