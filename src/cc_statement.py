"""Credit-card statement screenshot parser.

For credit cards Plaid can't reach (Capital One Canada is one example —
not in Plaid's CA catalog), the user screenshots a monthly statement and
drops the image in #accountant. The bot:

  1. Detects the image (handled in bot.py on_message)
  2. Sends it to Gemini 2.5 Flash via OpenRouter with a structured prompt
  3. Parses returned JSON into a list of {date, merchant, amount, category,
     is_business}
  4. Posts a bulk-confirm embed — ✅ logs all is_business=true items as
     expenses, ❌ skips all
  5. Dedup: per-line hash (date|merchant|amount_cents) → don't re-log on
     accidental re-upload

Cost: Gemini 2.5 Flash ~$0.075/M input tokens. A statement screenshot
is ~258 tokens (image) + ~500 (prompt) = ~750 in, ~600 out (JSON) → roughly
$0.0001 per statement. Negligible.
"""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import discord
import httpx

import core
import db
import money
from categories import resolve_category, deductible_pct_for


log = logging.getLogger("accountant.cc_statement")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
VISION_MODEL = os.getenv("VISION_MODEL", "google/gemini-2.5-flash")
ACCOUNTANT_CHANNEL_ID = int(os.getenv("ACCOUNTANT_CHANNEL_ID", "0"))
BOT_OWNER_ID = (os.getenv("BOT_OWNER_ID") or "").strip()

# Hard cap on items extracted from one statement so a malicious image
# can't trigger thousands of follow-up Discord posts or DB inserts.
MAX_ITEMS_PER_STATEMENT = 100

# Image size cap — Discord allows up to 25MB, but we don't need that big
# for OCR; cap to keep bandwidth + token cost bounded.
MAX_IMAGE_BYTES = 8 * 1024 * 1024


def _build_system_prompt() -> str:
    from _user_config import USER_CONTEXT
    return _PROMPT_TEMPLATE.replace("__USER_CONTEXT__", USER_CONTEXT)


_PROMPT_TEMPLATE = """You're parsing a credit-card statement screenshot for __USER_CONTEXT__.

Extract EVERY transaction line you can read. Output ONLY valid JSON in this exact shape (no prose, no markdown fences):

{
  "card_last4": "1234" | null,
  "statement_period": "MM/DD/YYYY - MM/DD/YYYY" | null,
  "items": [
    {
      "date": "YYYY-MM-DD",
      "merchant": "string",
      "amount_cad": 12.34,
      "category": "software" | "hardware" | "phone" | "internet" | "rent" | "professional_dev" | "other",
      "is_business": true | false,
      "reasoning": "1 sentence why this category and is_business"
    }
  ]
}

CATEGORY GUIDE:
- software: SaaS / dev tools (Anthropic, OpenAI, OpenRouter, Cursor, GitHub, Vercel, Supabase, JetBrains, Notion, Linear, Figma)
- hardware: Apple Store, Newegg, Best Buy laptop/monitor/peripherals
- phone: Rogers, Telus, Bell, Fido, Koodo, Freedom Mobile
- internet: Shaw, Telus, Bell, Rogers home plans
- rent: home office (rare on a CC)
- professional_dev: courses, books, conferences, training, Udemy, Coursera
- other: any business expense not above

IS_BUSINESS GUIDE:
- TRUE for: SaaS used for work, cloud infra, dev hardware, biz courses, AI APIs, work-trip flights/hotels
- FALSE for: groceries, restaurants (unless client meeting context), gas, retail/clothing, entertainment, gym, bars, personal Apple Music/iCloud, Uber for personal, gambling, alcohol
- If genuinely unsure → FALSE (the user will fix it; safer to under-claim than over-claim deductibles)

Refunds / payments / interest charges: SKIP these entirely (don't include in items).
If image is unreadable or not a CC statement: return {"items": [], "card_last4": null, "statement_period": null}.
"""


SYSTEM_PROMPT: str = _build_system_prompt()


# ─── Schema for dedup ────────────────────────────────────────────────────────

def ensure_schema() -> None:
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cc_statement_lines (
            line_hash TEXT PRIMARY KEY,
            occurred_at TEXT NOT NULL,
            merchant TEXT,
            amount_cad_cents INTEGER NOT NULL,
            expense_id INTEGER,
            logged_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'cc_statement'
        );
        CREATE INDEX IF NOT EXISTS idx_cc_lines_date
            ON cc_statement_lines(occurred_at DESC);
        """
    )
    conn.commit()
    conn.close()


def _line_hash(date_iso: str, merchant: str, amount_cents: int) -> str:
    raw = f"{date_iso}|{(merchant or '').strip().lower()}|{amount_cents}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _is_already_logged(date_iso: str, merchant: str, amount_cents: int) -> bool:
    h = _line_hash(date_iso, merchant, amount_cents)
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM cc_statement_lines WHERE line_hash=?", (h,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _record_logged_line(date_iso: str, merchant: str, amount_cents: int,
                        expense_id: Optional[int]) -> None:
    h = _line_hash(date_iso, merchant, amount_cents)
    conn = db.get_db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO cc_statement_lines "
            "(line_hash, occurred_at, merchant, amount_cad_cents, expense_id, logged_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (h, date_iso, merchant, amount_cents, expense_id,
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


# ─── Vision call ─────────────────────────────────────────────────────────────

async def _parse_image(image_bytes: bytes, mime_type: str) -> dict:
    """Send image to Gemini 2.5 Flash via OpenRouter, return parsed JSON."""
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY missing in env")

    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime_type};base64,{b64}"

    body = {
        "model": VISION_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text",
                 "text": "Parse this Capital One (or any Canadian CC) statement screenshot. Output JSON only."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    }

    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            f"{OPENROUTER_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://accountant-link.itsdevmade.com",
                "X-Title": "Accountant Agent",
            },
            json=body,
        )
        r.raise_for_status()
        resp = r.json()

    try:
        content = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"Bad OpenRouter response shape: {resp}") from e

    # Strip markdown code fences if the model added them
    content = content.strip()
    if content.startswith("```"):
        content = content.split("```", 2)[1]
        if content.startswith("json"):
            content = content[4:]
        content = content.rsplit("```", 1)[0]

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Vision returned non-JSON: {content[:200]}") from e

    items = parsed.get("items") or []
    if not isinstance(items, list):
        raise RuntimeError(f"items not a list: {type(items).__name__}")
    if len(items) > MAX_ITEMS_PER_STATEMENT:
        log.warning("Capped statement items %d → %d", len(items), MAX_ITEMS_PER_STATEMENT)
        items = items[:MAX_ITEMS_PER_STATEMENT]
    parsed["items"] = items
    return parsed


# ─── Bulk-confirm embed + reaction handler ───────────────────────────────────

def _build_embed(parsed: dict, dedup_skipped: int) -> discord.Embed:
    items = parsed.get("items") or []
    biz = [i for i in items if i.get("is_business")]
    personal = [i for i in items if not i.get("is_business")]

    biz_total_cents = sum(money.to_cents(str(i.get("amount_cad") or 0)) for i in biz)
    personal_total_cents = sum(money.to_cents(str(i.get("amount_cad") or 0)) for i in personal)

    settings = db.get_settings()
    deductible_total = 0
    gst_total = 0
    gst_rate = float(settings.get("gst_rate", 0.05))
    for i in biz:
        spec = resolve_category(i.get("category") or "other")
        amt = money.to_cents(str(i.get("amount_cad") or 0))
        if settings.get("gst_registered") and not spec.gst_exempt and amt:
            pre, gst = money.split_gst(amt, gst_rate)
        else:
            pre, gst = amt, 0
        deductible_total += money.pct_of(pre, deductible_pct_for(spec, settings))
        gst_total += gst

    period = parsed.get("statement_period") or "—"
    last4 = parsed.get("card_last4") or "????"

    embed = discord.Embed(
        title=f"💳 CC Statement — ····{last4}",
        color=0xF1C40F,
        description=f"Period: {period}\n**{len(biz)} business** + **{len(personal)} personal** lines"
                    + (f" • _{dedup_skipped} dupes already logged, skipped_" if dedup_skipped else ""),
    )

    # Business preview (up to 15 lines)
    if biz:
        lines = []
        for i in biz[:15]:
            cat = i.get("category") or "other"
            lines.append(f"`{i.get('date','?'):>10}`  ${float(i.get('amount_cad') or 0):>7.2f}  {cat[:8]:<8}  {(i.get('merchant') or '?')[:32]}")
        if len(biz) > 15:
            lines.append(f"… and {len(biz) - 15} more business")
        embed.add_field(
            name=f"🧾 Business — {money.fmt_cents(biz_total_cents, 'CAD')} gross",
            value="```" + "\n".join(lines) + "```",
            inline=False,
        )

    # Personal preview (up to 8 lines)
    if personal:
        lines = []
        for i in personal[:8]:
            lines.append(f"`{i.get('date','?'):>10}`  ${float(i.get('amount_cad') or 0):>7.2f}  {(i.get('merchant') or '?')[:40]}")
        if len(personal) > 8:
            lines.append(f"… and {len(personal) - 8} more personal")
        embed.add_field(
            name=f"🏠 Personal — {money.fmt_cents(personal_total_cents, 'CAD')} (will skip)",
            value="```" + "\n".join(lines) + "```",
            inline=False,
        )

    embed.add_field(
        name="📊 If confirmed",
        value=(f"Logs **{len(biz)}** expense rows totaling "
               f"{money.fmt_cents(biz_total_cents, 'CAD')}\n"
               f"Deductible after GST split: {money.fmt_cents(deductible_total, 'CAD')}\n"
               f"GST input credit: {money.fmt_cents(gst_total, 'CAD')}"),
        inline=False,
    )
    embed.set_footer(text="✅ log all business lines • ❌ skip everything (re-upload to retry)")
    return embed


async def _record_all_business(actor: str, parsed: dict) -> tuple[int, int, int]:
    """Record all is_business=true lines as expenses. Returns
    (logged, skipped_dupe, errors)."""
    logged = 0
    dupe = 0
    errs = 0
    for i in parsed.get("items") or []:
        if not i.get("is_business"):
            continue
        date_iso = i.get("date") or ""
        merchant = (i.get("merchant") or "").strip()
        amt_cad = i.get("amount_cad")
        try:
            amt_cents = money.to_cents(str(amt_cad))
        except Exception:
            errs += 1
            continue
        if amt_cents <= 0:
            continue
        if _is_already_logged(date_iso, merchant, amt_cents):
            dupe += 1
            continue
        try:
            new_id, _ = await core.record_expense(
                amount=str(amt_cad),
                currency="CAD",
                category=i.get("category") or "other",
                description=merchant or "(unknown)",
                date=date_iso or None,
                notes=f"[cc statement] {i.get('reasoning','')}",
                actor=actor,
                audit_reason="cc_statement:bulk_confirm",
            )
            _record_logged_line(date_iso, merchant, amt_cents, new_id)
            logged += 1
        except Exception as e:
            log.exception("Failed to log CC line %s/%s/%s: %s",
                          date_iso, merchant, amt_cad, e)
            errs += 1
    return logged, dupe, errs


# ─── Public entry points ─────────────────────────────────────────────────────

async def handle_image(bot: discord.Client, message: discord.Message,
                       attachment: discord.Attachment) -> None:
    """Download image, parse via Gemini, post bulk-confirm embed."""
    # Only the bot owner can upload statements — these turn into committed
    # expense rows in the user's books, so accepting from anyone in the channel
    # would be a real exposure even though the channel is private.
    if BOT_OWNER_ID and str(message.author.id) != BOT_OWNER_ID:
        log.info("Ignoring CC image from non-owner user=%s", message.author.id)
        return

    if attachment.size > MAX_IMAGE_BYTES:
        await message.reply(
            f"Image too big ({attachment.size // 1024}KB > "
            f"{MAX_IMAGE_BYTES // 1024}KB). Crop or compress first.",
            mention_author=False,
        )
        return

    typing_ctx = message.channel.typing()
    await typing_ctx.__aenter__()
    try:
        try:
            image_bytes = await attachment.read()
        except discord.HTTPException as e:
            await message.reply(f"Couldn't download attachment: {e}",
                                mention_author=False)
            return

        mime = attachment.content_type or "image/png"
        try:
            parsed = await _parse_image(image_bytes, mime)
        except Exception as e:
            log.exception("Vision parse failed: %s", e)
            await message.reply(f"Vision parser failed: {str(e)[:200]}",
                                mention_author=False)
            return
    finally:
        await typing_ctx.__aexit__(None, None, None)

    items = parsed.get("items") or []
    if not items:
        await message.reply(
            "Couldn't extract any transactions from that image. "
            "Make sure it's a CC statement screenshot with visible lines.",
            mention_author=False,
        )
        return

    # Pre-compute dedup count
    dedup_skipped = sum(
        1 for i in items
        if i.get("is_business") and _is_already_logged(
            i.get("date") or "",
            (i.get("merchant") or "").strip(),
            money.to_cents(str(i.get("amount_cad") or 0)) if i.get("amount_cad") else 0,
        )
    )

    embed = _build_embed(parsed, dedup_skipped)
    reply = await message.reply(embed=embed, mention_author=False)
    # Reuse the existing pending_confirmations table — intent='cc_statement'
    # is a new code path picked up by the reaction handler in nl.py.
    core.store_pending(
        message_id=reply.id, channel_id=message.channel.id,
        user_id=message.author.id, intent="cc_statement",
        parsed={"_cc_parsed": parsed},
        rate=1.0,
    )
    try:
        await reply.add_reaction("✅")
        await reply.add_reaction("❌")
    except discord.Forbidden:
        pass


async def confirm_pending(bot: discord.Client, pending: dict,
                          bot_msg: discord.Message, actor: str) -> None:
    """Called from nl.handle_reaction when ✅ on a cc_statement pending."""
    parsed_outer = pending["parsed"]
    parsed = parsed_outer.get("_cc_parsed") or {}
    logged, dupe, errs = await _record_all_business(actor, parsed)
    summary = (
        f"✅ Logged **{logged}** business expense(s) from CC statement"
        + (f" • {dupe} dupes skipped" if dupe else "")
        + (f" • ⚠️ {errs} error(s)" if errs else "")
    )
    try:
        await bot_msg.edit(content=summary, embed=None)
        await bot_msg.clear_reactions()
    except discord.HTTPException:
        pass


async def cancel_pending(bot: discord.Client, pending: dict,
                         bot_msg: discord.Message) -> None:
    """Called from nl.handle_reaction when ❌ on a cc_statement pending."""
    try:
        await bot_msg.edit(content="❌ Skipped this statement.", embed=None)
        await bot_msg.clear_reactions()
    except discord.HTTPException:
        pass
