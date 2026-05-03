"""Plaid Item health monitor.

Background task that periodically inspects each connected Plaid Item and
pings the user when something needs attention:

  • Stale syncs — last_synced_at older than STALE_HOURS without an error
    means the periodic loop or webhooks have stopped working for this item.
  • Recorded errors — last_error is set (transactions_sync raised) → ping
    once per error change (dedup via last_alerted_error column).
  • 90-day re-auth (Canadian banks) — Plaid sends ITEM/PENDING_EXPIRATION
    7 days before expiry; we forward that via the webhook handler. We also
    check connected_at + 83 days as a backup heuristic.
  • Login required — ITEM/USER_PERMISSION_REVOKED or
    ITEM/ITEM_LOGIN_REQUIRED via webhook handler.

Loops every CHECK_INTERVAL_SECS (default 6h). On startup, runs after a
30-second settle delay so other on_ready tasks don't compete.
"""
from __future__ import annotations
import asyncio
import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Optional

import discord

import db
import plaid_store


log = logging.getLogger("accountant.plaid_health")

CHECK_INTERVAL_SECS = int(os.getenv("PLAID_HEALTH_INTERVAL_SECS", str(6 * 3600)))
STALE_HOURS = int(os.getenv("PLAID_STALE_HOURS", "25"))
REAUTH_WARN_DAYS = int(os.getenv("PLAID_REAUTH_WARN_DAYS", "7"))
REAUTH_CADENCE_DAYS = int(os.getenv("PLAID_REAUTH_CADENCE_DAYS", "90"))
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))


def ensure_schema() -> None:
    """Idempotent table to dedup health alerts so we don't alert the user every
    6h about the same problem.

    Called from bot.py at startup (alongside plaid_store.ensure_schema) so
    the table exists BEFORE any webhook can route through handle_item_webhook.
    Previously this was inside run_loop() behind a 30s sleep — webhooks
    arriving in that window crashed silently with 'no such table'.
    """
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS plaid_health_alerts (
            item_id TEXT NOT NULL,
            alert_kind TEXT NOT NULL,    -- 'stale' | 'error' | 'reauth' | 'login_required'
            fingerprint TEXT NOT NULL,    -- error message hash, etc.
            alerted_at TEXT NOT NULL,
            PRIMARY KEY (item_id, alert_kind, fingerprint)
        );
        """
    )
    conn.commit()
    conn.close()


# Back-compat alias
_ensure_alert_schema = ensure_schema


def _has_alerted(item_id: str, kind: str, fingerprint: str) -> bool:
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM plaid_health_alerts WHERE item_id=? AND alert_kind=? AND fingerprint=?",
            (item_id, kind, fingerprint),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _record_alert(item_id: str, kind: str, fingerprint: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO plaid_health_alerts "
            "(item_id, alert_kind, fingerprint, alerted_at) VALUES (?, ?, ?, ?)",
            (item_id, kind, fingerprint, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


async def _post(bot: discord.Client, content: str) -> None:
    """Post a health alert. Defense-in-depth: even if a webhook payload
    gets through verification, never let attacker-supplied strings @ everyone
    or break Discord markdown formatting."""
    if not ACCOUNTANT_CHANNEL_ID:
        return
    channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException:
            return
    try:
        await channel.send(
            content,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as e:
        log.warning("Health alert send failed: %s", e)


def _safe(value: object, max_len: int = 60) -> str:
    """Escape Discord markdown + truncate. Use on any string sourced from
    a webhook payload before interpolating into a Discord message."""
    s = str(value or "")[:max_len]
    return discord.utils.escape_markdown(s)


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


# ─── Public API ──────────────────────────────────────────────────────────────

async def check_once(bot: discord.Client) -> dict:
    """Run a single health pass. Returns counts dict."""
    counts = {"checked": 0, "alerts": 0}
    now = datetime.now(timezone.utc)

    for item in plaid_store.list_items(status="active"):
        counts["checked"] += 1
        item_id = item["item_id"]
        inst = _safe(item.get("institution_id") or item_id[:12], 40)

        # 1. Stale sync — last_synced_at older than threshold AND no recorded error
        last_synced = _parse_iso(item.get("last_synced_at"))
        if last_synced and not item.get("last_error"):
            age_hours = (now - last_synced).total_seconds() / 3600
            if age_hours > STALE_HOURS:
                fp = f"{int(age_hours)}h"
                if not _has_alerted(item_id, "stale", fp):
                    await _post(bot,
                        f"⚠️ **Plaid item stale** — `{inst}` hasn't synced in "
                        f"{int(age_hours)} hours. Webhook silence or sync loop down. "
                        f"Try `/plaid sync` manually."
                    )
                    _record_alert(item_id, "stale", fp)
                    counts["alerts"] += 1

        # 2. Recorded error — dedup by hash so volatile suffixes (request_id,
        # timestamps) collapse to one alert per logical error class.
        last_error = (item.get("last_error") or "").strip()
        if last_error:
            import hashlib
            normalized = "".join(c for c in last_error.lower()
                                  if c.isalpha() or c.isspace())[:200]
            fp = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]
            if not _has_alerted(item_id, "error", fp):
                safe_err = _safe(last_error[:400], 400)
                await _post(bot,
                    f"❌ **Plaid item error** — `{inst}`\n"
                    f"```{safe_err}```\n"
                    f"Sync loop is failing. Check logs or relink via Plaid."
                )
                _record_alert(item_id, "error", fp)
                counts["alerts"] += 1

        # 3. Re-auth heuristic — connected_at + REAUTH_CADENCE_DAYS - WARN
        connected = _parse_iso(item.get("connected_at"))
        if connected:
            reauth_due = connected + timedelta(days=REAUTH_CADENCE_DAYS)
            warn_at = reauth_due - timedelta(days=REAUTH_WARN_DAYS)
            if now >= warn_at:
                days_until = (reauth_due - now).days
                fp = reauth_due.date().isoformat()
                if not _has_alerted(item_id, "reauth", fp):
                    if days_until <= 0:
                        message = (f"🔒 **Plaid re-auth overdue** — `{inst}` "
                                   f"connected {connected.date()}; ~90-day reauth "
                                   f"window has passed. Sync may stop. Reconnect via "
                                   f"a fresh hosted-link URL.")
                    else:
                        message = (f"🔒 **Plaid re-auth window opening** — `{inst}` "
                                   f"reauth in ~{days_until} days "
                                   f"(connected {connected.date()}). "
                                   f"Reconnect via a fresh hosted-link URL.")
                    await _post(bot, message)
                    _record_alert(item_id, "reauth", fp)
                    counts["alerts"] += 1

    return counts


async def run_loop(bot: discord.Client) -> None:
    """Forever loop — health-check every CHECK_INTERVAL_SECS.
    Schema is now ensured at module import via bot.py startup, not here.
    """
    log.info("Plaid health monitor started — interval=%ss, stale=%dh, reauth_warn=%dd",
             CHECK_INTERVAL_SECS, STALE_HOURS, REAUTH_WARN_DAYS)
    await asyncio.sleep(30)  # settle
    while True:
        try:
            r = await check_once(bot)
            if r.get("alerts"):
                log.info("Plaid health check: %s", r)
        except Exception as e:
            log.exception("Health loop top-level error: %s", e)
        await asyncio.sleep(CHECK_INTERVAL_SECS)


# ─── Webhook entry points ────────────────────────────────────────────────────

ITEM_WEBHOOK_KINDS = {
    "ERROR": ("login_required", "Plaid item errored — bank likely needs re-login"),
    "PENDING_EXPIRATION": ("reauth", "Plaid item access expires in <7 days — re-link soon"),
    "USER_PERMISSION_REVOKED": ("revoked", "User revoked permission — Plaid item disabled"),
    "ITEM_LOGIN_REQUIRED": ("login_required", "Plaid item requires re-login — sync stopped"),
    "NEW_ACCOUNTS_AVAILABLE": ("new_accounts", "Plaid found new accounts on this item — review"),
}


async def handle_item_webhook(bot: discord.Client, payload: dict) -> None:
    """Called from plaid_web on TYPE=ITEM webhooks. Posts a single Discord
    notice, dedupes via plaid_health_alerts.

    All payload-derived strings are markdown-escaped before being posted
    (defense-in-depth — even though the verifier already gated this).
    """
    code = payload.get("webhook_code") or ""
    item_id = payload.get("item_id") or ""
    if not item_id or code not in ITEM_WEBHOOK_KINDS:
        return
    kind, msg = ITEM_WEBHOOK_KINDS[code]
    fp = code  # one alert per code per item
    if _has_alerted(item_id, kind, fp):
        return
    safe_item = _safe(item_id[:18], 32)
    safe_code = _safe(code, 40)
    await _post(bot, f"⚠️ **{msg}** — item=`{safe_item}…` code=`{safe_code}`")
    _record_alert(item_id, kind, fp)
