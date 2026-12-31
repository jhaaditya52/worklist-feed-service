import logging

from fastapi.testclient import TestClient

from app import main


def test_readyz_fails_without_leaking_details(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://someuser:s3cret@127.0.0.1:1/db")
    monkeypatch.setattr(main, "_ready", False)
    monkeypatch.setattr(main.handler, "stream", __import__("sys").stdout)

    response = TestClient(main.app).get("/readyz")  # real connection attempt, nothing listens on port 1

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    out = capsys.readouterr().out
    assert "readiness_failed" in out
    for secret in ("s3cret", "someuser", "127.0.0.1"):
        assert secret not in out
