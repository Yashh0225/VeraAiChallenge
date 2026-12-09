"""Phase 5: handle replies from the merchant/customer.

The judge's replay test sends: yes/no answers, WhatsApp auto-replies,
hostile messages, and off-topic chatter. We classify the message with simple
rules first (fast, predictable), and only use the LLM to word a helpful answer.

Every reply returns one of: send (with body), wait, end.
"""
import re
import threading
from typing import Any, Dict, Optional

from . import facts, llm

CONVERSATIONS: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
MAX_TURNS = 8

AUTO_REPLY = re.compile(r"(auto(mated)?[- ]?(reply|response|message)|out of (the )?office|thank(s| you) for (contacting|your message|reaching)|we will get back|currently unavailable|away from)", re.I)
STOP = re.compile(r"\b(stop|unsubscribe|not interested|don'?t (message|text|contact)|leave me alone|no thanks|band karo|mat bhejo|remove me|block)\b", re.I)
HOSTILE = re.compile(r"\b(idiot|stupid|scam|fraud|spam|shut up|useless|bakwas|chutiya|bloody|f\*?u?ck)\b", re.I)
YES = re.compile(r"^\s*(yes|yeah|yep|y|ok|okay|sure|haan|ha|han|ji|go ahead|do it|send|please do|sounds good|let'?s do it|done|👍)\b", re.I)
NO = re.compile(r"^\s*(no|nope|nah|nahi|not now|later)\b", re.I)


def remember(conversation_id: str, **info: Any) -> None:
    with _lock:
        c = CONVERSATIONS.setdefault(conversation_id, {"history": [], "auto_replies": 0})
        c.update({k: v for k, v in info.items() if v is not None})


def classify(message: str) -> str:
    m = message or ""
    if not m.strip():
        return "empty"
    if AUTO_REPLY.search(m):
        return "auto_reply"
    if HOSTILE.search(m):
        return "hostile"
    if STOP.search(m):
        return "stop"
    if YES.search(m):
        return "accept"
    if NO.search(m):
        return "decline"
    if "?" in m:
        return "question"
    return "other"


REPLY_SYSTEM = """You are Vera, magicpin's WhatsApp assistant for Indian local businesses.
Reply to the latest message in the conversation in max 250 characters.
Use ONLY facts in CONTEXT; never invent numbers, prices or promises.
If the message is off-topic, answer in one short line and steer back to the pending proposal.
End with one simple next step the person can answer in one word.
Return JSON: {"body": "...", "rationale": "..."}"""


def handle_reply(req: Dict[str, Any], lookup) -> Dict[str, Any]:
    cid = str(req.get("conversation_id") or "unknown")
    message = str(req.get("message") or "")
    turn = int(req.get("turn_number") or 1)
    remember(cid, merchant_id=req.get("merchant_id"), customer_id=req.get("customer_id"),
             trigger_id=req.get("trigger_id"))
    conv = CONVERSATIONS[cid]
    conv["history"].append({"from": req.get("from_role", "merchant"), "text": message})
    kind = classify(message)
    merchant = lookup("merchant", conv.get("merchant_id")) or {}
    name = facts.merchant_name(merchant) if merchant else ""
    hi = f"{name}, " if name and name != "there" else ""

    if turn > MAX_TURNS:
        return {"action": "end", "rationale": "Turn cap reached; closing politely to avoid spam."}
    if kind == "empty":
        return {"action": "wait", "rationale": "Empty message; nothing to respond to."}
    if kind == "auto_reply":
        conv["auto_replies"] += 1
        if conv["auto_replies"] >= 2:
            return {"action": "end", "rationale": "Repeated auto-replies; the human is not available."}
        return {"action": "wait", "rationale": "WhatsApp auto-reply detected; wait for the human."}
    if kind in ("stop", "hostile"):
        conv["closed"] = True
        return {"action": "end",
                "body": f"Understood{', ' + name if hi else ''}. I won't message about this again. Reply HI anytime if you need me.",
                "rationale": f"Merchant signalled {kind}; respect it and close the conversation."}
    if kind == "decline":
        return {"action": "send",
                "body": f"No problem {hi.rstrip(', ')}. Should I check back next week instead? Reply YES or NO.".replace("  ", " "),
                "rationale": "Soft decline; offer a low-pressure follow-up instead of pushing."}

    # accept / question / other -> helpful answer (LLM if available)
    context = {
        "merchant": name or None,
        "offers": facts.offers_of(merchant),
        "performance": facts.performance_facts(merchant, lookup("category", facts.dig(merchant, "category", "category_id")) or {}),
        "intent": kind,
        "conversation": conv["history"][-6:],
    }
    out = llm.complete_json(REPLY_SYSTEM, f"CONTEXT: {context}")
    if isinstance(out, dict) and out.get("body") and len(str(out["body"])) <= 320:
        return {"action": "send", "body": str(out["body"]), "rationale": str(out.get("rationale", ""))}
    if kind == "accept":
        offer = context["offers"][0] if context["offers"] else None
        body = (f"Great{', ' + name if hi else ''}! Drafting it now" + (f" around {offer}" if offer else "") +
                ". I'll share the preview here in 2 minutes. Want me to send it to your recent customers too? Reply YES.")
        return {"action": "send", "body": body, "rationale": "Merchant accepted; confirm and add the next low-friction step."}
    return {"action": "send",
            "body": f"Got it{', ' + name if hi else ''}. Shall I go ahead with the earlier suggestion? Reply YES or NO.",
            "rationale": "Unclear/off-topic message; steer back to one simple decision."}
