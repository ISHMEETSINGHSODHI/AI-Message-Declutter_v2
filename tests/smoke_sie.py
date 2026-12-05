"""Check every configured SIE model responds. Run this first.

    python tests/smoke_sie.py

Needs SIE_API_KEY in .env. Each check is independent and reports its own
failure, so a model that is not in your catalogue names itself instead of
breaking the whole run.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from agent import sie_tools as s

TASKS = [
    {"id": "T101", "text": "Login page bug fix. sign in problem, login page ka bug"},
    {"id": "T102", "text": "Stock report export to Excel. excel sheet, stock sheet"},
]

checks, failed = [], []


def run(label: str, model: str, fn):
    try:
        out = fn()
        checks.append((label, model, "ok", str(out)[:110]))
    except Exception as e:                                       # noqa: BLE001
        checks.append((label, model, "FAIL", repr(e)[:110]))
        failed.append(label)


run("encode", s.EMBED_MODEL, lambda: s.embed(["Hello from SIE"]).shape)
run("match", s.EMBED_MODEL,
    lambda: s.match("bhai login ka bug fix hua?", TASKS)["id"])
run("score (rerank)", s.RERANK_MODEL,
    lambda: [(c["id"], round(c["rerank_score"], 4)) for c in s.rerank("login bug", TASKS)])
run("match + rerank", f"{s.EMBED_MODEL} + {s.RERANK_MODEL}",
    lambda: s.match("login ka bug", TASKS, use_rerank=True)["stage"])
run("extract (NER)", s.NER_MODEL,
    lambda: s.extract_entities("Paid 25000 rupees to Dev Kumar on 5 Dec 2026",
                               ["person", "amount", "date"]))
run("extract (PII guard)", s.PII_MODEL,
    lambda: s.find_pii("call me on 9826011111 and pay dev@okaxis"))
run("chat (reasoning engine)", s.LLM_MODEL,
    lambda: s.chat([{"role": "user", "content": "Reply with one word: ready"}],
                   max_tokens=8)["content"])

print(f"{'check':24} {'model':40} {'':6} detail")
for label, model, status, detail in checks:
    print(f"{label:24} {model:40} {status:6} {detail}")

print("\n" + s.stats.table())

if failed:
    print(f"\n{len(failed)} failed: {', '.join(failed)}")
    print("Check the model id against your catalogue:")
    print("  python -c \"from agent.sie_tools import get_client; "
          "print([m['name'] for m in get_client().list_models()])\"")
    sys.exit(1)

print(f"\nall {len(checks)} SIE checks passed")
s.save_cache()
