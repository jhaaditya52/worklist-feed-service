from unittest.mock import MagicMock

import psycopg
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_ready_runs_select_1(monkeypatch):
    connect = MagicMock()
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/db")
    monkeypatch.setattr(psycopg, "connect", connect)

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    connect.return_value.__enter__.return_value.execute.assert_called_once_with("SELECT 1")


def test_ready_hides_error_details(monkeypatch, caplog):
    monkeypatch.setenv("DATABASE_URL", "postgresql://someuser:s3cret@127.0.0.1:1/db")

    response = client.get("/ready")  # real connection attempt, nothing listens on port 1

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    for secret in ("s3cret", "someuser", "127.0.0.1"):
        assert secret not in caplog.text


def test_ready_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert client.get("/ready").status_code == 503
