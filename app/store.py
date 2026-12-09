"""Phase 2: the memory of the bot.

The judge pushes "context" (categories, merchants, customers, triggers) to us.
We keep the latest version of each one in a simple in-memory dictionary.

Rules from the challenge:
- Same (scope, context_id, version) sent twice  -> do nothing (idempotent).
- Higher version                                  -> replace the old one.
- Lower version                                   -> ignore (stale update).
"""
import threading
import time
from typing import Any, Dict, Optional, Tuple

SCOPES = ("category", "merchant", "customer", "trigger")


def normalize_scope(scope: str) -> str:
    s = (scope or "").strip().lower()
    if s.endswith("ies"):
        s = s[:-3] + "y"
    elif s.endswith("s"):
        s = s[:-1]
    return s


class ContextStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (scope, context_id) -> {"version": int, "payload": dict, "stored_at": str}
        self._items: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # Messages we already sent, so we never repeat ourselves.
        self.sent_suppression_keys: Dict[str, float] = {}
        self.started_at = time.time()

    def upsert(self, scope: str, context_id: str, version: Any, payload: Any) -> Dict[str, Any]:
        scope = normalize_scope(scope)
        key = (scope, str(context_id))
        try:
            version_num = float(version)
        except (TypeError, ValueError):
            version_num = 0.0
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            existing = self._items.get(key)
            if existing is not None and version_num <= existing["version"]:
                # Same or older version: no-op. The spec answers 409 "stale_version".
                cur = existing["version"]
                return {"accepted": False, "reason": "stale_version",
                        "current_version": int(cur) if cur == int(cur) else cur}
            ack_id = f"ack_{context_id}_v{version}"
            self._items[key] = {"version": version_num, "payload": payload or {},
                                "stored_at": now, "ack_id": ack_id}
            return {"accepted": True, "ack_id": ack_id, "stored_at": now}

    def get(self, scope: str, context_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not context_id:
            return None
        item = self._items.get((normalize_scope(scope), str(context_id)))
        return item["payload"] if item else None

    def all(self, scope: str) -> Dict[str, Any]:
        scope = normalize_scope(scope)
        return {cid: v["payload"] for (s, cid), v in list(self._items.items()) if s == scope}

    def version(self, scope: str, context_id: Optional[str]) -> float:
        item = self._items.get((normalize_scope(scope), str(context_id)))
        return item["version"] if item else 0.0

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self.sent_suppression_keys.clear()

    def counts(self) -> Dict[str, int]:
        out = {s: 0 for s in SCOPES}
        for (s, _cid) in list(self._items.keys()):
            out[s] = out.get(s, 0) + 1
        return out


STORE = ContextStore()
