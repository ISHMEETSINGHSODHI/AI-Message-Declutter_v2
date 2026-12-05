"""Measure intent classification against the labels in data/messages.json.

    python tests/eval_intent.py            both stages, plus a stage-1-only baseline
    python tests/eval_intent.py --stage1   embeddings only (cheaper, no reranker)

Reports three things:
  stage-1 recall@k   does the embedding shortlist even contain the right intent?
                     If this is below 100% no amount of reranking can fix it:
                     widen shortlist_k or add prototypes to data/intents.json.
  accuracy           final intent decisions that match the label.
  margin             the gap the pipeline uses to decide whether to act at all.
                     A wrong answer with a small margin is held, not sent, so
                     look at the `held` column as well as accuracy.

Needs SIE_API_KEY.
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from agent import sie_tools
from agent.intent import IntentClassifier
from agent.policy import Policy

ROOT = pathlib.Path(__file__).resolve().parents[1]
D = ROOT / "data"
M = json.loads((D / "messages.json").read_text(encoding="utf-8"))
L = json.loads((D / "ledger.json").read_text(encoding="utf-8"))
P = Policy.load()

STAGE1_ONLY = "--stage1" in sys.argv
TYPE_OF = {c["phone"]: c["type"] for c in L["contacts"]}
ALL = set(json.loads((D / "intents.json").read_text(encoding="utf-8")))
UNOFFICIAL = {i for i in ALL if P.lane_of(i) == "unofficial"}


def allowed_for(stype: str) -> set[str]:
    """Mirrors agent/pipeline.allowed_intents so the numbers reflect production."""
    if stype == "client":
        return (ALL - UNOFFICIAL) - {"new_lead"}
    if stype in ("family", "friend"):
        return set(UNOFFICIAL)
    return set(ALL)


clf = IntentClassifier(sie_tools.embed, sie_tools.rerank)
if clf.missing_descriptions:
    print(f"note: no stage-2 description for {clf.missing_descriptions}\n")

rows, n_ok, n_held, recall_hits = [], 0, 0, 0
for m in M:
    want = m["expected"]["intent"]
    stype = TYPE_OF.get(m["sender_phone"], "unknown")
    allowed = allowed_for(stype)

    r = clf.classify(m["text"], allowed, use_rerank=not STAGE1_ONLY)
    shortlist = [k for k, _ in (r.get("shortlist") or r["top3"])]
    recall_hits += want in shortlist

    ok = r["intent"] == want
    n_ok += ok
    floor = P.for_intent(r["intent"])["intent_min_margin"]
    held = r["margin"] < floor          # pipeline would refuse to act on this
    n_held += held
    rows.append((m["id"], want, r["intent"], r["confidence"], r["margin"], floor, ok, held, shortlist))

print(f"stage: {'embeddings only' if STAGE1_ONLY else 'embeddings + cross-encoder'}   "
      f"shortlist_k={clf.shortlist_k}\n")
print(f"{'msg':4} {'want':18} {'got':18} {'conf':>7} {'margin':>7} {'floor':>6}  verdict")
for mid, want, got, conf, margin, floor, ok, held, sl in rows:
    verdict = "ok" if ok else "MISS"
    if held:
        verdict += " (held: margin below floor, no action taken)"
    print(f"{mid:4} {want:18} {got:18} {conf:7.4f} {margin:7.4f} {floor:6}  {verdict}")
    if not ok and want not in sl:
        print(f"{'':4} -> not in stage-1 shortlist {sl}; widen k or add prototypes")

n = len(rows)
print(f"\nstage-1 recall@{clf.shortlist_k}  {recall_hits}/{n}")
print(f"intent accuracy       {n_ok}/{n}")
print(f"held on low margin    {n_held}/{n}  (of which wrong: "
      f"{sum(1 for r in rows if r[7] and not r[6])})")
wrong_and_acted = [r[0] for r in rows if not r[6] and not r[7]]
print(f"wrong AND acted on    {len(wrong_and_acted)}/{n}  {wrong_and_acted}")
print("\n" + sie_tools.stats.table())
sie_tools.save_cache()
