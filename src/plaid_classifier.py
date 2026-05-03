"""Routing logic — decide what to do with each new Plaid transaction.

Three buckets:
  silent   → auto-skip (internal transfers, interest, CC bill payments) or
             auto-log via a learned vendor rule
  prefill  → ask Discord with a guessed kind/category — comes from a Gmail
             receipt match (same date ±2d, same amount ±$0.50) or a known
             recurring rule
  ask      → open question — bot can't tell, asks user

EQ Bank quirk: most EQ Card purchases come through with name="Merchant
Transaction" and no merchant_name — completely anonymous. These always go
to ASK unless a Gmail receipt match exists. CHECKING-side transactions
have rich labels and many can be silenced or prefilled.
"""
from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import Callable, Optional, Tuple


log = logging.getLogger("accountant.plaid_classifier")


@dataclass
class ClassifyResult:
    decision: str                       # 'silent' | 'prefill' | 'ask'
    kind: Optional[str] = None          # 'business' | 'personal' | 'transfer' | 'income'
    category: Optional[str] = None      # expense category name (None for income/transfer)
    vendor_name: Optional[str] = None   # canonical/display name
    rule_id: Optional[int] = None       # vendor rule that matched (silent path)
    match_id: Optional[int] = None      # gmail expense row that matched (prefill)
    reason: str = ""                    # human-readable explanation


# Rule = callable(name_lower, amount_cents) → (rule_id, kind, category, vendor_name) | None
VendorRuleLookup = Callable[[str, int], Optional[Tuple[int, str, Optional[str], Optional[str]]]]
# Match = callable(date_iso, abs_amount_cents) → (expense_id, vendor, category) | None
GmailMatchLookup = Callable[[str, int], Optional[Tuple[int, str, Optional[str]]]]


# ─── Pattern detectors ────────────────────────────────────────────────────────
# All pattern lists live in _user_config.py so deployers customize for their
# bank without touching this rule engine. Defaults work for many Canadian
# banks (especially EQ Bank); US/UK users will want to adjust.
from _user_config import (
    INTERNAL_TRANSFER_NAMES as _INTERNAL_TRANSFER_NAMES,
    INTEREST_NAMES as _INTEREST_NAMES,
    BILL_PAY_PATTERNS as _BILL_PAY_PATTERNS,
    ETRANSFER_PATTERNS as _ETRANSFER_PATTERNS,
    DIRECT_DEPOSIT_PATTERNS as _DIRECT_DEPOSIT_PATTERNS,
    ANONYMOUS_MERCHANT_PATTERNS as _ANONYMOUS_EQ_PATTERNS,
)


def _norm_name(tx: dict) -> str:
    return ((tx.get("name") or "") or (tx.get("merchant_name") or "")).strip().lower()


# ─── Main entry point ────────────────────────────────────────────────────────

def classify(tx: dict, *, vendor_rule_lookup: VendorRuleLookup,
             gmail_match_lookup: GmailMatchLookup) -> ClassifyResult:
    """Classify a single transaction. `tx` shape:
        {"name": str, "merchant_name": str, "amount_cents": int, "occurred_at": "YYYY-MM-DD"}
    Plaid convention: amount > 0 = money OUT (expense), amount < 0 = money IN (income/refund).
    """
    name = _norm_name(tx)
    amt_cents = int(round(float(tx.get("amount_cents") or 0)))
    abs_cents = abs(amt_cents)
    is_inflow = amt_cents < 0

    # 1. Hard-coded silent rules (these never need user attention)
    for pat in _INTERNAL_TRANSFER_NAMES:
        if pat in name:
            return ClassifyResult(
                decision="silent", kind="transfer",
                vendor_name="Internal transfer",
                reason=f"matched internal transfer pattern: {pat!r}",
            )
    for pat in _INTEREST_NAMES:
        if pat in name:
            return ClassifyResult(
                decision="silent", kind="personal",
                vendor_name=tx.get("name") or "Interest",
                reason=f"matched interest pattern: {pat!r}",
            )
    for pat in _BILL_PAY_PATTERNS:
        if pat in name:
            return ClassifyResult(
                decision="silent", kind="transfer",
                vendor_name=tx.get("name") or "CC bill payment",
                reason=f"matched CC bill payment pattern: {pat!r}",
            )

    # 2. Learned vendor rule lookup
    try:
        rule = vendor_rule_lookup(name, amt_cents)
    except Exception as e:
        log.warning("vendor_rule_lookup crashed: %s", e)
        rule = None
    if rule is not None:
        rule_id, kind, category, vendor_name = rule
        return ClassifyResult(
            decision="silent", kind=kind, category=category,
            vendor_name=vendor_name, rule_id=rule_id,
            reason=f"matched vendor rule #{rule_id}",
        )

    # 3. Gmail receipt prefill match (outflows only — emails are receipts)
    if not is_inflow:
        try:
            match = gmail_match_lookup(tx.get("occurred_at") or "", abs_cents)
        except Exception as e:
            log.warning("gmail_match_lookup crashed: %s", e)
            match = None
        if match is not None:
            expense_id, vendor, category = match
            return ClassifyResult(
                decision="prefill", kind="business",
                category=category or "other", vendor_name=vendor,
                match_id=expense_id,
                reason=f"matched gmail expense #{expense_id}",
            )

    # 4. Open ask
    is_anon = any(pat in name for pat in _ANONYMOUS_EQ_PATTERNS)
    is_etransfer = any(pat in name for pat in _ETRANSFER_PATTERNS)

    if is_inflow:
        return ClassifyResult(
            decision="ask", kind="income",
            reason="inflow — needs source/category",
        )

    if is_anon:
        reason = "anonymous EQ Card purchase"
    elif is_etransfer:
        reason = "Interac e-Transfer"
    else:
        reason = "first-time merchant"
    return ClassifyResult(
        decision="ask", kind="business",
        reason=reason,
    )
