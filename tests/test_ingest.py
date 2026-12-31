"""Checks on uploaded files, with no database."""
from datetime import date

import pytest

from app import ingest, rules

TODAY = date(2026, 12, 29)
ROW = {"member_id": "TEST-1", "contact_prefs": {"do_not_contact": False, "phone": True},
       "enrollment_status": "active", "open_gaps": ["GSD"], "risk_tier": 1}
CLAIM = {"member_id": "TEST-1", "code": "GSD", "service_date": "2026-12-01", "received_date": "2026-12-02"}


def page(number=1, total=1, snapshot="2026-12-23", data=()):
    return {"page": number, "total_pages": total, "snapshot_date": snapshot, "data": list(data)}


def test_complete_pages_in_any_order_are_accepted():
    assert ingest.check_pages([page(2, 2), page(1, 2), page(2, 2)], TODAY) == date(2026, 12, 23)


@pytest.mark.parametrize("pages, message", [
    ([["not a page"]], "not an export page"),
    ([page() | {"data": None}], "not an export page"),
    ([page(number="1")], "not an export page"),
    ([page(1, 2), page(2, 2, snapshot="2026-12-24")], "different exports"),
    ([page(1, 2)], "pages are missing"),
    ([page(1, 1), page(2, 1)], "pages are missing"),
    ([page(total=None)], "pages are missing"),
    ([page(total=10**15)], "pages are missing"),
    ([page(total=[1])], "pages are missing"),
    ([page(snapshot=None)], "bad snapshot_date"),
    ([page(snapshot=["2026-12-23"])], "bad snapshot_date"),
    ([page(snapshot="23/12/2026")], "bad snapshot_date"),
    ([page(snapshot="2026-12-30")], "in the future"),
])
def test_pages_that_cannot_be_trusted_are_refused(pages, message):
    with pytest.raises(ingest.BadImport, match=message):
        ingest.check_pages(pages, TODAY)


def test_content_hash_ignores_key_order_and_sees_any_change():
    assert ingest.content_hash({"a": 1, "b": 2}) == ingest.content_hash({"b": 2, "a": 1})
    assert ingest.content_hash({"a": 1}) != ingest.content_hash({"a": 2})


@pytest.mark.parametrize("changes", [
    {"member_id": 7}, {"contact_prefs": {"do_not_contact": "no", "phone": True}}, {"enrollment_status": "unknown"},
    {"open_gaps": "GSD"}, {"open_gaps": [1]}, {"risk_tier": "2"}, {"risk_tier": True}, {"risk_tier": 10**12},
    {"last_contact_at": "2026-12-01T10:00:00"}, {"last_contact_at": 5}, {"last_contact_outcome": ["reached"]},
    {"phone": 5550100001}, {"first_name": {"a": 1}}, {"care_manager": ["CM"]}, {"birth_year": "1970s"},
    {"birth_year": 10**12},
])
def test_a_member_row_with_a_wrong_type_is_rejected(changes):
    assert rules.member_problem(ROW | changes)


def test_optional_member_fields_may_be_missing_or_null():
    assert rules.member_problem(ROW) is None
    assert rules.member_problem(ROW | {"phone": None, "birth_year": None, "care_manager": None}) is None


@pytest.mark.parametrize("row, message", [
    (None, "missing member_id or code"),
    (CLAIM | {"code": ""}, "missing member_id or code"),
    (CLAIM | {"service_date": None}, "bad service_date"),
    (CLAIM | {"received_date": "soon"}, "bad received_date"),
    (CLAIM | {"received_date": "2027-01-01"}, "received_date is in the future"),
])
def test_bad_claims_are_named(row, message):
    assert rules.claim_problem(row, TODAY) == message
