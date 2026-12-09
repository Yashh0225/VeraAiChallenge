"""Mini version of magicpin's harness (testing-brief §4) for local runs.

    uvicorn app.main:app --port 8080          # terminal 1
    python scripts/local_harness.py           # terminal 2  (BOT_URL to override)

Pushes the expanded dataset like the real warmup (5 categories, 50 merchants,
200 customers), then pushes triggers in waves and calls /v1/tick with a
simulated clock, printing every message the bot decides to send.
"""
import json
import os
import urllib.request
from pathlib import Path

BOT = os.getenv("BOT_URL", "http://localhost:8080").rstrip("/")
EXP = Path(__file__).resolve().parent.parent / "expanded"


def call(method, path, body=None):
    req = urllib.request.Request(BOT + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def push_dir(scope, folder):
    n = 0
    for f in sorted((EXP / folder).glob("*.json")):
        d = json.loads(f.read_text())
        cid = d.get("slug") or d.get("customer_id") or d.get("merchant_id") or d.get("id")
        n += bool(call("POST", "/v1/context", {"scope": scope, "context_id": cid, "version": 1, "payload": d,
                                              "delivered_at": "2026-04-26T09:45:00Z"}).get("accepted"))
    return n


print("healthz:", call("GET", "/v1/healthz"))
print("pushed:", {s: push_dir(s, f) for s, f in [("category", "categories"), ("merchant", "merchants"), ("customer", "customers")]})
print("healthz after warmup:", call("GET", "/v1/healthz")["contexts_loaded"])

pairs = json.loads((EXP / "test_pairs.json").read_text())["pairs"]
tids = [p["trigger_id"] for p in pairs]
for t in tids:
    d = json.loads((EXP / "triggers" / f"{t}.json").read_text())
    call("POST", "/v1/context", {"scope": "trigger", "context_id": t, "version": 1, "payload": d})

import time
wait = int(os.getenv("WAIT_AFTER_TRIGGERS", "0"))
if wait:
    print(f"waiting {wait}s so the bot can pre-compose with the LLM...")
    time.sleep(wait)
minute = 30
for i in range(0, len(tids), 10):
    now = f"2026-04-26T10:{minute:02d}:00Z"
    res = call("POST", "/v1/tick", {"now": now, "available_triggers": tids[i:i + 10]})
    print(f"\n=== tick {now}: {len(res['actions'])} actions")
    for a in res["actions"]:
        print(f"\n[{a['trigger_id']}] -> {a['customer_id'] or a['merchant_id']} ({a['send_as']}, cta={a['cta']})\n{a['body']}")
    minute += 5

conv = res["actions"][0]["conversation_id"] if res["actions"] else "conv_x"
for turn, msg in enumerate(["Ok let's do it. What's next?", "Btw can you help me file GST?", "Stop messaging me, useless."], start=2):
    print(f"\nmerchant: {msg}\nbot: {call('POST', '/v1/reply', {'conversation_id': conv, 'from_role': 'merchant', 'message': msg, 'turn_number': turn})}")
