"""Phase 4: compose(category, merchant, trigger, customer?) -> one message.

Pipeline:
  1. facts.build_fact_sheet  -> the only facts we are allowed to use (code)
  2. LLM writes the wording   -> must return {"body", "rationale"}
  3. validate                 -> reject any number not in the fact sheet
  4. fallback template        -> if the LLM is down, slow, or hallucinated
"""
import datetime as dt
import json
import re
from typing import Any, Dict, Optional

from . import facts, llm

MAX_LEN = 320

SYSTEM_PROMPT = """You are Vera, magicpin's WhatsApp assistant for Indian local businesses.
Write ONE short WhatsApp message (max 300 characters) using ONLY the facts given.

Hard rules:
- Never invent numbers, prices, dates, names, offers or claims. Use only values in FACTS.
- Open with the person's name and the specific reason you are writing NOW (the trigger).
- Cite 1-2 concrete numbers/offers from FACTS (e.g. a metric vs peer median, an existing offer).
- Match the category voice given in VOICE.
- End with exactly ONE low-effort call to action the reader can answer in one word (e.g. "Reply YES and I'll ...").
- If AUDIENCE is "customer", write on behalf of the business to its customer: warm, personal, no internal metrics, no peer benchmarks.
- No hashtags, no generic marketing fluff, no more than one emoji.
Return JSON: {"body": "...", "rationale": "one sentence: which signal you chose and why"}"""

ACTION_HINTS = {
    "research": "draft a short patient/customer message around the insight",
    "digest": "draft a short message around the insight",
    "dip": "launch a quick offer to win back demand",
    "drop": "launch a quick offer to win back demand",
    "festival": "set up a festive offer before the rush",
    "event": "set up an offer for the event",
    "review": "draft a polite reply to the review",
    "rating": "draft replies to recent reviews",
    "lapsed": "send a win-back note to these customers",
    "recall": "send recall reminders",
    "renewal": "send renewal reminders",
    "stock": "update the listing",
    "weather": "push a timely offer",
    "competitor": "match with a sharper offer",
    "milestone": "share the milestone with customers",
}


def _action_for(kind: str) -> str:
    for k, v in ACTION_HINTS.items():
        if k in kind:
            return v
    return "set this up for you"


def _week_tag(now: Optional[str]) -> str:
    try:
        d = dt.datetime.fromisoformat(str(now).replace("Z", "+00:00")) if now else dt.datetime.utcnow()
    except ValueError:
        d = dt.datetime.utcnow()
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def suppression_key(trigger: Dict[str, Any], kind: str, merchant_id: str,
                    customer_id: Optional[str], now: Optional[str]) -> str:
    given = facts.dig(trigger, "suppression_key", "dedupe_key")
    if given:
        return str(given)
    parts = [kind.split(":")[0][:32], merchant_id]
    if customer_id:
        parts.append(customer_id)
    parts.append(_week_tag(now))
    return ":".join(parts)


def validate(body: str, sheet: Dict[str, Any]) -> Optional[str]:
    """Return an error string if the message breaks a rule, else None."""
    if not body or len(body) > MAX_LEN:
        return "empty or too long"
    allowed = facts.allowed_numbers(sheet)
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", body):
        clean = n.replace(",", "")
        if clean in allowed:
            continue
        try:
            if float(clean) <= 10:  # tiny counts like "2 minutes" are fine
                continue
        except ValueError:
            pass
        return f"number {n} not in facts"
    return None


def template_message(sheet: Dict[str, Any]) -> str:
    """Deterministic fallback. Still specific: name + trigger + real number + offer + one CTA."""
    name = sheet["merchant_name"]
    if sheet["audience"] == "customer":
        cust = next((f.split(": ", 1)[1] for f in sheet["customer"] if f.startswith("customer name")), "there")
        biz = sheet.get("business_name") or name
        offer = f" {sheet['offers'][0]} is available for you this week." if sheet["offers"] else ""
        return f"Hi {cust}, it's {biz}.{offer} Want me to book a slot for you? Reply YES."[:MAX_LEN]
    kind = sheet["trigger_kind"].replace("_", " ")
    bits = [f"{name}, quick heads-up on {kind}."]
    if sheet["trigger_facts"]:
        f0 = sheet["trigger_facts"][0].split(": ", 1)[-1]
        bits.append(f0[0].upper() + f0[1:] + ("" if f0.endswith(".") else "."))
    if sheet["performance"]:
        bits.append("Your " + sheet["performance"][0] + ".")
    if sheet["offers"]:
        bits.append(f"You already have {sheet['offers'][0]}.")
    bits.append(f"Want me to {_action_for(sheet['trigger_kind'])}? Reply YES.")
    msg = " ".join(bits)
    return msg if len(msg) <= MAX_LEN else msg[:MAX_LEN - 3].rsplit(" ", 1)[0] + "..."


def compose(category: Dict[str, Any], merchant: Dict[str, Any], trigger: Dict[str, Any],
            customer: Optional[Dict[str, Any]] = None, *, merchant_id: str = "",
            trigger_id: str = "", customer_id: Optional[str] = None,
            now: Optional[str] = None, use_llm: bool = True) -> Dict[str, Any]:
    sheet = facts.build_fact_sheet(category or {}, merchant or {}, trigger or {}, customer, trigger_id)
    user_prompt = (f"VOICE: {sheet['voice']}\nAUDIENCE: {sheet['audience']}\n"
                   f"FACTS:\n{json.dumps(sheet, ensure_ascii=False, indent=1)}")
    out = llm.complete_json(SYSTEM_PROMPT, user_prompt) if use_llm else None
    body, rationale, source = None, None, "llm"
    if isinstance(out, dict):
        body = str(out.get("body", "")).strip()
        err = validate(body, sheet)
        if err:
            print(f"[compose] rejected LLM output ({err}); using template")
            body = None
        else:
            rationale = str(out.get("rationale", "")).strip()
    if not body:
        body, source = template_message(sheet), "template"
        rationale = f"Trigger '{sheet['trigger_kind']}' with merchant metrics/offer; deterministic template."
    return {
        "body": body,
        "cta": "open_ended",
        "send_as": "merchant" if sheet["audience"] == "customer" else "vera",
        "suppression_key": suppression_key(trigger or {}, sheet["trigger_kind"], merchant_id, customer_id, now),
        "rationale": rationale,
        "source": source,
    }
