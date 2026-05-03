"""Storage layer for Plaid Items + Transactions + Vendor Rules.
Encrypts access_tokens at rest.
"""
from __future__ import annotations
import json
from datetime import datetime, timezone
from typing import Optional

import db
import crypto


def ensure_schema() -> None:
    """Idempotent schema setup. Called on bot startup."""
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS plaid_items (
            item_id TEXT PRIMARY KEY,
            access_token_enc TEXT NOT NULL,
            institution_id TEXT,
            institution_name TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            cursor TEXT,
            connected_at TEXT NOT NULL,
            last_synced_at TEXT,
            last_error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_plaid_items_status
            ON plaid_items(status);

        CREATE TABLE IF NOT EXISTS plaid_accounts (
            account_id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL,
            name TEXT,
            official_name TEXT,
            type TEXT,
            subtype TEXT,
            mask TEXT,
            currency TEXT,
            connected_at TEXT NOT NULL,
            FOREIGN KEY (item_id) REFERENCES plaid_items(item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_plaid_accounts_item
            ON plaid_accounts(item_id);

        CREATE TABLE IF NOT EXISTS plaid_transactions (
            transaction_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            posted_at TEXT,
            amount_cents INTEGER NOT NULL,
            currency TEXT NOT NULL,
            merchant_name TEXT,
            name TEXT,
            category_primary TEXT,
            category_detailed TEXT,
            payment_channel TEXT,
            pending INTEGER NOT NULL DEFAULT 0,
            raw_json TEXT,
            status TEXT NOT NULL DEFAULT 'new',
                          -- 'new'      = freshly synced, awaiting routing
                          -- 'pending'  = posted to Discord for confirmation
                          -- 'logged'   = recorded as expense (links via expense_id)
                          -- 'skipped'  = personal/non-business, ignored
                          -- 'voided'   = Plaid removed the transaction
            expense_id INTEGER,
            confidence TEXT,
            classified_kind TEXT,         -- 'business' or 'personal'
            classified_category TEXT,     -- our category name
            seen_at TEXT NOT NULL,
            processed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_plaid_tx_status
            ON plaid_transactions(status, seen_at);
        CREATE INDEX IF NOT EXISTS idx_plaid_tx_item
            ON plaid_transactions(item_id, occurred_at DESC);

        -- Learned vendor rules — built up from user replies + manual seeds.
        -- Lookup precedence: name_exact > amount_recurring > name_contains.
        CREATE TABLE IF NOT EXISTS plaid_vendor_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern_type TEXT NOT NULL,    -- 'name_exact' | 'name_contains' | 'amount_recurring'
            pattern TEXT NOT NULL,          -- normalized merchant/name string (lowercase)
            amount_cents INTEGER,           -- only set for 'amount_recurring' (NULL otherwise)
            kind TEXT NOT NULL,             -- 'business' | 'personal' | 'transfer' | 'income'
            category TEXT,                  -- expense category (NULL for income/transfer)
            vendor_name TEXT,               -- canonical display name
            decision TEXT NOT NULL DEFAULT 'silent',  -- 'silent' | 'prefill'
            hit_count INTEGER NOT NULL DEFAULT 0,
            last_hit_at TEXT,
            created_at TEXT NOT NULL,
            created_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_plaid_vendor_rules_pattern
            ON plaid_vendor_rules(pattern);
        CREATE INDEX IF NOT EXISTS idx_plaid_vendor_rules_amount
            ON plaid_vendor_rules(amount_cents);
        """
    )
    conn.commit()
    conn.close()


# ─── Items ────────────────────────────────────────────────────────────────────

def save_item(item_id: str, access_token: str, institution_id: Optional[str],
              institution_name: Optional[str]) -> None:
    """Insert a new Item or refresh an existing one. access_token is encrypted
    before being stored — DB never sees plaintext."""
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO plaid_items
                (item_id, access_token_enc, institution_id, institution_name,
                 status, connected_at)
            VALUES (?, ?, ?, ?, 'active', ?)
            ON CONFLICT(item_id) DO UPDATE SET
                access_token_enc = excluded.access_token_enc,
                institution_id = excluded.institution_id,
                institution_name = excluded.institution_name,
                status = 'active',
                connected_at = excluded.connected_at,
                last_error = NULL
            """,
            (
                item_id,
                crypto.encrypt(access_token),
                institution_id,
                institution_name,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def list_items(status: str = "active") -> list[dict]:
    conn = db.get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM plaid_items WHERE status=? ORDER BY connected_at",
            (status,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_item_access_token(item_id: str) -> Optional[str]:
    """Decrypt and return the access_token for an Item. None if not found."""
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT access_token_enc FROM plaid_items WHERE item_id=? AND status='active'",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        return crypto.safe_decrypt(row["access_token_enc"])
    finally:
        conn.close()


def update_cursor(item_id: str, cursor: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            "UPDATE plaid_items SET cursor=?, last_synced_at=?, last_error=NULL WHERE item_id=?",
            (cursor, datetime.now(timezone.utc).isoformat(), item_id),
        )
        conn.commit()
    finally:
        conn.close()


def mark_item_error(item_id: str, error_msg: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            "UPDATE plaid_items SET last_error=?, last_synced_at=? WHERE item_id=?",
            (error_msg[:500], datetime.now(timezone.utc).isoformat(), item_id),
        )
        conn.commit()
    finally:
        conn.close()


def disconnect_item(item_id: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            "UPDATE plaid_items SET status='disconnected' WHERE item_id=?",
            (item_id,),
        )
        conn.commit()
    finally:
        conn.close()


# ─── Accounts ─────────────────────────────────────────────────────────────────

def upsert_account(account_id: str, item_id: str, name: Optional[str],
                   official_name: Optional[str], type_: Optional[str],
                   subtype: Optional[str], mask: Optional[str],
                   currency: Optional[str]) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO plaid_accounts
                (account_id, item_id, name, official_name, type, subtype,
                 mask, currency, connected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                name = excluded.name,
                official_name = excluded.official_name,
                type = excluded.type,
                subtype = excluded.subtype,
                mask = excluded.mask,
                currency = excluded.currency
            """,
            (account_id, item_id, name, official_name, type_, subtype, mask,
             currency, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def list_accounts(item_id: Optional[str] = None) -> list[dict]:
    conn = db.get_db()
    try:
        if item_id:
            rows = conn.execute(
                "SELECT * FROM plaid_accounts WHERE item_id=?", (item_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM plaid_accounts").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ─── Transactions ─────────────────────────────────────────────────────────────

def save_transaction(tx: dict, item_id: str) -> bool:
    """Insert a Plaid transaction. Returns True if newly inserted, False if
    already existed (idempotent on transaction_id)."""
    conn = db.get_db()
    try:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO plaid_transactions
                (transaction_id, account_id, item_id, occurred_at, posted_at,
                 amount_cents, currency, merchant_name, name,
                 category_primary, category_detailed, payment_channel,
                 pending, raw_json, status, seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
            """,
            (
                tx["transaction_id"],
                tx["account_id"],
                item_id,
                tx.get("date") or "",
                tx.get("authorized_date") or tx.get("date") or "",
                int(round(float(tx.get("amount") or 0) * 100)),
                tx.get("iso_currency_code") or tx.get("unofficial_currency_code") or "CAD",
                tx.get("merchant_name"),
                tx.get("name"),
                _category_primary(tx),
                _category_detailed(tx),
                tx.get("payment_channel"),
                1 if tx.get("pending") else 0,
                json.dumps(tx, default=str)[:8000],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _category_primary(tx: dict) -> Optional[str]:
    pf = (tx.get("personal_finance_category") or {})
    return pf.get("primary") if isinstance(pf, dict) else None


def _category_detailed(tx: dict) -> Optional[str]:
    pf = (tx.get("personal_finance_category") or {})
    return pf.get("detailed") if isinstance(pf, dict) else None


def update_tx_status(transaction_id: str, status: str,
                     expense_id: Optional[int] = None,
                     classified_kind: Optional[str] = None,
                     classified_category: Optional[str] = None,
                     confidence: Optional[str] = None) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            """
            UPDATE plaid_transactions
            SET status = ?,
                expense_id = COALESCE(?, expense_id),
                classified_kind = COALESCE(?, classified_kind),
                classified_category = COALESCE(?, classified_category),
                confidence = COALESCE(?, confidence),
                processed_at = ?
            WHERE transaction_id = ?
            """,
            (status, expense_id, classified_kind, classified_category,
             confidence, datetime.now(timezone.utc).isoformat(),
             transaction_id),
        )
        conn.commit()
    finally:
        conn.close()


def void_transaction(transaction_id: str) -> None:
    """Mark a Plaid transaction as voided (Plaid removed it from their feed)."""
    update_tx_status(transaction_id, "voided")


def list_new_transactions(limit: int = 50) -> list[dict]:
    """Return transactions awaiting classification + routing."""
    conn = db.get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM plaid_transactions WHERE status='new' "
            "ORDER BY seen_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_transaction(transaction_id: str) -> Optional[dict]:
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT * FROM plaid_transactions WHERE transaction_id=?",
            (transaction_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ─── Vendor rules (learned classifications) ───────────────────────────────────

def match_vendor_rule(name_lower: str, amount_cents: int) -> Optional[tuple]:
    """Return (rule_id, kind, category, vendor_name) for the first matching
    vendor rule, or None.

    Match precedence:
      1. name_exact      — full string equality
      2. amount_recurring — amount matches AND pattern substring is in name
      3. name_contains   — pattern substring is in name
    """
    name_lower = (name_lower or "").strip().lower()
    if not name_lower:
        return None
    conn = db.get_db()
    try:
        # 1. Exact name match
        row = conn.execute(
            "SELECT id, kind, category, vendor_name FROM plaid_vendor_rules "
            "WHERE pattern_type='name_exact' AND pattern=? LIMIT 1",
            (name_lower,),
        ).fetchone()
        if row:
            _bump_rule_hit(conn, row["id"])
            return (row["id"], row["kind"], row["category"], row["vendor_name"])

        # 2. Amount-recurring (e.g. "Spotify $9.99" same merchant + same amount)
        rows = conn.execute(
            "SELECT id, pattern, kind, category, vendor_name "
            "FROM plaid_vendor_rules WHERE pattern_type='amount_recurring' "
            "AND amount_cents=?",
            (amount_cents,),
        ).fetchall()
        for r in rows:
            if (r["pattern"] or "") in name_lower:
                _bump_rule_hit(conn, r["id"])
                return (r["id"], r["kind"], r["category"], r["vendor_name"])

        # 3. Name contains
        rows = conn.execute(
            "SELECT id, pattern, kind, category, vendor_name "
            "FROM plaid_vendor_rules WHERE pattern_type='name_contains'",
        ).fetchall()
        for r in rows:
            pat = (r["pattern"] or "")
            if pat and pat in name_lower:
                _bump_rule_hit(conn, r["id"])
                return (r["id"], r["kind"], r["category"], r["vendor_name"])
        return None
    finally:
        conn.close()


def _bump_rule_hit(conn, rule_id: int) -> None:
    conn.execute(
        "UPDATE plaid_vendor_rules SET hit_count=hit_count+1, last_hit_at=? WHERE id=?",
        (datetime.now(timezone.utc).isoformat(), rule_id),
    )
    conn.commit()


def learn_vendor_rule(*, pattern_type: str, pattern: str,
                      amount_cents: Optional[int],
                      kind: str, category: Optional[str],
                      vendor_name: Optional[str], decision: str = "silent",
                      created_by: Optional[str] = None) -> int:
    """Insert or refresh a vendor rule. Idempotent on
    (pattern_type, pattern, amount_cents)."""
    pattern = (pattern or "").strip().lower()
    if not pattern:
        raise ValueError("pattern cannot be empty")
    conn = db.get_db()
    try:
        existing = conn.execute(
            """
            SELECT id FROM plaid_vendor_rules
            WHERE pattern_type=? AND pattern=?
              AND COALESCE(amount_cents, -1) = COALESCE(?, -1)
            LIMIT 1
            """,
            (pattern_type, pattern, amount_cents),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE plaid_vendor_rules
                SET kind=?, category=?, vendor_name=?, decision=?
                WHERE id=?
                """,
                (kind, category, vendor_name, decision, existing["id"]),
            )
            conn.commit()
            return existing["id"]
        cur = conn.execute(
            """
            INSERT INTO plaid_vendor_rules
                (pattern_type, pattern, amount_cents, kind, category,
                 vendor_name, decision, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pattern_type, pattern, amount_cents, kind, category,
             vendor_name, decision,
             datetime.now(timezone.utc).isoformat(), created_by),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_vendor_rules() -> list[dict]:
    conn = db.get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM plaid_vendor_rules ORDER BY hit_count DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ─── Gmail receipt match (for prefill) ────────────────────────────────────────

def find_recent_gmail_expense(date_iso: str, amount_cents: int,
                              window_days: int = 2,
                              tolerance_cents: int = 50) -> Optional[tuple]:
    """Look for a recent Gmail-sourced expense matching this date+amount within
    a window (±2 days, ±$0.50 by default). Returns (expense_id, vendor, category)
    or None.

    We tag Gmail-sourced expenses by checking notes LIKE '[email from %'.
    """
    if not date_iso:
        return None
    conn = db.get_db()
    try:
        row = conn.execute(
            """
            SELECT id, description, category, amount_cad_cents, occurred_at
            FROM expenses
            WHERE status='active'
              AND notes LIKE '[email from %'
              AND occurred_at BETWEEN date(?, ?) AND date(?, ?)
              AND ABS(amount_cad_cents - ?) <= ?
            ORDER BY occurred_at DESC
            LIMIT 1
            """,
            (date_iso, f"-{window_days} days",
             date_iso, f"+{window_days} days",
             amount_cents, tolerance_cents),
        ).fetchone()
        if not row:
            return None
        return (row["id"], row["description"] or "", row["category"])
    finally:
        conn.close()
