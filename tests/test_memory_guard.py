"""Memory dedupe/recall and the two-layer guard. No API key, no network.

    python tests/test_memory_guard.py

SIE is replaced by a deterministic fake embedder so the logic around the model
is tested without the model. Model quality is a separate question, measured by
tests/eval_intent.py and tests/eval_match.py.
"""
import pathlib
import re
import sys
import tempfile

import numpy as np

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from agent.guard import check_reply, rule_guard
from agent.memory import Memory

ok = 0


def check(label, cond):
    global ok
    assert cond, f"FAILED: {label}"
    ok += 1


# A bag-of-words embedder: deterministic, offline, and close enough that
# rewordings land near each other the way real embeddings would.
VOCAB = {}


def fake_embed(texts):
    out = []
    for t in texts:
        toks = re.findall(r"\w+", t.lower())
        v = np.zeros(64, dtype=np.float32)
        for tok in toks:
            v[VOCAB.setdefault(tok, len(VOCAB) % 64)] += 1.0
        out.append(v / (np.linalg.norm(v) or 1.0))
    return np.stack(out)


# -------------------------------------------------------------------- memory
with tempfile.TemporaryDirectory() as td:
    cfg = {"path": str(pathlib.Path(td) / "mem"), "dedupe_threshold": 0.95,
           "dedupe_window_hours": 24, "recall_k": 3, "recall_min_score": 0.3}
    mem = Memory(cfg, embed_fn=fake_embed)
    check("memory starts empty", len(mem) == 0)

    m1 = {"id": "m01", "sender_phone": "+91982", "received_at": "2026-12-05T09:02",
          "text": "bhai login page ka bug fix ho gaya kya"}
    mem.remember_message(m1, {"intent": {"intent": "status_query"},
                              "action": "queue_for_owner", "reason": "matched T101"})
    check("one message remembered", len(mem) == 1)

    mem.remember_message(m1, {"intent": {}, "action": "x", "reason": "y"})
    check("the same id is not stored twice", len(mem) == 1)

    # identical text, different timestamp: the pipeline's exact-match key would
    # miss this because it includes received_at. Memory should catch it.
    resend = {**m1, "id": "m16", "received_at": "2026-12-05T11:30"}
    dup = mem.find_duplicate(resend)
    check("resend at a later time is caught", dup and dup["message_id"] == "m01")
    check("duplicate reports its similarity", dup["score"] >= 0.95)

    # same words, different sender: a genuinely different message
    other = {**resend, "id": "m99", "sender_phone": "+91999"}
    check("same text from another sender is not a duplicate",
          mem.find_duplicate(other) is None)

    # same sender, same text, three days later: a fresh question
    later = {**resend, "id": "m98", "received_at": "2026-12-08T09:02"}
    check("outside the window it is not a duplicate", mem.find_duplicate(later) is None)

    unrelated = {"id": "m02", "sender_phone": "+91982", "received_at": "2026-12-05T10:00",
                 "text": "invoice ki copy bhej dijiye"}
    check("an unrelated message is not a duplicate", mem.find_duplicate(unrelated) is None)

    mem.remember_message(unrelated, {"intent": {"intent": "document_request"},
                                     "action": "queue_for_owner", "reason": "INV-2026-014"})
    hits = mem.recall("login bug", k=3, min_score=0.1)
    check("recall finds the login message first", hits and hits[0]["message_id"] == "m01")
    check("recall returns the past decision", hits[0]["action"] == "queue_for_owner")
    check("recall respects k", len(mem.recall("login", k=1, min_score=0.0)) == 1)

    saved = mem.save()
    check("memory saves", saved is not None)
    reloaded = Memory(cfg, embed_fn=fake_embed)
    check("memory reloads from disk", len(reloaded) == 2)
    check("reloaded memory still dedupes",
          reloaded.find_duplicate(resend)["message_id"] == "m01")
    reloaded.clear()
    check("clear empties memory", len(reloaded) == 0)

# --------------------------------------------------------------------- guard
BLOCK = {
    "sure, 20k it is": "contains_amount",
    "the price will be shared": "mentions_price",
    "I will deliver by 5 Dec 2026": "commits_to_date",
    "call me on 9826011111": "contains_phone",
    "pay to dev@okaxis": "contains_upi_id",
    "share the OTP please": "mentions_credential",
}
for text, reason in BLOCK.items():
    rs = rule_guard(text)
    check(f"rule layer blocks {reason!r}", reason in rs)
    check(f"check_reply blocks {text!r}", not check_reply(text)["allowed"])

for text in ["Thanks, noted. Dev will get back to you shortly.",
             "Abhi thoda busy hoon, baad mein baat karta hoon.",
             "नोट कर लिया। Dev जल्द ही दस्तावेज़ भेज देंगे।"]:
    v = check_reply(text)
    check(f"approved template passes the guard: {text[:30]!r}", v["allowed"])

# every shipped template must pass its own guard, in every language
from agent import templates
PARAMS = {"options": "A / B", "invoice_id": "INV-1"}
for key, langs in templates.T.items():
    for lang in langs:
        text = templates.render(key, lang, "Dev", **PARAMS)
        check(f"template {key}/{lang} passes the guard", check_reply(text)["allowed"])

# the model layer may only ever add reasons, never clear one
clean = check_reply("Thanks, noted.", use_model=False)
check("model layer off is recorded", clean["model"] is None)


def fake_model_guard(text, min_score=0.5):
    return {"ok": True, "reasons": [], "spans": []}


import agent.guard as guard_mod

real = guard_mod.model_guard
guard_mod.model_guard = fake_model_guard
try:
    v = check_reply("sure, 20k it is", use_model=True)
    check("a permissive model cannot unblock a rule hit", v["allowed"] is False)
    check("the rule reason survives", "contains_amount" in v["reasons"])
finally:
    guard_mod.model_guard = real


def broken_model_guard(text, min_score=0.5):
    return {"ok": False, "reasons": [], "spans": [], "error": "network down"}


guard_mod.model_guard = broken_model_guard
try:
    v = check_reply("Thanks, noted.", use_model=True)
    check("guard still answers when SIE is unreachable", v["allowed"] is True)
    check("the failure is visible in the verdict", v["model"]["ok"] is False)
    v2 = check_reply("sure, 20k it is", use_model=True)
    check("rule floor holds when SIE is unreachable", v2["allowed"] is False)
finally:
    guard_mod.model_guard = real

print(f"OK: {ok} checks - memory dedupe/recall/persistence, guard layering, all templates")
