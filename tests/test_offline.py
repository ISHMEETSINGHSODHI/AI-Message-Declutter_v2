"""Runs with no API key: python tests/test_offline.py"""
import sys, json, pathlib
import numpy as np
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent.normalize import find_amounts, find_dates, find_utr, has_relative_date, scope_segments
from agent import sie_tools

# --- amounts
assert find_amounts("Paid ₹25,000 to Dev") == [25000]
assert find_amounts("Budget: Rs 18,000/-") == [18000]
assert find_amounts("budget around 40k") == [40000]
assert find_amounts("Is the fee still 18k?") == [18000]
assert find_amounts("Rohan bol raha hoon, 15 hazaar ka payment kal kar dunga") == [15000]
assert find_amounts("1.5 lakh ka kaam") == [150000]
assert find_amounts("Aapne jeeta hai ₹10 lakh") == [1000000]
assert find_amounts("5 Dec 2026, UPI Ref No 426112345678") == []   # dates/UTR are not money
assert find_amounts("पाँच 2 हज़ार") == [2000]
# --- dates / UTR / relative
assert find_dates("Delivery: 20 Dec 2026") == ["2026-12-20"]
assert find_dates("5 Dec 2026, 10:41 AM") == ["2026-12-05"]
assert find_utr("UPI Ref No 426112345678 | 5 Dec") == ["426112345678"]
assert has_relative_date("kal client demo hai") and has_relative_date("इस हफ्ते पेमेंट")
assert not has_relative_date("Delivery: 20 Dec 2026")

# --- scope splitting for documents
assert scope_segments("WORK ORDER WO-77 | Scope: Appointment booking flow and SMS reminders | Budget: Rs 18,000/-") == ["Appointment booking flow", "SMS reminders"]
assert scope_segments("Hi, can you send the stock report as Excel by Monday?") == ["Hi, can you send the stock report as Excel by Monday?"]

# --- match() status logic with fake embeddings (no network)
def fake_embed(texts):
    vecs = {"q": [1,0,0], "a": [0.99,0.1,0], "b": [0.98,0.12,0], "far": [0,1,0]}
    v = np.array([vecs[t] for t in texts], dtype=float)
    return v / np.linalg.norm(v, axis=1, keepdims=True)
cands = lambda *ks: [{"id": k, "text": k} for k in ks]
r = sie_tools.match("q", cands("a", "far"), embed_fn=fake_embed)
assert r["status"] == "matched" and r["id"] == "a", r
r = sie_tools.match("q", cands("a", "b"), embed_fn=fake_embed)
assert r["status"] == "ambiguous" and r["id"] is None, r
r = sie_tools.match("q", cands("far"), embed_fn=fake_embed)
assert r["status"] == "no_match", r
assert sie_tools.match("q", [], embed_fn=fake_embed)["status"] == "no_match"

# --- dataset integrity
d = pathlib.Path(__file__).resolve().parents[1] / "data"
L = json.loads((d/"ledger.json").read_text(encoding="utf-8"))
M = json.loads((d/"messages.json").read_text(encoding="utf-8"))
phones = {c["phone"] for c in L["contacts"]}
task_ids = {t["id"] for t in L["tasks"]}; inv_ids = {i["id"] for i in L["invoices"]}
for m in M:
    e = m["expected"]
    if e["match_status"] == "matched":
        ids = e["match_id"] if isinstance(e["match_id"], list) else [e["match_id"]]
        assert all(i in (task_ids if e["match_target"] == "task" else inv_ids) for i in ids), m["id"]
print(f"OK: normalisers, match() logic, {len(M)} messages, "
      f"{len({m['sender_phone'] for m in M} - phones)} unknown senders")
