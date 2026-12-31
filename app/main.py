import logging
import os

import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="Worklist feed")
log = logging.getLogger("uvicorn.error")


@app.get("/health")
def health():
    """The host calls this to check the service is alive. No member data here."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Can we reach the database? Error details stay out of the response."""
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:
        # Log the error type only: the message can contain the host or user name.
        log.error("readiness check failed: %s", type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ready"}
