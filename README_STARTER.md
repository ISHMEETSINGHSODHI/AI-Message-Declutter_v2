# Starter pack v3

```
run_demo.py            python run_demo.py (real SIE) or --offline (no key). Writes out/results.json, audit.jsonl, digest.md
data/                  ledger.json, messages.json (20 labelled), owner.json (guardrails), intents.json (intent prototypes)
agent/sie_tools.py     SIE: embed, match (matched/ambiguous/no_match), extract_entities, rerank (optional)
agent/intent.py        SIE embeddings -> intent (nearest prototype phrase)
agent/pipeline.py      the agent: lane -> fields -> match -> rules -> guarded template reply -> approval queue
agent/rules.py         overdue, invoice matching (plain code)
agent/guard.py         outgoing-message guard (plain code)
agent/approvals.py     approval queue with owner/manager roles + audit log
agent/templates.py     reply templates: English, Hindi, Hinglish
tests/                 test_offline, test_pipeline_offline (no key) | smoke_sie, eval_match, eval_pipeline (need key)
```
Voice/photo/PDF messages use `text` as stand-in for transcription/OCR (`fixture_text: true`).
