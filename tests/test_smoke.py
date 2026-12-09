"""Run: python -m pytest -q   (uses fake data shaped like the challenge examples)"""
from fastapi.testclient import TestClient

from app.main import app
from app.store import STORE

client = TestClient(app)


def push(scope, cid, payload, version=1):
    return client.post("/v1/context", json={"scope": scope, "context_id": cid, "version": version,
                                            "payload": payload, "delivered_at": "2026-04-20T10:00:00Z"}).json()


def setup_module():
    push("category", "dentists", {"slug": "dentists", "peer_benchmarks": {"ctr": 3.0}})
    push("merchant", "m_001_drmeera", {"identity": {"name": "Dr. Meera", "locality": "South Delhi", "category": "dentists"},
                                       "performance": {"ctr": 2.1, "calls_30d": 41},
                                       "offers": [{"title": "Dental Cleaning", "price": 299}]})
    push("trigger", "trg_1", {"kind": "research_digest", "merchant_id": "m_001_drmeera", "priority": "high",
                              "payload": {"headline": "Fluoride varnish cuts caries by 37% in adults"}})


def test_health_and_metadata():
    h = client.get("/v1/healthz").json()
    assert h["status"] == "ok" and h["contexts_loaded"]["merchant"] >= 1
    assert "team_name" in client.get("/v1/metadata").json()


def test_context_idempotent():
    a = push("merchant", "m_x", {"identity": {"name": "X"}}, version=1)
    b = push("merchant", "m_x", {"identity": {"name": "Y"}}, version=1)
    assert b.get("noop") and STORE.get("merchant", "m_x")["identity"]["name"] == "X"
    push("merchant", "m_x", {"identity": {"name": "Z"}}, version=2)
    assert STORE.get("merchant", "m_x")["identity"]["name"] == "Z"


def test_tick_and_reply():
    r = client.post("/v1/tick", json={"now": "2026-04-20T10:05:00Z", "available_triggers": ["trg_1", "missing"]}).json()
    assert len(r["actions"]) == 1
    a = r["actions"][0]
    print(a["body"])
    assert "Dr. Meera" in a["body"] and "299" in a["body"]
    # same trigger again -> suppressed
    r2 = client.post("/v1/tick", json={"now": "2026-04-20T10:10:00Z", "available_triggers": ["trg_1"]}).json()
    assert r2["actions"] == []
    cid = a["conversation_id"]
    assert client.post("/v1/reply", json={"conversation_id": cid, "from_role": "merchant", "message": "Yes please", "turn_number": 2}).json()["action"] == "send"
    assert client.post("/v1/reply", json={"conversation_id": cid, "from_role": "merchant", "message": "Thank you for contacting us, we will get back", "turn_number": 3}).json()["action"] == "wait"
    assert client.post("/v1/reply", json={"conversation_id": cid, "from_role": "merchant", "message": "STOP this is spam", "turn_number": 4}).json()["action"] == "end"
