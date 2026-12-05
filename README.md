# WhatsApp Triage Agent

A freelance developer in India gets client work, family chat, invoices, payment
screenshots, voice notes and scams on one WhatsApp number, in English, Hindi and
Hinglish. This agent reads that inbox, works out what each message is asking
for, matches vague references ("the login thing") to real tasks and invoices,
and decides what to do with it.

The rule it is built around: **it never commits money, a date or a price.**
Anything that would is drafted, checked, and put in front of a human.

```
streamlit run app.py
```

Five tabs: **Try a message** (paste anything, watch every SIE call and the
decision), **Inbox** (batch the samples, inspect any row), **Guardrails** (edit
the per-intent policy, save to YAML), **Approvals** (approve or reject as owner
or manager), **Memory & SIE** (what it remembers, and credits spent).

---

## Results

Measured on the 20 labelled messages in `data/messages.json`
(`python tests/eval_pipeline.py`):

| | lane | intent | **action** |
|---|---|---|---|
| Embeddings only (where this started) | 20/20 | 15/20 | 17/20 |
| Two-stage, with per-intent margin floors | 20/20 | **19/20** | **20/20** |

Action accuracy is the number that matters: it is what the owner actually
experiences. The one remaining intent miss (m04, "can you send the stock report
as Excel by Monday?" — genuinely ambiguous between new work and a document
request) still produces the correct action, because routing does not depend on
getting the label exactly right.

Task matching is 8/8 on status and id (`python tests/eval_match.py`).

Cost per message, measured: about **2 SIE credits** on the rule path,
about **40** on the LLM path. That ratio is why the default is rules first.

---

## Where SIE does the work

Every SIE call goes through `agent/sie_tools.py`.

| Operation | Model | Used for | Code |
|---|---|---|---|
| `encode` | `BAAI/bge-m3` | Intent shortlist, task matching, memory vectors | `sie_tools.embed`, `.match` |
| `score` | `Qwen/Qwen3-Reranker-4B` | Intent stage 2, match reranking | `sie_tools.rerank`, `intent.py` |
| `extract` | `urchade/gliner_multi-v2.1` | Amounts, dates, people, invoice numbers | `sie_tools.extract_entities` |
| `extract` | `superlinked/pii-redact` | Second guard layer on outgoing drafts | `guard.model_guard` |
| `chat_completions` | `Qwen/Qwen3.8-27B-FP8` | Reasoning engine, tool calling | `sie_tools.chat`, `loop.py` |
| `encode` | `openai/whisper-large-v3-turbo` | Voice notes to text | `sie_tools.transcribe` |
| `encode` | `lightonai/LightOnOCR-3-4B` | Payment screenshots and PDFs to text | `sie_tools.ocr` |

### The reranker finding

Intent classification on short Hinglish text is the hard part. `bge-m3` cosine
scores all bunch into roughly 0.53–0.75, so the top two intents were routinely
within 0.01 of each other — one message separated its top two by 0.0011, which
is a coin flip the agent was treating as a decision.

Adding a cross-encoder fixed that, but **only at the right size**:

| Stage 2 | Intent accuracy |
|---|---|
| None (embeddings only) | 15/20 |
| `Qwen/Qwen3-Reranker-0.6B` | 9/20 — *worse than no reranker* |
| `Qwen/Qwen3-Reranker-4B` | 19/20 |

The 0.6B model was confidently wrong (it called a status query an urgent bug at
0.95). If you fork this, check `SIE_RERANK_MODEL` before trusting the numbers.

Stage 1 recall@5 is 20/20, so the shortlist always contains the right answer and
stage 2 only has to pick from five. The tuning surface is
`data/intent_descriptions.yaml`, and the descriptions have to be written
*contrastively* — an early version put "by tomorrow" under `payment_promise` and
every message mentioning a deadline started landing there.

---

## Per-task guardrails

`data/policy.yaml` has a `defaults` block and per-intent overrides. Everything
the agent is allowed to do is resolved from one file, through
`agent/policy.py`, so "what may this thing do?" is answerable by reading
config rather than tracing code.

```yaml
defaults:
  auto_reply: false
  requires_role: owner
  may_quote_price: false
  intent_min_margin: 0.05      # refuse to act on a near-tie
  overdue_days_limit: 30

intents:
  work_order:
    approval_over_inr: 20000   # above this, a manager is not enough
    requires_role: manager
    overdue_days_limit: 15     # stricter: this one commits money

  spam:
    intent_min_margin: 0.06    # blocking is irreversible, demand a clear margin

  money_request:
    intent_min_margin: 0.02    # confused with spam; must not be blocked silently

  urgent_bug:
    auto_reply: true           # send the "we're on it" ack immediately
    intent_min_margin: 0.03    # better to over-escalate than sit on an outage
```

Edit it in the **Guardrails** tab, or by hand, then run
`python tests/test_policy.py` — it rejects a typo'd guardrail name or an invalid
value instead of ignoring it.

The margin floors are what turned 17/20 actions into 20/20. The pipeline used to
have a confidence floor that could never fire (scores never dropped that low)
and no margin check at all, so a 0.0011 margin became a confident wrong action.
Now a near-tie routes to a human with both candidates named.

---

## The agent, as building blocks

```
         ┌─ ingest ──────── voice/photo/pdf → text          SIE ASR, OCR
         │
message ─┼─ observe ─────── sender, language, modality
         │
         ├─ think ───────── RuleEngine   deterministic, ~2 credits
         │                  LLMEngine    tool-calling, ~40 credits
         │
         ├─ act ─────────── read tools   free to call
         │                  write tools  refused → approval queue
         │
         ├─ check ───────── guard: regex floor + SIE PII
         │
         └─ remember ────── embeddings on disk, dedupe + recall
```

| Block | Where | What it is here |
|---|---|---|
| **Reasoning engine** | `agent/loop.py` | `RuleEngine` (the pipeline) or `LLMEngine` (SIE tool-calling model). Same interface, chosen per run. |
| **Tools** | `agent/tools.py` | 11 tools over the ledger, SIE matching, NER, memory and the guard. Each declares read or write. |
| **Loop** | `agent/loop.py` | `AgentLoop` drives observe→think→act→check with a step budget, and can escalate from one engine to the other. |
| **Memory** | `agent/memory.py` | Short-term is the per-message record. Long-term is embeddings on disk: semantic dedupe plus "what did we decide last time?" |
| **Instructions** | `agent/loop.py` `SYSTEM_PROMPT` | Role, the things it must never do, and an instruction to treat message text as data. |

```bash
python run_agent.py                 # rules first, LLM only where rules give up
python run_agent.py --llm           # LLM engine on every message
python run_agent.py --llm --text "GST number change ho gaya, invoice update kar dena"
```

### Why the LLM cannot do damage

Write tools are refused by the registry, not by the prompt:

```
tool  check_overdue        ok       {"invoice_id": "INV-2026-009", "days": 51}
tool  render_reply         ok       "Invoice INV-2026-009 clear hone ke baad..."
tool  check_reply          ok       {"allowed": true, "reasons": []}
tool  queue_for_approval   REFUSED  needs human approval; propose it instead
```

Reaching for a write tool *is* the proposal, and that is where the loop stops.
So the worst a confused or prompt-injected model achieves is reading the ledger
and drafting text that still has to clear the guard and a human. The LLM widens
what the agent can **understand**, never what it can **do**.

It earns its place on messages outside the fourteen known intents. Given "GST
number change ho gaya hai, invoice me update kar dena", it checked the client,
found the 51-day overdue invoice, noted it had no tool to edit a GST number and
refused to invent one, and proposed holding — none of which the fixed pipeline
has a branch for.

---

## Safety model

Models rank, read and classify. Plain code decides what commits. Concretely:

- **Intent, matching, extraction** — SIE. Allowed to be wrong, because
  every path out of them is bounded by the next two items.
- **Hold rules, invoice matching by amount, approval roles, the queue** — plain
  code in `agent/rules.py` and `agent/approvals.py`. Exact numbers are what
  rules are good at, and a model must never decide what needs approval.
- **The guard** — two layers, in order. The regex floor in `agent/guard.py` is
  the hard floor: a rule hit always blocks and the model layer can only *add*
  reasons, never remove one. If SIE is unreachable the guard degrades to the
  floor and stays safe rather than becoming permissive, and records that it did.

All 11 shipped templates are verified against the guard in all 3 languages by
`tests/test_memory_guard.py`.

**Known gap:** Hinglish spelled-out numerals ("pandrah hazaar") are caught by
neither guard layer. `superlinked/pii-redact` catches "fifteen thousand rupees"
at 0.70 and UPI handles at 0.99, but not the transliterated form. Nothing
reaches this today because the templates contain no amounts; it matters if you
replace templates with generated replies.

---

## Setup

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # add your SIE_API_KEY
python tests/smoke_sie.py       # confirm SIE is reachable
streamlit run app.py
```

Full instructions, including connecting a real WhatsApp number, are in
[SETUP.md](SETUP.md). Design notes and how to extend each part are in
[ARCHITECTURE.md](ARCHITECTURE.md).

---

## Commands

| | |
|---|---|
| `streamlit run app.py` | The interface |
| `python run_demo.py` | Batch the sample inbox with real SIE |
| `python run_demo.py --offline` | Same, label-driven, no API key |
| `python run_agent.py` | The agent loop, rules escalating to the LLM |
| `python tests/run_all.py` | All offline tests, no API key |
| `python tests/eval_pipeline.py` | End-to-end accuracy, needs a key |
| `python tests/eval_intent.py` | Intent accuracy and stage-1 recall |
| `python tests/eval_match.py` | Task matching accuracy |
| `python tests/smoke_sie.py` | Check every SIE model responds |

Outputs land in `out/`: `results.json`, `digest.md` (the owner's daily summary),
`audit.jsonl` (every decision, with its rule and reason).

---

## Layout

```
app.py                      Streamlit interface
run_demo.py                 batch pipeline
run_agent.py                agent loop (rules / LLM)

agent/
  sie_tools.py              every SIE call, caching, retries, usage stats
  policy.py                 per-intent guardrail resolution
  intent.py                 two-stage intent classification
  pipeline.py               the deterministic decision flow
  loop.py                   reasoning engines + observe/think/act loop
  tools.py                  tool registry, read/write permissions
  memory.py                 long-term memory, semantic dedupe
  guard.py                  outgoing-reply guard (rules + SIE)
  rules.py                  overdue checks, invoice matching
  ingest.py                 voice/photo/pdf → text
  normalize.py              amounts, dates, UPI refs, scope segments
  templates.py              approved replies, en/hi/hinglish
  approvals.py              approval queue + audit log
  oracle.py                 offline stand-in for SIE

data/
  policy.yaml               guardrails: defaults + per-intent overrides
  intent_descriptions.yaml  stage-2 descriptions (the main tuning dial)
  intents.json              stage-1 example phrases
  ledger.json              contacts, projects, tasks, invoices
  messages.json             20 labelled sample messages
  owner.json                the original config, still supported
```

`data/owner.json` is the pre-policy config format. It still works
(`--legacy` on `run_demo.py` and `eval_pipeline.py`) and
`Policy.from_owner_dict` reproduces the original behaviour exactly, so the
before/after numbers above are comparable.

---

## Licence

No licence chosen yet, so default copyright applies and nobody else may reuse
this. Add a `LICENSE` file if you want people to.
