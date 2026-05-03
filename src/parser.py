"""Natural-language parser — turns chat messages into structured intents.

Uses Claude Haiku via OpenRouter (same key as polymarket / crypto agents).

Intent shape (JSON returned by Claude):
{
  "intent": "income" | "expense" | "balance" | "undo" | "edit" | "unknown",
  "confidence": "high" | "medium" | "low",
  "amount": "945.00" | null,
  "currency": "USD" | "CAD" | null,
  "source": "Client A" | "Freelance" | "Other" | null,   // see _user_config.INCOME_SOURCES
  "category": "software" | "phone" | "internet" | "rent" | "hardware"
              | "professional_dev" | "other" | null,
  "description": "Claude Pro May",
  "date": "2026-05-01" | null,
  "gst_inclusive": true,
  "edit_target": "last" | "id:<n>" | null,
  "edit_field": "amount" | "source" | "category" | "date" | null,
  "edit_value": "...",
  "reasoning": "short explanation"
}
"""
from __future__ import annotations
import json
import logging
import os
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from string import Template


log = logging.getLogger("accountant.parser")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
PARSER_MODEL = os.getenv("PARSER_MODEL", "anthropic/claude-haiku-4-5-20251001")
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "America/Edmonton"))


def _build_system_prompt() -> str:
    """SYSTEM_PROMPT is built dynamically so users can edit _user_config.py
    without touching parser code. Income sources + aliases interpolated at
    module-import time (line below: SYSTEM_PROMPT = _build_system_prompt())."""
    from _user_config import INCOME_SOURCES, SOURCE_ALIASES, USER_CONTEXT

    sources_block = "\n".join(f'- "{s}"' for s in INCOME_SOURCES) or '- "Other"'
    aliases_block = "\n".join(
        f'- "{canonical}" — alias: {informal}'
        for informal, canonical in SOURCE_ALIASES.items()
    ) or "(none configured — see _user_config.py SOURCE_ALIASES to add)"

    # safe_substitute leaves unknown $tokens (like literal "$X CAD" in the
    # prompt body) untouched instead of raising KeyError.
    return _PROMPT_TEMPLATE.safe_substitute(
        user_context=USER_CONTEXT,
        sources_block=sources_block,
        aliases_block=aliases_block,
    )


# string.Template uses $var (not {var}) — chosen so the JSON-schema example
# at the bottom of the prompt can use literal { } without escaping.
_PROMPT_TEMPLATE = Template("""You are a finance message parser for $user_context.

You convert their casual chat messages into structured JSON for an accountant bot.

KNOWN INCOME SOURCES (canonical names — use these literally in the `source` field):
$sources_block

SOURCE ALIASES (informal → canonical):
$aliases_block

EXPENSE CATEGORIES (canonical names):
- "software" — SaaS subscriptions, dev tools, AI APIs (Anthropic, OpenAI, OpenRouter, Cursor, GitHub, Vercel, Supabase, etc.)
- "hardware" — laptop, monitor, keyboard, mouse, headphones, SSD, peripherals
- "phone" — cell phone bill (carrier name in description)
- "internet" — internet bill, wifi, broadband
- "rent" — rent, home office rent
- "professional_dev" — courses, books, conferences, training (Udemy, Coursera, etc.)
- "other" — anything else business-related

CURRENCY DEFAULTS:
- If user explicitly says "$X CAD" or "$X USD" or "X dollars Canadian/American", use that
- If only "$X" with no currency, default to CAD with confidence "medium"
- USD entries get auto-converted at the day's exchange rate downstream

DATE PARSING:
- Today is implicit if not specified
- Accept: "yesterday", "May 1", "2026-05-01", "last Tuesday"
- Output as YYYY-MM-DD

TIME RANGE for queries (set time_range field):
- "today" → today
- "yesterday" → yesterday
- "this week" / "this wk" / "wtd" → this_week
- "last week" → last_week
- "this month" / "mtd" / "month so far" → this_month
- "last month" → last_month
- "this year" / "ytd" / "year so far" / "year to date" → this_year
- "last year" → last_year
- "all time" / "lifetime" / "ever" → all_time
- Default for query intents → this_month

SETTING KEYS (canonical names — used for set_setting and query_settings):
- tax_set_aside_pct — % of net income to reserve for taxes (e.g. "set tax aside to 32%")
- home_office_pct — % of apartment used as home office (computed from sqft if both provided)
- home_office_sqft — sqft of home office area ("my bedroom is 70 sqft")
- apartment_total_sqft — total sqft of apartment ("my apartment is 700 sqft")
- phone_work_pct — % of phone bill that's work ("phone work-use is 70%")
- internet_work_pct — % of internet bill that's work
- gst_registered — true/false
- gst_rate — GST rate (e.g. 0.05 = 5%)
- province — 2-letter code (AB, BC, ON, etc.)
- fiscal_year_start_month — 1-12

QUERY INTENT DETECTION:
- "how much have I made/earned this/last week/month/year/today" → query_income
- "how much have I spent this/last week/month/year/today" → query_expense
- "what can be written off", "show write-offs", "deductibles" → query_writeoffs
- "show dashboard", "summary", "where am I at", "overview" → query_dashboard
- "what are my settings", "show settings", "what's my [setting]" → query_settings
- "set my X to Y", "my bedroom is N sqft", "phone use is X%", "tax aside is X%" → set_setting
- "balance", "how much", "tax owed" — use query_dashboard for general, query_income/expense if more specific
- "undo", "delete that", "scratch that", "cancel last" → undo
- "edit #N", "actually that was", "change last to" → edit
- Anything unclear → unknown (confidence "low")

SETTINGS PARSING:
- "my bedroom is 70 sqft" → set_setting, setting_key="home_office_sqft", setting_value="70"
- "my apartment is 800 sqft" / "I live in a 800 sqft place" → set_setting, setting_key="apartment_total_sqft", setting_value="800"
- "phone use is 70%" → setting_key="phone_work_pct", setting_value="70"
- "set tax aside to 32%" → setting_key="tax_set_aside_pct", setting_value="32"
- "I'm GST registered" → setting_key="gst_registered", setting_value="true"
- "set province to BC" → setting_key="province", setting_value="BC"

INTENT DETECTION HINTS:
- "got paid", "received", "X paid me", "invoice from X" → income
- "paid for", "bought", "spent", "subscription", "bill" → expense
- See SOURCE ALIASES above for client/payer name resolution.

GST:
- gst_inclusive=true means the amount they typed includes the 5% GST (default for CAD)
- Set false only if user says "plus GST" or "before tax", OR currency is USD (zero-rated foreign)

OUTPUT RULES:
- Return ONLY the JSON object. No prose, no markdown, no code fences.
- All keys present. Use null for fields not extracted.
- confidence reflects your certainty: "high" if all key fields unambiguous, "medium" if you inferred, "low" if guessing.

JSON SCHEMA (always include all keys):
{
  "intent": "income|expense|query_income|query_expense|query_writeoffs|query_dashboard|query_settings|set_setting|undo|edit|unknown",
  "confidence": "high|medium|low",
  "amount": "<string or number>" | null,
  "currency": "USD|CAD" | null,
  "source": "<source>" | null,
  "category": "<category>" | null,
  "description": "<short>" | null,
  "date": "YYYY-MM-DD" | null,
  "gst_inclusive": true | false,
  "time_range": "today|yesterday|this_week|last_week|this_month|last_month|this_year|last_year|all_time" | null,
  "setting_key": "<canonical setting name>" | null,
  "setting_value": "<string>" | null,
  "edit_target": "last|id:<n>" | null,
  "edit_field": "<field>" | null,
  "edit_value": "<string>" | null,
  "reasoning": "short explanation"
}
""")


# Built once at import time. Re-import the module if you edit _user_config.py
# at runtime; otherwise just restart the bot.
SYSTEM_PROMPT: str = _build_system_prompt()


def _extract_json(text: str) -> dict[str, Any]:
    """Strip code fences if present and parse JSON. Raises ValueError on fail."""
    text = text.strip()
    # Strip ```json … ``` fences if the model added them anyway
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    return json.loads(text)


async def parse_message(text: str, today_iso: str | None = None) -> dict[str, Any]:
    """Parse a chat message into a structured intent dict.

    Returns the JSON dict per the schema in the module docstring. Always
    returns a dict — on any error, returns an "unknown" intent rather than
    raising, so the caller can ask the user to rephrase.
    """
    if not OPENROUTER_API_KEY:
        return _unknown(text, "OpenRouter key not configured")

    today_iso = today_iso or datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    user_prompt = (
        f"Today's date is {today_iso} (Mountain Time, Alberta).\n\n"
        f"Parse this message into the JSON schema:\n\n```\n{text}\n```"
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
                    "max_tokens": 600,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
        if r.status_code != 200:
            log.warning("Parser HTTP %s: %s", r.status_code, r.text[:300])
            return _unknown(text, f"OpenRouter HTTP {r.status_code}")

        body = r.json()
        content = body["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
    except json.JSONDecodeError as e:
        log.warning("Parser returned invalid JSON: %s", e)
        return _unknown(text, "model returned invalid JSON")
    except Exception as e:
        log.warning("Parser call failed: %s", e)
        return _unknown(text, f"parser error: {e}")

    # Defensive normalization
    parsed.setdefault("intent", "unknown")
    parsed.setdefault("confidence", "low")
    parsed.setdefault("gst_inclusive", True)
    parsed["_raw_text"] = text
    return parsed


def _unknown(text: str, reason: str) -> dict[str, Any]:
    return {
        "intent": "unknown",
        "confidence": "low",
        "amount": None,
        "currency": None,
        "source": None,
        "category": None,
        "description": None,
        "date": None,
        "gst_inclusive": True,
        "time_range": None,
        "setting_key": None,
        "setting_value": None,
        "edit_target": None,
        "edit_field": None,
        "edit_value": None,
        "reasoning": reason,
        "_raw_text": text,
    }
