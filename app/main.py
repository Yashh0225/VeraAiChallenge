"""Phase 1 + 6: the web server (FastAPI) and the decision loop.

Endpoints required by the challenge (docs/challenge-testing-brief.md §2):
  POST /v1/context  -> store data the judge pushes (idempotent, versioned)
  POST /v1/tick     -> "wake up": decide which messages to send right now
  POST /v1/reply    -> the merchant/customer answered: send / wait / end
  GET  /v1/healthz  -> "I'm alive" + how much data is loaded
  GET  /v1/metadata -> who we are
  POST /v1/teardown -> optional: wipe state at the end of the test
"""
import concurrent.futures as cf
import datetime as dt
import os
import queue
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import composer, llm, replies
from .store import SCOPES, STORE, normalize_scope

app = FastAPI(title="Vera bot")
TICK_BUDGET_S = float(os.getenv("TICK_BUDGET_S", "9"))  # judge waits 10-30s; stay safely under
MAX_ACTIONS = 20
POOL = cf.ThreadPoolExecutor(max_workers=8)
PREWARM = os.getenv("PREWARM", "1") == "1"

# Composed messages ready to send, keyed by trigger + versions of every context used.
READY: Dict[tuple, Dict[str, Any]] = {}
_prewarm_q: "queue.Queue[str]" = queue.Queue()


async def body_json(request: Request) -> Dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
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
        "model": llm.model_name() if llm.enabled() else "deterministic-templates",
        "approach": "Code picks the trigger and the facts (digest item, metrics vs peers, real offers, customer state) "
                    "and a per-trigger-kind playbook; the LLM only writes the wording; a validator rejects invented "
                    "numbers, taboo words and URLs, falling back to grounded templates. Rule-based reply router for "
                    "auto-replies, intent switches, opt-outs and off-topic asks.",
        "contact_email": os.getenv("CONTACT_EMAIL", ""),
        "version": os.getenv("BOT_VERSION", "2.0.0"),
        "submitted_at": os.getenv("SUBMITTED_AT", "2026-12-10T05:00:00Z"),
    }


@app.post("/v1/context")
async def context(request: Request):
    data = await body_json(request)
    scope = normalize_scope(data.get("scope", ""))
    if scope not in SCOPES:
        return JSONResponse(status_code=400, content={"accepted": False, "reason": "invalid_scope",
                                                      "details": f"scope must be one of {SCOPES}"})
    if not data.get("context_id") or not isinstance(data.get("payload"), dict):
        return JSONResponse(status_code=400, content={"accepted": False, "reason": "malformed",
                                                      "details": "context_id and payload object are required"})
    result = STORE.upsert(scope, data["context_id"], data.get("version", 1), data["payload"])
    if not result.get("accepted"):
        return JSONResponse(status_code=409, content=result)
    if PREWARM and llm.enabled() and scope == "trigger":
        _prewarm_q.put(str(data["context_id"]))
    return result


@app.get("/v1/debug/llm/probe")
def debug_llm_probe(model: str = "", level: str = "minimal"):
    """Time one tiny LLM call (no secrets returned)."""
    import urllib.error
    m = model or llm.model_name()
    body = {"contents": [{"role": "user", "parts": [{"text": 'Return JSON {"ok": true}'}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    if level != "none":
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": level}
    t = time.time()
    try:
        data = llm._post_json(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                              body, {"x-goog-api-key": llm.API_KEY}, 40)
        return {"model": m, "seconds": round(time.time() - t, 2), "ok": True, "usage": data.get("usageMetadata")}
    except urllib.error.HTTPError as e:
        return {"model": m, "seconds": round(time.time() - t, 2), "ok": False, "error": f"HTTP {e.code} {e.read().decode(errors='ignore')[:300]}"}
    except Exception as e:
        return {"model": m, "seconds": round(time.time() - t, 2), "ok": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/v1/debug/llm")
def debug_llm():
    """Health of the LLM path (no secrets): call counts, recent errors, rejected drafts."""
    return {"enabled": llm.enabled(), "provider": llm.PROVIDER, "model": llm.model_name(),
            "dead_models": sorted(llm._dead_models),
            "resting": {m: int(t - time.time()) for m, t in llm._resting.items() if t > time.time()}, "ready_messages": len(READY), **llm.STATS}


@app.post("/v1/teardown")
def teardown():
    STORE.clear()
    READY.clear()
    replies.CONVERSATIONS.clear()
    replies.MERCHANT_STATE.clear()
    replies.BLOCKED_MERCHANTS.clear()
    return {"ok": True}


# ---------------- helpers ----------------

def _parse_time(v: Any) -> Optional[dt.datetime]:
    if not v:
        return None
    try:
        t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _gather(trigger_id: str) -> Optional[Dict[str, Any]]:
    """Collect the 4 contexts for one trigger. None = we lack the data to message safely."""
    trig = STORE.get("trigger", trigger_id)
    if not trig:
        return None
    mid = trig.get("merchant_id") or (trig.get("payload") or {}).get("merchant_id")
    merchant = STORE.get("merchant", mid)
    if not merchant:
        return None  # never message without real merchant data
    category = STORE.get("category", merchant.get("category_slug")) or {}
    cid = trig.get("customer_id")
    customer = STORE.get("customer", cid) if cid else None
    if cid and not customer:
        return None  # customer-facing trigger but we don't know the customer
    key = (trigger_id, STORE.version("trigger", trigger_id), STORE.version("merchant", mid),
           STORE.version("category", merchant.get("category_slug")), STORE.version("customer", cid))
    return {"trigger_id": trigger_id, "trigger": trig, "merchant_id": mid, "merchant": merchant,
            "category": category, "customer_id": cid, "customer": customer, "key": key}


def _compose(c: Dict[str, Any], use_llm: bool, llm_timeout: Optional[float] = None) -> Dict[str, Any]:
    ready = READY.get(c["key"])
    if ready:
        return ready
    msg = composer.compose(c["category"], c["merchant"], c["trigger"], c["customer"], use_llm=use_llm,
                           llm_timeout=llm_timeout)
    if msg["source"] == "llm":
        READY[c["key"]] = msg
    return msg


def _prewarm_worker():
    """Background: compose triggers as soon as they arrive, so /v1/tick is instant."""
    while True:
        tid = _prewarm_q.get()
        try:
            c = _gather(tid)
            if c and c["key"] not in READY:
                _compose(c, use_llm=True, llm_timeout=25)  # background: no rush
        except Exception as e:
            print(f"[prewarm] {tid}: {e}")
        time.sleep(60.0 / max(llm.RPM, 1) * 0.5)  # leave half the quota for live calls


threading.Thread(target=_prewarm_worker, daemon=True).start()


def _keep_awake():
    """Free Render instances sleep after 15 min with no inbound traffic. Render sets
    RENDER_EXTERNAL_URL; calling our own public URL every 10 min counts as traffic."""
    import urllib.request
    url = os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(url.rstrip("/") + "/v1/healthz", timeout=20).read()
        except Exception as e:
            print(f"[keepalive] {e}")


threading.Thread(target=_keep_awake, daemon=True).start()


def _clock_looks_simulated(now_t: Optional[dt.datetime]) -> bool:
    """True if `now` fits the dataset's timeline. If most stored triggers are already
    expired at `now`, the caller is using wall-clock time against an older simulated
    dataset, and expiry can't be judged reliably, so we don't drop everything."""
    if not now_t:
        return False
    exps = [_parse_time(t.get("expires_at")) for t in STORE.all("trigger").values()]
    exps = [e for e in exps if e]
    if not exps:
        return False
    expired = sum(1 for e in exps if e < now_t)
    return expired / len(exps) <= 0.5


def plan_tick(now: Optional[str], trigger_ids: List[str]) -> List[Dict[str, Any]]:
    now_t = _parse_time(now)
    check_expiry = _clock_looks_simulated(now_t)
    candidates = []
    for tid in trigger_ids:
        c = _gather(str(tid))
        if not c:
            continue
        if str(c["merchant_id"]) in replies.BLOCKED_MERCHANTS:
            continue  # merchant opted out: restraint
        exp = _parse_time(c["trigger"].get("expires_at"))
        if check_expiry and exp and exp < now_t:
            continue  # stale trigger: sending it would be a bad decision
        if c["customer"] and not _customer_ok(c["customer"]):
            continue  # no consent: don't message the customer
        sk = composer.suppression_key(c["trigger"], c["merchant_id"])
        if sk in STORE.sent_suppression_keys:
            continue  # already sent this one
        c["suppression_key"] = sk
        c["urgency"] = float(c["trigger"].get("urgency") or 2)
        candidates.append(c)
    candidates.sort(key=lambda c: (-c["urgency"], c["trigger_id"]))  # most urgent first, deterministic
    chosen, used = [], set()
    for c in candidates:
        recipient = (c["merchant_id"], c["customer_id"])
        if recipient in used:
            continue  # one message per recipient per tick: no spam
        used.add(recipient)
        chosen.append(c)
        if len(chosen) >= MAX_ACTIONS:
            break
    return chosen


def _customer_ok(customer: Dict[str, Any]) -> bool:
    from .facts import customer_can_be_messaged
    return customer_can_be_messaged(customer)


def _conversation_id(c: Dict[str, Any]) -> str:
    who = c["customer_id"] or c["merchant_id"]
    return f"conv_{who}_{c['trigger']['kind']}_{c['trigger_id'][-6:]}"


@app.post("/v1/tick")
async def tick(request: Request):
    data = await body_json(request)
    trigger_ids = [t if isinstance(t, str) else (t or {}).get("id") for t in data.get("available_triggers") or []]
    started = time.time()
    plan = plan_tick(data.get("now"), [t for t in trigger_ids if t])
    futures = [(POOL.submit(_compose, c, True), c) for c in plan]
    actions = []
    for fut, c in futures:
        remaining = TICK_BUDGET_S - (time.time() - started)
        try:
            msg = fut.result(timeout=max(0.05, remaining))
        except Exception:
            msg = _compose(c, False)  # too slow or failed -> instant grounded template
        STORE.sent_suppression_keys[c["suppression_key"]] = time.time()
        conv_id = _conversation_id(c)
        replies.remember(conv_id, merchant_id=c["merchant_id"], customer_id=c["customer_id"],
                         trigger_id=c["trigger_id"], next_step=msg["next_step"], bot_bodies=[msg["body"]],
                         history=[{"from": "bot", "text": msg["body"]}])
        actions.append({
            "conversation_id": conv_id, "merchant_id": c["merchant_id"], "customer_id": c["customer_id"],
            "send_as": msg["send_as"], "trigger_id": c["trigger_id"],
            "template_name": msg["template_name"], "template_params": msg["template_params"],
            "body": msg["body"], "cta": msg["cta"], "suppression_key": msg["suppression_key"],
            "rationale": msg["rationale"],
        })
    return {"actions": actions}


@app.post("/v1/reply")
async def reply(request: Request):
    data = await body_json(request)
    return replies.handle_reply(data, STORE.get)
