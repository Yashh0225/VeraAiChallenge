"""Phase 4: talk to the LLM.

- Provider is chosen with env vars, so you can switch without code changes:
    LLM_PROVIDER = gemini | openai | groq | none
    LLM_API_KEY  = your key
    LLM_MODEL    = optional model override
- temperature 0 + a cache keyed on the prompt -> same input gives same output
  (the judge checks that answers are stable).
- Any error or timeout returns None, and the caller falls back to a template.
  The bot must never crash or go silent.
"""
import hashlib
import json
import os
import threading
import urllib.request
from typing import Optional

PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()
API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
DEFAULT_MODELS = {"gemini": "gemini-3.8-flash", "openai": "gpt-4o-mini", "groq": "llama-3.3-70b-versatile"}
MODEL = os.getenv("LLM_MODEL") or DEFAULT_MODELS.get(PROVIDER, "")
TIMEOUT = float(os.getenv("LLM_TIMEOUT", "12"))

_cache: dict = {}
_lock = threading.Lock()


def enabled() -> bool:
    return PROVIDER != "none" and bool(API_KEY)


def _post_json(url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _call(system: str, user: str) -> str:
    if PROVIDER == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }
        data = _post_json(url, body, {"x-goog-api-key": API_KEY})
        return data["candidates"][0]["content"]["parts"][0]["text"]
    base = {"openai": "https://api.openai.com/v1", "groq": "https://api.groq.com/openai/v1"}.get(
        PROVIDER, os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"))
    body = {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    data = _post_json(f"{base}/chat/completions", body, {"Authorization": f"Bearer {API_KEY}"})
    return data["choices"][0]["message"]["content"]


def complete_json(system: str, user: str) -> Optional[dict]:
    if not enabled():
        return None
    key = hashlib.sha256((MODEL + system + user).encode()).hexdigest()
    with _lock:
        if key in _cache:
            return _cache[key]
    try:
        text = _call(system, user).strip()
        if text.startswith("```"):
            text = text.strip("`").split("\n", 1)[-1]
        result = json.loads(text)
    except Exception as e:  # network error, timeout, bad JSON...
        print(f"[llm] fallback: {type(e).__name__}: {e}")
        return None
    with _lock:
        _cache[key] = result
    return result
