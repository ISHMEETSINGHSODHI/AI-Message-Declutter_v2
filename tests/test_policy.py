"""Policy resolution and tool permissions. No API key, no network.

    python tests/test_policy.py

Run this after editing data/policy.yaml: it will tell you about a typo'd
guardrail or an invalid value before a demo does.
"""
import json
import pathlib
import sys

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from agent.policy import OVERRIDABLE, Policy, PolicyError
from agent.tools import ToolRegistry, build_registry

ok = 0


def check(label, cond):
    global ok
    assert cond, f"FAILED: {label}"
    ok += 1


# ---------------------------------------------------------------- the real file
P = Policy.load(root / "data" / "policy.yaml")
check("policy.yaml loads", P.defaults and P.intents)
check("owner name present", P.owner.get("name"))

# every intent the pipeline can emit must resolve to a complete guardrail set
from agent.pipeline import ALL_INTENTS
REQUIRED = {"lane", "auto_reply", "requires_role", "match_target", "match_threshold",
            "match_margin", "intent_min_score", "intent_min_margin", "on_no_match",
            "on_low_confidence", "overdue_days_limit"}
for intent in ALL_INTENTS:
    g = P.for_intent(intent)
    missing = REQUIRED - set(g)
    check(f"{intent} resolves every guardrail (missing {missing})", not missing)

# overrides actually override, and defaults actually fall through
wo = P.for_intent("work_order")
check("work_order overrides approval_over_inr", wo["approval_over_inr"] == 20000)
check("work_order overdue limit is stricter than default",
      wo["overdue_days_limit"] < P.defaults["overdue_days_limit"])
check("work_order inherits may_quote_price from defaults",
      wo["may_quote_price"] == P.defaults["may_quote_price"])
check("work_order records what was overridden",
      "approval_over_inr" in wo["_overridden"] and "may_quote_price" not in wo["_overridden"])

# approval authority must rise with the amount, never fall. This regressed once:
# a refactor made small work orders need the manager and big ones only the owner.
from agent.approvals import RANK
from agent.oracle import oracle_deps
from agent.pipeline import Pipeline

_ledger = json.loads((root / "data" / "ledger.json").read_text(encoding="utf-8"))
_msgs = json.loads((root / "data" / "messages.json").read_text(encoding="utf-8"))
_m07 = next(m for m in _msgs if m["id"] == "m07")            # budget Rs 18,000
_big = {**_m07, "id": "m07-big", "text": _m07["text"].replace("18,000", "35,000")}
for label, pol in [("policy.yaml", P), ("owner.json", Policy.from_owner_dict(
        json.loads((root / "data" / "owner.json").read_text(encoding="utf-8"))))]:
    pipe = Pipeline(_ledger, pol, oracle_deps(_msgs + [_big]))
    small, big = pipe.process(_m07), pipe.process(_big)
    check(f"{label}: an 18k work order needs the owner", small["requires_role"] == "owner")
    check(f"{label}: a 35k work order needs the manager", big["requires_role"] == "manager")
    check(f"{label}: authority never falls as the amount rises",
          RANK[big["requires_role"]] >= RANK[small["requires_role"]])
    q = pipe.queue
    check(f"{label}: the owner cannot approve the 35k order",
          q.decide(big["queue_id"], True, "dev", "owner")["ok"] is False)
    check(f"{label}: the manager can", q.decide(big["queue_id"], True, "asha", "manager")["ok"])

# irreversible actions must demand a wider margin than cheap ones
check("spam needs a clearer margin than request",
      P.for_intent("spam")["intent_min_margin"] > P.for_intent("request")["intent_min_margin"])

# nothing may quote a price or commit money by default
for intent in ALL_INTENTS:
    g = P.for_intent(intent)
    check(f"{intent} may not quote a price", g["may_quote_price"] is False)
    check(f"{intent} may not commit money", g["may_commit_money"] is False)

# lanes partition cleanly
unofficial = P.intents_in_lane("unofficial")
check("unofficial lane is the expected five",
      unofficial == {"spam", "chitchat", "invite", "money_request", "group_announcement"})

# ------------------------------------------------------------------ validation
for bad, why in [
    ({"defaults": {"lane": "official"}, "intents": {"spam": {"nonsense": 1}}}, "unknown key"),
    ({"defaults": {"lane": "sideways"}}, "bad lane"),
    ({"defaults": {"requires_role": "intern"}}, "bad role"),
    ({"defaults": {"lane": "official"}, "intents": {"spam": "yes"}}, "intent not a mapping"),
    ({}, "no defaults"),
]:
    try:
        Policy(bad)
        raise AssertionError(f"FAILED: accepted invalid policy ({why})")
    except PolicyError:
        ok += 1

try:
    P.set_override("spam", "not_a_guardrail", True)
    raise AssertionError("FAILED: set_override accepted an unknown guardrail")
except PolicyError:
    ok += 1

check("OVERRIDABLE covers every default key",
      not (set(P.defaults) - OVERRIDABLE - {"checks"}))

# --------------------------------------------------------------- legacy bridge
legacy = Policy.from_owner_dict(
    json.loads((root / "data" / "owner.json").read_text(encoding="utf-8")))
check("legacy work_order keeps its manager limit",
      legacy.for_intent("work_order")["approval_over_inr"] == 20000)
check("legacy has no margin floor (it predates the feature)",
      legacy.for_intent("request")["intent_min_margin"] == 0.0)
check("legacy routes task intents to tasks",
      legacy.for_intent("status_query")["match_target"] == "task")
check("legacy routes payment intents to invoices",
      legacy.for_intent("payment_proof")["match_target"] == "invoice")
check("Policy.coerce accepts a legacy dict",
      isinstance(Policy.coerce({"guardrails": {}, "name": "x"}), Policy))
check("Policy.coerce passes a Policy straight through", Policy.coerce(P) is P)

# ------------------------------------------------------------ round-trip a save
tmp = root / "out" / "policy_roundtrip.yaml"
tmp.parent.mkdir(exist_ok=True)
P.set_override("chitchat", "auto_reply", False)
P.save(tmp)
again = Policy.load(tmp)
check("saved override survives a reload", again.for_intent("chitchat")["auto_reply"] is False)
P.clear_override("chitchat", "auto_reply")
tmp.unlink(missing_ok=True)

# ------------------------------------------------------------ tool permissions
ledger = json.loads((root / "data" / "ledger.json").read_text(encoding="utf-8"))
reg = build_registry(ledger, P, memory=None, allow_writes=False)

writes = [t["name"] for t in reg.describe() if t["writes"]]
check("there is at least one write tool", writes)
check("write tools are hidden from the default schema list",
      not any(s["function"]["name"] in writes for s in reg.schemas()))

denied = reg.call("queue_for_approval", {"message_id": "m1", "action": "x", "reason": "y"})
check("write tool is refused without approval", denied["ok"] is False)
check("refusal explains itself", "approval" in denied["error"])

check("unknown tool fails cleanly", reg.call("nope", {})["ok"] is False)
check("bad JSON arguments fail cleanly", reg.call("lookup_contact", "{not json")["ok"] is False)
check("wrong arguments fail cleanly", reg.call("lookup_contact", {"nope": 1})["ok"] is False)

got = reg.call("lookup_contact", {"phone": "+919826011111"})
check("read tool works", got["ok"] and got["result"]["id"] == "C1")
check("unknown number is reported, not invented",
      reg.call("lookup_contact", {"phone": "+910000000000"})["result"]["type"] == "unknown")
check("every call is recorded for audit", len(reg.calls) >= 6)

r2 = ToolRegistry(allow_writes=True)
r2.add("w", "writes", {"type": "object", "properties": {}}, lambda: "done", writes=True)
check("write tool runs when writes are allowed", r2.call("w", {})["result"] == "done")

print(f"OK: {ok} checks - policy resolution, validation, legacy bridge, tool permissions")
