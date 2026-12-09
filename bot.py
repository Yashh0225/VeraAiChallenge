"""Challenge deliverable §7.1: compose(category, merchant, trigger, customer) -> dict.

Thin wrapper around app/composer.py so the judge can import it directly.
"""
from app.composer import compose as _compose


def compose(category: dict, merchant: dict, trigger: dict, customer: dict | None = None) -> dict:
    out = _compose(category, merchant, trigger, customer)
    return {k: out[k] for k in ("body", "cta", "send_as", "suppression_key", "rationale")}
