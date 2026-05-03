"""Plaid-related slash commands.

  /plaid_backfill [days] [max]   — replay skipped backlog transactions as
                                    live asks so the user can categorize the
                                    historical data he wants on the books.
  /plaid_status                  — quick health snapshot per linked Item.
"""
from __future__ import annotations
import logging
import os
from datetime import date, timedelta
from typing import Optional

import discord
from discord import app_commands

import db
import money
import plaid_store
import plaid_sync


log = logging.getLogger("accountant.plaid_commands")

BOT_OWNER_ID = (os.getenv("BOT_OWNER_ID") or "").strip()


def _is_owner(interaction: discord.Interaction) -> bool:
    return BOT_OWNER_ID and str(interaction.user.id) == BOT_OWNER_ID


@app_commands.command(
    name="plaid_backfill",
    description="Replay backlog transactions as asks so you can categorize them",
)
@app_commands.describe(
    days="How many days back to look (default 7, max 90)",
    max_items="Max transactions to surface this run (default 10, max 25)",
)
async def plaid_backfill(
    interaction: discord.Interaction,
    days: app_commands.Range[int, 1, 90] = 7,
    max_items: app_commands.Range[int, 1, 25] = 10,
) -> None:
    if not _is_owner(interaction):
        await interaction.response.send_message(
            "Only the bot owner can run this command.", ephemeral=True,
        )
        return

    cutoff = (date.today() - timedelta(days=days)).isoformat()

    conn = db.get_db()
    try:
        # Include 'expired' so asks that timed out (10-min TTL elapsed
        # before user reacted) can be resurrected — otherwise they're
        # silently lost income/expense data.
        rows = conn.execute(
            """
            SELECT transaction_id, occurred_at, name, amount_cents
            FROM plaid_transactions
            WHERE status = 'skipped'
              AND confidence IN ('backlog', 'backlog_flood', 'too_old', 'expired')
              AND occurred_at >= ?
            ORDER BY occurred_at DESC
            LIMIT ?
            """,
            (cutoff, max_items),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        await interaction.response.send_message(
            f"No backlog transactions found in the last {days} days.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(thinking=True, ephemeral=True)

    counts = {"ask": 0, "prefill": 0, "silent": 0,
              "skipped_too_old": 0, "skipped_backlog": 0,
              "not_found": 0, "error": 0}
    for r in rows:
        try:
            outcome = await plaid_sync.replay_existing(
                interaction.client, r["transaction_id"],
            )
            counts[outcome] = counts.get(outcome, 0) + 1
        except Exception as e:
            log.exception("backfill replay failed for %s: %s",
                          r["transaction_id"][:12], e)
            counts["error"] += 1

    msg = (
        f"📤 Backfill complete — replayed {len(rows)} transaction(s) "
        f"from the last {days} days.\n"
        f"• Posted as asks: **{counts['ask'] + counts['prefill']}**\n"
        f"• Auto-classified silent: **{counts['silent']}**\n"
        + (f"• Errors: {counts['error']}\n" if counts['error'] else "")
        + "\nReply to each ask in #accountant or react ❌ to skip."
    )
    await interaction.followup.send(msg, ephemeral=True)


@app_commands.command(
    name="plaid_status",
    description="Show health snapshot for each linked Plaid Item",
)
async def plaid_status(interaction: discord.Interaction) -> None:
    if not _is_owner(interaction):
        await interaction.response.send_message(
            "Only the bot owner can run this command.", ephemeral=True,
        )
        return

    items = plaid_store.list_items(status="active")
    if not items:
        await interaction.response.send_message(
            "No active Plaid items linked.", ephemeral=True,
        )
        return

    conn = db.get_db()
    try:
        embed = discord.Embed(title="🏦 Plaid items", color=0x3498DB)
        for item in items:
            iid = item["item_id"]
            inst = item.get("institution_id") or "?"
            n_acct = conn.execute(
                "SELECT COUNT(*) c FROM plaid_accounts WHERE item_id=?",
                (iid,),
            ).fetchone()["c"]
            statuses = conn.execute(
                "SELECT status, COUNT(*) c FROM plaid_transactions "
                "WHERE item_id=? GROUP BY status",
                (iid,),
            ).fetchall()
            status_breakdown = ", ".join(f"{s['status']}={s['c']}" for s in statuses) or "(no txs)"

            value = (
                f"institution: `{inst}`\n"
                f"accounts: {n_acct}\n"
                f"txs: {status_breakdown}\n"
                f"last_sync: {item.get('last_synced_at') or '(never)'}\n"
                + (f"⚠️ last_error: `{item['last_error'][:80]}`\n"
                   if item.get('last_error') else "")
            )
            embed.add_field(name=f"`{iid[:18]}…`", value=value, inline=False)
    finally:
        conn.close()

    await interaction.response.send_message(embed=embed, ephemeral=True)


def register(tree: app_commands.CommandTree) -> None:
    tree.add_command(plaid_backfill)
    tree.add_command(plaid_status)
