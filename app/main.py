from fastapi import FastAPI

app = FastAPI(title="StreamSync API")

@app.get("/health")
def health_check():
    return {"status": "ok"}
    