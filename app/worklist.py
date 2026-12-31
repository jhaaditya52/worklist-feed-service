"""Gaps, lists and ranking, worked out when asked from one tenant's rows."""

import os
from collections import Counter
from datetime import datetime, timezone

from app import ingest, rules


def now():
    """The real clock, in one place so tests can fix it."""
    return datetime.now(timezone.utc)


def build(conn, tenant):
    """Every member of this tenant with their gaps, list, reason and warnings, in rank order."""
    dates = conn.execute("SELECT today, measure_year_end FROM tenants WHERE tenant_id = %s", (tenant,)).fetchone()
    members = conn.execute("SELECT * FROM golden_members WHERE tenant_id = %s", (tenant,)).fetchall()
    claims = {}
    for record in ingest.current_rows(conn, tenant, "claims"):
        claims.setdefault(record["data"]["member_id"], []).append(record["data"])
    numbers = Counter(rules.phone_digits(m["phone"]) for m in members)
    versions, calls = {}, {}
    for record in conn.execute("SELECT record_id, data FROM source_records WHERE tenant_id = %s AND source = 'members' "
                               "ORDER BY event_date, content_hash", (tenant,)):
        versions.setdefault(record["record_id"], []).append(record["data"])
    for member_id, history in versions.items():
        calls[member_id] = rules.export_calls(history)
    for call in conn.execute("SELECT member_id, outcome, at, phone_digits FROM outcomes "
                             "WHERE tenant_id = %s ORDER BY at, id", (tenant,)):
        calls.setdefault(call["member_id"], []).append(call)
    held = {r["member_id"] for r in conn.execute("SELECT member_id FROM holds WHERE tenant_id = %s", (tenant,))}
    reached_days = int(os.environ.get("RECENT_DAYS_REACHED", "7"))
    attempt_days = int(os.environ.get("RECENT_DAYS_ATTEMPT", "1"))  # voicemail, no answer

    recency_today = rules.recency_day(dates["today"], now())  # gaps and claims keep the snapshot date

    entries = []
    for member in members:
        member = rules.apply_calls(member, calls.get(member["member_id"], []))
        member["data_hold"] = member["member_id"] in held
        gaps = rules.open_gaps(member["open_gaps"], claims.get(member["member_id"], []),
                               dates["today"], dates["measure_year_end"])
        list_name, why = rules.classify(member, gaps)
        digits = rules.phone_digits(member["phone"])
        shared = list_name == "call" and numbers[digits] > 1
        recent = list_name == "call" and rules.recently_contacted(member, recency_today, reached_days, attempt_days)
        entries.append({"member": member, "gaps": gaps, "list": list_name, "why": why, "recent": recent,
                        "warnings": [rules.SHARED_NUMBER_WARNING] if shared else []})
    # On the call list, anyone contacted recently goes below everyone else.
    entries.sort(key=lambda e: (e["recent"], rules.sort_key(e["member"], e["gaps"])))
    return entries
