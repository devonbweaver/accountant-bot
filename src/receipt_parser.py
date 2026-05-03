"""Receipt parser — uses Claude Haiku via OpenRouter to read an email and
extract a structured expense entry.

Returns a dict shaped like the existing nl parser's expense intent (so the
NL flow can reuse the same confirmation embed + record_expense path).

Schema:
{
  "is_receipt": true|false,
  "confidence": "high|medium|low",
  "amount": "20.00",
  "currency": "USD"|"CAD",
  "vendor": "Anthropic",
  "category": "software"|"hardware"|"phone"|"internet"|"rent"|"professional_dev"|"other",
  "description": "Claude Max May subscription",
  "date": "YYYY-MM-DD",
  "reasoning": "..."
}
"""
from __future__ import annotations
import json
import logging
import os
import re
from typing import Any

import httpx


log = logging.getLogger("accountant.receipt_parser")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
PARSER_MODEL = os.getenv("PARSER_MODEL", "anthropic/claude-haiku-4.5")


def _build_system_prompt() -> str:
    from _user_config import USER_CONTEXT
    return _PROMPT_TEMPLATE.replace("__USER_CONTEXT__", USER_CONTEXT)


_PROMPT_TEMPLATE = """You read email receipts for __USER_CONTEXT__.

Your job: classify whether an email is a BUSINESS payment receipt, and if so,
extract structured fields.

THIS IS PHASE 1 — BUSINESS EXPENSES ONLY. Personal purchases must be excluded.

WHAT COUNTS AS A BUSINESS RECEIPT (set is_receipt=true, is_business=true):
- SaaS subscriptions used for work: Anthropic/Claude, OpenAI, OpenRouter,
  Cursor, GitHub, Vercel, Supabase, JetBrains, Linear, Notion (paid)
- Cloud infra: AWS, GCP, DigitalOcean, Linode, Cloudflare, Vercel, Railway
- API usage charges from any of the above
- Business hardware: laptop, monitor, peripherals (typically from Amazon, Apple
  Store, Newegg, manufacturer-direct) — only if clearly work-related (programming
  hardware, dev tools, etc.)
- Phone/internet bills (Rogers, Telus, Bell, Freedom, Fido, Koodo)
- Professional development: Udemy/Coursera/MasterClass courses, technical books,
  conference tickets

WHAT IS NOT A BUSINESS RECEIPT (set is_business=false; we will skip these):
- Personal shopping: jewelry, clothing, food delivery, groceries, restaurants
- Apple Pay purchases that look like consumer goods (rings, watches, retail
  shopping at malls/stores) even if the receipt comes from Apple
- App Store / iCloud / Apple Music personal subscriptions
- Amazon orders that look like consumer products (kitchen, household, gifts)
- Streaming services (Netflix, Spotify, Disney+, etc.)
- Gym memberships
- Personal travel
- Any unclear consumer purchase — when in doubt, mark is_business=false

WHAT IS NOT A RECEIPT AT ALL (set is_receipt=false):
- Marketing emails ("New features available!")
- Account notifications without a charge ("password changed", "new login")
- Refund/cancellation confirmations
- Trial-period reminders that don't include a charge
- Statement summaries (vs. actual charge confirmations)

EXPENSE CATEGORIES (canonical names):
- "software" — Anthropic/Claude, OpenRouter, Cursor, GitHub, Vercel, Supabase, ChatGPT/OpenAI, JetBrains, AWS, GCP, any SaaS, any API service
- "hardware" — laptop, MacBook, monitor, peripherals, electronics retailers
- "phone" — Rogers, Telus, Bell, Freedom, Fido, Koodo bills
- "internet" — internet/wifi/broadband bills
- "rent" — rent, lease payments
- "professional_dev" — Udemy, Coursera, MasterClass, books, conference tickets
- "other" — anything else

CURRENCY:
- Most US SaaS bills in USD (Anthropic, OpenAI, Cursor, GitHub, Vercel)
- Most Canadian services in CAD
- Look for explicit "$X USD" / "$X CAD" / "USD" / "CAD" / currency symbols

DATE: extract the actual charge date if shown in the email, else use the email's Date header (provided in input).

OUTPUT: JSON only, no prose, no fences. All keys present. Use null for fields not extractable.

Schema:
{
  "is_receipt": true|false,
  "is_business": true|false,
  "confidence": "high|medium|low",
  "amount": "<string>" | null,
  "currency": "USD" | "CAD" | null,
  "vendor": "<short name>" | null,
  "category": "software"|"hardware"|"phone"|"internet"|"rent"|"professional_dev"|"other" | null,
  "description": "<one-line summary>",
  "date": "YYYY-MM-DD" | null,
  "reasoning": "<short explanation>"
}
"""


SYSTEM_PROMPT: str = _build_system_prompt()


def _extract_json(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    return json.loads(text)


async def parse_receipt(*, email_from: str, subject: str, snippet: str,
                         body: str, email_date_iso: str) -> dict[str, Any]:
    """Parse an email into a structured receipt dict. Always returns a dict."""
    if not OPENROUTER_API_KEY:
        return _not_receipt("OpenRouter key not configured")

    # Trim body to keep prompt cheap; receipts are usually short
    body = (body or "")[:6000]
    snippet = (snippet or "")[:600]

    user_prompt = (
        f"Email date: {email_date_iso}\n"
        f"From: {email_from}\n"
        f"Subject: {subject}\n\n"
        f"Snippet:\n{snippet}\n\n"
        f"Body:\n{body}\n\n"
        "Extract per the schema."
    )

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(
                f"{OPENROUTER_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": PARSER_MODEL,
                    "temperature": 0.0,
                    "max_tokens": 500,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
        if r.status_code != 200:
            log.warning("Receipt parser HTTP %s: %s", r.status_code, r.text[:300])
            return _not_receipt(f"HTTP {r.status_code}")
        body_json = r.json()
        content = body_json["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
    except json.JSONDecodeError as e:
        log.warning("Receipt parser bad JSON: %s", e)
        return _not_receipt("invalid JSON from model")
    except Exception as e:
        log.warning("Receipt parser error: %s", e)
        return _not_receipt(f"parser error: {e}")

    # Defensive defaults
    parsed.setdefault("is_receipt", False)
    parsed.setdefault("is_business", False)
    parsed.setdefault("confidence", "low")
    return parsed


def _not_receipt(reason: str) -> dict[str, Any]:
    return {
        "is_receipt": False,
        "is_business": False,
        "confidence": "low",
        "amount": None,
        "currency": None,
        "vendor": None,
        "category": None,
        "description": None,
        "date": None,
        "reasoning": reason,
    }
