"""Phase 3: pick the facts with plain code (no AI here).

Why? An LLM asked to "write a message about this merchant" will happily invent
numbers. The judge punishes made-up facts hard. So code decides WHAT can be
said (real numbers, real offers, the real reason to act now) and the LLM only
decides HOW to say it.

Field names below follow the official dataset (dataset/*.json and
docs/challenge-testing-brief.md section 3).
"""
import re
from typing import Any, Dict, List, Optional

# ----------------------------- small helpers -----------------------------

def pct(x: Any) -> Optional[str]:
    """0.021 -> '2.1%', -0.5 -> '50%' (sign handled by the caller's wording)."""
    try:
        v = abs(float(x)) * 100
    except (TypeError, ValueError):
        return None
    return f"{v:.1f}".rstrip("0").rstrip(".") + "%"


def money(x: Any) -> str:
    try:
        return f"₹{int(float(x)):,}"
    except (TypeError, ValueError):
        return str(x)


def humanize(s: Any) -> str:
    return str(s).replace("_", " ").strip()


def first_name_of(customer_name: str) -> str:
    """'Aanya (parent: Sneha)' -> we message the parent, 'Sneha'."""
    m = re.search(r"parent:\s*([^)]+)\)", customer_name or "")
    if m:
        return m.group(1).strip()
    return (customer_name or "").strip()


# ----------------------------- category -----------------------------

def find_digest_item(category: Dict[str, Any], item_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not item_id:
        return None
    for d in category.get("digest") or []:
        if d.get("id") == item_id:
            return d
    return None


def voice_of(category: Dict[str, Any]) -> Dict[str, Any]:
    v = category.get("voice") or {}
    return {
        "tone": humanize(v.get("tone", "friendly_practical")),
        "register": humanize(v.get("register", "")),
        "code_mix": humanize(v.get("code_mix", "")),
        "vocab_allowed": (v.get("vocab_allowed") or [])[:10],
        "taboos": v.get("vocab_taboo") or [],
    }


# ----------------------------- merchant -----------------------------

def salutation(merchant: Dict[str, Any], category_slug: str) -> str:
    ident = merchant.get("identity") or {}
    first = ident.get("owner_first_name")
    if first:
        # Dentists are addressed as "Dr. X" (category voice salutation_examples).
        return f"Dr. {first}" if category_slug == "dentists" and not first.startswith("Dr") else first
    return f"{ident.get('name', 'there')} team"


def active_offers(merchant: Dict[str, Any]) -> List[str]:
    return [o["title"] for o in merchant.get("offers") or []
            if o.get("title") and o.get("status", "active") == "active"]


def performance_lines(merchant: Dict[str, Any], category: Dict[str, Any]) -> List[str]:
    perf = merchant.get("performance") or {}
    peer = category.get("peer_stats") or {}
    days = perf.get("window_days", 30)
    out = []
    if perf.get("ctr") is not None:
        line = f"CTR {pct(perf['ctr'])} (last {days}d)"
        if peer.get("avg_ctr") is not None:
            rel = "below" if perf["ctr"] < peer["avg_ctr"] else "above"
            line += f", {rel} peer median {pct(peer['avg_ctr'])}"
        out.append(line)
    for key, peer_key in (("views", "avg_views_30d"), ("calls", "avg_calls_30d"), ("directions", "avg_directions_30d")):
        if perf.get(key) is not None:
            line = f"{perf[key]} {key} in last {days}d"
            if peer.get(peer_key) is not None:
                line += f" (peer avg {peer[peer_key]})"
            out.append(line)
    if perf.get("leads") is not None:
        out.append(f"{perf['leads']} leads in last {days}d")
    for k, v in (perf.get("delta_7d") or {}).items():
        p = pct(v)
        if p and float(v) != 0:
            metric = k.replace("_pct", "")
            out.append(f"{metric} {'up' if float(v) > 0 else 'down'} {p} vs previous week")
    return out


def aggregate_lines(merchant: Dict[str, Any]) -> List[str]:
    out = []
    for k, v in (merchant.get("customer_aggregate") or {}).items():
        if v is None:
            continue
        if isinstance(v, float) and v < 1 and ("pct" in k or "share" in k):
            out.append(f"{humanize(k).replace(' pct', '')}: {pct(v)}")
        else:
            out.append(f"{humanize(k)}: {v}")
    return out


def history_lines(merchant: Dict[str, Any], n: int = 2) -> List[str]:
    out = []
    for turn in (merchant.get("conversation_history") or [])[-n:]:
        out.append(f"{turn.get('from')} ({str(turn.get('ts', ''))[:10]}): {turn.get('body', '')[:160]}")
    return out


def review_lines(merchant: Dict[str, Any]) -> List[str]:
    out = []
    for r in merchant.get("review_themes") or []:
        line = f"{humanize(r.get('theme'))} ({r.get('sentiment')}, {r.get('occurrences_30d')}x in 30d)"
        if r.get("common_quote"):
            line += f' quote: "{r["common_quote"]}"'
        out.append(line)
    return out


def language_hint(merchant: Dict[str, Any], customer: Optional[Dict[str, Any]]) -> str:
    if customer:
        pref = str((customer.get("identity") or {}).get("language_pref", "english")).lower()
        if pref in ("hi", "hindi"):
            return "Hindi (Devanagari not needed; Romanized Hindi with simple English words is fine)"
        if "hi" in pref:
            return "Hindi-English code-mix (natural Hinglish, mostly simple words)"
        if "mix" in pref:
            return f"English with a light touch of {pref.split('-')[0]} words only if natural; mostly English"
        return "English"
    langs = (merchant.get("identity") or {}).get("languages") or ["en"]
    if "hi" in langs:
        return "English. You MAY add one short natural Hindi phrase (max 4 words); the rest must be English"
    return "English"


# ----------------------------- trigger -----------------------------

PCT_KEYS = ("delta_pct", "perf_dip_pct", "estimated_uplift_pct")


def trigger_lines(trigger: Dict[str, Any], category: Dict[str, Any]) -> List[str]:
    p = trigger.get("payload") or {}
    if p.get("placeholder"):
        return []  # generated triggers carry no detail: rely on merchant data instead
    out = []
    for k, v in p.items():
        if k in ("category", "top_item_id", "digest_item_id", "alert_id", "category_relevance"):
            continue
        if k in PCT_KEYS or k.endswith("_pct"):
            out.append(f"{humanize(k)}: {'-' if float(v) < 0 else '+'}{pct(v)}")
        elif k == "available_slots" or k == "next_session_options":
            out.append(f"{humanize(k)}: " + " | ".join(s.get("label", s.get("iso", "")) for s in v))
        elif isinstance(v, list):
            out.append(f"{humanize(k)}: {', '.join(humanize(i) for i in v)}")
        elif isinstance(v, (str, int, float)) and not isinstance(v, bool):
            v = nice_date(v) if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v) else v
            out.append(f"{humanize(k)}: {v if not isinstance(v, str) else humanize(v) if '_' in v and ' ' not in v else v}")
        elif isinstance(v, bool):
            out.append(f"{humanize(k)}: {'yes' if v else 'no'}")
    return out


def digest_for_trigger(trigger: Dict[str, Any], category: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    p = trigger.get("payload") or {}
    return find_digest_item(category, p.get("top_item_id") or p.get("digest_item_id") or p.get("alert_id"))


def digest_lines(item: Optional[Dict[str, Any]]) -> List[str]:
    if not item:
        return []
    out = [f"title: {item.get('title')}", f"source: {item.get('source')}"]
    for k in ("trial_n", "patient_segment", "date", "credits", "summary", "actionable"):
        if item.get(k) not in (None, ""):
            out.append(f"{humanize(k)}: {humanize(item[k]) if k == 'patient_segment' else nice_date(item[k])}")
    return out


KIND_KEYWORDS = {
    "ipl": ["ipl", "match"], "festival": ["festival", "diwali", "wedding", "bridal"],
    "seasonal": ["seasonal", "season", "summer", "resolution"], "competitor": ["compete", "competition", "price"],
    "perf": ["trend", "visibility", "walk-in", "schedule"], "review": ["complaint", "review"],
    "unverified": ["verified", "visibility"], "dormant": ["trend"], "curious": ["trend"],
}


def related_insights(trigger: Dict[str, Any], category: Dict[str, Any], limit: int = 2) -> List[str]:
    """Category digest items related to this trigger kind (gives the LLM real data to add judgment,
    e.g. 'Saturday IPL matches cut restaurant covers 12%')."""
    kind = str(trigger.get("kind", "")).lower()
    words = [w for k, ws in KIND_KEYWORDS.items() if k in kind for w in ws]
    if not words:
        return []
    scored = []
    for d in category.get("digest") or []:
        text = f"{d.get('id', '')} {d.get('title', '')} {d.get('kind', '')}".lower()
        hits = sum(w in text for w in words)
        if hits:
            scored.append((-hits, d.get("id", ""), d))
    out = []
    for _, _, d in sorted(scored)[:limit]:
        out.append(f"{d.get('title')} — {d.get('summary', '')} (source: {d.get('source')})")
    return out


def weekday_of(iso: Any) -> Optional[str]:
    import datetime as _dt
    try:
        return _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).strftime("%A")
    except ValueError:
        return None


# ----------------------------- customer -----------------------------

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def nice_date(v: Any) -> Any:
    """'2026-05-12' -> '12 May 2026' so the LLM never prints raw ISO dates."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(T.*)?", str(v)) if isinstance(v, str) else None
    return f"{int(m.group(3))} {MONTHS[int(m.group(2)) - 1]} {m.group(1)}" if m else v


def customer_lines(customer: Optional[Dict[str, Any]]) -> List[str]:
    if not customer:
        return []
    ident = customer.get("identity") or {}
    rel = customer.get("relationship") or {}
    pref = customer.get("preferences") or {}
    out = [f"name: {ident.get('name')}", f"state: {humanize(customer.get('state', ''))}"]
    if ident.get("age_band"):
        out.append(f"age band: {humanize(ident['age_band'])}")
    for k in ("first_visit", "last_visit", "visits_total", "favourite_dish", "lifetime_value"):
        if rel.get(k) not in (None, "", []):
            out.append(f"{humanize(k)}: {nice_date(rel[k])}")
    services = [s for s in rel.get("services_received") or [] if s != "..."]
    if services:
        out.append("services received: " + ", ".join(humanize(s) for s in services[-4:]))
    if rel.get("chronic_conditions"):
        out.append("chronic conditions: " + ", ".join(humanize(c) for c in rel["chronic_conditions"]))
    for k, v in pref.items():
        if k not in ("channel",) and v not in (None, ""):
            out.append(f"preference {humanize(k)}: {humanize(v) if isinstance(v, str) else v}")
    if pref.get("channel") and "via" in str(pref["channel"]):
        out.append(f"message is read by: {humanize(pref['channel']).replace('whatsapp via ', '')} (address them politely)")
    consent = customer.get("consent") or {}
    out.append("consent scope: " + (", ".join(humanize(s) for s in consent.get("scope") or []) or "none"))
    return out


def customer_can_be_messaged(customer: Optional[Dict[str, Any]]) -> bool:
    if not customer:
        return True
    pref = customer.get("preferences") or {}
    consent = customer.get("consent") or {}
    return bool(consent.get("scope")) and pref.get("reminder_opt_in", True) is not False


# ----------------------------- the fact sheet -----------------------------

def build_fact_sheet(category: Dict[str, Any], merchant: Dict[str, Any],
                     trigger: Dict[str, Any], customer: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    slug = category.get("slug") or merchant.get("category_slug") or ""
    ident = merchant.get("identity") or {}
    digest = digest_for_trigger(trigger, category)
    sheet = {
        "category": slug,
        "audience": "customer" if customer else "merchant",
        "salutation": salutation(merchant, slug),
        "owner_first_name": ident.get("owner_first_name"),
        "business_name": ident.get("name"),
        "locality": ", ".join(x for x in (ident.get("locality"), ident.get("city")) if x),
        "language": language_hint(merchant, customer),
        "voice": voice_of(category),
        "trigger_kind": trigger.get("kind", "update"),
        "trigger_source": trigger.get("source"),
        "trigger_urgency": trigger.get("urgency"),
        "trigger_facts": trigger_lines(trigger, category),
        "digest_item": digest_lines(digest),
        "related_category_insights": [] if digest else related_insights(trigger, category),
        "event_weekday": weekday_of((trigger.get("payload") or {}).get("match_time_iso")
                                    or (trigger.get("payload") or {}).get("date")),
        "active_offers": active_offers(merchant),
        "category_offer_catalog": [o["title"] for o in (category.get("offer_catalog") or [])][:6],
        "performance": performance_lines(merchant, category),
        "customer_aggregate": aggregate_lines(merchant),
        "signals": [humanize(s) for s in merchant.get("signals") or []],
        "review_themes": review_lines(merchant),
        "subscription": {k: v for k, v in (merchant.get("subscription") or {}).items() if v is not None},
        "recent_conversation": history_lines(merchant),
        "customer": customer_lines(customer),
        "customer_first_name": first_name_of((customer or {}).get("identity", {}).get("name", "")) if customer else None,
    }
    if not customer:
        sheet.pop("customer")
        sheet.pop("customer_first_name")
    return sheet


NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> set:
    out = set()
    for n in NUM_RE.findall(text):
        try:
            out.add(float(n.replace(",", "")))
        except ValueError:
            pass
    return out


def allowed_numbers(sheet: Dict[str, Any]) -> set:
    """Every number that appears in the fact sheet. The message may only use these."""
    return numbers_in(repr(sheet))
