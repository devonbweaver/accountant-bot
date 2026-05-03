"""Core income/expense recording logic — shared between slash commands and
NL parsing flow. Pure functions that take parsed values, write to DB +
audit log, and return an embed-ready summary dict.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional, Any

import discord

import db
import money
import fx
from categories import resolve_category, deductible_pct_for


MT_TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


def _now_mt_iso_date() -> str:
    return datetime.now(MT_TZ).strftime("%Y-%m-%d")


def normalize_source(raw: Optional[str]) -> str:
    """Normalize a free-text income source against the canonical INCOME_SOURCES
    list and SOURCE_ALIASES from _user_config.py.

    Lookup order:
      1. SOURCE_ALIASES (informal → canonical) — case-insensitive
      2. Case-insensitive match against INCOME_SOURCES
      3. Fallback: return the input as typed (so unknown sources still log)
    """
    from _user_config import INCOME_SOURCES, SOURCE_ALIASES
    s = (raw or "").strip()
    if not s:
        return "Other" if "Other" in INCOME_SOURCES else (INCOME_SOURCES[0] if INCOME_SOURCES else "Other")
    sl = s.lower()
    if sl in {k.lower(): v for k, v in SOURCE_ALIASES.items()}:
        return SOURCE_ALIASES[next(k for k in SOURCE_ALIASES if k.lower() == sl)]
    for canonical in INCOME_SOURCES:
        if sl == canonical.lower():
            return canonical
    return s


def parse_date(s: Optional[str]) -> str:
    if not s:
        return _now_mt_iso_date()
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return _now_mt_iso_date()


def fy_start_iso() -> str:
    settings = db.get_settings()
    fy_month = int(settings.get("fiscal_year_start_month", 1))
    now = datetime.now(MT_TZ)
    year = now.year if now.month >= fy_month else now.year - 1
    return f"{year:04d}-{fy_month:02d}-01"


# ─── Income ───────────────────────────────────────────────────────────────────

async def record_income(
    *,
    amount: str | float,
    currency: str,
    source: str,
    date: Optional[str] = None,
    gst_inclusive: bool = True,
    notes: Optional[str] = None,
    actor: str,
    audit_reason: str,
) -> tuple[int, dict[str, Any]]:
    """Insert an income row + audit event. Returns (id, summary dict for embed)."""
    gross_cents = money.to_cents(amount)
    if gross_cents <= 0:
        raise ValueError("Amount must be positive")

    cur = currency.upper().strip()
    occurred = parse_date(date)
    rate = await fx.resolve_rate(cur, occurred)
    src_canonical = normalize_source(source)

    settings = db.get_settings()
    gst_registered = bool(settings.get("gst_registered"))
    gst_rate = float(settings.get("gst_rate", 0.05))
    set_aside_pct = float(settings.get("tax_set_aside_pct", 30.0))

    gross_cad_cents = money.apply_rate(gross_cents, rate)
    if gst_registered and gst_inclusive:
        net_cad_cents, gst_cad_cents = money.split_gst(gross_cad_cents, gst_rate)
    else:
        net_cad_cents = gross_cad_cents
        gst_cad_cents = 0
    set_aside_cad_cents = money.pct_of(net_cad_cents, set_aside_pct)

    txid = db.new_transaction_id()
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = db.get_db()
    try:
        cur_db = conn.execute(
            """
            INSERT INTO income
                (transaction_id, occurred_at, source,
                 gross_amount_cents, gross_currency, exchange_rate,
                 gross_amount_cad_cents, gst_collected_cad_cents,
                 net_income_cad_cents, tax_set_aside_cad_cents,
                 notes, status, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                txid, occurred, src_canonical,
                gross_cents, cur, rate,
                gross_cad_cents, gst_cad_cents,
                net_cad_cents, set_aside_cad_cents,
                notes, now_iso, actor,
            ),
        )
        new_id = cur_db.lastrowid
        conn.commit()
    finally:
        conn.close()

    after_snapshot = {
        "source": src_canonical, "occurred_at": occurred,
        "gross_cents": gross_cents, "currency": cur, "rate": rate,
        "gross_cad_cents": gross_cad_cents,
        "gst_cad_cents": gst_cad_cents,
        "net_cad_cents": net_cad_cents,
        "set_aside_cad_cents": set_aside_cad_cents,
        "notes": notes,
    }
    db.write_audit(
        actor=actor, action="create", entity_type="income",
        entity_id=new_id, transaction_id=txid,
        before=None, after=after_snapshot, reason=audit_reason,
    )

    return new_id, {
        "id": new_id,
        "txid": txid,
        "src_canonical": src_canonical,
        "occurred": occurred,
        "currency": cur,
        "rate": rate,
        "gross_cents": gross_cents,
        "gross_cad_cents": gross_cad_cents,
        "gst_cad_cents": gst_cad_cents,
        "net_cad_cents": net_cad_cents,
        "set_aside_cad_cents": set_aside_cad_cents,
        "set_aside_pct": set_aside_pct,
    }


def income_summary_embed(summary: dict[str, Any]) -> discord.Embed:
    """Build the post-record embed with YTD totals."""
    fy = fy_start_iso()
    conn = db.get_db()
    try:
        ytd = conn.execute(
            """
            SELECT COALESCE(SUM(net_income_cad_cents), 0) AS net,
                   COALESCE(SUM(gst_collected_cad_cents), 0) AS gst,
                   COALESCE(SUM(tax_set_aside_cad_cents), 0) AS set_aside
            FROM income WHERE status='active' AND occurred_at >= ?
            """,
            (fy,),
        ).fetchone()
    finally:
        conn.close()

    embed = discord.Embed(
        title=f"💰 Income logged — {summary['src_canonical']}",
        color=0x2ECC71,
    )
    embed.add_field(name=f"Gross ({summary['currency']})",
                    value=money.fmt_cents(summary["gross_cents"], summary["currency"]),
                    inline=True)
    embed.add_field(name="Gross (CAD)",
                    value=money.fmt_cents(summary["gross_cad_cents"], "CAD"),
                    inline=True)
    if summary["gst_cad_cents"]:
        embed.add_field(name="GST collected",
                        value=money.fmt_cents(summary["gst_cad_cents"], "CAD"),
                        inline=True)
    embed.add_field(name="Net income",
                    value=money.fmt_cents(summary["net_cad_cents"], "CAD"),
                    inline=True)
    embed.add_field(name=f"Tax set-aside ({summary['set_aside_pct']:g}%)",
                    value=money.fmt_cents(summary["set_aside_cad_cents"], "CAD"),
                    inline=True)
    embed.add_field(name="Date", value=summary["occurred"], inline=True)
    embed.add_field(name="YTD net income",
                    value=money.fmt_cents(int(ytd["net"]), "CAD"), inline=True)
    embed.add_field(name="YTD GST owing CRA",
                    value=money.fmt_cents(int(ytd["gst"]), "CAD"), inline=True)
    embed.add_field(name="YTD tax set-aside",
                    value=money.fmt_cents(int(ytd["set_aside"]), "CAD"), inline=True)
    embed.set_footer(
        text=f"id #{summary['id']} • txid {summary['txid'][:8]} • rate {summary['rate']:.4f} • /undo to void"
    )
    return embed


# ─── Expense ──────────────────────────────────────────────────────────────────

async def record_expense(
    *,
    amount: str | float,
    currency: str,
    category: str,
    description: Optional[str] = None,
    date: Optional[str] = None,
    notes: Optional[str] = None,
    actor: str,
    audit_reason: str,
) -> tuple[int, dict[str, Any]]:
    amt_cents = money.to_cents(amount)
    if amt_cents <= 0:
        raise ValueError("Amount must be positive")

    cur = currency.upper().strip()
    occurred = parse_date(date)
    rate = await fx.resolve_rate(cur, occurred)

    spec = resolve_category(category)
    settings = db.get_settings()
    deductible_pct = deductible_pct_for(spec, settings)

    amount_cad_cents = money.apply_rate(amt_cents, rate)
    gst_registered = bool(settings.get("gst_registered"))
    gst_rate = float(settings.get("gst_rate", 0.05))
    if gst_registered and not spec.gst_exempt:
        pre_tax_cad, gst_paid_cad_cents = money.split_gst(amount_cad_cents, gst_rate)
    else:
        pre_tax_cad = amount_cad_cents
        gst_paid_cad_cents = 0

    deductible_cad_cents = money.pct_of(pre_tax_cad, deductible_pct)

    txid = db.new_transaction_id()
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = db.get_db()
    try:
        cur_db = conn.execute(
            """
            INSERT INTO expenses
                (transaction_id, occurred_at, category, description,
                 amount_cents, currency, exchange_rate, amount_cad_cents,
                 gst_paid_cad_cents, deductible_pct, deductible_cad_cents,
                 notes, status, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                txid, occurred, spec.name, description,
                amt_cents, cur, rate, amount_cad_cents,
                gst_paid_cad_cents, deductible_pct, deductible_cad_cents,
                notes, now_iso, actor,
            ),
        )
        new_id = cur_db.lastrowid
        conn.commit()
    finally:
        conn.close()

    after_snapshot = {
        "category": spec.name, "description": description,
        "occurred_at": occurred, "amount_cents": amt_cents,
        "currency": cur, "rate": rate,
        "amount_cad_cents": amount_cad_cents,
        "gst_paid_cad_cents": gst_paid_cad_cents,
        "deductible_pct": deductible_pct,
        "deductible_cad_cents": deductible_cad_cents,
        "notes": notes,
    }
    db.write_audit(
        actor=actor, action="create", entity_type="expense",
        entity_id=new_id, transaction_id=txid,
        before=None, after=after_snapshot, reason=audit_reason,
    )

    return new_id, {
        "id": new_id,
        "txid": txid,
        "category": spec.name,
        "description": description,
        "occurred": occurred,
        "currency": cur,
        "rate": rate,
        "amount_cents": amt_cents,
        "amount_cad_cents": amount_cad_cents,
        "gst_paid_cad_cents": gst_paid_cad_cents,
        "deductible_pct": deductible_pct,
        "deductible_cad_cents": deductible_cad_cents,
    }


def expense_summary_embed(summary: dict[str, Any]) -> discord.Embed:
    fy = fy_start_iso()
    conn = db.get_db()
    try:
        ytd = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cad_cents), 0) AS total,
                   COALESCE(SUM(deductible_cad_cents), 0) AS deductible,
                   COALESCE(SUM(gst_paid_cad_cents), 0) AS gst_paid
            FROM expenses WHERE status='active' AND occurred_at >= ?
            """,
            (fy,),
        ).fetchone()
    finally:
        conn.close()

    embed = discord.Embed(
        title=f"🧾 Expense logged — {summary['category']}",
        color=0xE67E22,
    )
    if summary.get("description"):
        embed.description = summary["description"]
    embed.add_field(name=f"Amount ({summary['currency']})",
                    value=money.fmt_cents(summary["amount_cents"], summary["currency"]),
                    inline=True)
    embed.add_field(name="Amount (CAD)",
                    value=money.fmt_cents(summary["amount_cad_cents"], "CAD"),
                    inline=True)
    if summary["gst_paid_cad_cents"]:
        embed.add_field(name="GST paid (ITC)",
                        value=money.fmt_cents(summary["gst_paid_cad_cents"], "CAD"),
                        inline=True)
    embed.add_field(name=f"Deductible ({summary['deductible_pct']:g}%)",
                    value=money.fmt_cents(summary["deductible_cad_cents"], "CAD"),
                    inline=True)
    embed.add_field(name="Date", value=summary["occurred"], inline=True)
    embed.add_field(name="YTD expenses",
                    value=money.fmt_cents(int(ytd["total"]), "CAD"), inline=True)
    embed.add_field(name="YTD deductible",
                    value=money.fmt_cents(int(ytd["deductible"]), "CAD"), inline=True)
    embed.add_field(name="YTD GST input credits",
                    value=money.fmt_cents(int(ytd["gst_paid"]), "CAD"), inline=True)
    embed.set_footer(
        text=f"id #{summary['id']} • txid {summary['txid'][:8]} • rate {summary['rate']:.4f} • /undo to void"
    )
    return embed


# ─── Confirmation preview ─────────────────────────────────────────────────────

def income_preview_embed(parsed: dict[str, Any], rate_hint: float, settings: dict) -> discord.Embed:
    """Build a 'about to log' embed showing what the bot understood. Used by NL flow."""
    cur = (parsed.get("currency") or "CAD").upper()
    src = normalize_source(parsed.get("source"))
    amt_str = parsed.get("amount") or "0"
    try:
        gross_cents = money.to_cents(amt_str)
    except Exception:
        gross_cents = 0
    gross_cad_cents = money.apply_rate(gross_cents, rate_hint)
    gst_inclusive = bool(parsed.get("gst_inclusive", True))
    gst_rate = float(settings.get("gst_rate", 0.05))
    if settings.get("gst_registered") and gst_inclusive and gross_cad_cents:
        net_cad, gst_cad = money.split_gst(gross_cad_cents, gst_rate)
    else:
        net_cad, gst_cad = gross_cad_cents, 0
    set_aside_pct = float(settings.get("tax_set_aside_pct", 30.0))
    set_aside = money.pct_of(net_cad, set_aside_pct)

    embed = discord.Embed(
        title="💰 Confirm income entry",
        color=0xF1C40F,
        description=f"From **{src}** on **{parse_date(parsed.get('date'))}**",
    )
    embed.add_field(name=f"Gross ({cur})", value=money.fmt_cents(gross_cents, cur), inline=True)
    embed.add_field(name="Gross (CAD)", value=money.fmt_cents(gross_cad_cents, "CAD"), inline=True)
    if gst_cad:
        embed.add_field(name="GST collected", value=money.fmt_cents(gst_cad, "CAD"), inline=True)
    embed.add_field(name="Net income", value=money.fmt_cents(net_cad, "CAD"), inline=True)
    embed.add_field(name=f"Tax set-aside ({set_aside_pct:g}%)",
                    value=money.fmt_cents(set_aside, "CAD"), inline=True)
    embed.add_field(name="Rate", value=f"{rate_hint:.4f}", inline=True)
    if parsed.get("reasoning"):
        embed.set_footer(text=f"React ✅ to confirm or ❌ to cancel • parser: {parsed['reasoning'][:120]}")
    else:
        embed.set_footer(text="React ✅ to confirm or ❌ to cancel")
    return embed


def expense_preview_embed(parsed: dict[str, Any], rate_hint: float, settings: dict) -> discord.Embed:
    cur = (parsed.get("currency") or "CAD").upper()
    spec = resolve_category(parsed.get("category") or "other")
    deductible_pct = deductible_pct_for(spec, settings)
    amt_str = parsed.get("amount") or "0"
    try:
        amt_cents = money.to_cents(amt_str)
    except Exception:
        amt_cents = 0
    amount_cad = money.apply_rate(amt_cents, rate_hint)
    gst_rate = float(settings.get("gst_rate", 0.05))
    if settings.get("gst_registered") and not spec.gst_exempt and amount_cad:
        pre_tax_cad, gst_paid = money.split_gst(amount_cad, gst_rate)
    else:
        pre_tax_cad, gst_paid = amount_cad, 0
    deductible = money.pct_of(pre_tax_cad, deductible_pct)

    desc = parsed.get("description") or ""
    embed = discord.Embed(
        title=f"🧾 Confirm expense — {spec.name}",
        color=0xF1C40F,
        description=f"{desc} • {parse_date(parsed.get('date'))}" if desc else parse_date(parsed.get("date")),
    )
    embed.add_field(name=f"Amount ({cur})", value=money.fmt_cents(amt_cents, cur), inline=True)
    embed.add_field(name="Amount (CAD)", value=money.fmt_cents(amount_cad, "CAD"), inline=True)
    if gst_paid:
        embed.add_field(name="GST paid (ITC)", value=money.fmt_cents(gst_paid, "CAD"), inline=True)
    embed.add_field(name=f"Deductible ({deductible_pct:g}%)",
                    value=money.fmt_cents(deductible, "CAD"), inline=True)
    embed.add_field(name="Rate", value=f"{rate_hint:.4f}", inline=True)
    if parsed.get("reasoning"):
        embed.set_footer(text=f"React ✅ to confirm or ❌ to cancel • parser: {parsed['reasoning'][:120]}")
    else:
        embed.set_footer(text="React ✅ to confirm or ❌ to cancel")
    return embed


# ─── Pending confirmation storage ─────────────────────────────────────────────

def _ensure_pending_schema() -> None:
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS pending_confirmations (
            message_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            intent TEXT NOT NULL,
            parsed_json TEXT NOT NULL,
            rate_used REAL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE INDEX IF NOT EXISTS idx_pending_user
            ON pending_confirmations(user_id, status);
        """
    )
    conn.commit()
    conn.close()


_ensure_pending_schema()


def store_pending(message_id: int, channel_id: int, user_id: int,
                  intent: str, parsed: dict, rate: float) -> None:
    import json
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO pending_confirmations
                (message_id, channel_id, user_id, intent, parsed_json, rate_used, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(message_id), str(channel_id), str(user_id),
                intent, json.dumps(parsed), rate,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def load_pending(message_id: int) -> Optional[dict]:
    import json
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT * FROM pending_confirmations WHERE message_id=? AND status='pending'",
            (str(message_id),),
        ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["parsed"] = json.loads(out["parsed_json"])
        return out
    finally:
        conn.close()


def resolve_pending(message_id: int, status: str) -> None:
    """Mark pending confirmation as confirmed/cancelled/expired."""
    conn = db.get_db()
    try:
        conn.execute(
            "UPDATE pending_confirmations SET status=? WHERE message_id=?",
            (status, str(message_id)),
        )
        conn.commit()
    finally:
        conn.close()
