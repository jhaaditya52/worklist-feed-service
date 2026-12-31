"""The business rules, as plain functions with no database, so they are easy to test."""

import re
from datetime import date, datetime, timezone

MEASURES = ("GSD", "EED")
ENROLLMENT = ("active", "pending", "deceased")
SHARED_NUMBER_WARNING = "Shared number: confirm who you're speaking to before discussing health details"


def phone_digits(phone):
    """Return the 10 digits, or None if the number cannot be dialled."""
    digits = re.sub(r"\D", "", phone or "")
    return digits if len(digits) == 10 else None


def member_problem(row):
    """Why a member row cannot be trusted, or None. Unclear consent counts as a problem."""
    if not isinstance(row, dict) or not isinstance(row.get("member_id"), str) or not row["member_id"]:
        return "missing member_id"
    prefs = row.get("contact_prefs")
    if not isinstance(prefs, dict) or not all(isinstance(prefs.get(k), bool) for k in ("do_not_contact", "phone")):
        return "contact preferences missing or unreadable"
    if row.get("enrollment_status") not in ENROLLMENT:
        return "unknown enrollment_status"
    gaps = row.get("open_gaps")
    if not isinstance(gaps, list) or not all(isinstance(g, str) for g in gaps):
        return "open_gaps is not a list"
    if type(row.get("risk_tier")) is not int:
        return "risk_tier is not a number"
    if row.get("last_contact_at") is not None:
        try:
            when = datetime.fromisoformat(row["last_contact_at"])
        except (TypeError, ValueError):
            return "bad last_contact_at"
        if when.tzinfo is None:
            return "last_contact_at has no time zone"
    return None


def claim_problem(row, today):
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k] for k in ("member_id", "code")):
        return "missing member_id or code"
    for field in ("service_date", "received_date"):
        try:
            value = date.fromisoformat(row.get(field))
        except (TypeError, ValueError):
            return f"bad {field}"
        if value > today:
            return f"{field} is in the future"
    return None


def open_gaps(export_gaps, claims, today, year_end):
    """Export gaps minus those a claim closes this measure year. A1C-LAB never matches GSD."""
    last_year_end = year_end.replace(year=year_end.year - 1)
    closed = {
        c["code"] for c in claims
        if c.get("note") == "closes_gap"
        and last_year_end < date.fromisoformat(c["service_date"]) <= min(today, year_end)
    }
    return [m for m in MEASURES if m in export_gaps and m not in closed]


def classify(member, gaps):
    """Return (list name, why). Only 'call' and 'find_contact' are ever contacted."""
    if member["enrollment_status"] == "deceased":
        return "excluded", "deceased"
    if member["do_not_contact"]:
        return "excluded", "do_not_contact"
    if member["enrollment_status"] == "pending":
        return "excluded", "pending"
    if not gaps:
        return "excluded", "no_open_gap"
    if not member["phone_consent"]:
        return "excluded", "no_phone_consent"
    if member["last_contact_outcome"] == "wrong_number":
        return "find_contact", "wrong_number"
    if not phone_digits(member["phone"]):
        return "find_contact", "bad_phone"
    return "call", "call"


def sort_key(member, gaps):
    """More gaps, higher risk tier, longest since contact (never first), then member ID."""
    last = member["last_contact_at"]
    return (-len(gaps), -member["risk_tier"], last or datetime.min.replace(tzinfo=timezone.utc), member["member_id"])


def explain(member, gaps):
    last = member["last_contact_at"]
    contacted = f"last contacted {last.astimezone(timezone.utc).date()}" if last else "never contacted"
    plural = "s" if len(gaps) != 1 else ""
    return f"{len(gaps)} open gap{plural} ({', '.join(gaps)}), risk tier {member['risk_tier']}, {contacted}"
