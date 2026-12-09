"""Phase 4: talk to the LLM (Gemini by default).

Env vars (set them on Render, never commit them):
    LLM_PROVIDER = gemini | openai | groq | none
    LLM_API_KEY  = your key
    LLM_MODEL    = optional; for Gemini we try a list of models in order
    LLM_RPM      = requests per minute we allow ourselves (free tiers are small)

Design choices:
- temperature 0 + a cache keyed on the prompt: same input -> same output.
- a tiny rate limiter so we don't burn the free quota and get 429 errors.
- any error or timeout returns None; the caller falls back to a template.
"""
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()
API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY") or ""
TIMEOUT = float(os.getenv("LLM_TIMEOUT", "8"))
RPM = float(os.getenv("LLM_RPM", "12"))

GEMINI_MODELS = [m for m in [os.getenv("LLM_MODEL")] if m] + [
    # Measured from Render on 2026-12-09 (tiny prompt): 3.5-flash-lite 2.5s, 3.1-flash-lite 0.5s,
    # 3.6-flash ~36s (too slow for the judge's 10-30s budget), 3.8-flash free daily quota tiny.
    "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]
OTHER_DEFAULTS = {"openai": "gpt-4o-mini", "groq": "llama-3.3-70b-versatile"}

_cache: dict = {}
_lock = threading.Lock()
_calls: list = []           # timestamps of recent calls (rate limiter)
_dead_models: set = set()   # models that returned 404 for this key
_resting: dict = {}         # model -> time until which we skip it (after a 429)
_cooldown_until = 0.0       # after a 429 we pause LLM calls for a bit
STATS = {"calls": 0, "ok": 0, "errors": [], "rate_limited_skips": 0}  # visible at /v1/debug/llm


def _err(msg: str) -> None:
    print(f"[llm] {msg}")
    STATS["errors"] = (STATS["errors"] + [msg[:300]])[-10:]


def enabled() -> bool:
    return PROVIDER != "none" and bool(API_KEY)


def model_name() -> str:
    if PROVIDER == "gemini":
        now = time.time()
        return next((m for m in GEMINI_MODELS if m not in _dead_models and _resting.get(m, 0) < now), GEMINI_MODELS[-1])
    return os.getenv("LLM_MODEL") or OTHER_DEFAULTS.get(PROVIDER, "")


_no_thinking: set = set()


def _thinking_level(model: str) -> Optional[str]:
    if model in _no_thinking or not model.startswith("gemini-3") or "lite" in model:
        return None
    return os.getenv("LLM_THINKING", "low" if model.startswith("gemini-3.8") else "minimal")


def _post_json(url: str, body: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _call(system: str, user: str, timeout: float) -> str:
    if PROVIDER == "gemini":
        now = time.time()
        for model in [m for m in GEMINI_MODELS if m not in _dead_models and _resting.get(m, 0) < now]:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            gen = {"temperature": 0, "responseMimeType": "application/json"}
            level = _thinking_level(model)
            if level:  # less "thinking" = much lower latency; our task is wording, not reasoning
                gen["thinkingConfig"] = {"thinkingLevel": level}
            body = {"systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": gen}
            try:
                try:
                    data = _post_json(url, body, {"x-goog-api-key": API_KEY}, timeout)
                except urllib.error.HTTPError as e:
                    if e.code != 400 or "thinkingConfig" not in gen:
                        raise
                    _err(f"{model} rejected thinkingLevel={level}; retrying without it")
                    _no_thinking.add(model)
                    gen.pop("thinkingConfig")
                    data = _post_json(url, body, {"x-goog-api-key": API_KEY}, timeout)
            except urllib.error.HTTPError as e:
                if e.code == 404:  # model not available for this key: try the next one
                    _dead_models.add(model)
                    _err(f"model {model} not found, trying next")
                    continue
                if e.code in (500, 503):  # Google says the model is overloaded: try the next model now
                    _resting[model] = time.time() + 30
                    _err(f"{e.code} on {model} (overloaded), trying next")
                    continue
                if e.code == 429:  # this model's free quota is used up: rest it, try the next model
                    detail = e.read().decode(errors="ignore")
                    _resting[model] = time.time() + (3600 if "PerDay" in detail or "limit: 0" in detail else 60)
                    _err(f"429 on {model}: {detail[detail.find('quotaId'):][:160] or detail[:160]}")
                    continue
                raise
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        raise RuntimeError("no Gemini model available right now (all resting after 429)")
    base = {"openai": "https://api.openai.com/v1", "groq": "https://api.groq.com/openai/v1"}.get(
        PROVIDER, os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"))
    body = {"model": model_name(), "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    data = _post_json(f"{base}/chat/completions", body, {"Authorization": f"Bearer {API_KEY}"}, timeout)
    return data["choices"][0]["message"]["content"]


def _take_slot() -> bool:
    """Simple sliding-window rate limiter. False = over budget, use the template."""
    now = time.time()
    with _lock:
        if now < _cooldown_until:
            return False
        while _calls and now - _calls[0] > 60:
            _calls.pop(0)
        if len(_calls) >= RPM:
            return False
        _calls.append(now)
        return True


def cache_key(system: str, user: str) -> str:
    return hashlib.sha256((system + user).encode()).hexdigest()


def cached(system: str, user: str) -> Optional[dict]:
    return _cache.get(cache_key(system, user))


def complete_json(system: str, user: str, timeout: Optional[float] = None) -> Optional[dict]:
    global _cooldown_until
    if not enabled():
        return None
    key = cache_key(system, user)
    if key in _cache:
        return _cache[key]
    if not _take_slot():
        STATS["rate_limited_skips"] += 1
        return None
    STATS["calls"] += 1
    try:
        text = _call(system, user, timeout or TIMEOUT).strip()
        if text.startswith("```"):
            text = text.strip("`").split("\n", 1)[-1].rsplit("```", 1)[0]
        result, _ = json.JSONDecoder().raw_decode(text[text.find("{"):])  # first JSON object only
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _cooldown_until = time.time() + 20
        try:
            detail = e.read().decode()[:200]
        except Exception:
            detail = ""
        _err(f"HTTP {e.code} {detail}")
        return None
    except Exception as e:  # timeout, bad JSON, network...
        _err(f"{type(e).__name__}: {e}")
        return None
    STATS["ok"] += 1
    with _lock:
        _cache[key] = result
    return result
