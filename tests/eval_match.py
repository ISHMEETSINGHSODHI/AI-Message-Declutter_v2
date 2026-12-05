"""Needs SIE_API_KEY.  python tests/eval_match.py
Scores task matching on the labelled messages. This produces your 'Proof' numbers.
Each message is matched only against the sender's own client's tasks."""
import sys, json, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent import sie_tools
from agent.normalize import scope_segments

d = pathlib.Path(__file__).resolve().parents[1] / "data"
L = json.loads((d/"ledger.json").read_text(encoding="utf-8"))
M = json.loads((d/"messages.json").read_text(encoding="utf-8"))
G = json.loads((d/"owner.json").read_text(encoding="utf-8"))["guardrails"]["match"]
client_of = {c["phone"]: c["id"] for c in L["contacts"] if c["type"] == "client"}

rows, ok_status, ok_id = [], 0, 0
for m in M:
    e = m["expected"]
    if e["match_target"] != "task" or m["duplicate_of"] or m["sender_phone"] not in client_of:
        continue
    cands = [t for t in L["tasks"] if t["client_id"] == client_of[m["sender_phone"]]]
    segs = scope_segments(m["text"])
    rs = [sie_tools.match(x, cands, threshold=G["threshold"], margin=G["margin"]) for x in segs]
    if isinstance(e["match_id"], list):          # multi-item document: compare the set of matched ids
        got_ids = sorted(x["id"] for x in rs if x["id"])
        r = {"status": "matched" if got_ids else "no_match", "id": ",".join(got_ids) or None,
             "confidence": min(x["confidence"] for x in rs)}
        s_ok = r["status"] == e["match_status"]; i_ok = got_ids == sorted(e["match_id"])
        e = {**e, "match_id": ",".join(sorted(e["match_id"]))}
    else:
        r = rs[0]
        s_ok = r["status"] == e["match_status"]; i_ok = (r["id"] == e["match_id"])
    ok_status += s_ok; ok_id += i_ok
    rows.append((m["id"], e["match_status"], r["status"], e["match_id"], r["id"], r["confidence"], "ok" if s_ok and i_ok else "MISS"))
print(f"{'msg':4} {'want':9} {'got':9} {'want_id':12} {'got_id':12} {'conf':6}")
for r in rows: print(f"{r[0]:4} {r[1]:9} {r[2]:9} {str(r[3]):12} {str(r[4]):12} {r[5]:<6} {r[6]}")
print(f"\nstatus accuracy {ok_status}/{len(rows)}   id accuracy {ok_id}/{len(rows)}")
print("If there are MISSes: look at the confidence column, then adjust threshold/margin in data/owner.json or improve the task 'text' aliases.")
