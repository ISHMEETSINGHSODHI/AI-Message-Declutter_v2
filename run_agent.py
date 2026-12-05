"""The agent loop, as opposed to the fixed pipeline.

    python run_agent.py                      rules first, LLM only where rules give up
    python run_agent.py --llm                force the LLM engine on every message
    python run_agent.py --llm -m m06         one message
    python run_agent.py --text "..."         an ad-hoc message

Why both engines exist:

  The rule pipeline handles the fourteen known intents for 4-5 SIE credits
  per text message (measured on 24 unseen messages). It cannot do anything
  sensible with a message that is none of those fourteen things.

  The LLM engine reasons from the tools instead of from a fixed flow, so it can
  handle the unexpected, but it cost 251 and 298 credits on the two messages it
  was measured on, 50 to 70 times the rule path, and needs 6 or 7 model calls
  of about 2 seconds each, some up to 7.
  Running it on everything wastes both.

So the default is rules first, escalating to the LLM only when the classifier's
margin was too thin to act on. Both engines are held to the same guard, the same
approval roles and the same read-only tool set.
"""
import argparse
import json
import pathlib
import sys

root = pathlib.Path(__file__).parent
sys.path.insert(0, str(root))

from agent import sie_tools
from agent.approvals import Audit, ApprovalQueue
from agent.loop import AgentLoop, LLMEngine, RuleEngine
from agent.pipeline import Pipeline
from agent.policy import Policy
from agent.tools import build_registry

ap = argparse.ArgumentParser()
ap.add_argument("--llm", action="store_true", help="use the LLM engine for every message")
ap.add_argument("-m", "--message", help="one message id, e.g. m06")
ap.add_argument("--text", help="process an ad-hoc message instead of the samples")
ap.add_argument("--sender", default="+919827022222", help="sender phone for --text")
ap.add_argument("--steps", type=int, default=8)
args = ap.parse_args()

ledger = json.loads((root / "data/ledger.json").read_text(encoding="utf-8"))
messages = json.loads((root / "data/messages.json").read_text(encoding="utf-8"))
policy = Policy.load()

if args.text:
    messages = [{"id": "m-live", "sender_phone": args.sender, "modality": "text",
                 "language": "hinglish", "text": args.text, "media_file": None,
                 "fixture_text": False,
                 "received_at": f"{policy.owner.get('as_of')}T12:00",
                 "expected": {}, "duplicate_of": None}]
elif args.message:
    messages = [m for m in messages if m["id"] == args.message] or messages[:1]

(root / "out").mkdir(exist_ok=True)
audit = Audit(str(root / "out/agent_audit.jsonl"))

from agent.memory import Memory
memory = Memory(policy.memory) if policy.memory.get("enabled") else None

pipeline = Pipeline(ledger, policy, audit_path=str(root / "out/audit.jsonl"), memory=memory)
registry = build_registry(ledger, policy, memory=memory, allow_writes=False,
                          queue=pipeline.queue)
llm = LLMEngine(registry, policy, max_steps=args.steps)

if args.llm:
    loop = AgentLoop(llm, audit=audit)
    print(f"engine: LLM only ({sie_tools.LLM_MODEL})\n")
else:
    loop = AgentLoop(RuleEngine(pipeline), audit=audit, escalate_to=llm)
    print(f"engine: rules, escalating to {sie_tools.LLM_MODEL} on low confidence\n")

for msg in messages:
    print("=" * 78)
    print(f"{msg['id']}  from {msg['sender_phone']}  [{msg['modality']}/{msg['language']}]")
    print(f"  {msg['text'][:150]}")
    print("-" * 78)

    out = loop.run_one(msg)
    for s in out.get("steps", []):
        if s["kind"] == "tool":
            flag = "ok" if s["ok"] else "REFUSED"
            detail = s.get("error") or json.dumps(s.get("result"), ensure_ascii=False,
                                                  default=str)
            print(f"  tool  {s['tool']:18} {flag:8} {detail[:150]}")
        elif s["kind"] == "proposal":
            print(f"  proposes: {s['arguments'].get('action')}")
        else:
            print(f"  {s['kind']}: {(s.get('content') or '')[:400]}")

    p = out.get("proposal") or {}
    rec = out.get("record") or {}
    print(f"\n  engine    {out['engine']}{'  (escalated)' if out.get('escalated') else ''}")
    print(f"  action    {rec.get('action') or p.get('action') or '-'}")
    print(f"  approver  {rec.get('requires_role') or p.get('requires_role') or '-'}")
    if p.get("reason"):
        print(f"  reasoning {p['reason'][:600]}")
    if p.get("reply") or (rec.get("reply") or {}).get("text"):
        print(f"  draft     {p.get('reply') or rec['reply']['text']}")
    print()

print("SIE usage:")
print(sie_tools.stats.table())
sie_tools.save_cache()
if memory:
    memory.save()
print(f"\naudit: out/agent_audit.jsonl")
