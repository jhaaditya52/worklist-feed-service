"""End to end against a local Postgres. All rows here are invented."""

import io
import json
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app import worklist as worklist_module

URL = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/worklist_test")


@pytest.fixture
def client(monkeypatch):
    host = psycopg.conninfo.conninfo_to_dict(URL).get("host")
    assert host in ("localhost", "127.0.0.1"), "tests wipe the database, so only a local one is allowed"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    keys = {"op": ("magnolia-bay", "operator"), "cm": ("magnolia-bay", "care_manager"),
            "agent": ("magnolia-bay", "agent"), "other": ("demo-tenant", "care_manager"), "otherop": ("demo-tenant", "operator")}
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("KEY_HASHES", ",".join(f"{auth.key_hash(k)}:{t}:{k}:{r}" for k, (t, r) in keys.items()))
    monkeypatch.setattr(main, "_ready", False)
    with TestClient(main.app) as test_client:
        yield test_client


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


def member(member_id, **changes):
    base = {"member_id": member_id, "first_name": "Test", "last_name": member_id, "birth_year": 1970,
            "preferred_language": "en", "phone": f"(555) 010-{int(member_id[-2:]):04d}", "care_manager": "CM One",
            "risk_tier": 2, "open_gaps": ["GSD"], "last_contact_at": None, "last_contact_outcome": None,
            "contact_prefs": {"do_not_contact": False, "phone": True, "sms": False}, "enrollment_status": "active"}
    return base | changes


def claim(member_id, code="GSD", note="closes_gap"):
    return {"member_id": member_id, "code": code, "service_date": "2026-12-01",
            "received_date": "2026-12-02", "note": note}


def upload(client, members, claims=(), snapshot="2026-12-23", pages=None, key="op"):
    if pages is None:
        pages = [{"snapshot_date": snapshot, "page": 1, "total_pages": 1, "data": list(members)}]
    files = [("members", (f"p{i}.json", io.BytesIO(json.dumps(p).encode()))) for i, p in enumerate(pages)]
    files.append(("claims", ("c.json", io.BytesIO(json.dumps({"data": list(claims)}).encode()))))
    return client.post("/v1/imports", files=files, headers=bearer(key))


def worklist(client, key="cm", list_name="call"):
    params = {"care_manager": "CM One", "list": list_name}
    return client.get("/v1/worklist", params=params, headers=bearer(key)).json()["items"]


def rows(sql):
    with psycopg.connect(URL) as conn:
        return conn.execute(sql).fetchall()


def test_importing_twice_changes_nothing(client):
    members, claims = [member("TEST-01"), member("TEST-02", open_gaps=["GSD", "EED"])], [claim("TEST-01", "EED")]
    first = upload(client, members, claims).json()
    before = (worklist(client), rows("SELECT * FROM golden_members ORDER BY member_id"))
    second = upload(client, members, claims).json()

    assert first["new_versions"] == 3 and second["new_versions"] == 0 and second["already_seen"] == 3
    assert (worklist(client), rows("SELECT * FROM golden_members ORDER BY member_id")) == before


def test_repeated_page_is_harmless_and_missing_page_saves_nothing(client):
    page = {"snapshot_date": "2026-12-23", "page": 1, "total_pages": 1, "data": [member("TEST-01")]}
    counts = upload(client, [], pages=[page, page]).json()
    assert (counts["golden_members"], counts["already_seen"]) == (1, 1)

    half = {"snapshot_date": "2026-12-23", "page": 1, "total_pages": 2, "data": [member("TEST-02")]}
    assert upload(client, [], pages=[half]).status_code == 422
    assert rows("SELECT count(*) FROM golden_members") == [(1,)]
    assert rows("SELECT count(*) FROM ingest_runs WHERE status = 'failed'") == [(1,)]


def test_older_export_does_not_overwrite_and_blank_phone_does_not_erase(client):
    upload(client, [member("TEST-01", risk_tier=1)], snapshot="2026-12-20")
    upload(client, [member("TEST-01", risk_tier=4, phone="")], snapshot="2026-12-23")
    upload(client, [member("TEST-01", risk_tier=3)], snapshot="2026-12-21")
    assert rows("SELECT risk_tier, phone FROM golden_members") == [(4, "(555) 010-0001")]


def test_claims_and_exclusions(client):
    people = [member("TEST-01"), member("TEST-02"), member("TEST-03", enrollment_status="deceased"),
              member("TEST-04", contact_prefs={"do_not_contact": True, "phone": True}),
              member("TEST-05", last_contact_outcome="wrong_number")]
    upload(client, people, [claim("TEST-01"), claim("TEST-02", "A1C-LAB", "informational")])
    assert [i["member_id"] for i in worklist(client)] == ["TEST-02"]
    assert [i["member_id"] for i in worklist(client, list_name="find_contact")] == ["TEST-05"]


def test_shared_number_warns_without_saying_why(client):
    upload(client, [member("TEST-01", phone="555-010-9999"),
                    member("TEST-02", phone="(555) 010-9999", enrollment_status="deceased")])
    (item,) = worklist(client)
    assert item["warnings"] == ["Shared number: confirm who you're speaking to before discussing health details"]
    assert "TEST-02" not in json.dumps(item) and "deceased" not in json.dumps(item)


def test_second_tenant_sees_nothing_of_the_first(client):
    upload(client, [member("TEST-01")])
    assert worklist(client, key="other") == []
    response = client.post("/v1/members/lookup", json={"member_id": "TEST-01"}, headers=bearer("other"))
    assert response.status_code == 404


def test_keys_roles_and_contact_details(client):
    upload(client, [member("TEST-01")])
    body = {"member_id": "TEST-01"}
    assert client.post("/v1/members/lookup", json=body).status_code == 401
    assert client.post("/v1/members/lookup", json=body, headers=bearer("wrong")).status_code == 401
    assert client.post("/v1/members/lookup", json=body, headers=bearer("op")).status_code == 403
    assert upload(client, [member("TEST-02")], key="cm").status_code == 403
    assert "contact" in client.post("/v1/members/lookup", json=body, headers=bearer("cm")).json()
    assert "contact" not in client.post("/v1/members/lookup", json=body, headers=bearer("agent")).json()


def test_views_are_audited_and_no_audit_means_no_data(client):
    upload(client, [member("TEST-01")])
    worklist(client)
    assert rows("SELECT user_id, action, member_id FROM audit_log WHERE member_id IS NOT NULL") == [
        ("cm", "worklist:call", "TEST-01")]
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP TABLE audit_log")
    response = client.get("/v1/worklist", params={"care_manager": "CM One"}, headers=bearer("cm"))
    assert response.status_code == 503 and "TEST-01" not in response.text


def test_bad_rows_are_quarantined_and_logs_hold_no_member_data(client, capsys, monkeypatch):
    monkeypatch.setattr(main.handler, "stream", __import__("sys").stdout)
    counts = upload(client, [member("TEST-01"), member("TEST-02", contact_prefs=None)]).json()
    client.post("/v1/members/lookup", json={"member_id": "TEST-01"}, headers=bearer("cm"))
    worklist(client)

    assert (counts["quarantined"], counts["golden_members"]) == (1, 1)
    out = capsys.readouterr().out
    assert '"path": "/v1/members/lookup"' in out
    for private in ("TEST-01", "TEST-02", "555", "CM One"):
        assert private not in out


def test_home_and_status_are_public_and_show_only_totals(client):
    upload(client, [member("TEST-01")])
    upload(client, [member("TEST-01")])

    assert "Authorization: Bearer" in client.get("/").text
    body = client.get("/status")
    run = body.json()["last_run"]
    assert (run["result"], run["rows_read"], run["new"], run["unchanged"], run["rejected"]) == ("succeeded", 1, 0, 1, 0)
    assert "TEST-01" not in body.text and "555" not in body.text


def test_list_members_by_care_manager(client):
    upload(client, [member("TEST-01"), member("TEST-02", enrollment_status="deceased"),
                    member("TEST-03", care_manager="CM Two")])

    def listed(key="cm", **params):
        return client.get("/v1/members", params={"care_manager": "CM One"} | params, headers=bearer(key))

    body = listed().json()
    assert body["total"] == 2
    assert {(i["member_id"], i["status"]) for i in body["items"]} == {("TEST-01", "call"), ("TEST-02", "deceased")}
    assert len(listed(limit=1, offset=1).json()["items"]) == 1
    assert listed(key="other").json()["total"] == 0
    assert listed(key="agent").status_code == 403
    assert rows("SELECT count(*) FROM audit_log WHERE action = 'list_members'") == [(3,)]


def log_call(client, member_id, outcome, key="request-0001", user="cm"):
    return client.post("/v1/outcomes", json={"member_id": member_id, "outcome": outcome},
                       headers=bearer(user) | {"Idempotency-Key": key})


def test_outcome_is_recorded_once_and_changes_the_list_at_once(client):
    upload(client, [member("TEST-01"), member("TEST-02")])
    assert [i["member_id"] for i in worklist(client)] == ["TEST-01", "TEST-02"]

    first = log_call(client, "TEST-01", "voicemail")
    again = log_call(client, "TEST-01", "voicemail")
    assert (first.status_code, again.status_code, again.json()["replayed"]) == (201, 200, True)
    assert rows("SELECT count(*) FROM outcomes") == [(1,)]
    assert [i["member_id"] for i in worklist(client)] == ["TEST-02", "TEST-01"]
    assert log_call(client, "TEST-01", "reached").status_code == 409


def test_reimport_does_not_undo_an_outcome_but_a_new_number_clears_wrong_number(client):
    old = [member("TEST-01", last_contact_at="2026-12-01T10:00:00Z", last_contact_outcome="voicemail")]
    upload(client, old)
    assert log_call(client, "TEST-01", "wrong_number").json()["list"] == "find_contact"

    upload(client, old)
    assert worklist(client) == []
    assert [i["member_id"] for i in worklist(client, list_name="find_contact")] == ["TEST-01"]

    upload(client, [old[0] | {"phone": "(555) 010-7777"}], snapshot="2026-12-28")
    assert [i["member_id"] for i in worklist(client)] == ["TEST-01"]


def test_outcome_needs_a_key_the_right_role_and_the_right_tenant(client):
    upload(client, [member("TEST-01")])
    body = {"member_id": "TEST-01", "outcome": "reached"}
    assert client.post("/v1/outcomes", json=body, headers=bearer("cm")).status_code == 422
    assert log_call(client, "TEST-01", "reached", user="agent").status_code == 403
    assert log_call(client, "TEST-01", "reached", user="other").status_code == 404
    assert log_call(client, "TEST-01", "shouted").status_code == 422
    assert rows("SELECT count(*) FROM outcomes") == [(0,)]


def ids(client, **kwargs):
    return [i["member_id"] for i in worklist(client, **kwargs)]


def test_voicemail_drops_for_1_day_reached_for_7_and_both_are_settings(client, monkeypatch):
    def load(outcome, day, snapshot):
        upload(client, [member("TEST-01", risk_tier=4, last_contact_at=f"2026-12-{day}T10:00:00Z",
                               last_contact_outcome=outcome), member("TEST-02", risk_tier=1)], snapshot=snapshot)
        return ids(client)

    monkeypatch.setattr(worklist_module, "now", lambda: datetime(2026, 12, 29, 18, tzinfo=timezone.utc))
    assert load("voicemail", 27, "2026-12-27") == ["TEST-01", "TEST-02"]  # two days ago: try again
    assert load("no_answer", 28, "2026-12-28") == ["TEST-02", "TEST-01"]
    monkeypatch.setenv("RECENT_DAYS_ATTEMPT", "0")
    assert ids(client) == ["TEST-01", "TEST-02"]
    assert load("reached", 23, "2026-12-29") == ["TEST-02", "TEST-01"]  # reached 6 days ago
    monkeypatch.setenv("RECENT_DAYS_REACHED", "5")
    assert ids(client) == ["TEST-01", "TEST-02"]


def test_a_logged_voicemail_wears_off_but_gaps_keep_the_snapshot_date(client, monkeypatch):
    upload(client, [member("TEST-01", risk_tier=4), member("TEST-02", risk_tier=1)])
    log_call(client, "TEST-01", "voicemail")
    ((logged_at,),) = rows("SELECT at FROM outcomes")
    monkeypatch.setattr(worklist_module, "now", lambda: logged_at)
    assert ids(client) == ["TEST-02", "TEST-01"]
    monkeypatch.setattr(worklist_module, "now", lambda: logged_at + timedelta(days=2))
    assert ids(client) == ["TEST-01", "TEST-02"]
    assert [i["open_gaps"] for i in worklist(client)] == [["GSD"], ["GSD"]]


def test_same_member_id_in_two_tenants_stays_separate(client):
    upload(client, [member("TEST-01", risk_tier=4)])
    upload(client, [member("TEST-01", risk_tier=1, care_manager="Demo CM")], key="otherop")
    log_call(client, "TEST-01", "opted_out", user="other")

    assert [(i["member_id"], i["risk_tier"]) for i in worklist(client)] == [("TEST-01", 4)]
    found = client.post("/v1/members/lookup", json={"member_id": "TEST-01"}, headers=bearer("other")).json()
    assert (found["care_manager"], found["risk_tier"], found["status"]) == ("Demo CM", 1, "do_not_contact")


def test_new_valid_number_returns_an_exported_wrong_number_to_the_call_list(client):
    row = member("TEST-01", last_contact_at="2026-12-01T10:00:00Z", last_contact_outcome="wrong_number")
    upload(client, [row], snapshot="2026-12-20")
    assert ids(client, list_name="find_contact") == ["TEST-01"]
    upload(client, [row | {"phone": "(555) 010-7777"}], snapshot="2026-12-23")
    assert ids(client) == ["TEST-01"]


def test_newest_valid_phone_wins_over_a_newer_broken_one(client):
    upload(client, [member("TEST-01")], snapshot="2026-12-20")
    upload(client, [member("TEST-01", phone="N/A")], snapshot="2026-12-23")
    assert rows("SELECT phone FROM golden_members") == [("(555) 010-0001",)]
    assert ids(client) == ["TEST-01"]


def test_member_whose_newest_row_is_rejected_is_on_neither_list_until_fixed(client):
    upload(client, [member("TEST-01")], snapshot="2026-12-20")
    upload(client, [member("TEST-01", contact_prefs=None)], snapshot="2026-12-23")
    upload(client, [member("TEST-01")], snapshot="2026-12-20")  # the old file again does not release them
    assert ids(client) == [] and ids(client, list_name="find_contact") == []
    upload(client, [member("TEST-01", risk_tier=3)], snapshot="2026-12-23")
    assert ids(client) == ["TEST-01"]


def test_opted_out_removes_at_once_and_reimport_does_not_undo_it(client):
    upload(client, [member("TEST-01")])
    assert log_call(client, "TEST-01", "opted_out").json()["status"] == "do_not_contact"
    assert ids(client) == []
    upload(client, [member("TEST-01")])
    upload(client, [member("TEST-01", risk_tier=4)], snapshot="2026-12-28")
    assert ids(client) == [] and ids(client, list_name="find_contact") == []


def test_a_null_character_is_bad_input_not_an_outage(client):
    upload(client, [member("TEST-01")])
    assert log_call(client, "a\x00b", "reached").status_code == 422
    assert client.post("/v1/members/lookup", json={"member_id": "a\x00b"}, headers=bearer("cm")).status_code == 422


@pytest.mark.parametrize("stricter, status", [
    ({"contact_prefs": {"do_not_contact": True, "phone": True}}, "do_not_contact"),
    ({"contact_prefs": {"do_not_contact": False, "phone": False}}, "no_phone_consent"),
    ({"enrollment_status": "deceased"}, "deceased"),
])
def test_two_rows_with_the_same_date_the_stricter_one_wins(client, stricter, status):
    # Several pairs, so that a winner picked by content hash cannot pass by luck.
    ids_used = [f"TEST-{n:02d}" for n in range(1, 9)]
    upload(client, [member(i) for i in ids_used] + [member(i, **stricter) for i in ids_used])
    listed = client.get("/v1/members", params={"care_manager": "CM One"}, headers=bearer("cm")).json()["items"]
    assert {i["status"] for i in listed} == {status}


def test_one_odd_row_is_quarantined_and_does_not_break_reads(client):
    bad = member("TEST-02", phone=5550100002, last_contact_outcome=["reached"])
    counts = upload(client, [member("TEST-01"), bad]).json()
    assert counts["quarantined"] == 1
    assert ids(client) == ["TEST-01"]


def raw_upload(client, members_text, claims_text='{"data": []}'):
    files = [("members", ("p.json", io.BytesIO(members_text.encode()))),
             ("claims", ("c.json", io.BytesIO(claims_text.encode())))]
    return client.post("/v1/imports", files=files, headers=bearer("op"))


@pytest.mark.parametrize("text, status", [
    ("{", 422),
    ('{"page": 1, "total_pages": 1, "snapshot_date": "2026-12-23", "data": [], "x": NaN}', 422),
    ('{"page": 1, "total_pages": 1, "snapshot_date": "2026-12-23", "data": [{"x": "\\u0000"}]}', 422),
    ("[" * 100_000, 422),
    (" " * (main.MAX_FILE_BYTES + 1), 413),
])
def test_unusable_files_are_refused_without_a_server_error(client, text, status):
    assert raw_upload(client, text).status_code == status
    assert rows("SELECT count(*) FROM source_records") == [(0,)]


def test_claims_file_that_is_not_an_export_saves_nothing(client):
    page = json.dumps({"page": 1, "total_pages": 1, "snapshot_date": "2026-12-23", "data": [member("TEST-01")]})
    assert raw_upload(client, page, "[]").status_code == 422
    assert rows("SELECT count(*) FROM golden_members") == [(0,)]


def test_status_before_any_import_and_bad_paging(client):
    assert client.get("/status").json() == {"last_run": None}
    for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        response = client.get("/v1/members", params={"care_manager": "CM One"} | params, headers=bearer("cm"))
        assert response.status_code == 422
    response = client.get("/v1/worklist", params={"care_manager": "CM One", "list": "x"}, headers=bearer("cm"))
    assert response.status_code == 422


def test_app_still_starts_when_the_database_is_down(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    monkeypatch.setattr(main, "_ready", False)
    with TestClient(main.app) as down:
        assert down.get("/healthz").status_code == 200
        assert down.get("/status").status_code == 503


def top(client, key="cm", **params):
    return client.get("/v1/todays-20", params={"care_manager": "CM One"} | params, headers=bearer(key))


def test_todays_20_takes_the_first_20_with_the_same_exclusions(client):
    people = [member(f"TEST-{n:02d}", risk_tier=1 + n % 4) for n in range(1, 26)]
    people += [member("TEST-30", risk_tier=4, contact_prefs={"do_not_contact": True, "phone": True}),
               member("TEST-31", risk_tier=4, enrollment_status="deceased"),
               member("TEST-32", risk_tier=4, last_contact_outcome="wrong_number"),
               member("TEST-33", risk_tier=4), member("TEST-34", care_manager="CM Two")]
    upload(client, people, [claim("TEST-33")])
    before = worklist(client)

    body = top(client).json()
    assert [i["member_id"] for i in body["items"]] == [i["member_id"] for i in before][:20]
    assert (len(body["items"]), body["returned"], body["limit"]) == (20, 20, 20) and body["days_left_in_measure_year"] == 2
    assert not {"TEST-30", "TEST-31", "TEST-32", "TEST-33", "TEST-34"} & {i["member_id"] for i in body["items"]}
    assert all(i["deadline_boost"] == 1000 for i in body["items"])
    assert worklist(client) == before
    assert rows("SELECT count(*) FROM audit_log WHERE action = 'todays_20'") == [(20,)]


def test_todays_20_preview_date_roles_and_tenants(client):
    upload(client, [member("TEST-01", open_gaps=["GSD", "EED"])])
    assert top(client).json()["items"][0]["deadline_boost"] == 2000
    later = top(client, as_of="2027-01-05").json()
    assert (later["days_left_in_measure_year"], later["items"][0]["deadline_boost"]) == (-5, 0)
    assert top(client, as_of="2026-12-28").status_code == 422
    assert top(client, as_of="soon").status_code == 422
    assert top(client, key="agent").status_code == 200
    assert top(client, key="op").status_code == 403
    assert top(client, key="other").json()["items"] == []


def test_todays_20_returns_fewer_rather_than_padding_the_list(client):
    upload(client, [member("TEST-01"), member("TEST-02", enrollment_status="deceased"),
                    member("TEST-03", contact_prefs={"do_not_contact": True, "phone": True}),
                    member("TEST-04", phone="N/A"), member("TEST-05", open_gaps=[])])
    log_call(client, "TEST-01", "voicemail")  # recently contacted still counts as callable
    body = top(client).json()
    assert [i["member_id"] for i in body["items"]] == ["TEST-01"]
    assert (body["returned"], body["limit"]) == (1, 20)
    log_call(client, "TEST-01", "opted_out", key="request-0002")
    assert top(client).json()["returned"] == 0
