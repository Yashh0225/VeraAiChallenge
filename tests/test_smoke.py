"""Run: python -m pytest -q   (uses the official seed data in dataset/)"""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import composer
from app.main import app

client = TestClient(app)
DS = Path(__file__).resolve().parent.parent / "dataset"
CATS = {f.stem: json.loads(f.read_text()) for f in (DS / "categories").glob("*.json")}
MERCHANTS = {m["merchant_id"]: m for m in json.loads((DS / "merchants_seed.json").read_text())["merchants"]}
CUSTOMERS = {c["customer_id"]: c for c in json.loads((DS / "customers_seed.json").read_text())["customers"]}
TRIGGERS = {t["id"]: t for t in json.loads((DS / "triggers_seed.json").read_text())["triggers"]}


def push(scope, cid, payload, version=1):
    return client.post("/v1/context", json={"scope": scope, "context_id": cid, "version": version,
                                            "payload": payload, "delivered_at": "2026-04-26T10:00:00Z"})


def setup_module():
    client.post("/v1/teardown")
    for k, v in CATS.items():
        push("category", k, v)
    for k, v in MERCHANTS.items():
        push("merchant", k, v)
    for k, v in CUSTOMERS.items():
        push("customer", k, v)
    for k, v in TRIGGERS.items():
        push("trigger", k, v)


def test_health_and_metadata():
    h = client.get("/v1/healthz").json()
    assert h["contexts_loaded"] == {"category": 5, "merchant": 10, "customer": 15, "trigger": 25}
    assert "team_name" in client.get("/v1/metadata").json()


def test_context_versioning():
    r = push("merchant", "m_001_drmeera_dentist_delhi", MERCHANTS["m_001_drmeera_dentist_delhi"], 1)
    assert r.status_code == 409 and r.json()["reason"] == "stale_version"
    assert push("bogus", "x", {}).status_code == 400


def test_every_seed_trigger_composes_without_invented_numbers():
    for t in TRIGGERS.values():
        m = MERCHANTS[t["merchant_id"]]
        c = CUSTOMERS.get(t.get("customer_id"))
        out = composer.compose(CATS[m["category_slug"]], m, t, c, use_llm=False)
        sheet = composer.facts.build_fact_sheet(CATS[m["category_slug"]], m, t, c)
        assert composer.validate(out["body"], sheet, []) is None, (t["id"], out["body"])
        assert out["send_as"] == ("merchant_on_behalf" if c else "vera")


def test_tick_then_replies():
    r = client.post("/v1/tick", json={"now": "2026-04-26T10:35:00Z",
                                      "available_triggers": ["trg_001_research_digest_dentists", "trg_003_recall_due_priya"]}).json()
    assert len(r["actions"]) == 2
    a = next(x for x in r["actions"] if x["trigger_id"] == "trg_001_research_digest_dentists")
    assert "JIDA" in a["body"] and "2,100" in a["body"]
    again = client.post("/v1/tick", json={"now": "2026-04-26T10:40:00Z", "available_triggers": ["trg_001_research_digest_dentists"]}).json()
    assert again["actions"] == []  # suppression: never send the same thing twice
    cid = a["conversation_id"]
    rep = lambda msg, n: client.post("/v1/reply", json={"conversation_id": cid, "merchant_id": a["merchant_id"],
                                                        "from_role": "merchant", "message": msg, "turn_number": n}).json()
    ok = rep("Ok lets do it. Whats next?", 2)
    assert ok["action"] == "send" and "would you" not in ok["body"].lower()
    assert rep("can you help me with GST filing?", 3)["action"] == "send"
    assert rep("Stop messaging me. This is useless spam.", 4)["action"] == "end"


def test_auto_reply_backoff():
    auto = "Thank you for contacting us! Our team will respond shortly."
    acts = [client.post("/v1/reply", json={"conversation_id": f"conv_auto_{i}", "merchant_id": "m_003_studio11_salon_hyderabad",
                                           "from_role": "merchant", "message": auto, "turn_number": i + 1}).json()["action"]
            for i in range(1, 4)]
    assert acts == ["send", "wait", "end"]


def test_expired_trigger_is_skipped_on_simulated_clock():
    r = client.post("/v1/tick", json={"now": "2026-04-27T10:00:00Z", "available_triggers": ["trg_010_ipl_match_delhi"]}).json()
    assert r["actions"] == []


def test_llm_output_is_validated(monkeypatch):
    from app import llm
    monkeypatch.setattr(llm, "API_KEY", "x")
    monkeypatch.setattr(llm, "PROVIDER", "gemini")
    m, t = MERCHANTS["m_001_drmeera_dentist_delhi"], TRIGGERS["trg_001_research_digest_dentists"]
    good = '{"body": "Dr. Meera, JIDA Oct 2026 p.14: 2,100-patient trial, 38% fewer caries with 3-month recall. Want me to draft a patient note?", "rationale": "digest"}'
    monkeypatch.setattr(llm, "_call", lambda s, u, timeout: good)
    assert composer.compose(CATS["dentists"], m, t, None)["source"] == "llm"
    bad = '{"body": "Dr. Meera, 4,000 patients saw 55% gains! Reply YES.", "rationale": "x"}'
    monkeypatch.setattr(llm, "_call", lambda s, u, timeout: bad)
    llm._cache.clear()
    out = composer.compose(CATS["dentists"], m, t, None)
    assert out["source"] == "template" and "4,000" not in out["body"]
