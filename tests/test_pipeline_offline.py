"""No key needed:  python tests/test_pipeline_offline.py
Drives the pipeline with label-based stand-ins for SIE, so this checks the RULES, guard and approval logic."""
import sys, json, pathlib
root = pathlib.Path(__file__).resolve().parents[1]; sys.path.insert(0, str(root))
from agent.pipeline import Pipeline
from agent.oracle import oracle_deps
from agent.guard import check_reply
from agent import templates

L, O, M = (json.loads((root/"data"/f).read_text(encoding="utf-8")) for f in ("ledger.json", "owner.json", "messages.json"))
p = Pipeline(L, O, oracle_deps(M))
R = {r["message_id"]: r for r in p.run(M)}

bad = [(m["id"], m["expected"]["action"], R[m["id"]]["action"]) for m in M if R[m["id"]]["action"] != m["expected"]["action"]]
assert not bad, f"action mismatches (id, want, got): {bad}"

# every official reply waits for approval; only unofficial / clarifying replies auto-send; nothing money-ish auto-sends
for r in R.values():
    rp = r["reply"]
    if not rp: continue
    assert rp["guard"]["allowed"], (r["message_id"], rp["guard"])
    if rp["send_state"] == "auto_send":
        assert r["lane"] == "unofficial" or r["action"] == "ask_sender", r["message_id"]
# specific behaviours
assert R["m06"]["rule"] == "overdue_invoice" and "51 days" in R["m06"]["reason"]
assert R["m05"]["action"] == "ask_sender" and "Admin dashboard" in R["m05"]["reply"]["text"]
assert R["m18"]["match"]["id"] == "INV-2026-014" and R["m18"]["match"]["partial"] is True   # 15,000 equals a PAID invoice: must not match it
assert R["m03"]["match"]["method"] == "amount_exact" and R["m17"]["match"]["id"] == "INV-2026-014"
assert R["m16"]["action"] == "dedupe"
assert R["m14"]["lane"] == "unofficial" and R["m14"]["action"] == "hold"
assert R["m07"]["extracted"]["amounts"] == [18000]

# guard blocks what it should
for bad_text in ["Total is ₹18,000", "I'll deliver by 20 Dec 2026", "pay to dev@upi", "the price is fine", "call 9876543210", "Kal tak ho jayega, monday"]:
    assert not check_reply(bad_text)["allowed"], bad_text
for key in templates.T:                                   # every template in every language passes the guard
    for lang in ("en", "hi", "hinglish"):
        t = templates.render(key, lang, "Dev", invoice_id="INV-2026-009", options="A / B")
        assert check_reply(t)["allowed"], (key, lang, check_reply(t))

# approval roles
from agent.approvals import Audit, ApprovalQueue
q = ApprovalQueue(Audit())
iid = q.add({"message_id": "x", "action": "queue_for_owner", "reason": "big", "requires_role": "manager", "reply": {"send_state": "pending_owner_approval"}})
assert q.decide(iid, True, "dev", "owner") == {"ok": False, "error": "needs_manager"}
assert q.decide(iid, True, "asha", "manager")["ok"] and q.items[iid]["reply"]["send_state"] == "sent_after_approval"
print(f"OK: {len(M)} messages -> expected actions, guard, approval roles")
