"""Connections and tables. Every table that holds member data is keyed by tenant first."""

import os

import psycopg
from psycopg.rows import dict_row

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  tenant_id TEXT PRIMARY KEY,
  today DATE NOT NULL,              -- the snapshot date the logic treats as "today"
  measure_year_end DATE NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
  key_hash TEXT PRIMARY KEY,        -- never the key itself
  tenant_id TEXT NOT NULL REFERENCES tenants,
  user_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('operator','care_manager','agent'))
);
CREATE TABLE IF NOT EXISTS ingest_runs (
  run_id BIGSERIAL PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  status TEXT NOT NULL CHECK (status IN ('succeeded','failed')),
  detail JSONB NOT NULL
);
-- Every accepted version of every source row. Never updated.
CREATE TABLE IF NOT EXISTS source_records (
  tenant_id TEXT NOT NULL REFERENCES tenants,
  source TEXT NOT NULL,
  record_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  event_date DATE NOT NULL,
  data JSONB NOT NULL,
  PRIMARY KEY (tenant_id, source, record_id, content_hash)
);
CREATE TABLE IF NOT EXISTS quarantine (
  tenant_id TEXT NOT NULL REFERENCES tenants,
  source TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  reason TEXT NOT NULL,
  data JSONB NOT NULL,
  PRIMARY KEY (tenant_id, source, content_hash)
);
-- Members whose newest row was rejected: not contacted until a good row arrives.
CREATE TABLE IF NOT EXISTS holds (
  tenant_id TEXT NOT NULL REFERENCES tenants,
  member_id TEXT NOT NULL,
  snapshot_date DATE NOT NULL,
  PRIMARY KEY (tenant_id, member_id)
);
CREATE TABLE IF NOT EXISTS golden_members (
  tenant_id TEXT NOT NULL REFERENCES tenants,
  member_id TEXT NOT NULL,
  first_name TEXT, last_name TEXT, birth_year INT, preferred_language TEXT,
  care_manager TEXT, risk_tier INT NOT NULL, open_gaps TEXT[] NOT NULL,
  last_contact_at TIMESTAMPTZ, last_contact_outcome TEXT, phone TEXT,
  do_not_contact BOOLEAN NOT NULL, phone_consent BOOLEAN NOT NULL, enrollment_status TEXT NOT NULL,
  PRIMARY KEY (tenant_id, member_id)
);
-- Calls logged here. Imports never touch this table.
CREATE TABLE IF NOT EXISTS outcomes (
  id BIGSERIAL PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  member_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('reached','voicemail','no_answer','wrong_number','opted_out')),
  at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  user_id TEXT NOT NULL,
  phone_digits TEXT,                -- the number that was on file for this call
  UNIQUE (tenant_id, idempotency_key),
  FOREIGN KEY (tenant_id, member_id) REFERENCES golden_members
);
CREATE TABLE IF NOT EXISTS audit_log (
  id BIGSERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL DEFAULT now(),
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  action TEXT NOT NULL,
  member_id TEXT
);
"""

TENANTS = ("magnolia-bay", "demo-tenant")


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3, row_factory=dict_row)


def setup():
    """Create tables, the two tenants, and load key hashes from KEY_HASHES."""
    keys = [k.strip().split(":") for k in os.environ.get("KEY_HASHES", "").split(",") if k.strip()]
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(1)")
        conn.execute(SCHEMA)
        for tenant in TENANTS:
            conn.execute("INSERT INTO tenants VALUES (%s, '2026-12-29', '2026-12-31') ON CONFLICT DO NOTHING", (tenant,))
        if keys:  # the variable is the whole list, so removing a hash revokes that key
            conn.execute("DELETE FROM api_keys")
            for key_hash, tenant, user_id, role in keys:
                conn.execute("INSERT INTO api_keys VALUES (%s, %s, %s, %s)", (key_hash, tenant, user_id, role))
