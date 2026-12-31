"""Load member pages and claims in one all-or-nothing transaction."""

import hashlib
import json
from datetime import date

from psycopg.types.json import Jsonb

from app import rules


class BadImport(Exception):
    """The files as a whole cannot be trusted, so nothing is saved."""


def content_hash(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def check_pages(pages, today):
    """All pages of one snapshot must be present. A page sent twice is harmless."""
    if not all(isinstance(p, dict) and isinstance(p.get("data"), list) and type(p.get("page")) is int for p in pages):
        raise BadImport("a member file is not an export page")
    if len({repr((p.get("snapshot_date"), p.get("total_pages"))) for p in pages}) != 1:
        raise BadImport("pages come from different exports")
    total = pages[0].get("total_pages")
    numbers = {p["page"] for p in pages}
    # Compare counts first: building every number up to a huge total_pages would exhaust memory.
    if type(total) is not int or len(numbers) != total or numbers != set(range(1, total + 1)):
        raise BadImport("one or more pages are missing")
    try:
        snapshot = date.fromisoformat(pages[0]["snapshot_date"])
    except (KeyError, TypeError, ValueError):
        raise BadImport("bad snapshot_date") from None
    if snapshot > today:
        raise BadImport("snapshot_date is in the future")
    return snapshot


def run(conn, tenant, pages, claims_file):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant,))  # one import per tenant at a time
    today = conn.execute("SELECT today FROM tenants WHERE tenant_id = %s", (tenant,)).fetchone()["today"]
    snapshot = check_pages(pages, today)
    if not isinstance(claims_file, dict) or not isinstance(claims_file.get("data"), list):
        raise BadImport("the claims file is not a claims export")

    counts = {"member_rows": 0, "claim_rows": 0, "new_versions": 0, "already_seen": 0, "quarantined": 0}

    def save(source, record_id, event_date, row, problem):
        if problem:
            conn.execute("INSERT INTO quarantine VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                         (tenant, source, content_hash(row), problem, Jsonb(row)))
            counts["quarantined"] += 1
            return
        new = conn.execute("INSERT INTO source_records VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                           (tenant, source, record_id, content_hash(row), event_date, Jsonb(row))).rowcount
        counts["new_versions" if new else "already_seen"] += 1

    good, bad = set(), set()
    for page in pages:
        for row in page["data"]:
            counts["member_rows"] += 1
            problem = rules.member_problem(row)
            member_id = row.get("member_id") if isinstance(row, dict) else None
            if isinstance(member_id, str) and member_id:
                (bad if problem else good).add(member_id)
            save("members", None if problem else row["member_id"], snapshot, row, problem)
    for row in claims_file["data"]:
        counts["claim_rows"] += 1
        problem = rules.claim_problem(row, today)
        record_id = None if problem else f"{row['member_id']}|{row['code']}|{row['service_date']}"
        save("claims", record_id, None if problem else row["received_date"], row, problem)

    update_holds(conn, tenant, snapshot, good, bad)
    rebuild_members(conn, tenant)
    counts["golden_members"] = conn.execute(
        "SELECT count(*) AS n FROM golden_members WHERE tenant_id = %s", (tenant,)).fetchone()["n"]
    counts["claims_without_member"] = conn.execute(
        """SELECT count(*) AS n FROM source_records s WHERE s.tenant_id = %s AND s.source = 'claims'
           AND NOT EXISTS (SELECT 1 FROM golden_members g
                           WHERE g.tenant_id = s.tenant_id AND g.member_id = s.data->>'member_id')""",
        (tenant,)).fetchone()["n"]
    return counts


def current_rows(conn, tenant, source):
    """Newest version of each record. An older export loaded later never wins.

    Two member rows with the same date: the one that forbids more contact wins.
    """
    return conn.execute(
        """SELECT DISTINCT ON (record_id) record_id, data FROM source_records
           WHERE tenant_id = %s AND source = %s
           ORDER BY record_id, event_date DESC,
                    coalesce(data->'contact_prefs'->>'do_not_contact' = 'true', false) DESC,
                    coalesce(data->>'enrollment_status' = 'deceased', false) DESC,
                    coalesce(data->'contact_prefs'->>'phone' = 'false', false) DESC,
                    content_hash DESC""",
        (tenant, source)).fetchall()


def update_holds(conn, tenant, snapshot, good, bad):
    """Hold a member whose newest row is bad. A good row at least as new releases them."""
    for member_id in bad:
        conn.execute(
            """INSERT INTO holds SELECT %(t)s, %(m)s, %(d)s WHERE NOT EXISTS (
                 SELECT 1 FROM source_records WHERE tenant_id = %(t)s AND source = 'members'
                 AND record_id = %(m)s AND event_date > %(d)s)
               ON CONFLICT (tenant_id, member_id)
               DO UPDATE SET snapshot_date = greatest(holds.snapshot_date, EXCLUDED.snapshot_date)""",
            {"t": tenant, "m": member_id, "d": snapshot})
    for member_id in good - bad:
        conn.execute("DELETE FROM holds WHERE tenant_id = %s AND member_id = %s AND snapshot_date <= %s",
                     (tenant, member_id, snapshot))


def rebuild_members(conn, tenant):
    # The newest number that can be dialled wins; a blank or broken one never erases it.
    phones = {r["record_id"]: r["phone"] for r in conn.execute(
        """SELECT DISTINCT ON (record_id) record_id, data->>'phone' AS phone FROM source_records
           WHERE tenant_id = %s AND source = 'members' AND coalesce(data->>'phone', '') <> ''
           ORDER BY record_id, length(regexp_replace(data->>'phone', '[^0-9]', '', 'g')) = 10 DESC,
                    event_date DESC, content_hash DESC""", (tenant,))}
    columns = ["tenant_id", "member_id", "first_name", "last_name", "birth_year", "preferred_language",
               "care_manager", "risk_tier", "open_gaps", "last_contact_at", "last_contact_outcome", "phone",
               "do_not_contact", "phone_consent", "enrollment_status"]
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns[2:])
    sql = (f"INSERT INTO golden_members ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))}) "
           f"ON CONFLICT (tenant_id, member_id) DO UPDATE SET {updates}")
    values = []
    for record in current_rows(conn, tenant, "members"):
        row = record["data"]
        values.append((tenant, record["record_id"], row.get("first_name"), row.get("last_name"),
                       row.get("birth_year"), row.get("preferred_language"), row.get("care_manager"),
                       row["risk_tier"], row["open_gaps"], row.get("last_contact_at"),
                       row.get("last_contact_outcome"), phones.get(record["record_id"]),
                       row["contact_prefs"]["do_not_contact"], row["contact_prefs"]["phone"],
                       row["enrollment_status"]))
    with conn.cursor() as cursor:
        cursor.executemany(sql, values)
