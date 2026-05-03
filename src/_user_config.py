"""=============================================================================
                    👋 EDIT THIS FILE TO MAKE THE BOT YOURS
=============================================================================

This is the single place to customize for your business. Everything else
(database schema, Plaid integration, Discord plumbing, vision pipeline) is
generic and shouldn't need editing for a basic deployment.

What's here:
  • INCOME_SOURCES         — your clients / income streams
  • SOURCE_ALIASES         — short-hand → canonical source name mapping
  • RECEIPT_SENDER_DOMAINS — Gmail addresses that send business receipts
  • RECEIPT_KEYWORDS       — subject-line phrases that look receipt-y
  • CLASSIFIER_PATTERNS    — Plaid transaction names that auto-skip silently
  • USER_CONTEXT           — short bio fed into LLM prompts (geography, role)
  • BOT_DISPLAY_NAME       — shown in Plaid Link UI and Discord ping messages

After you edit, restart the bot. No DB migration needed for these changes.
=============================================================================
"""
from __future__ import annotations


# ─── Income sources ──────────────────────────────────────────────────────────
# Canonical names used in the database + dashboard. Add your clients /
# revenue streams here. The bot will autocomplete these in /income.
INCOME_SOURCES: list[str] = [
    "Client A",
    "Client B",
    "Freelance",
    "Other",
]

# Map informal references → canonical INCOME_SOURCES name. Useful when you
# type "alex" and want it to log as "Acme Corp".
# Keys are lowercased before comparison; values must be in INCOME_SOURCES.
SOURCE_ALIASES: dict[str, str] = {
    # "alex": "Acme Corp",
    # "ss": "Side Studio",
}


# ─── Gmail receipt allowlist ─────────────────────────────────────────────────
# The bot polls Gmail every 15 minutes looking for receipts from these
# senders. Narrow allowlist > wide one — Apple/Amazon/Stripe are excluded
# by default because they're flooded with personal purchases (App Store,
# retail, jewelry, etc.). The LLM parser does a second-pass is_business
# check, but starting from a clean allowlist saves cost.
#
# Add domains for the specific vendors you care about as business expenses.
RECEIPT_SENDER_DOMAINS: tuple[str, ...] = (
    # SaaS / dev tooling
    "anthropic.com", "openai.com", "openrouter.ai",
    "cursor.so", "cursor.com",
    "vercel.com", "supabase.com", "supabase.io",
    "github.com", "githubusercontent.com",
    "jetbrains.com", "linear.app", "notion.so", "notion.com",
    # Cloud infra
    "aws.amazon.com", "cloudflare.com", "linode.com", "digitalocean.com",
    "railway.app",
    # Telcos (examples — adjust for your country)
    # "rogers.com", "telus.com", "bell.ca",
    # Hardware (narrow — usually personal too)
    # "newegg.com", "newegg.ca",
)

# Subject-line keywords that flag a message as receipt-like. Any of these
# matching makes the LLM parse the email; otherwise it's skipped.
RECEIPT_KEYWORDS: tuple[str, ...] = (
    "receipt", "invoice", "your subscription", "payment", "renewed",
    "thanks for your purchase", "order confirmation", "billing",
)


# ─── Plaid classifier patterns ───────────────────────────────────────────────
# Plaid transactions whose `name` field contains any of these substrings
# get auto-skipped without pinging Discord. Defaults are tuned for Canadian
# banks (EQ Bank specifically) — adjust for your bank's transaction labels.
#
# These are LOWERCASED string matches.

# Internal transfers between your own accounts — never an expense
INTERNAL_TRANSFER_NAMES: tuple[str, ...] = (
    "card load", "card unload", "transfer from", "transfer to",
    "transfer from card",
)

# Interest income and similar small auto-postings — usually personal/skip
INTEREST_NAMES: tuple[str, ...] = (
    "interest payout", "interest received", "interest earned",
    "account closed received",
)

# Credit card bill payments from a bank account — classified as transfer
# (the actual deductible expenses come from the CC statement, not the
# bank-side payment line)
BILL_PAY_PATTERNS: tuple[str, ...] = (
    "payment to capital one",
    "payment to mastercard",
    "payment to visa",
    "credit card payment",
)

# E-Transfer patterns — used for nicer ask-message phrasing
ETRANSFER_PATTERNS: tuple[str, ...] = (
    "interac e-transfer",
    "interac etransfer",
    "zelle",      # for US users
    "venmo",
)

# Direct deposit / paycheck patterns — used for nicer ask-message phrasing
DIRECT_DEPOSIT_PATTERNS: tuple[str, ...] = (
    "direct deposit",
    "payroll",
    "paycheck",
)

# Anonymous merchant patterns — banks that strip merchant names on prepaid
# card transactions (EQ Bank in Canada labels everything "Merchant
# Transaction"). Anonymous lines always go to ask, never auto-classify.
ANONYMOUS_MERCHANT_PATTERNS: tuple[str, ...] = (
    "merchant transaction",
)


# ─── LLM context ─────────────────────────────────────────────────────────────
# Short bio that gets prepended to LLM system prompts (parser, receipt
# classifier, CC vision parser). Keep it factual — geography matters for
# tax math (this template assumes Canadian self-employed; non-Canadian users
# need to adjust the GST math in money.py and tax_settings defaults too).
USER_CONTEXT: str = (
    "a Canadian self-employed individual (Alberta, GST-registered)"
)


# ─── Bot identity ────────────────────────────────────────────────────────────
# Shown in the Plaid Link UI when the user connects their bank, and in some
# Discord ping messages.
BOT_DISPLAY_NAME: str = "Personal Accountant"
