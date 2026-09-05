import os
from dotenv import load_dotenv
from google import genai

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")
print("Key loaded:", api_key[:10] + "..." if api_key else "NONE FOUND")

client = genai.Client(api_key=api_key)

response = client.models.generate_content(
    model="gemini-flash-latest",
    contents="Say hello in one sentence.",
)
print("Response:", response.text)