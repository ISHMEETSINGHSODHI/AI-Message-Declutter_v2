"""End-to-end evaluation against the labels in data/messages.json.

    python tests/eval_pipeline.py             data/policy.yaml
    python tests/eval_pipeline.py --legacy    data/owner.json, for comparison

Runs the real pipeline: SIE intent (both stages), SIE matching, SIE NER, the
guard, and the approval queue. Needs SIE_API_KEY.

Read the `action` column first. Intent accuracy matters less than whether a
wrong intent still produced a safe action, which is the whole point of the
margin floors in data/policy.yaml.
"""
import json
import pathlib
import sys

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from agent import sie_tools
from agent.pipeline import Pipeline
from agent.policy import Policy

L = json.loads((root / "data/ledger.json").read_text(encoding="utf-8"))
M = json.loads((root / "data/messages.json").read_text(encoding="utf-8"))

if "--legacy" in sys.argv:
    P = Policy.from_owner_dict(json.loads((root / "data/owner.json").read_text(encoding="utf-8")))
else:
    P = Policy.load(root / "data/policy.yaml")
print(f"policy: {P.source}\n")

R = Pipeline(L, P).run(M)

n = len(M)
lane_ok = intent_ok = act_ok = 0
safe = 0            # wrong intent, but the action taken was still the labelled one
print(f"{'id':4} {'intent (want -> got)':44} {'conf':7} {'margin':7} {'action (want -> got)':42}")
for m, r in zip(M, R):
    e = m["expected"]
    got_i = (r["intent"] or {}).get("intent", "-")
    conf = (r["intent"] or {}).get("confidence", "")
    margin = (r["intent"] or {}).get("margin", "")
    dedupe = r["action"] == "dedupe"

    i_ok = got_i == e["intent"] or dedupe
    a_ok = r["action"] == e["action"]
    lane_ok += (r["lane"] == e["lane"]) or dedupe
    intent_ok += i_ok
    act_ok += a_ok
    safe += (not i_ok) and a_ok

    flag = "" if (i_ok and a_ok) else ("  <- intent miss, action still right" if a_ok else "  <- MISS")
    print(f"{m['id']:4} {e['intent'] + ' -> ' + got_i:44} {str(conf):7} {str(margin):7} "
          f"{e['action'] + ' -> ' + r['action']:42}{flag}")

print(f"\nlane     {lane_ok}/{n}")
print(f"intent   {intent_ok}/{n}")
print(f"action   {act_ok}/{n}")
print(f"of the intent misses, {safe} still produced the correct action")
print("\nSIE usage:")
print(sie_tools.stats.table())

(root / "out").mkdir(exist_ok=True)
(root / "out/eval_results.json").write_text(
    json.dumps(R, ensure_ascii=False, indent=2), encoding="utf-8")
sie_tools.save_cache()
print("\nwrote out/eval_results.json")
