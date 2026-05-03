"""Slash commands — thin wrappers over core.record_income / record_expense.

Same DB writes + audit log as the NL flow uses (core.py is the shared layer).
"""
from __future__ import annotations
import os
from typing import Optional

import discord
from discord import app_commands

import db
import money
import core
from categories import CATEGORIES


# Autocomplete options for /income source. Pulled from _user_config.py so
# users edit one place to customize what shows up in Discord.
from _user_config import INCOME_SOURCES as KNOWN_SOURCES


# ─── /income ──────────────────────────────────────────────────────────────────

async def _source_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    needle = (current or "").lower()
    return [
        app_commands.Choice(name=s, value=s)
        for s in KNOWN_SOURCES
        if needle in s.lower()
    ][:25]


@app_commands.command(
    name="income",
    description="Log an income payment (auto USD→CAD + GST split + tax set-aside)",
)
@app_commands.describe(
    amount="Gross amount that hit your bank (e.g. 945 or 1242.50)",
    currency="Currency received",
    source="Income source (autocompletes; free text allowed)",
    date="Date received (YYYY-MM-DD). Defaults to today.",
    gst_inclusive="True if the gross amount already INCLUDES GST you charged. Default true.",
    notes="Optional free-text note (invoice #, etc.)",
)
@app_commands.choices(
    currency=[
        app_commands.Choice(name="USD", value="USD"),
        app_commands.Choice(name="CAD", value="CAD"),
    ],
)
@app_commands.autocomplete(source=_source_autocomplete)
async def income_cmd(
    interaction: discord.Interaction,
    amount: str,
    currency: app_commands.Choice[str],
    source: str,
    date: Optional[str] = None,
    gst_inclusive: bool = True,
    notes: Optional[str] = None,
) -> None:
    await interaction.response.defer(thinking=True)
    try:
        _id, summary = await core.record_income(
            amount=amount,
            currency=currency.value,
            source=source,
            date=date,
            gst_inclusive=gst_inclusive,
            notes=notes,
            actor=str(interaction.user.id),
            audit_reason="slash:/income",
        )
    except ValueError as e:
        await interaction.followup.send(f"Couldn't log: {e}")
        return
    except Exception as e:
        await interaction.followup.send(f"Error: {e}")
        return

    await interaction.followup.send(embed=core.income_summary_embed(summary))


# ─── /expense ─────────────────────────────────────────────────────────────────

async def _category_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    needle = (current or "").lower()
    matches = [
        app_commands.Choice(name=f"{c.name} — {c.description}", value=c.name)
        for c in CATEGORIES
        if needle in c.name or any(needle in a for a in c.aliases)
    ]
    return matches[:25]


@app_commands.command(
    name="expense",
    description="Log a business expense (auto category, GST input credit, deductible %)",
)
@app_commands.describe(
    amount="Amount paid (gross, GST-inclusive)",
    currency="Currency paid",
    category="Expense category (autocompletes)",
    description="What it was for (e.g. 'Claude Max May')",
    date="Date paid (YYYY-MM-DD). Defaults to today.",
    notes="Optional free-text note",
)
@app_commands.choices(
    currency=[
        app_commands.Choice(name="USD", value="USD"),
        app_commands.Choice(name="CAD", value="CAD"),
    ],
)
@app_commands.autocomplete(category=_category_autocomplete)
async def expense_cmd(
    interaction: discord.Interaction,
    amount: str,
    currency: app_commands.Choice[str],
    category: str,
    description: Optional[str] = None,
    date: Optional[str] = None,
    notes: Optional[str] = None,
) -> None:
    await interaction.response.defer(thinking=True)
    try:
        _id, summary = await core.record_expense(
            amount=amount,
            currency=currency.value,
            category=category,
            description=description,
            date=date,
            notes=notes,
            actor=str(interaction.user.id),
            audit_reason="slash:/expense",
        )
    except ValueError as e:
        await interaction.followup.send(f"Couldn't log: {e}")
        return
    except Exception as e:
        await interaction.followup.send(f"Error: {e}")
        return

    await interaction.followup.send(embed=core.expense_summary_embed(summary))


# ─── /undo ────────────────────────────────────────────────────────────────────

@app_commands.command(
    name="undo",
    description="Void the most recent income or expense entry you logged",
)
async def undo_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    actor = str(interaction.user.id)

    conn = db.get_db()
    try:
        last_income = conn.execute(
            "SELECT id, transaction_id, source, gross_amount_cad_cents AS amt, occurred_at, created_at "
            "FROM income WHERE status='active' AND created_by=? "
            "ORDER BY created_at DESC LIMIT 1",
            (actor,),
        ).fetchone()
        last_expense = conn.execute(
            "SELECT id, transaction_id, category, amount_cad_cents AS amt, occurred_at, created_at "
            "FROM expenses WHERE status='active' AND created_by=? "
            "ORDER BY created_at DESC LIMIT 1",
            (actor,),
        ).fetchone()

        winner = None
        if last_income and last_expense:
            winner = ("income", last_income) if last_income["created_at"] > last_expense["created_at"] else ("expense", last_expense)
        elif last_income:
            winner = ("income", last_income)
        elif last_expense:
            winner = ("expense", last_expense)
        else:
            await interaction.followup.send("No recent entries to undo.", ephemeral=True)
            return

        kind, row = winner
        table = "income" if kind == "income" else "expenses"
        conn.execute(f"UPDATE {table} SET status='voided' WHERE id=?", (row["id"],))
        conn.commit()
    finally:
        conn.close()

    db.write_audit(
        actor=actor, action="void", entity_type=kind,
        entity_id=int(row["id"]),
        transaction_id=row["transaction_id"],
        before={"status": "active"}, after={"status": "voided"},
        reason="slash:/undo",
    )

    label = row["source"] if kind == "income" else row["category"]
    await interaction.followup.send(
        f"Voided {kind} #{row['id']} ({label}, {money.fmt_cents(int(row['amt']))} on {row['occurred_at']}).",
        ephemeral=True,
    )


# ─── /balance ─────────────────────────────────────────────────────────────────

@app_commands.command(
    name="balance",
    description="Show running totals for the current fiscal year",
)
async def balance_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True)
    fy_start = core.fy_start_iso()
    settings = db.get_settings()

    conn = db.get_db()
    try:
        inc = conn.execute(
            """
            SELECT COALESCE(SUM(gross_amount_cad_cents), 0) AS gross,
                   COALESCE(SUM(net_income_cad_cents), 0) AS net,
                   COALESCE(SUM(gst_collected_cad_cents), 0) AS gst_coll,
                   COALESCE(SUM(tax_set_aside_cad_cents), 0) AS set_aside,
                   COUNT(*) AS n
            FROM income WHERE status='active' AND occurred_at >= ?
            """,
            (fy_start,),
        ).fetchone()
        exp = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cad_cents), 0) AS total,
                   COALESCE(SUM(deductible_cad_cents), 0) AS deductible,
                   COALESCE(SUM(gst_paid_cad_cents), 0) AS gst_paid,
                   COUNT(*) AS n
            FROM expenses WHERE status='active' AND occurred_at >= ?
            """,
            (fy_start,),
        ).fetchone()
        by_source = conn.execute(
            """
            SELECT source, COALESCE(SUM(net_income_cad_cents), 0) AS net
            FROM income WHERE status='active' AND occurred_at >= ?
            GROUP BY source ORDER BY net DESC
            """,
            (fy_start,),
        ).fetchall()
    finally:
        conn.close()

    net_income = int(inc["net"])
    deductible = int(exp["deductible"])
    taxable = max(0, net_income - deductible)
    gst_owed = max(0, int(inc["gst_coll"]) - int(exp["gst_paid"]))

    embed = discord.Embed(
        title=f"📊 Balance — fiscal year from {fy_start}",
        color=0x3B82F6,
    )
    embed.add_field(name="Income (gross)", value=money.fmt_cents(int(inc["gross"])), inline=True)
    embed.add_field(name="Income (net)",   value=money.fmt_cents(net_income), inline=True)
    embed.add_field(name="Income entries", value=str(int(inc["n"])), inline=True)
    embed.add_field(name="Expenses (total)",     value=money.fmt_cents(int(exp["total"])), inline=True)
    embed.add_field(name="Expenses (deductible)", value=money.fmt_cents(deductible), inline=True)
    embed.add_field(name="Expense entries",      value=str(int(exp["n"])), inline=True)
    embed.add_field(name="Taxable income (net − deductibles)", value=money.fmt_cents(taxable), inline=False)
    embed.add_field(
        name=f"Tax set-aside accumulated ({float(settings.get('tax_set_aside_pct', 30)):g}%)",
        value=money.fmt_cents(int(inc["set_aside"])), inline=True,
    )
    embed.add_field(name="GST owed CRA (collected − ITC)", value=money.fmt_cents(gst_owed), inline=True)
    if by_source:
        lines = [f"• **{r['source']}** — {money.fmt_cents(int(r['net']))}" for r in by_source]
        embed.add_field(name="Net by source", value="\n".join(lines), inline=False)
    embed.set_footer(text="Tax set-aside is an ESTIMATE — real tax depends on bracketed federal+provincial+CPP")

    await interaction.followup.send(embed=embed)


# ─── registration ─────────────────────────────────────────────────────────────

def register(tree: app_commands.CommandTree) -> None:
    tree.add_command(income_cmd)
    tree.add_command(expense_cmd)
    tree.add_command(undo_cmd)
    tree.add_command(balance_cmd)
