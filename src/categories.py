"""Expense category config — deductible % per category for self-employed CRA filing.

The deductible_pct here is the DEFAULT — actual deductibility for partial-use
items (phone, internet, home office) is overridden by tax_settings if those
percentages are configured.

GST treatment per category:
  - 'rent': GST-exempt (residential) — never apply ITC
  - all others: assume GST-taxable when you paid GST on it
"""
from __future__ import annotations
from typing import NamedTuple


class CategorySpec(NamedTuple):
    name: str
    aliases: tuple[str, ...]
    default_deductible_pct: float
    gst_exempt: bool
    description: str


# Order matters — first alias match wins
CATEGORIES: list[CategorySpec] = [
    CategorySpec(
        name="software",
        aliases=("software", "subscription", "saas", "claude", "claude max",
                 "claude pro", "openrouter", "cursor", "github", "vercel",
                 "supabase", "openai", "chatgpt"),
        default_deductible_pct=100.0,
        gst_exempt=False,
        description="Software & API subscriptions (100% deductible)",
    ),
    CategorySpec(
        name="phone",
        aliases=("phone", "cell", "cellular", "mobile", "rogers", "telus",
                 "bell", "freedom", "fido", "koodo"),
        default_deductible_pct=50.0,    # overridden by tax_settings.phone_work_pct
        gst_exempt=False,
        description="Phone bill (work-use percentage)",
    ),
    CategorySpec(
        name="internet",
        aliases=("internet", "wifi", "broadband"),
        default_deductible_pct=50.0,    # overridden by tax_settings.internet_work_pct
        gst_exempt=False,
        description="Home internet (work-use percentage)",
    ),
    CategorySpec(
        name="rent",
        aliases=("rent", "home office", "office rent"),
        default_deductible_pct=15.0,    # overridden by tax_settings.home_office_pct
        gst_exempt=True,                # residential rent is GST-exempt
        description="Home office rent (sq ft percentage)",
    ),
    CategorySpec(
        name="hardware",
        aliases=("hardware", "laptop", "macbook", "computer", "monitor",
                 "keyboard", "mouse", "headphones", "ssd", "hard drive",
                 "peripheral"),
        default_deductible_pct=100.0,
        gst_exempt=False,
        description="Hardware & equipment (laptop, peripherals)",
    ),
    CategorySpec(
        name="professional_dev",
        aliases=("course", "book", "education", "training", "conference",
                 "workshop", "udemy", "coursera"),
        default_deductible_pct=100.0,
        gst_exempt=False,
        description="Professional development",
    ),
    CategorySpec(
        name="other",
        aliases=("other", "misc", "miscellaneous"),
        default_deductible_pct=100.0,
        gst_exempt=False,
        description="Other business expenses",
    ),
]


CATEGORY_NAMES = [c.name for c in CATEGORIES]
_BY_NAME = {c.name: c for c in CATEGORIES}


def resolve_category(name_or_alias: str) -> CategorySpec:
    """Return the CategorySpec for a given name or alias. Falls back to 'other'."""
    needle = (name_or_alias or "").strip().lower()
    if not needle:
        return _BY_NAME["other"]
    for cat in CATEGORIES:
        if needle == cat.name:
            return cat
        if any(needle == alias or needle in alias for alias in cat.aliases):
            return cat
    return _BY_NAME["other"]


def deductible_pct_for(cat: CategorySpec, settings: dict) -> float:
    """Return the actual deductible % for this category, applying any
    user-configured partial-use overrides from tax_settings."""
    if cat.name == "phone" and settings.get("phone_work_pct"):
        return float(settings["phone_work_pct"])
    if cat.name == "internet" and settings.get("internet_work_pct"):
        return float(settings["internet_work_pct"])
    if cat.name == "rent" and settings.get("home_office_pct"):
        return float(settings["home_office_pct"])
    return cat.default_deductible_pct
