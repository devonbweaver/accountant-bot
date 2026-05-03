"""Natural-language entry point for the Accountant agent.

Flow:
  1. User sends a message in #accountant (not a slash command).
  2. parser.parse_message() -> structured intent dict.
  3. Bot replies with a preview embed and adds ✅ ❌ reactions.
  4. We store the pending intent in DB keyed by the bot's reply message_id.
  5. User reacts:
     ✅ -> we call core.record_income / record_expense, post final embed.
     ❌ -> we mark pending as cancelled, edit message to acknowledge.
  6. Pending entries auto-expire after 10 minutes (handled lazily in
     handle_reaction by checking created_at).

Plaid extension:
  • If the user REPLIES (Discord reply chain) to one of the bot's pending
    Plaid asks, the reply text overrides the description/source and is
    routed straight to record_expense/income — no extra confirmation step.
  • On ✅/❌/reply for Plaid-sourced pendings, we also update
    plaid_transactions.status and (when the source name is non-anonymous)
    auto-learn a vendor rule so future identical txs route silently.

We never auto-log on first parse — the confirmation step is the safety net
against the LLM mis-reading a casual message.
"""
from __future__ import annotations
import logging
import os
from datetime import datetime, timezone, timedelta

from typing import Optional

import discord

import cc_statement
import core
import db
import fx
import parser as nl_parser
import plaid_store
import queries
from categories import resolve_category


log = logging.getLogger("accountant.nl")

PENDING_TTL_MINUTES = 10
CONFIRM_EMOJI = "✅"
CANCEL_EMOJI = "❌"


def _is_expired(created_at_iso: str) -> bool:
    try:
        ts = datetime.fromisoformat(created_at_iso)
    except Exception:
        return True
    age = datetime.now(timezone.utc) - ts
    return age > timedelta(minutes=PENDING_TTL_MINUTES)


def _safe_learn(*, pattern: str, kind: str, category: Optional[str],
                vendor_name: Optional[str], actor: str, label: str) -> None:
    """Single entry point for vendor rule auto-learning. Catches all errors so
    a learn failure never breaks the user-facing log/confirm flow.
    Extracted to dedupe the 5 near-identical try/except blocks the audit found.
    """
    try:
        plaid_store.learn_vendor_rule(
            pattern_type="name_exact",
            pattern=pattern,
            amount_cents=None,
            kind=kind,
            category=category,
            vendor_name=vendor_name,
            decision="silent",
            created_by=actor,
        )
    except Exception as e:
        log.warning("learn_vendor_rule (%s) failed: %s", label, e)


# ─── Plaid reply helpers ──────────────────────────────────────────────────────

async def _maybe_handle_plaid_reply(bot: discord.Client,
                                    message: discord.Message) -> bool:
    """If `message` is a Discord reply to one of our pending Plaid asks,
    treat the reply text as a description/source override and log it.
    Returns True if handled (caller should stop further parsing), else False.
    """
    ref = getattr(message, "reference", None)
    if not ref or not ref.message_id:
        return False
    pending = core.load_pending(ref.message_id)
    if not pending:
        return False
    parsed = pending["parsed"]
    plaid_tx_id = parsed.get("_plaid_tx_id")
    if not plaid_tx_id:
        return False  # not a Plaid-sourced pending — let normal flow handle

    if _is_expired(pending["created_at"]):
        core.resolve_pending(ref.message_id, "expired")
        try:
            await message.reply(
                "That Plaid ask expired (>10 min). Wait for the next sync or "
                "use /expense / /income to log it manually.",
                mention_author=False,
            )
        except discord.HTTPException:
            pass
        return True

    reply_text = (message.content or "").strip()
    if not reply_text:
        return False  # empty reply, nothing to act on

    intent = pending["intent"]
    actor = str(message.author.id)
    is_anonymous = bool(parsed.get("_plaid_anonymous"))
    raw_label = (parsed.get("_raw_text") or "").lower()
    # The actual Plaid-side name to learn from (e.g. "interac e-transfer sent to mom")
    source_name = ""
    if "[plaid " in raw_label and "] " in raw_label:
        source_name = raw_label.split("] ", 1)[1].strip()

    try:
        if intent == "expense":
            spec = resolve_category(reply_text)
            new_id, summary = await core.record_expense(
                amount=parsed.get("amount"),
                currency=parsed.get("currency") or "CAD",
                category=spec.name,
                description=reply_text,
                date=parsed.get("date"),
                notes=f"{parsed.get('_raw_text','')} :: reply={reply_text}",
                actor=actor,
                audit_reason=f"plaid:reply:{plaid_tx_id[:10]}",
            )
            embed = core.expense_summary_embed(summary)
            plaid_store.update_tx_status(
                plaid_tx_id, "logged", expense_id=new_id,
                classified_kind="business",
                classified_category=spec.name,
                confidence="user_reply",
            )
            # Auto-learn a vendor rule. Guard rails (audit findings):
            #   • Skip anonymous "Merchant Transaction" — pattern has no signal
            #   • Skip when category fell back to 'other' — typo replies like
            #     "spotfy" return spec='other' and would silently mis-categorize
            #     EVERY future occurrence of that merchant. User has to type a
            #     known category alias to teach the rule.
            if (not is_anonymous and source_name
                    and spec.name != "other"):
                _safe_learn(
                    pattern=source_name, kind="business",
                    category=spec.name, vendor_name=reply_text, actor=actor,
                    label="expense reply",
                )

        elif intent == "income":
            new_id, summary = await core.record_income(
                amount=parsed.get("amount"),
                currency=parsed.get("currency") or "CAD",
                source=reply_text,
                date=parsed.get("date"),
                notes=f"{parsed.get('_raw_text','')} :: reply={reply_text}",
                actor=actor,
                audit_reason=f"plaid:reply:{plaid_tx_id[:10]}",
            )
            embed = core.income_summary_embed(summary)
            # NOTE: don't pass expense_id — that column is for expense rows only.
            # Recovery from plaid_tx_id → income row goes through audit_log.
            plaid_store.update_tx_status(
                plaid_tx_id, "logged",
                classified_kind="income",
                confidence="user_reply",
            )
            # Income auto-learn is safer because there's no fallback category
            # ambiguity — but still skip anonymous patterns.
            if not is_anonymous and source_name:
                _safe_learn(
                    pattern=source_name, kind="income", category=None,
                    vendor_name=reply_text, actor=actor,
                    label="income reply",
                )
        else:
            # Unknown intent on a Plaid pending — resolve confirmation, also
            # mark plaid_transactions row as skipped so the next sync doesn't
            # leave it stuck in 'pending' status forever.
            core.resolve_pending(ref.message_id, "cancelled")
            if plaid_tx_id:
                plaid_store.update_tx_status(
                    plaid_tx_id, "skipped",
                    confidence="unknown_intent",
                )
            return True

        core.resolve_pending(ref.message_id, "confirmed")
        await message.reply(embed=embed, mention_author=False)
        # Tidy up the original ask: clear reactions, edit footer hint
        try:
            channel = bot.get_channel(int(pending["channel_id"])) or \
                      await bot.fetch_channel(int(pending["channel_id"]))
            bot_msg = await channel.fetch_message(int(pending["message_id"]))
            await bot_msg.clear_reactions()
        except Exception:
            pass
        return True

    except Exception as e:
        log.exception("Plaid reply handler failed: %s", e)
        try:
            await message.reply(
                "⚠️ Couldn't log that — check VPS logs for detail.",
                mention_author=False,
            )
        except discord.HTTPException:
            pass
        return True


# ─── Main message + reaction handlers ────────────────────────────────────────

async def handle_message(bot: discord.Client, message: discord.Message) -> None:
    """Handle a non-command message in #accountant. Parse + post preview."""
    text = (message.content or "").strip()
    if not text:
        return
    if text.startswith("/"):
        return

    # First: check if this is a reply to a pending Plaid ask
    if await _maybe_handle_plaid_reply(bot, message):
        return

    typing_ctx = message.channel.typing()
    await typing_ctx.__aenter__()
    try:
        parsed = await nl_parser.parse_message(text)
    finally:
        await typing_ctx.__aexit__(None, None, None)

    intent = parsed.get("intent") or "unknown"
    settings = db.get_settings()

    if intent == "income":
        cur = (parsed.get("currency") or "CAD").upper()
        date = core.parse_date(parsed.get("date"))
        rate = await fx.resolve_rate(cur, date)
        embed = core.income_preview_embed(parsed, rate, settings)
        reply = await message.reply(embed=embed, mention_author=False)
        core.store_pending(
            message_id=reply.id, channel_id=message.channel.id,
            user_id=message.author.id, intent="income",
            parsed=parsed, rate=rate,
        )
        try:
            await reply.add_reaction(CONFIRM_EMOJI)
            await reply.add_reaction(CANCEL_EMOJI)
        except discord.Forbidden:
            log.warning("Cannot add reactions — missing perms?")
        return

    if intent == "expense":
        cur = (parsed.get("currency") or "CAD").upper()
        date = core.parse_date(parsed.get("date"))
        rate = await fx.resolve_rate(cur, date)
        embed = core.expense_preview_embed(parsed, rate, settings)
        reply = await message.reply(embed=embed, mention_author=False)
        core.store_pending(
            message_id=reply.id, channel_id=message.channel.id,
            user_id=message.author.id, intent="expense",
            parsed=parsed, rate=rate,
        )
        try:
            await reply.add_reaction(CONFIRM_EMOJI)
            await reply.add_reaction(CANCEL_EMOJI)
        except discord.Forbidden:
            log.warning("Cannot add reactions — missing perms?")
        return

    if intent == "query_income":
        await message.reply(embed=queries.query_income_embed(parsed.get("time_range")),
                            mention_author=False)
        return
    if intent == "query_expense":
        await message.reply(embed=queries.query_expense_embed(parsed.get("time_range")),
                            mention_author=False)
        return
    if intent == "query_writeoffs":
        await message.reply(embed=queries.query_writeoffs_embed(),
                            mention_author=False)
        return
    if intent in ("query_dashboard", "balance"):
        await message.reply(embed=queries.query_dashboard_embed(),
                            mention_author=False)
        return
    if intent == "query_settings":
        await message.reply(embed=queries.query_settings_embed(),
                            mention_author=False)
        return

    if intent == "set_setting":
        key = parsed.get("setting_key")
        raw_value = parsed.get("setting_value")
        if not key or raw_value is None:
            await message.reply(
                "Couldn't tell which setting to change. Try: "
                "'set tax aside to 32%', 'phone use is 70%', or 'apartment is 800 sqft'.",
                mention_author=False,
            )
            return
        try:
            parsed_value = queries.parse_setting_value(key, str(raw_value))
        except Exception as e:
            await message.reply(f"Couldn't parse setting value `{raw_value}`: {e}",
                                mention_author=False)
            return
        embed = queries.setting_preview_embed(key, parsed_value)
        reply = await message.reply(embed=embed, mention_author=False)
        pending_payload = dict(parsed)
        pending_payload["setting_key"] = key
        pending_payload["setting_value"] = parsed_value if not isinstance(parsed_value, (int, float)) else parsed_value
        core.store_pending(
            message_id=reply.id, channel_id=message.channel.id,
            user_id=message.author.id, intent="set_setting",
            parsed=pending_payload, rate=0.0,
        )
        try:
            await reply.add_reaction(CONFIRM_EMOJI)
            await reply.add_reaction(CANCEL_EMOJI)
        except discord.Forbidden:
            log.warning("Cannot add reactions — missing perms?")
        return

    if intent == "undo":
        await message.reply(
            "Use `/undo` to void your most recent entry. (NL undo coming soon.)",
            mention_author=False,
        )
        return

    if intent == "edit":
        await message.reply(
            "For now use `/edit <kind> <id> <field> <value>` to amend a logged entry.",
            mention_author=False,
        )
        return

    hint = parsed.get("reasoning") or "couldn't tell if that was income, expense, or a question"
    await message.reply(
        f"Not sure what to do with that — {hint}.\n"
        "Try: `got paid 900 from Client A`, `bought a software subscription for 20`, "
        "or use a slash command (`/income`, `/expense`, `/balance`).",
        mention_author=False,
    )


async def handle_reaction(
    bot: discord.Client, payload: discord.RawReactionActionEvent
) -> None:
    """Process ✅ / ❌ reactions on bot's pending-confirmation messages."""
    if bot.user is not None and payload.user_id == bot.user.id:
        return
    emoji = str(payload.emoji)
    if emoji not in (CONFIRM_EMOJI, CANCEL_EMOJI):
        return

    pending = core.load_pending(payload.message_id)
    if pending is None:
        return

    # For Plaid-sourced pendings, the original "user_id" stored on the
    # pending is BOT_OWNER_ID (set when posting). We require BOT_OWNER_ID
    # to be set in env AND the reaction author to match it. Fail-closed if
    # BOT_OWNER_ID is missing — never allow arbitrary users to confirm
    # financial entries.
    parsed = pending["parsed"]
    is_plaid = bool(parsed.get("_plaid_tx_id"))
    bot_owner = (os.getenv("BOT_OWNER_ID") or "").strip()
    if is_plaid:
        if not bot_owner:
            log.warning("Plaid reaction received but BOT_OWNER_ID not set — ignoring")
            return
        if str(payload.user_id) != bot_owner:
            return
    else:
        if str(payload.user_id) != pending["user_id"]:
            return

    if _is_expired(pending["created_at"]):
        core.resolve_pending(payload.message_id, "expired")
        if is_plaid and parsed.get("_plaid_tx_id"):
            plaid_store.update_tx_status(
                parsed["_plaid_tx_id"], "skipped",
                confidence="expired",
            )
        return

    channel = bot.get_channel(payload.channel_id) or await bot.fetch_channel(payload.channel_id)
    try:
        bot_msg = await channel.fetch_message(payload.message_id)
    except discord.NotFound:
        core.resolve_pending(payload.message_id, "expired")
        return

    plaid_tx_id = parsed.get("_plaid_tx_id")
    is_anonymous = bool(parsed.get("_plaid_anonymous"))
    raw_label = (parsed.get("_raw_text") or "").lower()
    source_name = ""
    if "[plaid " in raw_label and "] " in raw_label:
        source_name = raw_label.split("] ", 1)[1].strip()

    # CC statement bulk-confirm — its own short-circuit branch.
    # Defense-in-depth: even though cc_statement.handle_image already gates
    # uploads by BOT_OWNER_ID (so user_id should always be the user's), require
    # BOT_OWNER_ID match here too in case any future code path stores a
    # cc_statement pending with a different user_id.
    if pending["intent"] == "cc_statement":
        cc_owner = (os.getenv("BOT_OWNER_ID") or "").strip()
        if not cc_owner:
            log.warning("CC reaction received but BOT_OWNER_ID not set — ignoring")
            return
        if str(payload.user_id) != cc_owner:
            return
        if emoji == CONFIRM_EMOJI:
            try:
                await cc_statement.confirm_pending(
                    bot, pending, bot_msg, str(payload.user_id),
                )
            except Exception as e:
                log.exception("cc_statement confirm failed: %s", e)
            core.resolve_pending(payload.message_id, "confirmed")
        else:
            try:
                await cc_statement.cancel_pending(bot, pending, bot_msg)
            except Exception as e:
                log.exception("cc_statement cancel failed: %s", e)
            core.resolve_pending(payload.message_id, "cancelled")
        return

    if emoji == CANCEL_EMOJI:
        core.resolve_pending(payload.message_id, "cancelled")
        if is_plaid and plaid_tx_id:
            plaid_store.update_tx_status(
                plaid_tx_id, "skipped",
                classified_kind="personal",
                confidence="user_skip",
            )
            # Auto-learn: this named pattern is personal — auto-skip future
            # ones. (Personal-skip rules are safe to auto-learn even on
            # 'other' category since there's no category written anyway.)
            if not is_anonymous and source_name:
                _safe_learn(
                    pattern=source_name, kind="personal", category=None,
                    vendor_name=None, actor=str(payload.user_id),
                    label="user skip",
                )
        try:
            await bot_msg.edit(content="❌ Skipped.", embed=None)
            await bot_msg.clear_reactions()
        except discord.HTTPException:
            pass
        return

    # ✅ — execute the pending intent
    intent = pending["intent"]
    actor = pending["user_id"]

    try:
        if intent == "income":
            new_id, summary = await core.record_income(
                amount=parsed.get("amount"),
                currency=parsed.get("currency") or "CAD",
                source=parsed.get("source") or "Other",
                date=parsed.get("date"),
                gst_inclusive=bool(parsed.get("gst_inclusive", True)),
                notes=parsed.get("_raw_text") or parsed.get("description") or None,
                actor=actor,
                audit_reason="plaid:confirmed" if is_plaid else "nl:confirmed",
            )
            core.resolve_pending(payload.message_id, "confirmed")
            embed = core.income_summary_embed(summary)
            await bot_msg.edit(embed=embed)
            try:
                await bot_msg.clear_reactions()
            except discord.HTTPException:
                pass
            if is_plaid and plaid_tx_id:
                # NOTE: don't pass expense_id for income rows — recovery
                # from plaid_tx_id → income row goes via audit_log.
                plaid_store.update_tx_status(
                    plaid_tx_id, "logged",
                    classified_kind="income",
                    confidence="user_confirm",
                )
                if not is_anonymous and source_name:
                    _safe_learn(
                        pattern=source_name, kind="income", category=None,
                        vendor_name=parsed.get("source") or None,
                        actor=actor, label="income confirm",
                    )
            return

        if intent == "expense":
            new_id, summary = await core.record_expense(
                amount=parsed.get("amount"),
                currency=parsed.get("currency") or "CAD",
                category=parsed.get("category") or "other",
                description=parsed.get("description"),
                date=parsed.get("date"),
                notes=parsed.get("_raw_text") or parsed.get("description"),
                actor=actor,
                audit_reason="plaid:confirmed" if is_plaid else "nl:confirmed",
            )
            core.resolve_pending(payload.message_id, "confirmed")
            embed = core.expense_summary_embed(summary)
            await bot_msg.edit(embed=embed)
            try:
                await bot_msg.clear_reactions()
            except discord.HTTPException:
                pass
            if is_plaid and plaid_tx_id:
                cat_for_log = parsed.get("category") or "other"
                plaid_store.update_tx_status(
                    plaid_tx_id, "logged", expense_id=new_id,
                    classified_kind="business",
                    classified_category=cat_for_log,
                    confidence="user_confirm",
                )
                # Same non-fallback guard as the reply path — don't burn
                # a permanent silent rule when the category is the generic
                # 'other' bucket.
                if (not is_anonymous and source_name
                        and cat_for_log != "other"):
                    _safe_learn(
                        pattern=source_name, kind="business",
                        category=cat_for_log,
                        vendor_name=parsed.get("description") or None,
                        actor=actor, label="expense confirm",
                    )
            return

        if intent == "set_setting":
            result = queries.apply_setting(
                actor=actor,
                key=parsed["setting_key"],
                value=parsed["setting_value"],
                audit_reason="nl:set_setting:confirmed",
            )
            core.resolve_pending(payload.message_id, "confirmed")
            done = discord.Embed(
                title="⚙️ Setting updated",
                description=f"`{result['key']}` changed from **{result['before']}** → **{result['after']}**",
                color=0x2ECC71,
            )
            if result.get("home_office_pct") and parsed["setting_key"] in ("home_office_sqft", "apartment_total_sqft"):
                done.add_field(
                    name="Derived home_office_pct",
                    value=f"{float(result['home_office_pct']):.2f}%",
                    inline=False,
                )
            await bot_msg.edit(embed=done)
            try:
                await bot_msg.clear_reactions()
            except discord.HTTPException:
                pass
            return

        core.resolve_pending(payload.message_id, "cancelled")
    except Exception as e:
        log.exception("Confirmation execution failed: %s", e)
        core.resolve_pending(payload.message_id, "error")
        try:
            await bot_msg.edit(content=f"⚠️ Error logging: {e}", embed=None)
        except discord.HTTPException:
            pass
