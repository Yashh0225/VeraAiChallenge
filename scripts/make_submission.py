"""Build submission.jsonl (challenge-brief §7.2) for the 30 canonical test pairs.

Usage:
    python dataset/generate_dataset.py --seed-dir dataset --out expanded
    python scripts/make_submission.py            # uses LLM if LLM_API_KEY is set
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bot import compose  # noqa: E402

EXP = ROOT / "expanded"


def load(kind, cid):
    p = EXP / kind / f"{cid}.json"
    return json.loads(p.read_text()) if cid and p.exists() else None


def main():
    pairs = json.loads((EXP / "test_pairs.json").read_text())["pairs"]
    out = []
    for pair in pairs:
        trig = load("triggers", pair["trigger_id"])
        merchant = load("merchants", pair["merchant_id"])
        category = load("categories", merchant["category_slug"])
        customer = load("customers", pair.get("customer_id"))
        msg = compose(category, merchant, trig, customer)
        out.append({"test_id": pair["test_id"], **msg})
        print(f"\n[{pair['test_id']}] {trig['kind']} -> {merchant['merchant_id']}\n{msg['body']}")
    (ROOT / "submission.jsonl").write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in out) + "\n")
    print(f"\nWrote {len(out)} lines to submission.jsonl")


if __name__ == "__main__":
    main()
