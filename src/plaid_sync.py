"""Plaid transaction sync engine.

For each active Plaid item:
  1. Drain /transactions/sync starting from the saved cursor
  2. INSERT OR IGNORE each transaction (idempotent on transaction_id)
  3. Newly inserted transactions get classified + routed:
       silent  → mark plaid_transactions.status='skipped' (no Discord ping)
       prefill → post yellow embed in #accountant with prefilled guess
       ask     → post yellow embed asking user to reply
  4. Save the new cursor

Triggered by:
  • Background loop every PLAID_SYNC_INTERVAL_SECS (default 1800 = 30 min)
  • Plaid TRANSACTIONS/SYNC_UPDATES_AVAILABLE webhook (immediate)
  • On-demand via plaid_sync.sync_item(bot, item_id)

Backlog protection: when the cursor is empty (first sync), Plaid returns
ALL historical transactions (potentially hundreds). We classify and store
all of them, but only post Discord asks for transactions in the last 30
days. Older asks are stored as 'skipped' with confidence='too_old' so
the user can backfill them deliberately later via a /backfill command.
"""
from __future__ import annotations
import asyncio
import logging
import os
from datetime import date as date_cls
from typing import Optional

import discord

import core
import db
import plaid_classifier
import plaid_client
import plaid_store
from categories import resolve_category


log = logging.getLogger("accountant.plaid_sync")

SYNC_INTERVAL_SECS = int(os.getenv("PLAID_SYNC_INTERVAL_SECS", "1800"))
ASK_AGE_LIMIT_DAYS = int(os.getenv("PLAID_ASK_AGE_LIMIT_DAYS", "30"))
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))
BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "0") or "0")

# Single in-process lock — multiple triggers (loop + webhook) shouldn't run
# the same sync simultaneously
_SYNC_LOCK = asyncio.Lock()

# Per-item in-flight tracking — a flood of webhooks for the same item shouldn't
# queue unbounded sync_item tasks. If a sync is already in flight or queued
# for an item, drop the new request.
_INFLIGHT_ITEMS: set[str] = set()


# ─── Public API ──────────────────────────────────────────────────────────────

async def sync_all_items(bot: discord.Client) -> dict:
    summary = {"items": 0, "added": 0, "modified": 0, "removed": 0,
               "silent": 0, "prefill": 0, "ask": 0,
               "skipped_too_old": 0, "errors": []}
    async with _SYNC_LOCK:
        for item in plaid_store.list_items(status="active"):
            try:
                r = await _sync_item_unlocked(bot, item)
                summary["items"] += 1
                for k in ("added", "modified", "removed", "silent",
                          "prefill", "ask", "skipped_too_old"):
                    summary[k] += r.get(k, 0)
            except Exception as e:
                log.exception("Sync failed for item %s: %s",
                              item["item_id"][:12], e)
                plaid_store.mark_item_error(item["item_id"], str(e))
                summary["errors"].append(
                    {"item": item["item_id"][:12], "error": str(e)[:200]}
                )
    return summary


async def replay_existing(bot: discord.Client, transaction_id: str) -> str:
    """Re-route a transaction that was previously stored in plaid_transactions
    (typically a 'skipped'/'backlog' row from the first-sync silent backfill).

    Acquires _SYNC_LOCK and adds the item to _INFLIGHT_ITEMS so it can't
    race with the periodic loop or webhook-triggered sync_item — which
    would double-post asks for the same Plaid tx.

    Returns one of: 'silent', 'prefill', 'ask', 'skipped_too_old',
    'skipped_backlog', 'not_found'.
    """
    row = plaid_store.get_transaction(transaction_id)
    if not row:
        return "not_found"
    item_id = row.get("item_id") or ""
    if item_id in _INFLIGHT_ITEMS:
        # Periodic sync or webhook-triggered sync is already touching this
        # item — defer to it rather than racing.
        log.info("replay_existing dedup: item=%s in flight, skipping replay",
                 item_id[:12])
        return "skipped_backlog"

    _INFLIGHT_ITEMS.add(item_id)
    try:
        async with _SYNC_LOCK:
            # Force status='new' so any stale state is wiped
            plaid_store.update_tx_status(transaction_id, "new",
                                         confidence="backfill_replay")
            tx = {
                "transaction_id": transaction_id,
                "name": row.get("name"),
                "merchant_name": row.get("merchant_name"),
                "amount": (row.get("amount_cents") or 0) / 100.0,
                "iso_currency_code": row.get("currency") or "CAD",
                "account_id": row.get("account_id"),
                "date": row.get("occurred_at"),
            }
            return await _route_one(bot, item_id, tx, silent_asks=False)
    finally:
        _INFLIGHT_ITEMS.discard(item_id)


async def sync_item(bot: discord.Client, item_id: str) -> dict:
    """Sync a single item by id. Used by the TRANSACTIONS webhook handler.

    Per-item dedup: if a sync is already in flight for this item, drop this
    request (the in-flight sync will pick up any new transactions anyway).
    """
    if item_id in _INFLIGHT_ITEMS:
        log.info("Plaid sync_item dedup: item=%s already in flight, dropping",
                 item_id[:12])
        return {"deduped": True}
    _INFLIGHT_ITEMS.add(item_id)
    try:
        async with _SYNC_LOCK:
            for item in plaid_store.list_items(status="active"):
                if item["item_id"] == item_id:
                    try:
                        return await _sync_item_unlocked(bot, item)
                    except Exception as e:
                        log.exception("sync_item crashed for %s: %s",
                                      item_id[:12], e)
                        plaid_store.mark_item_error(item_id, str(e))
                        return {"error": str(e)[:200]}
        return {"error": f"item {item_id[:12]} not found or not active"}
    finally:
        _INFLIGHT_ITEMS.discard(item_id)


# ─── Internal sync ───────────────────────────────────────────────────────────

async def _sync_item_unlocked(bot: discord.Client, item: dict) -> dict:
    item_id = item["item_id"]
    access_token = plaid_store.get_item_access_token(item_id)
    if not access_token:
        raise RuntimeError(f"no access_token for item {item_id[:12]}")

    counts = {"added": 0, "modified": 0, "removed": 0,
              "silent": 0, "prefill": 0, "ask": 0,
              "skipped_too_old": 0, "skipped_backlog": 0}
    cursor = item.get("cursor") or ""
    next_cursor = cursor
    # Empty cursor = first sync ever for this item. Plaid returns ALL
    # historical txs (potentially 100s). the user doesn't want to be paged
    # for hundreds of asks on connect — silence asks on first sync, the
    # txs are all recorded so a future /backfill command can replay them.
    is_first_sync = not cursor

    while True:
        # plaid_client.transactions_sync is sync HTTP under the hood — push
        # to a thread so we don't block the bot's asyncio loop
        resp = await asyncio.to_thread(
            plaid_client.transactions_sync, access_token, next_cursor, 100,
        )
        added = resp.get("added") or []
        modified = resp.get("modified") or []
        removed = resp.get("removed") or []
        next_cursor = resp.get("next_cursor") or next_cursor

        for tx in added:
            try:
                inserted = plaid_store.save_transaction(tx, item_id)
                txn_id = tx.get("transaction_id") or ""
                # Re-route stuck rows: a previous sync may have inserted the
                # row but crashed before posting/marking it. Always check
                # status — if still 'new', route it (regardless of whether
                # THIS sync was the inserter).
                existing = plaid_store.get_transaction(txn_id) if txn_id else None
                if not existing or existing.get("status") != "new":
                    continue
                if inserted:
                    counts["added"] += 1
                outcome = await _route_one(bot, item_id, tx,
                                           silent_asks=is_first_sync)
                if outcome in counts:
                    counts[outcome] += 1
            except Exception as e:
                # Per-tx failure must NOT abort the whole drain — that would
                # leave next_cursor unadvanced and force Plaid to re-return
                # the entire backlog on the next sync (O(N²) churn).
                log.exception("Plaid route_one failed for tx=%s: %s",
                              (tx.get("transaction_id") or "?")[:18], e)
                counts["errors"] = counts.get("errors", 0) + 1

        for tx in modified:
            counts["modified"] += 1
            plaid_store.save_transaction(tx, item_id)  # refresh raw_json

        for r in removed:
            counts["removed"] += 1
            txid = r.get("transaction_id", "")
            if txid:
                plaid_store.void_transaction(txid)

        if not resp.get("has_more"):
            break

    plaid_store.update_cursor(item_id, next_cursor)
    log.info(
        "Plaid sync item=%s first=%s added=%d modified=%d removed=%d "
        "silent=%d prefill=%d ask=%d too_old=%d backlog=%d",
        item_id[:12], is_first_sync, counts["added"], counts["modified"],
        counts["removed"], counts["silent"], counts["prefill"],
        counts["ask"], counts["skipped_too_old"], counts["skipped_backlog"],
    )

    # On first sync only, drop a single summary message so the user knows the
    # bot is alive without flooding him with N asks.
    if is_first_sync and (counts["skipped_backlog"] or counts["silent"]):
        try:
            channel_id = ACCOUNTANT_CHANNEL_ID
            if channel_id:
                channel = bot.get_channel(channel_id)
                if channel is None:
                    channel = await bot.fetch_channel(channel_id)
                total_recorded = (counts["silent"] + counts["skipped_backlog"]
                                  + counts["skipped_too_old"])
                await channel.send(
                    f"🏦 **Plaid backfill complete** — silently recorded "
                    f"{total_recorded} historical transactions "
                    f"({counts['silent']} silent rules + "
                    f"{counts['skipped_backlog']} backlog "
                    f"+ {counts['skipped_too_old']} too-old). "
                    f"From now on you'll only get asks for **new** transactions."
                )
        except Exception as e:
            log.warning("Failed to post first-sync summary: %s", e)
    return counts


def _date_iso(value) -> str:
    """Plaid SDK returns dates as datetime.date objects, not strings.
    Normalize to YYYY-MM-DD so downstream code (which expects strings) works."""
    if not value:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    return str(value)


async def _route_one(bot: discord.Client, item_id: str, tx: dict,
                     *, silent_asks: bool = False) -> str:
    """Classify + route a single new transaction. Returns one of:
    'silent', 'prefill', 'ask', 'skipped_too_old', 'skipped_backlog'.

    When silent_asks=True (first-sync backfill mode), classification still
    runs and the row gets recorded with classified_kind/category, but no
    Discord ask is posted — the row goes straight to status='skipped' with
    confidence='backlog'. A future /backfill command can replay these.
    """
    txn_id = tx.get("transaction_id")
    if not txn_id:
        return "silent"

    tx_for_classifier = {
        "name": tx.get("name"),
        "merchant_name": tx.get("merchant_name"),
        "amount_cents": int(round(float(tx.get("amount") or 0) * 100)),
        "occurred_at": _date_iso(tx.get("date")),
    }

    result = plaid_classifier.classify(
        tx_for_classifier,
        vendor_rule_lookup=plaid_store.match_vendor_rule,
        gmail_match_lookup=plaid_store.find_recent_gmail_expense,
    )

    # Silent path — no Discord ping
    if result.decision == "silent":
        plaid_store.update_tx_status(
            txn_id, "skipped",
            classified_kind=result.kind,
            classified_category=result.category,
            confidence="rule",
        )
        return "silent"

    # First-sync backfill: silently record without paging Discord
    if silent_asks:
        plaid_store.update_tx_status(
            txn_id, "skipped",
            classified_kind=result.kind,
            classified_category=result.category,
            confidence="backlog",
        )
        return "skipped_backlog"

    # Backlog protection — too-old asks get recorded as skipped
    days_old = _days_old(_date_iso(tx.get("date")))
    if days_old > ASK_AGE_LIMIT_DAYS:
        plaid_store.update_tx_status(
            txn_id, "skipped",
            classified_kind=result.kind,
            classified_category=result.category,
            confidence="too_old",
        )
        return "skipped_too_old"

    # Need to ask — post embed in #accountant
    accounts_map = {a["account_id"]: a
                    for a in plaid_store.list_accounts(item_id)}
    account = accounts_map.get(tx.get("account_id", ""))
    posted = await _post_ask(bot, item_id, tx, result, account)
    if posted:
        return result.decision  # 'prefill' or 'ask'
    return "silent"


def _days_old(date_iso: str) -> int:
    try:
        d = date_cls.fromisoformat(date_iso)
        return (date_cls.today() - d).days
    except Exception:
        return 0


# ─── Discord ask posting ─────────────────────────────────────────────────────

async def _post_ask(bot: discord.Client, item_id: str, tx: dict,
                    result: plaid_classifier.ClassifyResult,
                    account: Optional[dict]) -> bool:
    if not ACCOUNTANT_CHANNEL_ID:
        log.warning("ACCOUNTANT_CHANNEL_ID not set — can't post Plaid asks")
        return False

    channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException as e:
            log.warning("Cannot fetch #accountant: %s", e)
            return False

    amount_dollars = float(tx.get("amount") or 0)
    abs_amt = abs(amount_dollars)
    is_inflow = amount_dollars < 0
    txn_id = tx.get("transaction_id")
    raw_name = tx.get("name") or "?"
    merchant = tx.get("merchant_name") or ""
    date_iso = _date_iso(tx.get("date"))

    acct_label = "?"
    if account:
        nm = account.get("name") or "?"
        mk = account.get("mask") or "????"
        acct_label = f"{nm} ····{mk}"

    is_anonymous = "merchant transaction" in (raw_name or "").lower()

    # Build the parsed dict that the existing pending_confirmations flow needs
    if is_inflow and result.kind == "income":
        intent = "income"
        parsed = {
            "intent": "income",
            "amount": f"{abs_amt:.2f}",
            "currency": tx.get("iso_currency_code") or "CAD",
            "source": result.vendor_name or merchant or raw_name,
            "date": date_iso,
            "gst_inclusive": True,
            "_raw_text": f"[plaid {acct_label}] {raw_name}",
            "_plaid_tx_id": txn_id,
            "_plaid_account": acct_label,
            "_plaid_anonymous": is_anonymous,
            "reasoning": result.reason,
        }
    else:
        intent = "expense"
        # gst_inclusive defaults True for the typical case (CAD-domestic
        # SaaS/services include 5% GST). For categories the categories
        # module marks gst_exempt (e.g. residential rent), AND for unknown
        # merchant_name with no category match (we don't know if GST was
        # paid), we default to False so we don't fabricate an ITC claim.
        cat_name = result.category or "other"
        cat_spec = resolve_category(cat_name)
        gst_inclusive = (
            not cat_spec.gst_exempt
            and cat_name != "other"
            # Anonymous EQ Card txs have no merchant info — refuse to assume
            # GST was paid; user must edit later if it actually was.
            and not is_anonymous
        )
        parsed = {
            "intent": "expense",
            "amount": f"{abs_amt:.2f}",
            "currency": tx.get("iso_currency_code") or "CAD",
            "category": cat_name,
            "description": result.vendor_name or merchant or raw_name,
            "date": date_iso,
            "gst_inclusive": gst_inclusive,
            "_raw_text": f"[plaid {acct_label}] {raw_name}",
            "_plaid_tx_id": txn_id,
            "_plaid_account": acct_label,
            "_plaid_anonymous": is_anonymous,
            "reasoning": result.reason,
        }

    # Build the embed using existing core builders for consistency
    settings = db.get_settings()
    rate = 1.0
    try:
        import fx
        rate = await fx.resolve_rate(parsed["currency"], date_iso)
    except Exception:
        pass

    if intent == "income":
        embed = core.income_preview_embed(parsed, rate, settings)
    else:
        embed = core.expense_preview_embed(parsed, rate, settings)

    direction = "📥" if is_inflow else "📤"
    if result.decision == "prefill":
        embed.title = (
            f"{direction} Plaid: {parsed.get('description') or parsed.get('source') or 'transaction'}"
        )
        embed.set_author(name=f"{acct_label} • matched Gmail receipt")
        footer = "✅ confirm prefill • ❌ skip (personal/not deductible) • or reply with correction"
    else:
        embed.set_author(name=acct_label)
        if intent == "expense" and is_anonymous:
            embed.title = f"📤 Anonymous merchant —${abs_amt:.2f} — what was this?"
            footer = "Reply with description (e.g. 'chatgpt sub') • ❌ skip if personal"
        elif intent == "income":
            embed.title = f"📥 Got ${abs_amt:.2f} — where from?"
            footer = "Reply with source (e.g. 'invoice from Client A') • ❌ skip if personal"
        else:
            embed.title = f"{direction} Plaid: {raw_name[:80]}"
            footer = "✅ confirm • ❌ skip • or reply with correction"
    embed.set_footer(text=footer)

    user_id = BOT_OWNER_ID or 0
    try:
        msg = await channel.send(embed=embed)
        core.store_pending(
            message_id=msg.id, channel_id=channel.id,
            user_id=user_id, intent=intent,
            parsed=parsed, rate=rate,
        )
        plaid_store.update_tx_status(
            txn_id, "pending",
            classified_kind=result.kind,
            classified_category=result.category,
            confidence="prefill" if result.decision == "prefill" else "ask",
        )
        try:
            await msg.add_reaction("✅")
            await msg.add_reaction("❌")
        except discord.Forbidden:
            pass
        return True
    except discord.HTTPException as e:
        log.warning("Failed to post Plaid ask to #accountant: %s", e)
        return False


# ─── Background loop ─────────────────────────────────────────────────────────

async def run_loop(bot: discord.Client) -> None:
    """Forever loop — sync every active Plaid item every SYNC_INTERVAL_SECS."""
    log.info("Plaid sync loop started — interval=%ss, ask_age_limit=%dd",
             SYNC_INTERVAL_SECS, ASK_AGE_LIMIT_DAYS)
    # Brief settle delay so bot.on_ready finishes its other startup work first
    await asyncio.sleep(15)
    while True:
        try:
            r = await sync_all_items(bot)
            if r["items"] and (r["added"] or r["modified"] or r["removed"]):
                log.info("Plaid sync tick: %s", r)
        except Exception as e:
            log.exception("Sync loop top-level error: %s", e)
        await asyncio.sleep(SYNC_INTERVAL_SECS)
