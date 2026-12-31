"""End to end against a local Postgres. All rows here are invented."""

import io
import json
import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import auth, main

URL = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/worklist_test")


@pytest.fixture
def client(monkeypatch):
    host = psycopg.conninfo.conninfo_to_dict(URL).get("host")
    assert host in ("localhost", "127.0.0.1"), "tests wipe the database, so only a local one is allowed"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    keys = {"op": ("magnolia-bay", "operator"), "cm": ("magnolia-bay", "care_manager"),
            "agent": ("magnolia-bay", "agent"), "other": ("demo-tenant", "care_manager")}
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
