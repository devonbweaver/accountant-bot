"""Monthly credit-card statement reminder.

Background loop that drops a reminder embed in #accountant at the
configured day/hour each month, telling the user to upload their CC
statement screenshot. Useful for CCs that aren't connected via Plaid
(Capital One Canada being a notable example).

Config (set in .env):
  CC_REMINDER_DAY_OF_MONTH  — when your statement closes (default 23)
  CC_REMINDER_HOUR_MT       — local hour to remind (default 9)
  CC_REMINDER_INTERVAL_SECS — how often to check (default 3600 — hourly)
  TIMEZONE                  — IANA tz name for "local" (default America/Edmonton)
"""
from __future__ import annotations
import asyncio
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

import db


log = logging.getLogger("accountant.cc_reminder")

CHECK_INTERVAL_SECS = int(os.getenv("CC_REMINDER_INTERVAL_SECS", "3600"))
DAY_OF_MONTH = int(os.getenv("CC_REMINDER_DAY_OF_MONTH", "23"))
HOUR_MT = int(os.getenv("CC_REMINDER_HOUR_MT", "9"))
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))
MT_TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


def _ensure_state_schema() -> None:
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cc_reminder_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_sent_date TEXT
        );
        INSERT OR IGNORE INTO cc_reminder_state (id, last_sent_date) VALUES (1, NULL);
        """
    )
    conn.commit()
    conn.close()


def _last_sent() -> str | None:
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT last_sent_date FROM cc_reminder_state WHERE id=1"
        ).fetchone()
        return row["last_sent_date"] if row else None
    finally:
        conn.close()


def _try_claim(date_iso: str) -> bool:
    """Atomic — returns True only if THIS call updated the row."""
    conn = db.get_db()
    try:
        cur = conn.execute(
            "UPDATE cc_reminder_state SET last_sent_date=? "
            "WHERE id=1 AND (last_sent_date IS NULL OR last_sent_date != ?)",
            (date_iso, date_iso),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _build_embed(now_mt: datetime) -> discord.Embed:
    embed = discord.Embed(
        title="💳 Credit-card statement reminder",
        description=(
            f"It's the {DAY_OF_MONTH}{_ord(DAY_OF_MONTH)} — your monthly CC statement "
            "should be ready. Drop the screenshot here when convenient and I'll OCR it, "
            "categorize each line, and log the business ones to your books."
        ),
        color=0x9B59B6,
    )
    embed.add_field(
        name="How",
        value=(
            "1. Open your CC issuer's app → statement / activity page\n"
            "2. Screenshot the transaction list (full statement; multiple shots if long)\n"
            "3. Drag-drop the image(s) here\n"
            "4. Bot extracts → ✅ to log all business lines"
        ),
        inline=False,
    )
    embed.set_footer(text=f"Reminder fired {now_mt.strftime('%Y-%m-%d %H:%M %Z')}")
    return embed


def _ord(n: int) -> str:
    """Ordinal suffix for a day-of-month: 1→st, 2→nd, 3→rd, 4-20→th, etc."""
    if 10 <= n % 100 <= 20:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


async def _post_reminder(bot: discord.Client, now_mt: datetime) -> bool:
    if not ACCOUNTANT_CHANNEL_ID:
        return False
    channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException:
            return False
    try:
        await channel.send(embed=_build_embed(now_mt))
        return True
    except Exception as e:
        log.exception("CC reminder send failed: %s", e)
        return False


def _rollback_claim(prev_date_iso: str | None) -> None:
    """Restore the previous last_sent_date so the next tick retries."""
    conn = db.get_db()
    try:
        conn.execute(
            "UPDATE cc_reminder_state SET last_sent_date=? WHERE id=1",
            (prev_date_iso,),
        )
        conn.commit()
    finally:
        conn.close()


async def run_loop(bot: discord.Client) -> None:
    _ensure_state_schema()
    log.info(
        "CC reminder loop started — checks every %ds, fires on day-%d %02d:00 MT",
        CHECK_INTERVAL_SECS, DAY_OF_MONTH, HOUR_MT,
    )
    while True:
        try:
            now_mt = datetime.now(MT_TZ)
            today_iso = now_mt.date().isoformat()
            if (now_mt.day == DAY_OF_MONTH
                    and now_mt.hour == HOUR_MT):
                # Capture prev BEFORE the atomic claim so we can roll back
                # to the actual previous value (audit caught: hardcoding
                # None lost the last-sent state on first failure).
                prev = _last_sent()
                if _try_claim(today_iso):
                    if not await _post_reminder(bot, now_mt):
                        _rollback_claim(prev)
                        log.warning("CC reminder send failed — rolled back, will retry")
                    else:
                        log.info("CC reminder posted for %s", today_iso)
        except Exception as e:
            log.exception("CC reminder loop error: %s", e)
        await asyncio.sleep(CHECK_INTERVAL_SECS)
