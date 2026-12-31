"""Gaps, lists and ranking, worked out when asked from one tenant's rows."""

from collections import Counter

from app import ingest, rules


def build(conn, tenant):
    """Every member of this tenant with their gaps, list, reason and warnings, in rank order."""
    dates = conn.execute("SELECT today, measure_year_end FROM tenants WHERE tenant_id = %s", (tenant,)).fetchone()
    members = conn.execute("SELECT * FROM golden_members WHERE tenant_id = %s", (tenant,)).fetchall()
    claims = {}
    for record in ingest.current_rows(conn, tenant, "claims"):
        claims.setdefault(record["data"]["member_id"], []).append(record["data"])
    numbers = Counter(rules.phone_digits(m["phone"]) for m in members)

    entries = []
    for member in members:
        gaps = rules.open_gaps(member["open_gaps"], claims.get(member["member_id"], []),
                               dates["today"], dates["measure_year_end"])
        list_name, why = rules.classify(member, gaps)
        digits = rules.phone_digits(member["phone"])
        shared = list_name == "call" and numbers[digits] > 1
        entries.append({"member": member, "gaps": gaps, "list": list_name, "why": why,
                        "warnings": [rules.SHARED_NUMBER_WARNING] if shared else []})
    entries.sort(key=lambda e: rules.sort_key(e["member"], e["gaps"]))
    return entries
