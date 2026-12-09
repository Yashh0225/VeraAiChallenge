"""Phase 3: pick the facts with plain code (no AI here).

Why? An LLM that is asked "write a message about this merchant" will happily
invent numbers. The judge punishes made-up facts. So code decides WHAT to say
(the real numbers, the offer, the reason to act now), and the LLM only decides
HOW to say it.

The real data schema comes from the starter kit. This module is written to be
forgiving: it searches nested dictionaries for common key names, so small
schema differences do not break it.
"""
from typing import Any, Dict, Iterable, List, Optional

# ---------- small helpers to dig values out of unknown nested JSON ----------

def dig(d: Any, *keys: str, default: Any = None) -> Any:
    """Return the first value found for any of `keys`, searching nested dicts."""
    if not isinstance(d, dict):
        return default
    lowered = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in lowered and lowered[k.lower()] not in (None, "", [], {}):
            return lowered[k.lower()]
    for v in d.values():
        if isinstance(v, dict):
            found = dig(v, *keys, default=None)
            if found not in (None, "", [], {}):
                return found
    return default


def as_list(x: Any) -> List[Any]:
    if x is None:
        return []
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        return list(x.values())
    return [x]


def fmt_num(v: Any) -> str:
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        return f"{v:.1f}".rstrip("0").rstrip(".") if abs(v) < 1000 else f"{v:,.0f}"
    if isinstance(v, int):
        return f"{v:,}" if abs(v) >= 10000 else str(v)
    return str(v)


ACRONYMS = {"ctr": "CTR", "gmv": "GMV", "aov": "AOV", "roi": "ROI", "30d": "(30d)", "7d": "(7d)"}


def pretty_key(k: str) -> str:
    words = str(k).replace(".", " ").replace("_", " ").split()
    return " ".join(ACRONYMS.get(w.lower(), w) for w in words)

# ---------- category voice: how each business type should sound ----------

CATEGORY_VOICE = {
    "dentist": "clinical, calm and trustworthy. Talk about patients, recalls, hygiene, appointments. No hype, no emojis.",
    "salon": "warm and visual. Talk about looks, styles, bridal/festive bookings, before-after. One emoji is fine.",
    "restaurant": "timely and appetising. Talk about covers, orders, peak hours, dishes, weekends and festivals.",
    "gym": "energetic and goal-driven. Talk about members, renewals, trial passes, batches, streaks.",
    "pharmac": "utility-first and precise. Talk about refills, stock, delivery time, chronic-care customers. No hype.",
}


def category_slug(category: Dict[str, Any], merchant: Dict[str, Any]) -> str:
    raw = (dig(category, "slug", "category_id", "id", "name", "category")
           or dig(merchant, "category", "category_id", "vertical") or "")
    return str(raw).lower()


def category_voice(slug: str, category: Dict[str, Any]) -> str:
    given = dig(category, "voice", "tone", "voice_guidelines", "style")
    for key, voice in CATEGORY_VOICE.items():
        if key in slug:
            return f"{voice} {given}" if isinstance(given, str) else voice
    return given if isinstance(given, str) else "friendly, short and practical."

# ---------- the main job: build a fact sheet ----------

def merchant_name(merchant: Dict[str, Any]) -> str:
    return str(dig(merchant, "owner_name", "contact_name", "display_name", "name",
                   "business_name", default="there"))


def business_name(merchant: Dict[str, Any]) -> Optional[str]:
    v = dig(merchant, "business_name", "store_name", "name")
    return str(v) if v else None


def offers_of(merchant: Dict[str, Any]) -> List[str]:
    out = []
    for o in as_list(dig(merchant, "offers", "offer_catalog", "catalog", "deals")):
        if isinstance(o, dict):
            title = dig(o, "title", "name", "label", "description")
            price = dig(o, "price", "offer_price", "amount")
            if title and price is not None:
                p = str(price)
                out.append(f"{title} @ ₹{p}" if p.replace(".", "").isdigit() else f"{title} @ {p}")
            elif title:
                out.append(str(title))
        elif isinstance(o, str):
            out.append(o)
    return out[:3]


def numeric_items(d: Any, prefix: str = "") -> Iterable[tuple]:
    if isinstance(d, dict):
        for k, v in d.items():
            name = f"{prefix}{k}"
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                yield name, v
            elif isinstance(v, dict):
                yield from numeric_items(v, prefix=f"{name}.")


def performance_facts(merchant: Dict[str, Any], category: Dict[str, Any]) -> List[str]:
    perf = dig(merchant, "performance", "metrics", "stats") or {}
    bench = dig(category, "peer_benchmarks", "benchmarks", "peer_median", "peer_stats") or {}
    facts = []
    for key, val in numeric_items(perf):
        leaf = key.split(".")[-1]
        peer = dig(bench, leaf) if isinstance(bench, dict) else None
        unit = "%" if any(t in leaf.lower() for t in ("ctr", "rate", "pct", "percent", "conversion")) else ""
        if isinstance(peer, (int, float)) and not isinstance(peer, bool):
            facts.append(f"{pretty_key(key)}: {fmt_num(val)}{unit} vs peer median {fmt_num(peer)}{unit}")
        else:
            facts.append(f"{pretty_key(key)}: {fmt_num(val)}{unit}")
    return facts[:8]


def trigger_facts(trigger: Dict[str, Any]) -> List[str]:
    facts = []
    skip = {"merchant_id", "customer_id", "id", "trigger_id", "scope", "version"}
    payload = dig(trigger, "payload", "data", "details") or trigger
    for k, v in (payload.items() if isinstance(payload, dict) else []):
        if k in skip:
            continue
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and len(str(v)) < 160:
            facts.append(f"{pretty_key(k)}: {fmt_num(v)}")
        elif isinstance(v, list) and v and all(isinstance(i, str) for i in v):
            facts.append(f"{pretty_key(k)}: {', '.join(v[:3])}")
    return facts[:8]


def trigger_kind(trigger: Dict[str, Any], trigger_id: str = "") -> str:
    return str(dig(trigger, "kind", "type", "trigger_type", "name", default=trigger_id or "update")).lower()


def customer_facts(customer: Optional[Dict[str, Any]]) -> List[str]:
    if not customer:
        return []
    facts = []
    for label, keys in (("customer name", ("name", "first_name", "customer_name")),
                        ("last visit", ("last_visit", "last_visit_date", "last_order_date")),
                        ("visits", ("visit_count", "visits", "total_visits", "orders")),
                        ("last service", ("last_service", "last_purchase", "last_item")),
                        ("preferences", ("preferences", "interests", "tags")),
                        ("language", ("language", "preferred_language"))):
        v = dig(customer, *keys)
        if v not in (None, "", [], {}):
            v = ", ".join(map(str, v[:3])) if isinstance(v, list) else v
            facts.append(f"{label}: {fmt_num(v)}")
    return facts


def build_fact_sheet(category: Dict[str, Any], merchant: Dict[str, Any],
                     trigger: Dict[str, Any], customer: Optional[Dict[str, Any]],
                     trigger_id: str = "") -> Dict[str, Any]:
    slug = category_slug(category, merchant)
    return {
        "category": slug or "local business",
        "voice": category_voice(slug, category),
        "merchant_name": merchant_name(merchant),
        "business_name": business_name(merchant),
        "locality": dig(merchant, "locality", "area", "neighbourhood", "city"),
        "trigger_kind": trigger_kind(trigger, trigger_id),
        "trigger_facts": trigger_facts(trigger),
        "performance": performance_facts(merchant, category),
        "offers": offers_of(merchant),
        "customer": customer_facts(customer),
        "audience": "customer" if customer else "merchant",
    }


def allowed_numbers(sheet: Dict[str, Any]) -> set:
    """Every number that appears in the fact sheet. The message may only use these."""
    import re
    text = repr(sheet)
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
