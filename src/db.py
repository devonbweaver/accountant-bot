"""SQLite schema + low-level helpers for the Accountant agent.

Design choices:
  - Money stored as INTEGER cents to avoid float drift over a year.
  - Append-only audit_log table — every create/amend/void writes an event.
    Mutable rows on income/expense get a `status` column (active/voided)
    and an `amended_from_id` chain rather than overwrites.
  - GST is tracked separately from net income — money you collect for the CRA
    is NOT yours and shouldn't show up in tax-aside calculations as income.
  - Single tax_settings row (id=1) — preferences for province, set-aside %,
    home office %, etc. Editable via /settings (later commit).
"""
from __future__ import annotations
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = os.getenv("DB_PATH", "/root/accountant-agent/data/accountant.db")


def _ensure_dir() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)


def get_db() -> sqlite3.Connection:
    _ensure_dir()
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS income (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id TEXT UNIQUE NOT NULL,
            occurred_at TEXT NOT NULL,
            source TEXT NOT NULL,
            gross_amount_cents INTEGER NOT NULL,
            gross_currency TEXT NOT NULL,
            exchange_rate REAL NOT NULL DEFAULT 1.0,
            gross_amount_cad_cents INTEGER NOT NULL,
            gst_collected_cad_cents INTEGER NOT NULL DEFAULT 0,
            net_income_cad_cents INTEGER NOT NULL,
            tax_set_aside_cad_cents INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            amended_from_id INTEGER,
            created_at TEXT NOT NULL,
            created_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_income_occurred ON income(occurred_at DESC);
        CREATE INDEX IF NOT EXISTS idx_income_status ON income(status);

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id TEXT UNIQUE NOT NULL,
            occurred_at TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT,
            amount_cents INTEGER NOT NULL,
            currency TEXT NOT NULL,
            exchange_rate REAL NOT NULL DEFAULT 1.0,
            amount_cad_cents INTEGER NOT NULL,
            gst_paid_cad_cents INTEGER NOT NULL DEFAULT 0,
            deductible_pct REAL NOT NULL DEFAULT 100.0,
            deductible_cad_cents INTEGER NOT NULL,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            amended_from_id INTEGER,
            created_at TEXT NOT NULL,
            created_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_expenses_occurred ON expenses(occurred_at DESC);
        CREATE INDEX IF NOT EXISTS idx_expenses_status ON expenses(status);
        CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);

        -- Single-row config table (id always = 1)
        CREATE TABLE IF NOT EXISTS tax_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            province TEXT NOT NULL DEFAULT 'AB',
            tax_set_aside_pct REAL NOT NULL DEFAULT 30.0,
            home_office_pct REAL NOT NULL DEFAULT 0.0,
            home_office_sqft INTEGER,
            apartment_total_sqft INTEGER,
            phone_work_pct REAL NOT NULL DEFAULT 0.0,
            internet_work_pct REAL NOT NULL DEFAULT 0.0,
            fiscal_year_start_month INTEGER NOT NULL DEFAULT 1,
            gst_registered INTEGER NOT NULL DEFAULT 1,
            gst_rate REAL NOT NULL DEFAULT 0.05,
            updated_at TEXT NOT NULL
        );

        -- Append-only audit log. Every create/amend/void writes one row.
        -- Year-end report integrity depends on this — never UPDATE or DELETE
        -- audit rows.
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            actor TEXT,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            transaction_id TEXT,
            before_json TEXT,
            after_json TEXT,
            reason TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id);

        -- Gmail OAuth refresh tokens, one per connected Gmail account.
        CREATE TABLE IF NOT EXISTS gmail_accounts (
            email TEXT PRIMARY KEY,
            refresh_token TEXT NOT NULL,
            client_id TEXT NOT NULL,
            client_secret TEXT NOT NULL,
            last_polled_at TEXT,
            last_history_id TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            connected_at TEXT NOT NULL
        );

        -- Dedup table: every Gmail message-id we've already processed.
        CREATE TABLE IF NOT EXISTS gmail_seen (
            email TEXT NOT NULL,
            message_id TEXT NOT NULL,
            processed_at TEXT NOT NULL,
            outcome TEXT NOT NULL,        -- 'pending', 'logged', 'cancelled', 'skip'
            pending_message_id TEXT,      -- discord msg id if outcome='pending'
            PRIMARY KEY (email, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gmail_seen_processed
            ON gmail_seen(processed_at DESC);
        """
    )

    # Idempotent migrations for newly-added columns on existing DBs
    for col_decl in (
        ("home_office_sqft", "INTEGER"),
        ("apartment_total_sqft", "INTEGER"),
    ):
        try:
            conn.execute(f"ALTER TABLE tax_settings ADD COLUMN {col_decl[0]} {col_decl[1]}")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Seed defaults if tax_settings is empty
    row = conn.execute("SELECT id FROM tax_settings WHERE id=1").fetchone()
    if row is None:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO tax_settings
                (id, province, tax_set_aside_pct, home_office_pct,
                 phone_work_pct, internet_work_pct, fiscal_year_start_month,
                 gst_registered, gst_rate, updated_at)
            VALUES (1, ?, ?, 0, 0, 0, 1, ?, ?, ?)
            """,
            (
                os.getenv("PROVINCE", "AB"),
                float(os.getenv("TAX_SET_ASIDE_PCT", "30")),
                1 if os.getenv("GST_REGISTERED", "true").lower() == "true" else 0,
                float(os.getenv("GST_RATE", "0.05")),
                now,
            ),
        )
    conn.commit()
    conn.close()


def get_settings() -> dict[str, Any]:
    conn = get_db()
    row = conn.execute("SELECT * FROM tax_settings WHERE id=1").fetchone()
    conn.close()
    return dict(row) if row else {}


def new_transaction_id() -> str:
    return uuid.uuid4().hex


def write_audit(
    actor: str | None,
    action: str,
    entity_type: str,
    entity_id: int | None,
    transaction_id: str | None,
    before: dict | None,
    after: dict | None,
    reason: str | None,
) -> None:
    conn = get_db()
    conn.execute(
        """
        INSERT INTO audit_log
            (ts, actor, action, entity_type, entity_id, transaction_id,
             before_json, after_json, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(),
            actor,
            action,
            entity_type,
            entity_id,
            transaction_id,
            json.dumps(before, default=str) if before else None,
            json.dumps(after, default=str) if after else None,
            reason,
        ),
    )
    conn.commit()
    conn.close()
