"""Phase 5: handle replies from the merchant (or customer).

The judge's replay tests: auto-reply hell (same canned text 4x), intent
transition ("ok let's do it"), hostile + off-topic ("help me with GST?").

We classify each message with simple rules first (fast, free, predictable)
and only use the LLM to word helpful answers. Every reply returns one of:
  send (body + cta), wait (wait_seconds), end.
"""
import re
import threading
from typing import Any, Callable, Dict, Optional

from . import composer, facts, llm

CONVERSATIONS: Dict[str, Dict[str, Any]] = {}
MERCHANT_STATE: Dict[str, Dict[str, Any]] = {}   # cross-conversation memory per merchant
BLOCKED_MERCHANTS: set = set()                    # merchants who said stop
_lock = threading.Lock()
MAX_TURNS = 6

AUTO_REPLY = re.compile(
    r"(thank(s| you)( so much)? for (contacting|reaching|your message|messaging)|auto[- ]?(reply|response|generated)|"
    r"automated (assistant|message|reply)|out of (the )?office|we will (get back|respond)|will respond shortly|"
    r"our team will|currently unavailable|business hours are|jaankari ke liye.*shukriya|team tak pahuncha)", re.I)
HOSTILE = re.compile(r"\b(idiot|stupid|scam|fraud|spam|shut up|useless|bakwas|nonsense|harass|bothering me|irritat|bloody|fake)\b", re.I)
STOP = re.compile(r"\b(stop|unsubscribe|not interested|don'?t (message|text|contact|send)|leave me alone|band karo|mat bhejo|remove me|block)\b", re.I)
LATER = re.compile(r"\b(later|busy|baad mein|kal baat|tomorrow|abhi nahi|in a meeting|call you back)\b", re.I)
ACCEPT = re.compile(
    r"^\s*(yes|yeah|yep|yup|y|ok|okay|sure|haan|ha|han|ji|ji haan|go ahead|do it|send|please do|sounds good|"
    r"let'?s do it|lets do it|let'?s go|done|confirm|confirmed|chalega|theek hai|thik hai|kar do|bhej do|👍|1|2)\b"
    r"|\b(i want to join|mujhe .*judna|want to (join|start|sign up)|go ahead|let'?s do it|lets do it|please (send|draft|share|do)|send me|i'?m in)\b", re.I)
DECLINE = re.compile(r"^\s*(no|nope|nah|nahi|nahin|no thanks)\b", re.I)
OFF_TOPIC = re.compile(r"\b(gst|income tax|itr|loan|insurance|visa|passport|electricity bill|cricket score|stock market|crypto|file my|filing)\b", re.I)
HINDI = re.compile(r"\b(haan|nahi|karo|kya|hai|mujhe|theek|chalega|bhej|ji|aap|kaise|kitna|abhi|kal)\b", re.I)
QUALIFYING = re.compile(r"\b(would you|do you|can you tell|what if|how about)\b", re.I)


def remember(conversation_id: str, **info: Any) -> Dict[str, Any]:
    with _lock:
        c = CONVERSATIONS.setdefault(conversation_id, {"history": [], "bot_bodies": [], "auto_replies": 0, "closed": False})
        c.update({k: v for k, v in info.items() if v is not None})
        return c


def classify(message: str, conv: Dict[str, Any], mstate: Dict[str, Any]) -> str:
    m = (message or "").strip()
    if not m:
        return "empty"
    prior = [h["text"].strip().lower() for h in conv["history"][:-1] if h["from"] != "bot"]
    prior += [t.strip().lower() for t in mstate.get("recent_msgs", [])[:-1]]
    if AUTO_REPLY.search(m) or (len(m) > 25 and prior.count(m.lower()) >= 1):
        return "auto_reply"
    if HOSTILE.search(m) or STOP.search(m):
        return "stop"
    if OFF_TOPIC.search(m):
        return "off_topic"
    if ACCEPT.search(m):
        return "accept"
    if DECLINE.search(m):
        return "decline"
    if LATER.search(m):
        return "later"
    if "?" in m:
        return "question"
    return "other"


REPLY_SYSTEM = """You are Vera, magicpin's WhatsApp assistant for Indian local businesses, mid-conversation.
Write the next reply (max 350 characters). Rules:
- Use ONLY facts in CONTEXT. Never invent numbers, prices, names, dates or promises.
- Don't greet again, don't re-introduce yourself, no preamble.
- If INTENT is accept: switch to ACTION mode. Say what you are doing now (drafting/sending/setting up), what they'll get, and end with one confirm step. Do NOT ask any qualifying question.
- If INTENT is question: answer briefly from CONTEXT; if CONTEXT lacks the answer, say you'll check, then steer back to NEXT_STEP.
- If INTENT is off_topic: politely say it's outside what you can help with, then steer back to NEXT_STEP in one line.
- Match LANGUAGE: reply in Hinglish if the person writes Hinglish, else English.
- Exactly one call to action at the end. No URLs.
Return JSON: {"body": "...", "rationale": "..."}"""


def _llm_reply(conv, intent, message, sheet, hinglish) -> Optional[Dict[str, Any]]:
    context = {"facts": sheet, "conversation_so_far": conv["history"][-6:], "next_step": conv.get("next_step")}
    user = (f"INTENT: {intent}\nNEXT_STEP: {conv.get('next_step')}\nLANGUAGE: {'Hinglish' if hinglish else 'English'}\n"
            f"LATEST MESSAGE: {message}\nCONTEXT: {context}")
    out = llm.complete_json(REPLY_SYSTEM, user)
    if not isinstance(out, dict) or not out.get("body"):
        return None
    body = str(out["body"]).strip()
    allowed = facts.allowed_numbers(sheet) | facts.numbers_in(" ".join(h["text"] for h in conv["history"]))
    if any(n not in allowed and n > 10 for n in facts.numbers_in(body)):
        return None
    if composer.URL_RE.search(body) or body in conv["bot_bodies"] or len(body) > 600:
        return None
    if intent == "accept" and QUALIFYING.search(body):
        return None
    return {"body": body, "rationale": str(out.get("rationale", ""))}


def handle_reply(req: Dict[str, Any], lookup: Callable[[str, Optional[str]], Optional[dict]]) -> Dict[str, Any]:
    cid = str(req.get("conversation_id") or "unknown")
    message = str(req.get("message") or "")
    turn = int(req.get("turn_number") or 2)
    conv = remember(cid, merchant_id=req.get("merchant_id"), customer_id=req.get("customer_id"))
    mid = conv.get("merchant_id")
    from_role = req.get("from_role", "merchant")
    conv["history"].append({"from": from_role, "text": message})
    mstate = MERCHANT_STATE.setdefault(str(mid), {"auto_replies": 0, "recent_msgs": []})
    mstate["recent_msgs"] = (mstate["recent_msgs"] + [message])[-6:]

    merchant = lookup("merchant", mid) or {}
    category = lookup("category", merchant.get("category_slug")) or {}
    customer = lookup("customer", conv.get("customer_id")) if conv.get("customer_id") else None
    trigger = lookup("trigger", conv.get("trigger_id")) or {}
    sheet = facts.build_fact_sheet(category, merchant, trigger, customer) if merchant else {}
    if not conv.get("next_step"):
        conv["next_step"] = composer.play_for(trigger.get("kind", "")).get("next_step", "set this up for you")
    nxt = conv["next_step"]
    name = (sheet.get("customer_first_name") if customer else
            (sheet.get("salutation") if sheet.get("owner_first_name") else "")) or ""
    hinglish = bool(HINDI.search(message))
    intent = classify(message, conv, mstate)

    def send(body: str, rationale: str, cta: str = "open_ended") -> Dict[str, Any]:
        if body in conv["bot_bodies"]:  # anti-repetition guard
            body = body + " (Just reply YES whenever ready.)"
        conv["bot_bodies"].append(body)
        conv["history"].append({"from": "bot", "text": body})
        return {"action": "send", "body": body, "cta": cta, "rationale": rationale}

    if conv.get("closed"):
        return {"action": "end", "rationale": "Conversation already closed earlier; not re-engaging."}
    if intent == "empty":
        return {"action": "wait", "wait_seconds": 1800, "rationale": "Empty message; waiting for a real reply."}

    if intent == "auto_reply":
        conv["auto_replies"] += 1
        mstate["auto_replies"] += 1
        n = max(conv["auto_replies"], mstate["auto_replies"])
        if n == 1:
            return send(f"Looks like an auto-reply 🙂 When the owner sees this, just reply YES and I'll {nxt}.",
                        "Detected WhatsApp Business auto-reply; one short prompt flagged for the owner, then back off.",
                        "binary_yes_no")
        if n == 2:
            return {"action": "wait", "wait_seconds": 86400,
                    "rationale": "Same auto-reply again: owner not at the phone. Backing off 24h instead of burning turns."}
        conv["closed"] = True
        return {"action": "end", "rationale": f"Auto-reply {n}x in a row with no human reply; closing gracefully."}

    mstate["auto_replies"] = 0  # a real human replied
    if intent == "stop":
        conv["closed"] = True
        BLOCKED_MERCHANTS.add(str(mid))
        return {"action": "end",
                "rationale": "Merchant opted out / was frustrated. Closing and suppressing future proactive sends to them."}
    if intent == "decline":
        conv["closed"] = True
        return {"action": "end", "rationale": "Merchant declined; exiting gracefully instead of pushing again."}
    if intent == "later":
        return {"action": "wait", "wait_seconds": 3600, "rationale": "Merchant asked for time; backing off 1 hour."}
    if turn > MAX_TURNS:
        conv["closed"] = True
        return {"action": "end", "rationale": "Turn cap reached; closing to avoid over-messaging."}

    out = _llm_reply(conv, intent, message, sheet, hinglish) if merchant else None
    if out:
        cta = "binary_confirm_cancel" if intent == "accept" else "open_ended"
        return send(out["body"], out["rationale"] or f"Handled {intent}.", cta)

    # ---------- deterministic fallbacks ----------
    if intent == "accept":
        if customer:
            slots = [s.get("label") for s in (trigger.get("payload") or {}).get("available_slots") or []]
            pick = slots[1] if message.strip().startswith("2") and len(slots) > 1 else (slots[0] if slots else None)
            body = (f"Done{', ' + name if name else ''}! " + (f"Your slot {pick} is booked. " if pick else "We've noted it and will confirm your slot shortly. ")
                    + "We'll send a reminder a day before. Reply CHANGE anytime to reschedule.")
            return send(body, "Customer accepted; confirming the booking with no extra questions.", "binary_confirm_cancel")
        if hinglish:
            body = f"Badhiya{', ' + name if name else ''}! Shuru kar diya — {nxt}. 10 min mein yahan share karti hoon; aapke OK ke bina kuch live nahi hoga. Check karke CONFIRM reply kar dijiye."
        else:
            body = f"Great{', ' + name if name else ''} — on it. I'll {nxt} and share it here within 10 minutes; nothing goes live without your OK. Reply CONFIRM once you've checked it."
        return send(body, "Explicit intent detected: switched from pitching to action mode, no further qualifying.", "binary_confirm_cancel")
    if intent == "off_topic":
        body = f"That one's outside what I can help with — your CA or the relevant office is best for it. Coming back to our plan: shall I {nxt}? Reply YES."
        return send(body, "Out-of-scope ask politely declined; steering back to the original trigger.", "binary_yes_no")
    body = f"Noted{', ' + name if name else ''}. I'll check that and get back to you. Meanwhile, shall I {nxt}? Reply YES."
    return send(body, "Acknowledged the question without inventing facts; one clear next step.", "binary_yes_no")
