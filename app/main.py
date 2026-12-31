import json
import logging
import sys
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.responses import Response
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from app import auth, db, ingest, pages as site, rules, worklist

MAX_FILE_BYTES = 5_000_000
TODAYS_LIMIT = 20

log = logging.getLogger("worklist")
log.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter("%(message)s"))
log.addHandler(handler)
logging.getLogger("uvicorn.access").disabled = True  # it prints query strings


def log_event(**fields):
    """One JSON line. Never pass member data: no IDs, names, phones or error messages."""
    log.info(json.dumps(fields))


_ready = False


def ensure_setup():
    global _ready
    if not _ready:
        db.setup()
        _ready = True


@asynccontextmanager
async def lifespan(app):
    try:
        ensure_setup()
    except Exception as exc:
        log_event(event="setup_failed", error=type(exc).__name__)
    yield


app = FastAPI(title="Worklist feed", lifespan=lifespan)


@app.middleware("http")
async def request_log(request: Request, call_next):
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:  # for example the database is down, or the audit write failed
        log_event(event="error", error=type(exc).__name__)
        response = JSONResponse({"detail": "service unavailable"}, status_code=503)
    route = request.scope.get("route")
    log_event(event="request", method=request.method, path=getattr(route, "path", "unmatched"),
              status=response.status_code, ms=round((time.perf_counter() - started) * 1000),
              tenant=getattr(request.state, "tenant", None))
    return response


@app.get("/healthz")
def healthz():
    """Is the app running? No database, no member data."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Can we reach the database and are the tables there?"""
    try:
        ensure_setup()
        with db.connect() as conn:
            conn.execute("SELECT 1 FROM tenants")
    except Exception as exc:
        log_event(event="readiness_failed", error=type(exc).__name__)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ready"}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def home():
    return site.HOME


@app.get("/status")
def status():
    """Public: totals for the last Magnolia Bay import. No names, IDs, phones or keys."""
    ensure_setup()
    with db.connect() as conn:
        run = conn.execute("SELECT at, status, detail FROM ingest_runs WHERE tenant_id = 'magnolia-bay' "
                           "ORDER BY run_id DESC LIMIT 1").fetchone()
    if not run:
        return {"last_run": None}
    counts = run["detail"]
    return {"last_run": {"at": run["at"], "result": run["status"],
                         "rows_read": counts.get("member_rows", 0) + counts.get("claim_rows", 0),
                         "new": counts.get("new_versions", 0), "unchanged": counts.get("already_seen", 0),
                         "rejected": counts.get("quarantined", 0)}}


def read_json(upload):
    body = upload.file.read(MAX_FILE_BYTES + 1)
    if len(body) > MAX_FILE_BYTES:
        raise HTTPException(413, "file too large")
    try:
        data = json.loads(body, parse_constant=reject_constant)
        if has_null(data):
            raise HTTPException(422, "a file contains a null character, which cannot be stored")
        return data
    except (ValueError, RecursionError):
        raise HTTPException(422, "a file is not valid JSON") from None


def reject_constant(name):
    raise ValueError(name)  # NaN and Infinity are not JSON, and Postgres refuses them


def has_null(value):
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(has_null(k) or has_null(v) for k, v in value.items())
    return isinstance(value, list) and any(map(has_null, value))


@app.post("/v1/imports")
def import_files(members: list[UploadFile], claims: UploadFile, who=Depends(auth.require("operator"))):
    pages, claims_file, tenant = [read_json(f) for f in members], read_json(claims), who["tenant_id"]
    try:
        with db.connect() as conn:
            counts = ingest.run(conn, tenant, pages, claims_file)
            conn.execute("INSERT INTO ingest_runs (tenant_id, status, detail) VALUES (%s, 'succeeded', %s)",
                         (tenant, Jsonb(counts)))
            conn.execute("INSERT INTO audit_log (tenant_id, user_id, action) VALUES (%s, %s, 'import')",
                         (tenant, who["user_id"]))
    except ingest.BadImport as exc:
        with db.connect() as conn:
            conn.execute("INSERT INTO ingest_runs (tenant_id, status, detail) VALUES (%s, 'failed', %s)",
                         (tenant, Jsonb({"reason": str(exc)})))
        raise HTTPException(422, f"nothing was saved: {exc}") from None
    log_event(event="import", tenant=tenant, **counts)
    return counts


def audit(conn, who, action, member_ids):
    """Written in the same transaction as the read. If it fails, no data is returned."""
    with conn.cursor() as cursor:
        cursor.executemany("INSERT INTO audit_log (tenant_id, user_id, action, member_id) VALUES (%s, %s, %s, %s)",
                           [(who["tenant_id"], who["user_id"], action, m) for m in member_ids])


@app.get("/v1/worklist")
def get_worklist(care_manager: str, list: str = "call", limit: int = 50,
                 who=Depends(auth.require("care_manager", "agent"))):
    if list not in ("call", "find_contact") or not 1 <= limit <= 200:
        raise HTTPException(422, "list must be call or find_contact, limit 1 to 200")
    with db.connect() as conn:
        entries = [e for e in worklist.build(conn, who["tenant_id"])
                   if e["list"] == list and e["member"]["care_manager"] == care_manager]
        items = [{"rank": rank, "member_id": e["member"]["member_id"], "open_gaps": e["gaps"],
                  "risk_tier": e["member"]["risk_tier"], "reason": rules_reason(e), "warnings": e["warnings"]}
                 for rank, e in enumerate(entries[:limit], start=1)]
        audit(conn, who, f"worklist:{list}", [i["member_id"] for i in items])
        last = conn.execute("SELECT max(at) AS at FROM ingest_runs WHERE tenant_id = %s AND status = 'succeeded'",
                            (who["tenant_id"],)).fetchone()["at"]
    return {"loaded_at": last, "total": len(entries), "items": items}


def rules_reason(entry):
    text = rules.explain(entry["member"], entry["gaps"])
    if entry["recent"]:
        text += "; contacted recently, so ranked last"
    return f"{text}; {entry['why'].replace('_', ' ')}" if entry["list"] == "find_contact" else text


@app.get("/v1/todays-20")
def todays_20(care_manager: str, as_of: date | None = None,
              who=Depends(auth.require("care_manager", "agent"))):
    """One care manager's 20 to call first. as_of previews a later date."""
    with db.connect() as conn:
        dates = conn.execute("SELECT today, measure_year_end FROM tenants WHERE tenant_id = %s",
                             (who["tenant_id"],)).fetchone()
        day = as_of or dates["today"]
        if day < dates["today"]:
            raise HTTPException(422, "as_of cannot be before the snapshot date")
        chosen = worklist.todays(worklist.build(conn, who["tenant_id"], day), care_manager, TODAYS_LIMIT)
        items = []
        for rank, e in enumerate(chosen, start=1):
            score = rules.priority_score(e["member"], e["gaps"])
            items.append({"rank": rank, "member_id": e["member"]["member_id"], "open_gaps": e["gaps"],
                          "risk_tier": e["member"]["risk_tier"], "score": score + e["boost"],
                          "deadline_boost": e["boost"], "reason": rules_reason(e), "warnings": e["warnings"]})
        audit(conn, who, "todays_20", [i["member_id"] for i in items])
    return {"as_of": day, "days_left_in_measure_year": (dates["measure_year_end"] - day).days,
            "limit": TODAYS_LIMIT, "returned": len(items), "items": items}


@app.get("/v1/members")
def list_members(care_manager: str, limit: int = 50, offset: int = 0, who=Depends(auth.require("care_manager"))):
    """Everyone assigned to one care manager, including those not to be contacted, and why."""
    if not 1 <= limit <= 200 or offset < 0:
        raise HTTPException(422, "limit is 1 to 200, offset is 0 or more")
    with db.connect() as conn:
        entries = [e for e in worklist.build(conn, who["tenant_id"]) if e["member"]["care_manager"] == care_manager]
        items = [{"member_id": e["member"]["member_id"], "list": e["list"], "status": e["why"],
                  "open_gaps": e["gaps"], "risk_tier": e["member"]["risk_tier"]}
                 for e in entries[offset:offset + limit]]
        audit(conn, who, "list_members", [i["member_id"] for i in items])
    return {"total": len(entries), "items": items}


# Postgres cannot store a null character, so reject it as bad input.
MemberId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00]+$")]


class Lookup(BaseModel):
    member_id: MemberId


@app.post("/v1/members/lookup")
def lookup(body: Lookup, who=Depends(auth.require("care_manager", "agent"))):
    """A POST, so the member ID never appears in a URL."""
    with db.connect() as conn:
        entry = next((e for e in worklist.build(conn, who["tenant_id"])
                      if e["member"]["member_id"] == body.member_id), None)
        if not entry:
            raise HTTPException(404, "not found")  # also for another tenant's member
        member = entry["member"]
        result = {"member_id": member["member_id"], "care_manager": member["care_manager"],
                  "open_gaps": entry["gaps"], "list": entry["list"], "status": entry["why"],
                  "risk_tier": member["risk_tier"], "warnings": entry["warnings"]}
        # Contact details only for a care manager, and only for someone who may be contacted.
        if who["role"] == "care_manager" and entry["list"] != "excluded":
            result["contact"] = {k: member[k] for k in ("first_name", "last_name", "preferred_language", "phone")}
        audit(conn, who, "lookup", [member["member_id"]])
    return result


class Outcome(BaseModel):
    member_id: MemberId
    outcome: Literal["reached", "voicemail", "no_answer", "wrong_number", "opted_out"]


@app.post("/v1/outcomes", status_code=201)
def log_outcome(body: Outcome, response: Response,
                idempotency_key: str = Header(min_length=8, max_length=200),
                who=Depends(auth.require("care_manager"))):
    """Sending the same request again with the same key records it once."""
    tenant = who["tenant_id"]
    with db.connect() as conn:
        member = conn.execute("SELECT phone FROM golden_members WHERE tenant_id = %s AND member_id = %s",
                              (tenant, body.member_id)).fetchone()
        if not member:
            raise HTTPException(404, "not found")
        saved = conn.execute(
            "INSERT INTO outcomes (tenant_id, member_id, idempotency_key, outcome, user_id, phone_digits) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING at",
            (tenant, body.member_id, idempotency_key, body.outcome, who["user_id"],
             rules.phone_digits(member["phone"]))).fetchone()
        replayed = saved is None
        if replayed:
            saved = conn.execute("SELECT member_id, outcome, at FROM outcomes "
                                 "WHERE tenant_id = %s AND idempotency_key = %s", (tenant, idempotency_key)).fetchone()
            if (saved["member_id"], saved["outcome"]) != (body.member_id, body.outcome):
                raise HTTPException(409, "this Idempotency-Key was already used for a different outcome")
            response.status_code = 200
        entry = next(e for e in worklist.build(conn, tenant) if e["member"]["member_id"] == body.member_id)
        audit(conn, who, "outcome_replay" if replayed else "outcome", [body.member_id])
    return {"member_id": body.member_id, "outcome": body.outcome, "at": saved["at"], "replayed": replayed,
            "list": entry["list"], "status": entry["why"]}
