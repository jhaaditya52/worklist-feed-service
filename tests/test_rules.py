from datetime import date, datetime, timedelta, timezone

import pytest

from app import rules

TODAY, YEAR_END = date(2026, 12, 29), date(2026, 12, 31)


def member(**changes):
    base = {"member_id": "TEST-1", "enrollment_status": "active", "do_not_contact": False, "phone_consent": True,
            "last_contact_outcome": None, "last_contact_at": None, "phone": "(555) 010-0001", "risk_tier": 2}
    return base | changes


def claim(code, service_date="2026-12-01", note="closes_gap"):
    return {"code": code, "service_date": service_date, "note": note}


def test_only_a_closing_claim_for_the_same_measure_in_this_year_closes_a_gap():
    def gaps(*claims):
        return rules.open_gaps(["EED", "GSD"], claims, TODAY, YEAR_END)

    assert gaps() == ["GSD", "EED"]
    assert gaps(claim("EED")) == ["GSD"]
    assert gaps(claim("A1C-LAB", note="informational")) == ["GSD", "EED"]
    assert gaps(claim("GSD", "2025-12-31")) == ["GSD", "EED"]
    assert gaps(claim("GSD", "2026-12-30")) == ["GSD", "EED"]


def test_who_is_never_contacted():
    assert rules.classify(member(enrollment_status="deceased"), ["GSD"]) == ("excluded", "deceased")
    assert rules.classify(member(do_not_contact=True, phone_consent=True), ["GSD"]) == ("excluded", "do_not_contact")
    assert rules.classify(member(enrollment_status="pending"), ["GSD"]) == ("excluded", "pending")
    assert rules.classify(member(), []) == ("excluded", "no_open_gap")


def test_unreachable_members_go_to_find_contact_wrong_number_first():
    assert rules.classify(member(last_contact_outcome="wrong_number", phone="N/A"), ["GSD"]) == ("find_contact", "wrong_number")
    for phone in ("", "N/A", "555-0100", "(555) 010-01", None):
        assert rules.classify(member(phone=phone), ["GSD"]) == ("find_contact", "bad_phone")


def test_ranking_and_ties():
    early, late = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 6, 1, tzinfo=timezone.utc)
    people = [
        (member(member_id="f", risk_tier=4), ["GSD"]),
        (member(member_id="e", risk_tier=1), ["GSD", "EED"]),
        (member(member_id="d", last_contact_at=late), ["GSD"]),
        (member(member_id="c", last_contact_at=early), ["GSD"]),
        (member(member_id="b"), ["GSD"]),
        (member(member_id="a"), ["GSD"]),
    ]
    ordered = sorted(people, key=lambda p: rules.sort_key(*p))
    assert [m["member_id"] for m, _ in ordered] == ["e", "f", "a", "b", "c", "d"]


def test_bad_rows_are_named():
    good = {"member_id": "TEST-1", "contact_prefs": {"do_not_contact": False, "phone": True},
            "enrollment_status": "active", "open_gaps": [], "risk_tier": 1, "last_contact_at": None}
    assert rules.member_problem(good) is None
    assert "consent" not in (rules.member_problem(good | {"member_id": ""}) or "")
    assert rules.member_problem(good | {"contact_prefs": {}}) == "contact preferences missing or unreadable"
    assert rules.member_problem(good | {"last_contact_at": "yesterday"}) == "bad last_contact_at"
    row = {"member_id": "TEST-1", "code": "EED", "service_date": "2026-12-30", "received_date": "2026-12-29"}
    assert rules.claim_problem(row, TODAY) == "service_date is in the future"


def at(day):
    return datetime(2026, 12, day, tzinfo=timezone.utc)


def call(outcome, day, digits="5550100001"):
    return {"outcome": outcome, "at": at(day), "phone_digits": digits}


def test_wrong_number_applies_only_to_the_number_dialled():
    def outcome(person, *calls):
        return rules.apply_calls(person, calls)["last_contact_outcome"]

    person = member()
    assert outcome(person, call("wrong_number", 20)) == "wrong_number"
    assert outcome(person, call("wrong_number", 20), call("voicemail", 21)) == "wrong_number"
    assert outcome(person, call("wrong_number", 20), call("reached", 21)) == "reached"
    assert outcome(member(phone="(555) 010-0002"), call("wrong_number", 20)) is None


def test_the_number_dialled_comes_from_the_first_row_that_reports_the_call():
    reported = {"last_contact_at": "2026-12-01T10:00:00Z", "last_contact_outcome": "wrong_number"}
    (only,) = rules.export_calls([reported | {"phone": "(555) 010-0001"}, reported | {"phone": "(555) 010-0002"}])
    assert only["phone_digits"] == "5550100001"


def test_opted_out_is_permanent():
    assert rules.apply_calls(member(), [call("opted_out", 1), call("reached", 2)])["do_not_contact"] is True


def test_reached_counts_for_7_days_and_an_attempt_for_1():
    def recent(**changes):
        return rules.recently_contacted(member(**changes), TODAY, 7, 1)

    for day, expected in ((27, False), (28, True), (29, True), (31, True)):
        assert recent(last_contact_at=at(day)) is expected
    for day, expected in ((21, False), (22, True)):
        assert recent(last_contact_at=at(day), last_reached_at=at(day)) is expected
    assert recent() is False


def test_with_a_fixed_clock_a_voicemail_wears_off_and_reached_lasts_a_week():
    called = datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc)

    def recent(days_later, reached):
        person = member(last_contact_at=called, last_reached_at=called if reached else None)
        today = rules.recency_day(TODAY, called + timedelta(days=days_later))
        return rules.recently_contacted(person, today, 7, 1)

    assert recent(0, reached=False) and not recent(2, reached=False)
    assert recent(2, reached=True) and not recent(8, reached=True)
    assert rules.recency_day(TODAY, datetime(2026, 1, 1, tzinfo=timezone.utc)) == TODAY


@pytest.mark.parametrize("days_left, boost", [(29, 2000), (30, 0), (31, 0), (0, 2000), (-1, 0)])
def test_boost_applies_only_when_fewer_than_30_days_remain(days_left, boost):
    assert rules.deadline_boost(2, YEAR_END - timedelta(days=days_left), YEAR_END) == boost


def test_score_keeps_gaps_ahead_of_any_risk_tier():
    assert rules.priority_score(member(risk_tier=0), ["GSD", "EED"]) > rules.priority_score(member(risk_tier=100), ["GSD"])
