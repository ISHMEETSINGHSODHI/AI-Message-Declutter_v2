"""Batch run over data/messages.json.

    python run_demo.py              real SIE (needs SIE_API_KEY in .env)
    python run_demo.py --offline    label-driven stand-in, no key: rules only
    python run_demo.py --legacy     use data/owner.json instead of data/policy.yaml

Writes out/results.json, out/audit.jsonl and out/digest.md.
For the interactive version, run:  streamlit run app.py
"""
import json
import pathlib
import sys
from collections import defaultdict

root = pathlib.Path(__file__).parent
sys.path.insert(0, str(root))

from agent.pipeline import Pipeline
from agent.policy import Policy

OFFLINE = "--offline" in sys.argv
LEGACY = "--legacy" in sys.argv

ledger = json.loads((root / "data/ledger.json").read_text(encoding="utf-8"))
messages = json.loads((root / "data/messages.json").read_text(encoding="utf-8"))

if LEGACY:
    policy = Policy.from_owner_dict(json.loads((root / "data/owner.json").read_text(encoding="utf-8")))
else:
    policy = Policy.load(root / "data/policy.yaml")
print(f"policy: {policy.source}")

deps = memory = None
if OFFLINE:
    from agent.oracle import oracle_deps
    deps = oracle_deps(messages)
    policy.guard["use_sie_ner"] = False        # no network in offline mode
else:
    if policy.memory.get("enabled"):
        from agent.memory import Memory
        memory = Memory(policy.memory)

(root / "out").mkdir(exist_ok=True)
pipe = Pipeline(ledger, policy, deps, audit_path=str(root / "out/audit.jsonl"), memory=memory)
results = pipe.run(messages)

print(f"\n{'id':4} {'lane':10} {'intent':18} {'action':19} {'reply':22} reason")
for r in results:
    reply = r["reply"]["send_state"] if r["reply"] else "-"
    intent = (r["intent"] or {}).get("intent", "-")
    print(f"{r['message_id']:4} {r['lane'] or '-':10} {intent:18} {r['action']:19} "
          f"{reply:22} {r['reason']}")

(root / "out/results.json").write_text(
    json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

# ---- digest -----------------------------------------------------------------
BUCKET = {
    "queue_for_owner": "Needs your decision", "hold": "Needs your decision",
    "escalate_to_owner": "Needs your decision",
    "auto_reply": "Auto-handled", "auto_reply_holding": "Auto-handled",
    "ask_sender": "Auto-handled",
}
groups = defaultdict(list)
for r in results:
    groups[BUCKET.get(r["action"], "Ignored / digest only")].append(r)

lines = [f"# Daily digest for {policy.owner.get('name')} ({policy.owner.get('as_of')})\n"]
for title in ("Needs your decision", "Auto-handled", "Ignored / digest only"):
    rs = groups.get(title)
    if not rs:
        continue
    lines.append(f"## {title} ({len(rs)})")
    for r in rs:
        who = r["sender"]["name"] or r["sender"]["phone"]
        intent = r["intent"]["intent"] if r["intent"] else "duplicate"
        lines.append(f"- {r['message_id']} {who} [{intent}] {r['action']}: {r['reason']}")
    lines.append("")
(root / "out/digest.md").write_text("\n".join(lines), encoding="utf-8")

print("\nwrote out/results.json, out/audit.jsonl, out/digest.md")

if not OFFLINE:
    from agent import sie_tools
    print("\nSIE usage this run:")
    print(sie_tools.stats.table())
    sie_tools.save_cache()
    if memory is not None:
        memory.save()
