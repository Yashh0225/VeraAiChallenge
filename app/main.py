"""Phase 1 + 6: the web server (FastAPI) and the decision loop.

Endpoints required by the challenge:
  POST /v1/context  -> store data the judge pushes
  POST /v1/tick     -> "wake up": decide which messages to send right now
  POST /v1/reply    -> the merchant/customer answered; send / wait / end
  GET  /v1/healthz  -> "I'm alive" + how much data is loaded
  GET  /v1/metadata -> who we are
"""
import concurrent.futures as cf
import datetime as dt
import os
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request

from . import composer, facts, llm, replies
from .store import STORE

app = FastAPI(title="Vera bot")
TICK_BUDGET_S = float(os.getenv("TICK_BUDGET_S", "20"))  # judge timeout is 30s
MAX_ACTIONS = 20
POOL = cf.ThreadPoolExecutor(max_workers=8)


async def body_json(request: Request) -> Dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {"items": data}
    except Exception:
        return {}


@app.get("/")
def root():
    return {"service": "vera-bot", "endpoints": ["/v1/context", "/v1/tick", "/v1/reply", "/v1/healthz", "/v1/metadata"]}


@app.get("/v1/healthz")
def healthz():
    return {"status": "ok", "uptime_seconds": int(time.time() - STORE.started_at),
            "contexts_loaded": STORE.counts()}


@app.get("/v1/metadata")
def metadata():
    return {
        "team_name": os.getenv("TEAM_NAME", "Yash"),
        "team_members": [m.strip() for m in os.getenv("TEAM_MEMBERS", "Yash").split(",")],
        "model": f"{llm.PROVIDER}:{llm.MODEL}" if llm.enabled() else "deterministic-template",
        "approach": "Code picks the trigger and real facts (metrics, peer benchmarks, offers); "
                    "LLM only writes the wording; every number is validated against the input; "
                    "template fallback keeps it fast and hallucination-free.",
        "version": os.getenv("BOT_VERSION", "1.0.0"),
    }


@app.post("/v1/context")
async def context(request: Request):
    data = await body_json(request)
    # Accept both a single context and a batch ({"contexts": [...]}).
    batch = data.get("contexts") or data.get("items")
    if isinstance(batch, list):
        results = [STORE.upsert(c.get("scope"), c.get("context_id"), c.get("version"), c.get("payload"))
                   for c in batch if isinstance(c, dict)]
        last = results[-1] if results else {"accepted": False, "ack_id": None, "stored_at": None}
        return {**last, "count": len(results)}
    if not data.get("scope") or not data.get("context_id"):
        return {"accepted": False, "ack_id": None, "stored_at": None, "error": "scope and context_id required"}
    return STORE.upsert(data["scope"], data["context_id"], data.get("version", 0), data.get("payload"))


# ---------------- tick: the decision loop ----------------

def _parse_time(v: Any) -> Optional[dt.datetime]:
    if not v:
        return None
    try:
        t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


PRIORITY_WORDS = {"critical": 4, "urgent": 4, "high": 3, "medium": 2, "normal": 2, "low": 1}


def score_trigger(trig: Dict[str, Any]) -> float:
    """Higher = more worth sending now. Uses priority/urgency fields if the data has them."""
    p = facts.dig(trig, "priority", "urgency", "severity", "score", default=2)
    if isinstance(p, str):
        p = PRIORITY_WORDS.get(p.lower(), 2)
    try:
        return float(p)
    except (TypeError, ValueError):
        return 2.0


def plan_tick(now: Optional[str], trigger_ids: List[Any]) -> List[Dict[str, Any]]:
    now_t = _parse_time(now) or dt.datetime.now(dt.timezone.utc)
    candidates = []
    for t in trigger_ids:
        tid = t.get("trigger_id") or t.get("id") if isinstance(t, dict) else str(t)
        trig = STORE.get("trigger", tid) or (t if isinstance(t, dict) else None)
        if not trig:
            continue
        expires = _parse_time(facts.dig(trig, "expires_at", "valid_until", "expiry"))
        if expires and expires < now_t:
            continue  # stale trigger: sending it would be bad decision quality
        mid = str(facts.dig(trig, "merchant_id") or "")
        merchant = STORE.get("merchant", mid)
        if not merchant:
            continue  # never message without real merchant data
        cid = facts.dig(trig, "customer_id")
        candidates.append({"trigger_id": tid, "trigger": trig, "merchant_id": mid, "merchant": merchant,
                           "customer_id": str(cid) if cid else None,
                           "customer": STORE.get("customer", cid) if cid else None,
                           "score": score_trigger(trig)})
    candidates.sort(key=lambda c: (-c["score"], c["trigger_id"]))  # stable + deterministic
    chosen, used = [], set()
    for c in candidates:
        audience_key = (c["merchant_id"], c["customer_id"])
        if audience_key in used:
            continue  # one message per recipient per tick: no spam
        used.add(audience_key)
        chosen.append(c)
        if len(chosen) >= MAX_ACTIONS:
            break
    return chosen


def _compose(c: Dict[str, Any], now: Optional[str], use_llm: bool) -> Dict[str, Any]:
    cat_id = facts.dig(c["merchant"], "category", "category_id", "vertical")
    category = STORE.get("category", cat_id) or {}
    return composer.compose(category, c["merchant"], c["trigger"], c["customer"],
                            merchant_id=c["merchant_id"], trigger_id=c["trigger_id"],
                            customer_id=c["customer_id"], now=now, use_llm=use_llm)


@app.post("/v1/tick")
async def tick(request: Request):
    data = await body_json(request)
    now = data.get("now")
    trigger_ids = data.get("available_triggers") or []
    started = time.time()
    plan = plan_tick(now, trigger_ids)
    futures = {POOL.submit(_compose, c, now, True): c for c in plan}
    actions = []
    for fut, c in futures.items():
        remaining = max(0.1, TICK_BUDGET_S - (time.time() - started))
        try:
            msg = fut.result(timeout=remaining)
        except Exception:
            msg = _compose(c, now, False)  # too slow or failed -> instant template
        if msg["suppression_key"] in STORE.sent_suppression_keys:
            continue
        STORE.sent_suppression_keys[msg["suppression_key"]] = time.time()
        conv_id = f"conv_{c['merchant_id']}_{c['trigger_id']}"
        replies.remember(conv_id, merchant_id=c["merchant_id"], customer_id=c["customer_id"],
                         trigger_id=c["trigger_id"])
        action = {"merchant_id": c["merchant_id"], "trigger_id": c["trigger_id"],
                  "body": msg["body"], "cta": msg["cta"], "send_as": msg["send_as"],
                  "suppression_key": msg["suppression_key"], "rationale": msg["rationale"],
                  "conversation_id": conv_id}
        if c["customer_id"]:
            action["customer_id"] = c["customer_id"]
        actions.append(action)
    return {"actions": actions[:MAX_ACTIONS]}


@app.post("/v1/reply")
async def reply(request: Request):
    data = await body_json(request)
    return replies.handle_reply(data, STORE.get)
