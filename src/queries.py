"""NL query handlers — read-only intents that return an embed inline.

Routes from nl.py for:
  query_income, query_expense, query_writeoffs,
  query_dashboard, query_settings

Mutating set_setting goes through a confirmation flow (handled in nl.py with
existing pending-confirmation infrastructure, but the actual write logic is
implemented here as apply_setting()).
"""
from __future__ import annotations
import os
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import discord

import db
import money
import core
from categories import resolve_category, deductible_pct_for


MT_TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


# ─── Time range helpers ───────────────────────────────────────────────────────

def _now_mt() -> datetime:
    return datetime.now(MT_TZ)


def time_range_iso(time_range: Optional[str]) -> tuple[str, str, str]:
    """Convert an NL time range tag into (start_iso, end_iso, label).

    end_iso is EXCLUSIVE — use as `WHERE occurred_at >= start AND occurred_at < end`.
    Defaults to this_month when no range is given.
    """
    tr = (time_range or "this_month").lower()
    n = _now_mt().date()

    if tr == "today":
        return (n.isoformat(), (n + timedelta(days=1)).isoformat(), "today")
    if tr == "yesterday":
        y = n - timedelta(days=1)
        return (y.isoformat(), n.isoformat(), "yesterday")
    if tr == "this_week":
        # Monday of this week
        monday = n - timedelta(days=n.weekday())
        return (monday.isoformat(), (n + timedelta(days=1)).isoformat(),
                f"this week (since {monday.isoformat()})")
    if tr == "last_week":
        this_monday = n - timedelta(days=n.weekday())
        last_monday = this_monday - timedelta(days=7)
        return (last_monday.isoformat(), this_monday.isoformat(),
                f"last week ({last_monday.isoformat()} → {(this_monday - timedelta(days=1)).isoformat()})")
    if tr == "this_month":
        first = n.replace(day=1)
        return (first.isoformat(), (n + timedelta(days=1)).isoformat(),
                f"this month (since {first.isoformat()})")
    if tr == "last_month":
        first_this = n.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return (first_prev.isoformat(), first_this.isoformat(),
                f"last month ({first_prev.strftime('%B %Y')})")
    if tr == "this_year":
        # Use fiscal year start
        fy_start = core.fy_start_iso()
        return (fy_start, (n + timedelta(days=1)).isoformat(),
                f"this fiscal year (since {fy_start})")
    if tr == "last_year":
        fy_start_iso = core.fy_start_iso()
        try:
            fy_start_dt = datetime.fromisoformat(fy_start_iso).date()
        except Exception:
            fy_start_dt = n.replace(month=1, day=1)
        last_fy_start = fy_start_dt.replace(year=fy_start_dt.year - 1)
        return (last_fy_start.isoformat(), fy_start_dt.isoformat(),
                f"last fiscal year ({last_fy_start.isoformat()} → {(fy_start_dt - timedelta(days=1)).isoformat()})")
    if tr == "all_time":
        return ("0000-01-01", (n + timedelta(days=1)).isoformat(), "all time")

    # Fallback
    first = n.replace(day=1)
    return (first.isoformat(), (n + timedelta(days=1)).isoformat(),
            f"this month (since {first.isoformat()})")


# ─── Query: income ────────────────────────────────────────────────────────────

def query_income_embed(time_range: Optional[str]) -> discord.Embed:
    start, end, label = time_range_iso(time_range)
    settings = db.get_settings()

    conn = db.get_db()
    try:
        agg = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) set_aside,
                      COUNT(*) n
               FROM income WHERE status='active'
                 AND occurred_at>=? AND occurred_at<?""",
            (start, end),
        ).fetchone()
        by_src = conn.execute(
            """SELECT source, COALESCE(SUM(net_income_cad_cents),0) net
               FROM income WHERE status='active'
                 AND occurred_at>=? AND occurred_at<?
               GROUP BY source ORDER BY net DESC""",
            (start, end),
        ).fetchall()
    finally:
        conn.close()

    embed = discord.Embed(
        title=f"💰 Income — {label}",
        color=0x2ECC71,
    )
    embed.add_field(name="Gross", value=money.fmt_cents(int(agg["gross"])), inline=True)
    embed.add_field(name="Net (post-GST)", value=money.fmt_cents(int(agg["net"])), inline=True)
    embed.add_field(name="Entries", value=str(int(agg["n"])), inline=True)
    if int(agg["gst"]):
        embed.add_field(name="GST collected", value=money.fmt_cents(int(agg["gst"])), inline=True)
    embed.add_field(
        name=f"Tax set-aside ({float(settings.get('tax_set_aside_pct', 30)):g}%)",
        value=money.fmt_cents(int(agg["set_aside"])), inline=True,
    )
    if by_src:
        lines = [f"• **{r['source']}** — {money.fmt_cents(int(r['net']))}" for r in by_src]
        embed.add_field(name="By source", value="\n".join(lines), inline=False)
    if int(agg["n"]) == 0:
        embed.description = "No income logged in this range yet."
    return embed


# ─── Query: expense ───────────────────────────────────────────────────────────

def query_expense_embed(time_range: Optional[str]) -> discord.Embed:
    start, end, label = time_range_iso(time_range)

    conn = db.get_db()
    try:
        agg = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst,
                      COUNT(*) n
               FROM expenses WHERE status='active'
                 AND occurred_at>=? AND occurred_at<?""",
            (start, end),
        ).fetchone()
        by_cat = conn.execute(
            """SELECT category, COUNT(*) n,
                      COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible
               FROM expenses WHERE status='active'
                 AND occurred_at>=? AND occurred_at<?
               GROUP BY category ORDER BY total DESC""",
            (start, end),
        ).fetchall()
        recent = conn.execute(
            """SELECT category, description, amount_cad_cents, occurred_at
               FROM expenses WHERE status='active'
                 AND occurred_at>=? AND occurred_at<?
               ORDER BY occurred_at DESC, id DESC LIMIT 5""",
            (start, end),
        ).fetchall()
    finally:
        conn.close()

    embed = discord.Embed(
        title=f"🧾 Expenses — {label}",
        color=0xE67E22,
    )
    embed.add_field(name="Total spent", value=money.fmt_cents(int(agg["total"])), inline=True)
    embed.add_field(name="Deductible", value=money.fmt_cents(int(agg["deductible"])), inline=True)
    embed.add_field(name="Entries", value=str(int(agg["n"])), inline=True)
    if int(agg["gst"]):
        embed.add_field(name="GST paid (ITC)", value=money.fmt_cents(int(agg["gst"])), inline=True)
    if by_cat:
        lines = [f"• **{r['category']}** — {money.fmt_cents(int(r['total']))} ({int(r['n'])})"
                 for r in by_cat]
        embed.add_field(name="By category", value="\n".join(lines), inline=False)
    if recent:
        lines = []
        for r in recent:
            lbl = (r["description"] or r["category"])[:40]
            lines.append(f"• {lbl} — {money.fmt_cents(int(r['amount_cad_cents']))} ({r['occurred_at']})")
        embed.add_field(name="Recent", value="\n".join(lines), inline=False)
    if int(agg["n"]) == 0:
        embed.description = "No expenses logged in this range yet."
    return embed


# ─── Query: writeoffs ─────────────────────────────────────────────────────────

def query_writeoffs_embed() -> discord.Embed:
    fy = core.fy_start_iso()
    settings = db.get_settings()
    conn = db.get_db()
    try:
        rows = conn.execute(
            """SELECT category, COUNT(*) n,
                      COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst,
                      MAX(occurred_at) last_seen
               FROM expenses WHERE status='active' AND occurred_at>=?
               GROUP BY category
               ORDER BY deductible DESC""",
            (fy,),
        ).fetchall()
        total_d = conn.execute(
            "SELECT COALESCE(SUM(deductible_cad_cents),0) AS t "
            "FROM expenses WHERE status='active' AND occurred_at>=?",
            (fy,),
        ).fetchone()["t"]
    finally:
        conn.close()

    embed = discord.Embed(
        title="📉 Write-offs — fiscal year",
        description=f"From {fy} • Total deductible: **{money.fmt_cents(int(total_d))}**",
        color=0x9B59B6,
    )
    if not rows:
        embed.description += "\n\nNo expenses logged yet."
    else:
        for r in rows:
            spec = resolve_category(r["category"])
            pct = deductible_pct_for(spec, settings)
            stale = ""
            try:
                last_dt = datetime.fromisoformat(r["last_seen"])
                days = (_now_mt().date() - last_dt.date()).days
                if int(r["n"]) >= 2 and days > 40:
                    stale = f"\n  ⚠️ last entry {days}d ago — recurring miss?"
            except Exception:
                pass
            embed.add_field(
                name=f"{r['category']} ({pct:g}% deductible)",
                value=(
                    f"Spent: {money.fmt_cents(int(r['total']))}\n"
                    f"Deductible: **{money.fmt_cents(int(r['deductible']))}**\n"
                    f"Entries: {int(r['n'])}{stale}"
                ),
                inline=True,
            )
    return embed


# ─── Query: dashboard ─────────────────────────────────────────────────────────

def query_dashboard_embed() -> discord.Embed:
    fy = core.fy_start_iso()
    n = _now_mt().date()
    mtd = n.replace(day=1).isoformat()
    settings = db.get_settings()

    conn = db.get_db()
    try:
        ytd_inc = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) set_aside,
                      COUNT(*) n
               FROM income WHERE status='active' AND occurred_at>=?""",
            (fy,),
        ).fetchone()
        mtd_inc = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COUNT(*) n
               FROM income WHERE status='active' AND occurred_at>=?""",
            (mtd,),
        ).fetchone()
        ytd_exp = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst,
                      COUNT(*) n
               FROM expenses WHERE status='active' AND occurred_at>=?""",
            (fy,),
        ).fetchone()
        mtd_exp = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COUNT(*) n
               FROM expenses WHERE status='active' AND occurred_at>=?""",
            (mtd,),
        ).fetchone()
    finally:
        conn.close()

    ytd_taxable = max(0, int(ytd_inc["net"]) - int(ytd_exp["deductible"]))
    ytd_gst_owed = max(0, int(ytd_inc["gst"]) - int(ytd_exp["gst"]))
    mtd_net_position = int(mtd_inc["net"]) - int(mtd_exp["total"])

    embed = discord.Embed(
        title="📊 Dashboard",
        description=f"MTD: {mtd}  •  FYTD: from {fy}",
        color=0x3B82F6,
    )
    embed.add_field(
        name="📅 Month-to-date",
        value=(
            f"**Income**: {money.fmt_cents(int(mtd_inc['gross']))} gross / "
            f"{money.fmt_cents(int(mtd_inc['net']))} net "
            f"({int(mtd_inc['n'])} entries)\n"
            f"**Expenses**: {money.fmt_cents(int(mtd_exp['total']))} "
            f"({int(mtd_exp['n'])} entries)\n"
            f"**Net position**: {money.fmt_cents(mtd_net_position)}"
        ),
        inline=False,
    )
    embed.add_field(
        name="📆 Fiscal year-to-date",
        value=(
            f"**Income**: {money.fmt_cents(int(ytd_inc['gross']))} gross / "
            f"{money.fmt_cents(int(ytd_inc['net']))} net\n"
            f"**Expenses**: {money.fmt_cents(int(ytd_exp['total']))} / "
            f"deductible {money.fmt_cents(int(ytd_exp['deductible']))}\n"
            f"**Taxable income**: {money.fmt_cents(ytd_taxable)}"
        ),
        inline=False,
    )
    embed.add_field(
        name=f"💰 Tax set-aside ({float(settings.get('tax_set_aside_pct', 30)):g}%)",
        value=money.fmt_cents(int(ytd_inc["set_aside"])),
        inline=True,
    )
    embed.add_field(name="🏛️ GST owed CRA",
                    value=money.fmt_cents(ytd_gst_owed), inline=True)
    return embed


# ─── Query: settings ──────────────────────────────────────────────────────────

def query_settings_embed() -> discord.Embed:
    s = db.get_settings()
    embed = discord.Embed(title="⚙️ Settings", color=0x95A5A6)
    embed.add_field(name="Province", value=s.get("province", "?"), inline=True)
    embed.add_field(name="Tax set-aside %", value=f"{float(s.get('tax_set_aside_pct', 0)):g}%", inline=True)
    embed.add_field(name="GST registered", value="Yes" if s.get("gst_registered") else "No", inline=True)
    embed.add_field(name="GST rate", value=f"{float(s.get('gst_rate', 0))*100:g}%", inline=True)

    # Home office — show derived % + sqft if available
    sqft = s.get("home_office_sqft")
    total_sqft = s.get("apartment_total_sqft")
    if sqft and total_sqft:
        derived = float(sqft) / float(total_sqft) * 100
        embed.add_field(name="Home office", value=f"{derived:.1f}% ({sqft}/{total_sqft} sqft)", inline=True)
    elif s.get("home_office_pct"):
        embed.add_field(name="Home office %", value=f"{float(s.get('home_office_pct', 0)):g}%", inline=True)
    else:
        embed.add_field(name="Home office %", value="not set", inline=True)

    embed.add_field(name="Phone work %", value=f"{float(s.get('phone_work_pct', 0)):g}%", inline=True)
    embed.add_field(name="Internet work %", value=f"{float(s.get('internet_work_pct', 0)):g}%", inline=True)
    embed.add_field(name="Fiscal year start month",
                    value=str(int(s.get("fiscal_year_start_month", 1))), inline=True)
    return embed


# ─── Apply setting (called on confirmed set_setting NL intent) ────────────────

VALID_SETTING_KEYS = {
    "tax_set_aside_pct", "home_office_pct", "home_office_sqft",
    "apartment_total_sqft", "phone_work_pct", "internet_work_pct",
    "fiscal_year_start_month", "gst_registered", "gst_rate", "province",
}


def parse_setting_value(key: str, raw: str) -> object:
    """Parse a raw NL value into the right type for the column."""
    raw = (raw or "").strip()
    if key == "province":
        return raw.upper()[:2]
    if key == "gst_registered":
        return 1 if raw.lower() in ("true", "1", "yes", "y") else 0
    if key == "gst_rate":
        v = float(raw.rstrip("%"))
        return v / 100 if v > 1.0 else v
    if key in ("fiscal_year_start_month", "home_office_sqft", "apartment_total_sqft"):
        v = int(float(raw.rstrip("sqft").rstrip("ft").strip()))
        if key == "fiscal_year_start_month" and not (1 <= v <= 12):
            raise ValueError("month must be 1-12")
        if v < 0:
            raise ValueError("must be non-negative")
        return v
    # All other percentages
    return float(raw.rstrip("%"))


def apply_setting(actor: str, key: str, value: object, audit_reason: str) -> dict:
    """Write setting to DB, write audit row, return {key, before, after, derived}."""
    if key not in VALID_SETTING_KEYS:
        raise ValueError(f"unknown setting: {key}")

    before = db.get_settings()
    conn = db.get_db()
    try:
        conn.execute(
            f"UPDATE tax_settings SET {key}=?, updated_at=? WHERE id=1",
            (value, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

        # If sqft pair is now both set, recompute home_office_pct
        if key in ("home_office_sqft", "apartment_total_sqft"):
            row = conn.execute(
                "SELECT home_office_sqft, apartment_total_sqft FROM tax_settings WHERE id=1"
            ).fetchone()
            if row and row["home_office_sqft"] and row["apartment_total_sqft"]:
                pct = float(row["home_office_sqft"]) / float(row["apartment_total_sqft"]) * 100
                conn.execute(
                    "UPDATE tax_settings SET home_office_pct=?, updated_at=? WHERE id=1",
                    (pct, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
    finally:
        conn.close()

    after = db.get_settings()
    db.write_audit(
        actor=actor, action="amend",
        entity_type="tax_settings", entity_id=1, transaction_id=None,
        before={key: before.get(key)},
        after={key: after.get(key)},
        reason=audit_reason,
    )
    return {
        "key": key,
        "before": before.get(key),
        "after": after.get(key),
        "home_office_pct": after.get("home_office_pct"),
    }


def setting_preview_embed(key: str, value: object) -> discord.Embed:
    """Confirmation embed for set_setting NL intents."""
    cur = db.get_settings().get(key)
    embed = discord.Embed(
        title=f"⚙️ Confirm setting change",
        description=f"`{key}` will change from **{cur}** → **{value}**",
        color=0xF1C40F,
    )

    # Hint if this triggers a derived value
    if key in ("home_office_sqft", "apartment_total_sqft"):
        s = db.get_settings()
        sqft = value if key == "home_office_sqft" else s.get("home_office_sqft")
        total = value if key == "apartment_total_sqft" else s.get("apartment_total_sqft")
        if sqft and total:
            try:
                pct = float(sqft) / float(total) * 100
                embed.add_field(
                    name="Will derive home_office_pct",
                    value=f"{pct:.1f}% ({sqft}/{total} sqft)",
                    inline=False,
                )
            except (ValueError, ZeroDivisionError):
                pass
        elif key == "home_office_sqft" and not total:
            embed.add_field(
                name="⚠️ Need apartment total",
                value="I'll save the office sqft, but until you tell me your apartment's total sqft I can't compute the deductible %.",
                inline=False,
            )

    embed.set_footer(text="React ✅ to confirm or ❌ to cancel")
    return embed
