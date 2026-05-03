"""Sunday weekly digest.

Background loop that wakes hourly. When the local-MT clock hits Sunday
between 09:00 and 09:59 AND we haven't sent today, post the weekly summary
to #accountant.

Digest contents:
  • This week (Mon-Sun, MT) — gross income, GST collected, net, tax-aside,
    expenses, deductible
  • YTD totals (running tax + GST balances)
  • Pending items needing attention — Plaid asks awaiting reply, Gmail
    receipts awaiting confirm
  • Most-used vendor rules learned this week (so the user sees the bot getting
    smarter)
"""
from __future__ import annotations
import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord

import core
import db
import money


log = logging.getLogger("accountant.digest")

CHECK_INTERVAL_SECS = int(os.getenv("DIGEST_CHECK_INTERVAL_SECS", "3600"))
DIGEST_DOW = int(os.getenv("DIGEST_DAY_OF_WEEK", "6"))      # Sun=6 (Mon=0 in Python)
DIGEST_HOUR_MT = int(os.getenv("DIGEST_HOUR_MT", "9"))
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))
MT_TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


def _ensure_state_schema() -> None:
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS digest_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_sent_date TEXT
        );
        INSERT OR IGNORE INTO digest_state (id, last_sent_date) VALUES (1, NULL);
        """
    )
    conn.commit()
    conn.close()


def _last_sent_date() -> str | None:
    conn = db.get_db()
    try:
        row = conn.execute("SELECT last_sent_date FROM digest_state WHERE id=1").fetchone()
        return row["last_sent_date"] if row else None
    finally:
        conn.close()


def _try_claim_today(date_iso: str) -> bool:
    """Atomically mark today as the digest's send-day. Returns True iff
    THIS call won the race (i.e. last_sent_date was != today_iso). Used
    instead of read-then-write to avoid double-posting on rapid loop
    re-entry or restart-during-digest-hour."""
    conn = db.get_db()
    try:
        cur = conn.execute(
            "UPDATE digest_state SET last_sent_date=? WHERE id=1 AND "
            "(last_sent_date IS NULL OR last_sent_date != ?)",
            (date_iso, date_iso),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _rollback_claim(prev_date_iso: str | None) -> None:
    """If post fails, restore the previous last_sent_date so we retry next hour."""
    conn = db.get_db()
    try:
        conn.execute("UPDATE digest_state SET last_sent_date=? WHERE id=1",
                     (prev_date_iso,))
        conn.commit()
    finally:
        conn.close()


def _week_window_mt() -> tuple[str, str]:
    """Return (week_start_iso, week_end_iso) for the most-recently-completed
    Mon-Sun week, in YYYY-MM-DD strings (MT date)."""
    now_mt = datetime.now(MT_TZ)
    # If today is Sunday, the "week" is Mon (now-6) to today.
    days_back_to_monday = (now_mt.weekday() - 0) % 7
    week_start = (now_mt - timedelta(days=days_back_to_monday)).date()
    week_end = (week_start + timedelta(days=6))
    return week_start.isoformat(), week_end.isoformat()


def _build_digest_embed() -> discord.Embed:
    week_start, week_end = _week_window_mt()
    fy = core.fy_start_iso()

    conn = db.get_db()
    try:
        # Income — week
        wi = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) aside,
                      COUNT(*) n
               FROM income WHERE status='active'
                 AND occurred_at BETWEEN ? AND ?""",
            (week_start, week_end),
        ).fetchone()
        # Expenses — week
        we = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst_paid,
                      COUNT(*) n
               FROM expenses WHERE status='active'
                 AND occurred_at BETWEEN ? AND ?""",
            (week_start, week_end),
        ).fetchone()
        # YTD
        yi = conn.execute(
            """SELECT COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) aside
               FROM income WHERE status='active' AND occurred_at >= ?""",
            (fy,),
        ).fetchone()
        ye = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst_paid
               FROM expenses WHERE status='active' AND occurred_at >= ?""",
            (fy,),
        ).fetchone()
        # Pending counts
        pending_plaid = conn.execute(
            "SELECT COUNT(*) c FROM plaid_transactions WHERE status='pending'"
        ).fetchone()
        pending_gmail = conn.execute(
            "SELECT COUNT(*) c FROM gmail_seen WHERE outcome='pending'"
        ).fetchone()
        # Vendor rules learned in the past week
        new_rules = conn.execute(
            """SELECT pattern, kind, category, hit_count
               FROM plaid_vendor_rules
               WHERE created_at >= datetime('now', '-7 days')
               ORDER BY hit_count DESC, id DESC LIMIT 5"""
        ).fetchall()
    finally:
        conn.close()

    embed = discord.Embed(
        title=f"📊 Weekly Digest — {week_start} → {week_end}",
        color=0x3498DB,
    )
    # Week numbers
    embed.add_field(
        name=f"💰 Income (week, {wi['n']} entries)",
        value=(
            f"Gross: {money.fmt_cents(int(wi['gross']), 'CAD')}\n"
            f"GST collected: {money.fmt_cents(int(wi['gst']), 'CAD')}\n"
            f"Net: {money.fmt_cents(int(wi['net']), 'CAD')}\n"
            f"Tax set-aside: {money.fmt_cents(int(wi['aside']), 'CAD')}"
        ),
        inline=True,
    )
    embed.add_field(
        name=f"🧾 Expenses (week, {we['n']} entries)",
        value=(
            f"Total: {money.fmt_cents(int(we['total']), 'CAD')}\n"
            f"Deductible: {money.fmt_cents(int(we['deductible']), 'CAD')}\n"
            f"GST paid (ITC): {money.fmt_cents(int(we['gst_paid']), 'CAD')}"
        ),
        inline=True,
    )
    embed.add_field(name="​", value="​", inline=False)  # spacer
    # YTD
    net_ytd = int(yi['net'])
    expenses_ytd = int(ye['total'])
    profit_ytd = net_ytd - expenses_ytd  # cash-basis; gross of GST split
    embed.add_field(
        name="📈 YTD",
        value=(
            f"Net income: {money.fmt_cents(net_ytd, 'CAD')}\n"
            f"Expenses: {money.fmt_cents(expenses_ytd, 'CAD')}\n"
            f"Approx profit: {money.fmt_cents(profit_ytd, 'CAD')}\n"
            f"GST owed: {money.fmt_cents(int(yi['gst']) - int(ye['gst_paid']), 'CAD')}\n"
            f"Tax set-aside: {money.fmt_cents(int(yi['aside']), 'CAD')}"
        ),
        inline=False,
    )
    # Pending attention
    pp = int(pending_plaid["c"]) if pending_plaid else 0
    pg = int(pending_gmail["c"]) if pending_gmail else 0
    if pp or pg:
        embed.add_field(
            name="⏳ Awaiting your reply",
            value=f"Plaid asks: **{pp}** • Gmail receipts: **{pg}**",
            inline=False,
        )
    # New vendor rules
    if new_rules:
        lines = []
        for r in new_rules:
            badge = "💼" if r["kind"] == "business" else (
                "📥" if r["kind"] == "income" else
                "🏠" if r["kind"] == "personal" else "🔁"
            )
            cat = f" / {r['category']}" if r["category"] else ""
            lines.append(f"{badge} `{r['pattern'][:50]}`{cat} (hit {r['hit_count']}×)")
        embed.add_field(
            name="🧠 Learned this week",
            value="\n".join(lines),
            inline=False,
        )
    embed.set_footer(text="Auto-generated every Sunday morning. Have a good week.")
    return embed


async def _post_digest(bot: discord.Client) -> bool:
    if not ACCOUNTANT_CHANNEL_ID:
        log.warning("ACCOUNTANT_CHANNEL_ID not set — digest skipped")
        return False
    channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException:
            return False
    try:
        embed = _build_digest_embed()
        await channel.send(embed=embed)
        return True
    except Exception as e:
        log.exception("Digest send failed: %s", e)
        return False


# ─── Loop ────────────────────────────────────────────────────────────────────

async def run_loop(bot: discord.Client) -> None:
    _ensure_state_schema()
    log.info("Digest loop started — checks every %ds, fires Sun %02d:00 MT",
             CHECK_INTERVAL_SECS, DIGEST_HOUR_MT)
    while True:
        try:
            now_mt = datetime.now(MT_TZ)
            today_iso = now_mt.date().isoformat()
            if (now_mt.weekday() == DIGEST_DOW
                    and now_mt.hour == DIGEST_HOUR_MT):
                # Optimistic claim — atomic UPDATE prevents double-post if
                # the loop fires twice in the same hour or restart races.
                prev = _last_sent_date()
                if _try_claim_today(today_iso):
                    ok = await _post_digest(bot)
                    if ok:
                        log.info("Digest posted for %s", today_iso)
                    else:
                        # Rollback so next tick retries
                        _rollback_claim(prev)
                        log.warning("Digest post failed — rolled back claim, will retry")
        except Exception as e:
            log.exception("Digest loop error: %s", e)
        await asyncio.sleep(CHECK_INTERVAL_SECS)
