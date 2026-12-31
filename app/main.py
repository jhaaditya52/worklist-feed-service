from fastapi import FastAPI

app = FastAPI(title="Worklist feed")


@app.get("/health")
def health():
    """The host calls this to check the service is alive. No member data here."""
    return {"status": "ok"}
