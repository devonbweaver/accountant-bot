"""Storage helpers for Gmail OAuth refresh tokens + message dedup."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional

import db


def save_account(email: str, refresh_token: str,
                 client_id: str, client_secret: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO gmail_accounts
                (email, refresh_token, client_id, client_secret,
                 status, connected_at)
            VALUES (?, ?, ?, ?, 'active', ?)
            ON CONFLICT(email) DO UPDATE SET
                refresh_token = excluded.refresh_token,
                client_id = excluded.client_id,
                client_secret = excluded.client_secret,
                status = 'active',
                connected_at = excluded.connected_at
            """,
            (email, refresh_token, client_id, client_secret,
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def list_accounts() -> list[dict]:
    conn = db.get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM gmail_accounts WHERE status='active' "
            "ORDER BY connected_at"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def mark_polled(email: str, last_history_id: Optional[str] = None) -> None:
    conn = db.get_db()
    try:
        if last_history_id:
            conn.execute(
                "UPDATE gmail_accounts SET last_polled_at=?, last_history_id=? "
                "WHERE email=?",
                (datetime.now(timezone.utc).isoformat(), last_history_id, email),
            )
        else:
            conn.execute(
                "UPDATE gmail_accounts SET last_polled_at=? WHERE email=?",
                (datetime.now(timezone.utc).isoformat(), email),
            )
        conn.commit()
    finally:
        conn.close()


def is_seen(email: str, message_id: str) -> bool:
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM gmail_seen WHERE email=? AND message_id=?",
            (email, message_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def mark_seen(email: str, message_id: str, outcome: str,
              pending_message_id: Optional[str] = None) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO gmail_seen
                (email, message_id, processed_at, outcome, pending_message_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(email, message_id) DO UPDATE SET
                outcome = excluded.outcome,
                pending_message_id = excluded.pending_message_id,
                processed_at = excluded.processed_at
            """,
            (email, message_id,
             datetime.now(timezone.utc).isoformat(),
             outcome, pending_message_id),
        )
        conn.commit()
    finally:
        conn.close()


def disconnect(email: str) -> None:
    conn = db.get_db()
    try:
        conn.execute("UPDATE gmail_accounts SET status='disconnected' WHERE email=?", (email,))
        conn.commit()
    finally:
        conn.close()
