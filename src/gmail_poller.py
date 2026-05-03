"""Gmail polling background task.

Every POLL_INTERVAL seconds, for each connected Gmail account:
  1. Refresh access token from stored refresh token
  2. List messages newer than last poll, filtered to receipt-like senders
     and keywords
  3. For each unseen message:
     a. Fetch full payload (subject, body, from)
     b. Run receipt_parser
     c. If is_receipt: post a yellow "Confirm expense" embed in #accountant
        with ✅/❌ reactions. Mark as 'pending' in gmail_seen.
     d. Else: mark as 'skip' in gmail_seen.

The reaction handler in nl.py already handles ✅/❌ for any pending entry —
we just need to write the pending row with the right intent shape so it
reuses the existing confirmation flow.
"""
from __future__ import annotations
import asyncio
import base64
import logging
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import discord
import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import core
import db
import gmail_store
import receipt_parser


log = logging.getLogger("accountant.gmail_poller")

POLL_INTERVAL_SECS = int(os.getenv("GMAIL_POLL_INTERVAL_SECS", "900"))   # 15 min
LIST_LIMIT = 30   # how many messages per poll per account
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID"))

# Sender allowlist + subject keywords — defined in _user_config.py so users
# can extend without touching this poller. Apple/Amazon/Stripe/PayPal/Google
# are excluded by default because they're flooded with personal purchases
# (jewelry, app store, retail, etc.). The LLM parser does a second-pass
# is_business check too, but starting from a clean allowlist saves cost.
from _user_config import (
    RECEIPT_SENDER_DOMAINS,
    RECEIPT_KEYWORDS,
)


def _build_query() -> str:
    """Construct a Gmail search query that matches receipt-like mail in the
    last 30 days. Newer-than filter keeps initial backfill bounded."""
    keyword_clause = " OR ".join(f'"{kw}"' for kw in RECEIPT_KEYWORDS)
    sender_clause = " OR ".join(f"from:{d}" for d in RECEIPT_SENDER_DOMAINS)
    return f"newer_than:30d ({sender_clause} OR {keyword_clause})"


def _decode_part(part: dict) -> str:
    """Extract text/plain or text/html body from a single Gmail message part."""
    body = part.get("body", {})
    data = body.get("data")
    if data:
        try:
            return base64.urlsafe_b64decode(data + "===").decode("utf-8", errors="replace")
        except Exception:
            return ""
    parts = part.get("parts") or []
    out = []
    for p in parts:
        out.append(_decode_part(p))
    return "\n".join(out)


def _extract_text(message: dict) -> tuple[str, str, str, str]:
    """Return (from, subject, snippet, body_text)."""
    payload = message.get("payload", {}) or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", []) or []}
    from_addr = headers.get("from", "")
    subject = headers.get("subject", "")
    snippet = message.get("snippet", "") or ""

    # Prefer text/plain part
    body = ""
    parts = payload.get("parts") or []
    if parts:
        plain = next((p for p in parts if p.get("mimeType") == "text/plain"), None)
        if plain:
            body = _decode_part(plain)
        else:
            html = next((p for p in parts if p.get("mimeType") == "text/html"), None)
            if html:
                body = _decode_part(html)
    if not body:
        body = _decode_part(payload)
    return from_addr, subject, snippet, body


def _email_date_iso(message: dict) -> str:
    headers = {h["name"].lower(): h["value"]
               for h in (message.get("payload", {}) or {}).get("headers", []) or []}
    date_hdr = headers.get("date", "")
    if not date_hdr:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        dt = parsedate_to_datetime(date_hdr)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _build_credentials(account: dict) -> Credentials:
    return Credentials(
        token=None,
        refresh_token=account["refresh_token"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=account["client_id"],
        client_secret=account["client_secret"],
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )


async def _post_pending_expense(
    bot: discord.Client, email: str, message_id: str, parsed: dict
) -> Optional[int]:
    """Post a yellow 'Confirm expense' embed in #accountant for a parsed receipt.
    Returns the bot message id if posted, else None.
    """
    channel = bot.get_channel(ACCOUNTANT_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ACCOUNTANT_CHANNEL_ID)
        except discord.HTTPException:
            return None

    settings = db.get_settings()
    # Hand the parsed dict through the existing expense_preview_embed builder.
    # Need to massage shape to match what core.expense_preview_embed expects.
    rate_hint = 1.38 if (parsed.get("currency") or "").upper() == "USD" else 1.0
    try:
        import fx
        rate_hint = await fx.resolve_rate(parsed.get("currency") or "CAD", parsed.get("date"))
    except Exception:
        pass

    preview_input = {
        "intent": "expense",
        "amount": parsed.get("amount") or "0",
        "currency": parsed.get("currency") or "CAD",
        "category": parsed.get("category") or "other",
        "description": parsed.get("description") or parsed.get("vendor") or "",
        "date": parsed.get("date"),
        "gst_inclusive": True,
        "reasoning": parsed.get("reasoning"),
        "_raw_text": f"[email from {email}] {parsed.get('description') or ''}",
    }
    embed = core.expense_preview_embed(preview_input, rate_hint, settings)
    embed.title = f"📧 Confirm expense — {parsed.get('vendor') or 'email receipt'}"
    embed.set_author(name=f"From {email}")

    try:
        msg = await channel.send(embed=embed)
        # Use the existing pending_confirmations infrastructure so reaction
        # handler in nl.py picks it up automatically.
        core.store_pending(
            message_id=msg.id, channel_id=channel.id,
            user_id=int(os.getenv("BOT_OWNER_ID", "0")) or 0,
            intent="expense",
            parsed=preview_input, rate=rate_hint,
        )
        await msg.add_reaction("✅")
        await msg.add_reaction("❌")
        return msg.id
    except Exception as e:
        log.warning("Failed to post pending expense for %s: %s", email, e)
        return None


async def _poll_account(bot: discord.Client, account: dict) -> int:
    """Poll a single Gmail account. Returns # of new pending entries posted."""
    email = account["email"]
    creds = _build_credentials(account)
    try:
        creds.refresh(Request())
    except Exception as e:
        log.warning("Refresh failed for %s: %s", email, e)
        return 0

    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    query = _build_query()

    try:
        resp = service.users().messages().list(
            userId="me", q=query, maxResults=LIST_LIMIT,
        ).execute()
    except HttpError as e:
        log.warning("Gmail list failed for %s: %s", email, e)
        return 0

    messages = resp.get("messages") or []
    posted = 0
    for stub in messages:
        mid = stub["id"]
        if gmail_store.is_seen(email, mid):
            continue
        try:
            msg = service.users().messages().get(
                userId="me", id=mid, format="full",
            ).execute()
        except HttpError as e:
            log.warning("Gmail get failed for %s/%s: %s", email, mid, e)
            continue

        from_addr, subject, snippet, body_text = _extract_text(msg)
        date_iso = _email_date_iso(msg)
        try:
            parsed = await receipt_parser.parse_receipt(
                email_from=from_addr,
                subject=subject,
                snippet=snippet,
                body=body_text,
                email_date_iso=date_iso,
            )
        except Exception as e:
            log.warning("Receipt parser crashed for %s/%s: %s", email, mid, e)
            gmail_store.mark_seen(email, mid, "skip")
            continue

        if not parsed.get("is_receipt"):
            gmail_store.mark_seen(email, mid, "skip")
            continue
        if not parsed.get("is_business"):
            gmail_store.mark_seen(email, mid, "skip")
            log.info("[gmail/%s] skipped personal receipt: %s",
                     email, (subject or "")[:50])
            continue

        # Post pending expense
        pending_msg_id = await _post_pending_expense(bot, email, mid, parsed)
        if pending_msg_id is not None:
            gmail_store.mark_seen(email, mid, "pending", str(pending_msg_id))
            posted += 1
        else:
            gmail_store.mark_seen(email, mid, "skip")

    gmail_store.mark_polled(email)
    return posted


async def poll_loop(bot: discord.Client) -> None:
    """Forever-loop: poll all connected Gmail accounts on the configured cadence."""
    log.info("Gmail poll loop started — interval=%ss", POLL_INTERVAL_SECS)
    while True:
        try:
            accounts = gmail_store.list_accounts()
            if accounts:
                log.info("Polling %d Gmail account(s)…", len(accounts))
                for acct in accounts:
                    try:
                        n = await _poll_account(bot, acct)
                        if n:
                            log.info("[gmail/%s] %d new pending receipt(s)",
                                     acct["email"], n)
                    except Exception as e:
                        log.exception("Poll crash for %s: %s", acct["email"], e)
        except Exception as e:
            log.exception("Poll loop top-level error: %s", e)
        await asyncio.sleep(POLL_INTERVAL_SECS)
