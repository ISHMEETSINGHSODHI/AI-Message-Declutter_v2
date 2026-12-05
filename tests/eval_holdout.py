"""Accuracy on messages the system was never tuned on.  Needs SIE_API_KEY.

    python tests/eval_holdout.py

The 19/20 on data/messages.json is measured on the same messages the intent
descriptions were tuned against, so it overstates real accuracy. This runs the
real pipeline (SIE intent, matching, NER, guard; language detected, not
labelled) on data/holdout.json and reports:

  intent accuracy      how often the label is right
  wrong but safe       a wrong label that still ended with a human
  wrong and autonomous a wrong label the agent acted on by itself. This is
                       the number that matters for a real inbox.

Do not tune descriptions or prototypes against this file. Once you have, it
is just another training set and you need a new one.
"""
import json
import pathlib
import sys

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from agent import sie_tools
from agent.lang import detect
from agent.pipeline import Pipeline
from agent.policy import Policy

AUTONOMOUS = {"auto_reply", "auto_reply_holding", "block", "digest_only"}

L = json.loads((root / "data/ledger.json").read_text(encoding="utf-8"))
H = json.loads((root / "data/holdout.json").read_text(encoding="utf-8"))["messages"]
P = Policy.load()
pipe = Pipeline(L, P)

msgs = [{"id": h["id"], "sender_phone": h["sender_phone"], "modality": "text",
         "language": detect(h["text"]), "text": h["text"], "media_file": None,
         "fixture_text": False, "received_at": f"{P.today()}T{9 + i // 6:02d}:{(i * 7) % 60:02d}",
         "expected": {}, "duplicate_of": None} for i, h in enumerate(H)]

rows = []
for h, m in zip(H, msgs):
    r = pipe.process(m)
    it = r["intent"] or {}
    got = it.get("intent")
    if got == "unclear":
        got = f"unclear({it.get('candidate')})"
    reply = r.get("reply") or {}
    autonomous = r["action"] in AUTONOMOUS or reply.get("send_state") == "auto_send"
    rows.append({"id": h["id"], "want": h["intent"], "got": got, "ok": got == h["intent"],
                 "conf": it.get("confidence"), "margin": it.get("margin"),
                 "action": r["action"], "autonomous": autonomous,
                 "lang_ok": m["language"] == h["language"], "lang": m["language"],
                 "lang_want": h["language"]})

print(f"{'id':4} {'want':18} {'got':26} {'margin':>7}  {'action':19} result")
for x in rows:
    if x["ok"]:
        res = "ok"
    elif x["autonomous"]:
        res = "WRONG, ACTED ALONE"
    else:
        res = "wrong, but a human sees it"
    print(f"{x['id']:4} {x['want']:18} {x['got']:26} {str(x['margin']):>7}  {x['action']:19} {res}")

n = len(rows)
ok = sum(x["ok"] for x in rows)
wrong_safe = sum((not x["ok"]) and not x["autonomous"] for x in rows)
wrong_auto = [x["id"] for x in rows if not x["ok"] and x["autonomous"]]
lang_ok = sum(x["lang_ok"] for x in rows)

print(f"\nintent accuracy        {ok}/{n}")
print(f"wrong but safe         {wrong_safe}/{n}")
print(f"wrong and autonomous   {len(wrong_auto)}/{n}  {wrong_auto}")
print(f"language detection     {lang_ok}/{n}  "
      + str([(x['id'], x['lang_want'], x['lang']) for x in rows if not x['lang_ok']]))
print("\nSIE usage:")
print(sie_tools.stats.table())
s = sie_tools.stats.summary()
print(f"\n~{s['total_credits'] / n:.1f} credits per message (text only, warm embedding cache)")
sie_tools.save_cache()
