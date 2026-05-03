"""C4 slash commands — dashboard, writeoffs, year-end report, settings, edit.

All five new commands for Phase 1 finishing touches.
"""
from __future__ import annotations
import io
import json
import os
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import discord
from discord import app_commands

import db
import money
import core
from categories import CATEGORIES, resolve_category, deductible_pct_for


MT_TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


def _now_mt() -> datetime:
    return datetime.now(MT_TZ)


def _month_start_iso() -> str:
    n = _now_mt()
    return n.replace(day=1).strftime("%Y-%m-%d")


def _last_month_range() -> tuple[str, str]:
    """Return (start_iso, end_iso) for the previous calendar month."""
    n = _now_mt()
    first_this = n.replace(day=1)
    last_prev = first_this - timedelta(days=1)
    first_prev = last_prev.replace(day=1)
    return (first_prev.strftime("%Y-%m-%d"), first_this.strftime("%Y-%m-%d"))


# ─── /dashboard — better than /balance ────────────────────────────────────────

@app_commands.command(
    name="dashboard",
    description="Month-to-date + YTD income/expense overview",
)
async def dashboard_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True)

    fy = core.fy_start_iso()
    mtd = _month_start_iso()
    settings = db.get_settings()

    conn = db.get_db()
    try:
        # YTD income
        ytd_inc = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) set_aside,
                      COUNT(*) n
               FROM income WHERE status='active' AND occurred_at>=?""",
            (fy,),
        ).fetchone()
        # MTD income
        mtd_inc = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COUNT(*) n
               FROM income WHERE status='active' AND occurred_at>=?""",
            (mtd,),
        ).fetchone()
        # YTD expenses
        ytd_exp = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst,
                      COUNT(*) n
               FROM expenses WHERE status='active' AND occurred_at>=?""",
            (fy,),
        ).fetchone()
        # MTD expenses
        mtd_exp = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COUNT(*) n
               FROM expenses WHERE status='active' AND occurred_at>=?""",
            (mtd,),
        ).fetchone()
        # Top 5 expenses MTD
        top_mtd = conn.execute(
            """SELECT category, description, amount_cad_cents, occurred_at
               FROM expenses WHERE status='active' AND occurred_at>=?
               ORDER BY amount_cad_cents DESC LIMIT 5""",
            (mtd,),
        ).fetchall()
        # Income breakdown MTD by source
        src_mtd = conn.execute(
            """SELECT source, COALESCE(SUM(net_income_cad_cents),0) net
               FROM income WHERE status='active' AND occurred_at>=?
               GROUP BY source ORDER BY net DESC""",
            (mtd,),
        ).fetchall()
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

    # MTD block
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

    # YTD block
    embed.add_field(
        name="📆 Fiscal year-to-date",
        value=(
            f"**Income**: {money.fmt_cents(int(ytd_inc['gross']))} gross / "
            f"{money.fmt_cents(int(ytd_inc['net']))} net "
            f"({int(ytd_inc['n'])} entries)\n"
            f"**Expenses**: {money.fmt_cents(int(ytd_exp['total']))} / "
            f"deductible {money.fmt_cents(int(ytd_exp['deductible']))} "
            f"({int(ytd_exp['n'])} entries)\n"
            f"**Taxable income**: {money.fmt_cents(ytd_taxable)}"
        ),
        inline=False,
    )

    embed.add_field(
        name=f"💰 Tax set-aside ({float(settings.get('tax_set_aside_pct', 30)):g}%)",
        value=money.fmt_cents(int(ytd_inc["set_aside"])),
        inline=True,
    )
    embed.add_field(
        name="🏛️ GST owed CRA",
        value=money.fmt_cents(ytd_gst_owed),
        inline=True,
    )

    if src_mtd:
        lines = [f"• **{r['source']}** — {money.fmt_cents(int(r['net']))}" for r in src_mtd]
        embed.add_field(name="MTD income by source", value="\n".join(lines), inline=False)

    if top_mtd:
        lines = []
        for r in top_mtd:
            label = (r["description"] or r["category"])[:40]
            lines.append(f"• {label} — {money.fmt_cents(int(r['amount_cad_cents']))} ({r['occurred_at']})")
        embed.add_field(name="🔝 Top expenses MTD", value="\n".join(lines), inline=False)

    embed.set_footer(text="Tax set-aside is an ESTIMATE — real tax depends on bracketed federal+provincial+CPP")
    await interaction.followup.send(embed=embed)


# ─── /writeoffs ───────────────────────────────────────────────────────────────

@app_commands.command(
    name="writeoffs",
    description="Per-category deductible breakdown for the fiscal year",
)
async def writeoffs_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True)

    fy = core.fy_start_iso()
    settings = db.get_settings()

    conn = db.get_db()
    try:
        rows = conn.execute(
            """SELECT category,
                      COUNT(*) n,
                      COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst,
                      MAX(occurred_at) last_seen
               FROM expenses WHERE status='active' AND occurred_at>=?
               GROUP BY category
               ORDER BY deductible DESC""",
            (fy,),
        ).fetchall()
        total_deductible = conn.execute(
            "SELECT COALESCE(SUM(deductible_cad_cents),0) AS t "
            "FROM expenses WHERE status='active' AND occurred_at>=?",
            (fy,),
        ).fetchone()["t"]
    finally:
        conn.close()

    embed = discord.Embed(
        title="📉 Write-offs — fiscal year",
        description=f"From {fy} • Total deductible: **{money.fmt_cents(int(total_deductible))}**",
        color=0x9B59B6,
    )

    if not rows:
        embed.description += "\n\nNo expenses logged yet."
    else:
        for r in rows:
            spec = resolve_category(r["category"])
            pct = deductible_pct_for(spec, settings)
            # Stale / recurring flag — if we've seen 2+ entries in this category
            # and the last_seen is >40 days ago, flag it as possibly missed.
            stale_flag = ""
            try:
                last_dt = datetime.fromisoformat(r["last_seen"])
                days_since = (datetime.now(MT_TZ).date() - last_dt.date()).days
                if int(r["n"]) >= 2 and days_since > 40:
                    stale_flag = f"\n  ⚠️ last entry {days_since}d ago — recurring miss?"
            except Exception:
                pass
            embed.add_field(
                name=f"{r['category']} ({pct:g}% deductible)",
                value=(
                    f"Spent: {money.fmt_cents(int(r['total']))}\n"
                    f"Deductible: **{money.fmt_cents(int(r['deductible']))}**\n"
                    f"GST ITC: {money.fmt_cents(int(r['gst']))}\n"
                    f"Entries: {int(r['n'])}{stale_flag}"
                ),
                inline=True,
            )

    embed.set_footer(text="Deductible % comes from category default × your tax_settings overrides")
    await interaction.followup.send(embed=embed)


# ─── /yearend ─────────────────────────────────────────────────────────────────

def _build_yearend_text(year: int, data: dict) -> str:
    """Return a CRA-friendly plain-text year-end report."""
    lines = []
    lines.append(f"YEAR-END REPORT — {year}")
    lines.append("=" * 60)
    lines.append(f"Generated: {_now_mt().strftime('%Y-%m-%d %H:%M %Z')}")
    lines.append(f"Province: {data['province']}")
    lines.append("")

    # ── Income ─────
    lines.append("INCOME (CAD)")
    lines.append("-" * 60)
    if data["income_by_source"]:
        for src, amt in data["income_by_source"].items():
            lines.append(f"  {src:<30s} {money.fmt_cents(amt):>20s}")
    lines.append(f"  {'TOTAL GROSS INCOME':<30s} {money.fmt_cents(data['gross_income']):>20s}")
    lines.append(f"  {'GST collected (zero out)':<30s} {money.fmt_cents(-data['gst_collected']):>20s}")
    lines.append(f"  {'NET INCOME (T2125 line 8000)':<30s} {money.fmt_cents(data['net_income']):>20s}")
    lines.append("")

    # ── Expenses by category ─────
    lines.append("EXPENSES BY CATEGORY (CAD)")
    lines.append("-" * 60)
    for cat, info in data["expenses_by_category"].items():
        lines.append(
            f"  {cat:<20s} spent {money.fmt_cents(info['total']):>15s} "
            f"deductible {money.fmt_cents(info['deductible']):>15s}"
        )
    lines.append(f"  {'TOTAL DEDUCTIBLE':<30s} {money.fmt_cents(data['total_deductible']):>20s}")
    lines.append("")

    # ── Tax math ─────
    lines.append("TAX SUMMARY (estimate — verify with accountant)")
    lines.append("-" * 60)
    lines.append(f"  Net income                      {money.fmt_cents(data['net_income']):>20s}")
    lines.append(f"  Total deductible                ({money.fmt_cents(data['total_deductible'])})")
    lines.append(f"  TAXABLE INCOME (estimate)       {money.fmt_cents(data['taxable_income']):>20s}")
    lines.append("")
    lines.append(f"  Tax set-aside @ {data['tax_set_aside_pct']:g}% accumulated   {money.fmt_cents(data['tax_set_aside_accumulated']):>20s}")
    lines.append("")

    # ── GST ─────
    lines.append("GST")
    lines.append("-" * 60)
    lines.append(f"  GST collected (CAD sales)       {money.fmt_cents(data['gst_collected']):>20s}")
    lines.append(f"  GST input tax credits (paid)    ({money.fmt_cents(data['gst_paid'])})")
    lines.append(f"  NET GST OWING CRA               {money.fmt_cents(data['gst_owing']):>20s}")
    lines.append("")

    # ── T2125 hint ─────
    lines.append("T2125 LINE-ITEM HINTS")
    lines.append("-" * 60)
    lines.append(f"  Line 8000 (Sales/revenue, net):  {money.fmt_cents(data['net_income'])}")
    lines.append(f"  Line 9270 (Other expenses):      {money.fmt_cents(data['total_deductible'])}")
    lines.append(f"  Line 9946 (Net income before adj): {money.fmt_cents(data['taxable_income'])}")
    lines.append("")
    lines.append("Disclaimer: This is a software estimate, not professional tax advice.")
    lines.append("CPP self-employed contribution (~11.4%) and bracketed federal+provincial")
    lines.append("rates are NOT included in the set-aside calculation. Verify with accountant.")

    return "\n".join(lines)


@app_commands.command(
    name="yearend",
    description="Generate year-end report for your accountant (CRA T2125-friendly)",
)
@app_commands.describe(year="Calendar year to report on. Defaults to current year.")
async def yearend_cmd(
    interaction: discord.Interaction,
    year: Optional[int] = None,
) -> None:
    await interaction.response.defer(thinking=True)

    target_year = year or _now_mt().year
    start = f"{target_year:04d}-01-01"
    end = f"{target_year + 1:04d}-01-01"
    settings = db.get_settings()

    conn = db.get_db()
    try:
        # Income totals + by source
        inc = conn.execute(
            """SELECT COALESCE(SUM(gross_amount_cad_cents),0) gross,
                      COALESCE(SUM(net_income_cad_cents),0) net,
                      COALESCE(SUM(gst_collected_cad_cents),0) gst,
                      COALESCE(SUM(tax_set_aside_cad_cents),0) set_aside
               FROM income WHERE status='active' AND occurred_at>=? AND occurred_at<?""",
            (start, end),
        ).fetchone()
        src_rows = conn.execute(
            """SELECT source, COALESCE(SUM(gross_amount_cad_cents),0) gross
               FROM income WHERE status='active' AND occurred_at>=? AND occurred_at<?
               GROUP BY source ORDER BY gross DESC""",
            (start, end),
        ).fetchall()
        # Expenses by category
        cat_rows = conn.execute(
            """SELECT category,
                      COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst
               FROM expenses WHERE status='active' AND occurred_at>=? AND occurred_at<?
               GROUP BY category ORDER BY deductible DESC""",
            (start, end),
        ).fetchall()
        exp_totals = conn.execute(
            """SELECT COALESCE(SUM(amount_cad_cents),0) total,
                      COALESCE(SUM(deductible_cad_cents),0) deductible,
                      COALESCE(SUM(gst_paid_cad_cents),0) gst
               FROM expenses WHERE status='active' AND occurred_at>=? AND occurred_at<?""",
            (start, end),
        ).fetchone()
    finally:
        conn.close()

    data = {
        "province": settings.get("province", "AB"),
        "tax_set_aside_pct": float(settings.get("tax_set_aside_pct", 30.0)),
        "income_by_source": {r["source"]: int(r["gross"]) for r in src_rows},
        "gross_income": int(inc["gross"]),
        "gst_collected": int(inc["gst"]),
        "net_income": int(inc["net"]),
        "tax_set_aside_accumulated": int(inc["set_aside"]),
        "expenses_by_category": {
            r["category"]: {
                "total": int(r["total"]),
                "deductible": int(r["deductible"]),
                "gst": int(r["gst"]),
            }
            for r in cat_rows
        },
        "total_deductible": int(exp_totals["deductible"]),
        "gst_paid": int(exp_totals["gst"]),
    }
    data["taxable_income"] = max(0, data["net_income"] - data["total_deductible"])
    data["gst_owing"] = max(0, data["gst_collected"] - data["gst_paid"])

    # Embed summary
    embed = discord.Embed(
        title=f"📑 Year-end report — {target_year}",
        color=0x1ABC9C,
    )
    embed.add_field(name="Gross income", value=money.fmt_cents(data["gross_income"]), inline=True)
    embed.add_field(name="Net income (post-GST)", value=money.fmt_cents(data["net_income"]), inline=True)
    embed.add_field(name="Total deductible", value=money.fmt_cents(data["total_deductible"]), inline=True)
    embed.add_field(name="Taxable income (estimate)", value=money.fmt_cents(data["taxable_income"]), inline=True)
    embed.add_field(name="Tax set-aside accumulated", value=money.fmt_cents(data["tax_set_aside_accumulated"]), inline=True)
    embed.add_field(name="GST owing CRA", value=money.fmt_cents(data["gst_owing"]), inline=True)
    embed.set_footer(text="Full report attached as text file ↓ — hand to accountant")

    # Plain-text attachment
    text = _build_yearend_text(target_year, data)
    fbuf = io.BytesIO(text.encode("utf-8"))
    file = discord.File(fbuf, filename=f"yearend_{target_year}.txt")

    await interaction.followup.send(embed=embed, file=file)


# ─── /settings ────────────────────────────────────────────────────────────────

_SETTING_KEYS = [
    "tax_set_aside_pct",
    "home_office_pct",
    "phone_work_pct",
    "internet_work_pct",
    "fiscal_year_start_month",
    "gst_registered",
    "gst_rate",
    "province",
]


async def _settings_key_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    needle = (current or "").lower()
    return [app_commands.Choice(name=k, value=k) for k in _SETTING_KEYS if needle in k][:25]


settings_group = app_commands.Group(
    name="settings",
    description="View or update tax/business settings",
)


@settings_group.command(name="show", description="Show current settings")
async def settings_show(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    s = db.get_settings()
    embed = discord.Embed(title="⚙️ Settings", color=0x95A5A6)
    embed.add_field(name="Province", value=s.get("province", "?"), inline=True)
    embed.add_field(name="Tax set-aside %", value=f"{float(s.get('tax_set_aside_pct', 0)):g}%", inline=True)
    embed.add_field(name="GST registered", value="Yes" if s.get("gst_registered") else "No", inline=True)
    embed.add_field(name="GST rate", value=f"{float(s.get('gst_rate', 0))*100:g}%", inline=True)
    embed.add_field(name="Home office %", value=f"{float(s.get('home_office_pct', 0)):g}%", inline=True)
    embed.add_field(name="Phone work %", value=f"{float(s.get('phone_work_pct', 0)):g}%", inline=True)
    embed.add_field(name="Internet work %", value=f"{float(s.get('internet_work_pct', 0)):g}%", inline=True)
    embed.add_field(name="Fiscal year start month", value=str(int(s.get("fiscal_year_start_month", 1))), inline=True)
    embed.set_footer(text="Use /settings set <key> <value> to update")
    await interaction.followup.send(embed=embed, ephemeral=True)


@settings_group.command(name="set", description="Update a setting value")
@app_commands.describe(
    key="Which setting to update",
    value="New value (number for percentages, true/false for gst_registered, code for province)",
)
@app_commands.autocomplete(key=_settings_key_autocomplete)
async def settings_set(
    interaction: discord.Interaction, key: str, value: str,
) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)

    # Diagnostic: log exactly what came through Discord, byte-for-byte.
    # 70→200 anomaly reported 2026-05-01; this lets us see the raw input.
    import logging as _logging
    _logging.getLogger("accountant").info(
        "settings_set raw: key=%r (type=%s) value=%r (type=%s len=%d)",
        key, type(key).__name__, value, type(value).__name__, len(value or ""),
    )

    if key not in _SETTING_KEYS:
        await interaction.followup.send(
            f"Unknown key `{key}`. Allowed: {', '.join(_SETTING_KEYS)}",
            ephemeral=True,
        )
        return

    # Parse value by key type
    sql_value: object
    raw = value.strip()
    try:
        if key == "province":
            sql_value = raw.upper()[:2]
        elif key == "gst_registered":
            sql_value = 1 if raw.lower() in ("true", "1", "yes", "y") else 0
        elif key == "gst_rate":
            v = float(raw.rstrip("%"))
            if v > 1.0:
                v = v / 100.0
            sql_value = v
        elif key == "fiscal_year_start_month":
            sql_value = int(raw)
            if not (1 <= int(sql_value) <= 12):
                raise ValueError("month must be 1-12")
        else:
            # All other percentages
            v = float(raw.rstrip("%"))
            sql_value = v
    except Exception as e:
        await interaction.followup.send(f"Couldn't parse value `{value}`: {e}", ephemeral=True)
        return

    before = db.get_settings()
    conn = db.get_db()
    try:
        conn.execute(
            f"UPDATE tax_settings SET {key}=?, updated_at=? WHERE id=1",
            (sql_value, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    db.write_audit(
        actor=str(interaction.user.id), action="amend",
        entity_type="tax_settings", entity_id=1, transaction_id=None,
        before={key: before.get(key)}, after={key: sql_value},
        reason=f"slash:/settings set {key}",
    )

    await interaction.followup.send(
        f"✅ {key} → `{sql_value}` (was `{before.get(key)}`)",
        ephemeral=True,
    )


# ─── /edit ────────────────────────────────────────────────────────────────────

_EDIT_KIND_CHOICES = [
    app_commands.Choice(name="income", value="income"),
    app_commands.Choice(name="expense", value="expense"),
]
_EDITABLE_INCOME_FIELDS = {"source", "occurred_at", "notes"}
_EDITABLE_EXPENSE_FIELDS = {"category", "description", "occurred_at", "notes"}


@app_commands.command(
    name="edit",
    description="Amend a logged entry (audit-logged, immutable history preserved)",
)
@app_commands.describe(
    kind="income or expense",
    entry_id="ID of the entry (shown in the receipt embed footer)",
    field="Field to update",
    new_value="New value",
)
@app_commands.choices(kind=_EDIT_KIND_CHOICES)
async def edit_cmd(
    interaction: discord.Interaction,
    kind: app_commands.Choice[str],
    entry_id: int,
    field: str,
    new_value: str,
) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    table = "income" if kind.value == "income" else "expenses"
    allowed = _EDITABLE_INCOME_FIELDS if kind.value == "income" else _EDITABLE_EXPENSE_FIELDS

    field = field.strip()
    if field not in allowed:
        await interaction.followup.send(
            f"Field `{field}` not editable on {kind.value}. Allowed: {', '.join(sorted(allowed))}.\n"
            "For amount/currency edits, use `/undo` and re-log.",
            ephemeral=True,
        )
        return

    conn = db.get_db()
    try:
        row = conn.execute(
            f"SELECT * FROM {table} WHERE id=? AND status='active'", (entry_id,)
        ).fetchone()
        if not row:
            await interaction.followup.send(f"No active {kind.value} with id={entry_id}.", ephemeral=True)
            return
        before = dict(row)

        if field == "occurred_at":
            new_value = core.parse_date(new_value)
        elif field == "category":
            spec = resolve_category(new_value)
            new_value = spec.name

        conn.execute(
            f"UPDATE {table} SET {field}=? WHERE id=?",
            (new_value, entry_id),
        )
        conn.commit()
        after_row = conn.execute(
            f"SELECT * FROM {table} WHERE id=?", (entry_id,)
        ).fetchone()
        after = dict(after_row) if after_row else None
    finally:
        conn.close()

    db.write_audit(
        actor=str(interaction.user.id), action="amend",
        entity_type=kind.value, entity_id=entry_id,
        transaction_id=before.get("transaction_id"),
        before={field: before.get(field)},
        after={field: new_value},
        reason=f"slash:/edit {field}",
    )

    await interaction.followup.send(
        f"✅ {kind.value} #{entry_id} • `{field}` updated `{before.get(field)}` → `{new_value}`",
        ephemeral=True,
    )


# ─── registration ─────────────────────────────────────────────────────────────

# ─── /gmail group (status + unlink) ───────────────────────────────────────────

gmail_group = app_commands.Group(
    name="gmail",
    description="Manage connected Gmail accounts for auto-receipt logging",
)


@gmail_group.command(name="status", description="List connected Gmail accounts")
async def gmail_status_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    import gmail_store
    accounts = gmail_store.list_accounts()
    if not accounts:
        await interaction.followup.send(
            "No Gmail accounts connected. Run the auth helper on your Mac and DM me the refresh tokens.",
            ephemeral=True,
        )
        return
    embed = discord.Embed(title="📧 Connected Gmail accounts", color=0x4285F4)
    for a in accounts:
        last = a.get("last_polled_at") or "never"
        embed.add_field(
            name=a["email"],
            value=f"Last poll: {last}\nConnected: {a['connected_at'][:10]}",
            inline=False,
        )
    await interaction.followup.send(embed=embed, ephemeral=True)


@gmail_group.command(name="unlink", description="Disconnect a Gmail account")
@app_commands.describe(email="Gmail address to disconnect")
async def gmail_unlink_cmd(interaction: discord.Interaction, email: str) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    import gmail_store
    gmail_store.disconnect(email.strip().lower())
    await interaction.followup.send(f"✅ Disconnected {email}", ephemeral=True)


def register(tree: app_commands.CommandTree) -> None:
    tree.add_command(dashboard_cmd)
    tree.add_command(writeoffs_cmd)
    tree.add_command(yearend_cmd)
    tree.add_command(settings_group)
    tree.add_command(edit_cmd)
    tree.add_command(gmail_group)
