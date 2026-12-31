"""The business rules, as plain functions with no database, so they are easy to test."""

import re
from datetime import date, datetime, timedelta, timezone

MEASURES = ("GSD", "EED")
ENROLLMENT = ("active", "pending", "deceased")
TEXT_FIELDS = ("first_name", "last_name", "preferred_language", "care_manager", "phone", "last_contact_outcome")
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
    if type(row.get("risk_tier")) is not int or not 0 <= row["risk_tier"] <= 100:
        return "risk_tier is not a number from 0 to 100"
    birth_year = row.get("birth_year")
    if birth_year is not None and (type(birth_year) is not int or not 1900 <= birth_year <= 2100):
        return "birth_year is not a year"
    for field in TEXT_FIELDS:
        if row.get(field) is not None and not isinstance(row[field], str):
            return f"{field} is not text"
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


NEVER = datetime.min.replace(tzinfo=timezone.utc)


def export_calls(versions):
    """The calls an export reports, from one member's rows (oldest first), with the number dialled.

    A later row can repeat an old call next to a new number, so the number is taken from the
    first row that reports the call.
    """
    calls, last_good = {}, None
    for row in versions:
        digits = phone_digits(row.get("phone"))
        if row.get("last_contact_outcome"):
            at = datetime.fromisoformat(row["last_contact_at"]) if row.get("last_contact_at") else NEVER
            calls.setdefault((at, row["last_contact_outcome"]),
                             {"at": at, "outcome": row["last_contact_outcome"], "phone_digits": digits or last_good})
        last_good = digits or last_good
    return list(calls.values())


def apply_calls(member, calls):
    """The member as they stand after every known call, from the export and logged here.

    wrong_number sticks to the number dialled until someone is reached on it.
    opted_out is permanent.
    """
    after, bad_numbers = dict(member), set()
    for call in sorted(calls, key=lambda c: c["at"]):
        if call["outcome"] == "wrong_number":
            bad_numbers.add(call["phone_digits"])
        elif call["outcome"] == "reached":
            bad_numbers.discard(call["phone_digits"])
            after["last_reached_at"] = call["at"]
        elif call["outcome"] == "opted_out":
            after["do_not_contact"] = True
        if call["at"] > (after["last_contact_at"] or NEVER):
            after["last_contact_at"] = call["at"]
            after["last_contact_outcome"] = call["outcome"]
    if phone_digits(member["phone"]) in bad_numbers:
        after["last_contact_outcome"] = "wrong_number"
    elif after["last_contact_outcome"] == "wrong_number":
        after["last_contact_outcome"] = None  # that was a different number
    return after


def recency_day(snapshot_today, now):
    """Recency only: calls are stamped with the real clock, so count from whichever date is later."""
    return max(snapshot_today, now.astimezone(timezone.utc).date())


def recently_contacted(member, today, reached_days, attempt_days):
    """Reached within reached_days of today, or any contact within attempt_days (or later than today)."""
    def within(when, days):
        return bool(when) and when.astimezone(timezone.utc).date() >= today - timedelta(days=days)

    return within(member.get("last_reached_at"), reached_days) or within(member["last_contact_at"], attempt_days)


def classify(member, gaps):
    """Return (list name, why). Only 'call' and 'find_contact' are ever contacted."""
    if member["enrollment_status"] == "deceased":
        return "excluded", "deceased"
    if member["do_not_contact"]:
        return "excluded", "do_not_contact"
    if member.get("data_hold"):
        return "excluded", "data_problem"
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


# A gap outweighs any risk tier (0 to 100), so the score ranks in the same order as sort_key.
GAP_WEIGHT = 1000
BOOST_PER_GAP = 1000
BOOST_WINDOW_DAYS = 30


def deadline_boost(gap_count, as_of, year_end):
    """Extra score for each open gap when fewer than 30 days of the measure year remain."""
    days_left = (year_end - as_of).days
    return BOOST_PER_GAP * gap_count if 0 <= days_left < BOOST_WINDOW_DAYS else 0


def priority_score(member, gaps):
    return GAP_WEIGHT * len(gaps) + member["risk_tier"]


def sort_key(member, gaps):
    """More gaps, higher risk tier, longest since contact (never first), then member ID."""
    last = member["last_contact_at"]
    return (-len(gaps), -member["risk_tier"], last or NEVER, member["member_id"])


def explain(member, gaps):
    last = member["last_contact_at"]
    contacted = f"last contacted {last.astimezone(timezone.utc).date()}" if last else "never contacted"
    plural = "s" if len(gaps) != 1 else ""
    return f"{len(gaps)} open gap{plural} ({', '.join(gaps)}), risk tier {member['risk_tier']}, {contacted}"
