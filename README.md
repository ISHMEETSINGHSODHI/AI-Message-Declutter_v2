# WhatsApp Triage Agent

A freelance developer in India gets client work, family chat, invoices, payment
screenshots, voice notes and scams on one WhatsApp number, in English, Hindi and
Hinglish. This agent reads that inbox, works out what each message is asking
for, matches vague references ("the login thing") to real tasks and invoices,
and decides what happens next: an immediate safe reply, or a draft waiting for
a person.

It is built around one rule: **it never commits money, a date or a price.**
Anything that would is drafted, checked, and put in front of a human.

---

## What is real, and what is not yet

| | Status |
|---|---|
| Reading and deciding (intent, matching, extraction, guard) | **Real.** Every message goes through SIE models; see below. |
| Voice notes, payment screenshots, PDFs | **Real.** SIE Whisper, OCR and docling, tested on real files in `data/media/`. |
| Receiving WhatsApp messages | **Real code, simulated traffic.** `server.py` is a working webhook (signature check, retries, media download), tested with signed payloads in Meta's format. It has not yet been pointed at a real number, because that needs your Meta account. |
| Sending replies | **Dry run by default.** The send code is written against Meta's API, but nothing is sent until you add credentials and set `WHATSAPP_DRY_RUN=0`. |
| Clients, tasks, invoices | **Sample data.** `data/ledger.json` holds made-up clients. Replace it with yours. |

To try the whole path without a Meta account:

```bash
python tools/simulate_webhook.py --fresh   # 9 signed webhooks: text, voice, screenshot, PDF
streamlit run app.py                       # Live inbox tab: approve, edit or reject
```

To connect a real number, follow [SETUP.md](SETUP.md) step by step.

---

## Results

Two measurements. Read the second one.

**On the 20 sample messages** (`tests/eval_pipeline.py`): intent 19/20, action
20/20. These are the messages the intent descriptions were tuned against, so
this overstates real accuracy.

**On 24 messages never used for tuning** (`tests/eval_holdout.py`):

| | |
|---|---|
| Intent correct | 18/24 |
| Wrong, but a human sees it before anything happens | 4/24 |
| **Wrong, and the agent acted on its own** | **2/24** |
| Reply language detected correctly | 23/24 |

The two autonomous mistakes (h11, h16) were invitations read as small talk, so
the agent sent "busy, will talk later" instead of "can't confirm, will let you
know". Neither reply commits anything, but the agent did act on a wrong reading.

The holdout was written by the same author who tuned the descriptions, which
makes it easier than real traffic. The number that matters is the one from your
own messages: export a few weeks of chats, label 50 of them, and run the eval on
those.

**Cost**, measured with SIE's own credit counts: about **4–5 credits** per text
message on the rule path. A voice note adds about 22 (Whisper), a screenshot
about 36 (OCR), a PDF about 40 (docling). The LLM path cost 251 and 298 credits
on the two messages measured, which is why it only runs when the rules cannot
decide.

---

## Where SIE does the work

Every SIE call goes through `agent/sie_tools.py`, which also counts calls,
latency and credits per model (`stats.table()`).

| SIE operation | Model | Used for | Code |
|---|---|---|---|
| `encode` | `BAAI/bge-m3` | Intent shortlist, task matching, memory vectors | `sie_tools.embed`, `.match` |
| `score` | `Qwen/Qwen3-Reranker-4B` | Intent decision (stage 2), match reranking | `sie_tools.rerank`, `intent.py` |
| `extract` | `urchade/gliner_multi-v2.1` | Amounts, dates, people, invoice numbers; money written in words in outgoing drafts | `sie_tools.extract_entities`, `guard.model_guard` |
| `extract` | `superlinked/pii-redact` | Phone numbers, emails and UPI ids in outgoing drafts | `guard.model_guard` |
| `extract` | `openai/whisper-large-v3-turbo` | Voice notes to text (WhatsApp's OGG/Opus, no conversion) | `sie_tools.transcribe` |
| `extract` | `lightonai/LightOnOCR-3-4B` | Payment screenshots to text | `sie_tools.ocr` |
| `extract` | `docling` | PDFs to text, including scanned ones | `sie_tools.read_document` |
| `chat_completions` | `Qwen/Qwen3.8-27B-FP8` | Reasoning engine with tool calling | `sie_tools.chat`, `loop.py` |

### The reranker finding

On short Hinglish messages, `bge-m3` cosine scores bunch into roughly 0.53–0.75,
so the top two intents were often within 0.01 of each other. A cross-encoder
fixed that, but only at the right size:

| Intent decision | Sample-set accuracy |
|---|---|
| Embeddings only | 15/20 |
| + `Qwen3-Reranker-0.6B` | 9/20, worse than no reranker |
| + `Qwen3-Reranker-4B` | 19/20 |

The 0.6B model was confidently wrong: it called a status query an urgent bug at
0.95. If you fork this, check `SIE_RERANK_MODEL` before trusting any numbers.

---

## Per-task guardrails

`data/policy.yaml` has a `defaults` block and per-intent overrides. Everything
the agent may do is resolved from that one file through `agent/policy.py`.

```yaml
defaults:
  auto_reply: false
  requires_role: owner
  may_quote_price: false
  intent_min_margin: 0.05      # refuse to act on a near-tie
  overdue_days_limit: 30

intents:
  work_order:
    approval_over_inr: 20000   # above this, the manager must approve
    overdue_days_limit: 15     # stricter: this one commits money
  spam:
    intent_min_margin: 0.06    # blocking is irreversible, demand a clear margin
  urgent_bug:
    auto_reply: true           # send the "we're on it" ack immediately
```

Edit it in the **Guardrails** tab or by hand, then run
`python tests/test_policy.py`, which rejects a misspelled guardrail or an invalid
value instead of ignoring it. The live server reloads the file on the next
message; no restart needed.

**What the margin floors actually did.** On the sample set they never fired:
the improvement there came from the 4B reranker. On the holdout they fired
twice (h07, h12), with margins of 0.018 and 0.0007, and sent both to a person.
In both cases the top guess was actually right, so the floors cost two
accuracy points to avoid acting on a coin flip. That is the intended trade.

---

## The live path

```
WhatsApp ──► server.py  verify signature → store in SQLite → answer 200
                │
                ▼  background
            agent/live.py
              download media → SIE Whisper / OCR / docling → detect language
              → pipeline (SIE intent, matching, NER, guard)
              → safe reply sent now   OR   queued for you
                │
                ▼
            Live inbox tab: edit, Send / Reject / "I replied myself"
                │
                ▼
            WhatsApp ◄── reply, then delivery status back via webhook
```

Things it handles that a demo usually skips, each with a test in
`tests/test_live.py`:

- **Forged webhooks.** Anything without a valid `X-Hub-Signature-256` is
  refused, so a stranger cannot post a fake "payment done".
- **Retries.** Meta delivers at least once and retries for 7 days. The message
  id is the database key, so a retry does nothing.
- **Crashes.** Messages are saved before Meta gets its 200, and anything
  unfinished is processed again on restart.
- **Failures reach you.** An unreadable voice note or an SIE outage becomes a
  held queue item saying so. Nothing is dropped silently.
- **The 24-hour window.** WhatsApp only allows free-form replies within 24
  hours of the sender's last message. The UI shows the time left and refuses to
  attempt a send after it closes.
- **Usernames.** Since 2026 a sender may hide their number behind a username.
  They arrive with only a business-scoped id; the agent treats them as unknown
  senders and replies to that id.

---

## The agent, as building blocks

| Block | Where | What it is here |
|---|---|---|
| **Reasoning engine** | `agent/loop.py` | `RuleEngine` (the pipeline, ~4–5 credits) or `LLMEngine` (SIE tool-calling model, ~250–300). Same interface. |
| **Tools** | `agent/tools.py` | 11 tools over the ledger, SIE matching, NER, memory and the guard. Each declares read or write. |
| **Loop** | `agent/loop.py` | `AgentLoop` runs observe → think → act → check with a step budget, rules first, escalating to the LLM only on low confidence. |
| **Memory** | `agent/memory.py` | Embeddings on disk: catches reworded resends, recalls how similar messages were handled. |
| **Instructions** | `agent/loop.py` `SYSTEM_PROMPT` | Role, what it must never do, and an instruction to treat message text as data. |

```bash
python run_agent.py --llm --text "GST number change ho gaya, invoice update kar dena"
```

Write tools are refused by the registry, not by the prompt. When the model
reaches for one, that is its proposal and the loop stops there. So the worst a
confused or prompt-injected model can do is read the ledger and draft text that
still has to pass the guard and a person.

---

## Safety model

Models rank, read and classify. Plain code decides what commits.

- **SIE:** intent, matching, extraction, reading media. Allowed to be wrong,
  because everything after it is bounded by the next two points.
- **Plain code:** hold rules, invoice matching by exact amount, approval roles,
  the queue (`rules.py`, `approvals.py`, `store.py`).
- **The guard:** a regex floor that always blocks on a hit, then two SIE
  extractors (pii-redact for contact details, GLiNER for money in words) that
  can only add reasons. If SIE is unreachable the floor still holds. Measured:
  "fifteen thousand rupees" and "twenty-five thousand" are blocked, and none of
  the 33 template renders is falsely blocked.

**Known gap:** Hinglish spelled-out numbers ("pandrah hazaar") still pass both
layers. Today's replies are fixed templates with no amounts in them, so nothing
reaches this gap, but it matters if replies are ever generated.

---

## Known limitations

- **Accuracy on your messages is unknown** until you label some. See Results.
- **Invitations and small talk get confused** (both holdout autonomous errors).
  If that matters to you, set `auto_reply: false` for `chitchat`.
- **Serverless cold starts are slow.** The first OCR call took 169 seconds in
  testing; later calls took about 3. The webhook answers Meta immediately, so
  this delays the reply but loses nothing.
- **Group chats do not arrive.** Groups from the WhatsApp app are not passed to
  the API (Meta's coexistence docs list them as not synced), so
  `group_announcement` only fires for notices someone forwards to you directly.
- **The role picker is not a login.** Anyone at the UI can choose "manager".
  The UI only listens on 127.0.0.1 for that reason.
- **The ledger is a JSON file you edit by hand.** Contacts are matched by phone
  number, so a username-only sender is always "unknown".

---

## Setup

```bash
./setup.sh                             # one time: uv, Python 3.13, all dependencies, .env
# add your SIE_API_KEY to .env
uv run python tests/smoke_sie.py       # confirm SIE is reachable
uv run python tests/run_all.py         # offline tests, no key needed
uv run streamlit run app.py
```

`setup.sh` uses [uv](https://docs.astral.sh/uv/). Dependencies are declared in
`pyproject.toml` and pinned in `uv.lock`. Prefix commands with `uv run`, or run
`source .venv/bin/activate` once and use them as written below. Without uv:
`python -m venv venv && source venv/bin/activate && pip install -r requirements.txt`
(Python 3.12 or newer).

[SETUP.md](SETUP.md) covers connecting a real WhatsApp number. Design notes and
how to extend each part are in [ARCHITECTURE.md](ARCHITECTURE.md). How it was
built, with every measurement and every mistake along the way, is in
[WORKLOG.md](WORKLOG.md).

## Commands

| | |
|---|---|
| `streamlit run app.py` | The interface |
| `python server.py` | The WhatsApp webhook server |
| `python tools/simulate_webhook.py` | Signed test webhooks through the real path, always dry-run |
| `python run_demo.py` | Batch the 20 sample messages through SIE |
| `python run_demo.py --offline` | Same, label-driven, no API key |
| `python run_agent.py` | The agent loop, rules escalating to the LLM |
| `python tests/run_all.py` | All offline tests |
| `python tests/eval_holdout.py` | Accuracy on unseen messages (needs a key) |
| `python tests/eval_pipeline.py` | Accuracy on the sample set (needs a key) |
| `python tests/smoke_sie.py` | Check every SIE model responds |

## Layout

```
app.py                      Streamlit interface (Live inbox + sample tools)
server.py                   WhatsApp webhook server
run_demo.py / run_agent.py  batch pipeline / agent loop
tools/simulate_webhook.py   end-to-end test without Meta

agent/
  sie_tools.py              every SIE call, caching, retries, usage and credits
  live.py                   live message handling, approvals, delivery statuses
  whatsapp.py               signatures, payload parsing, media download, sending
  store.py                  SQLite: inbound, queue, outbound, audit
  ingest.py                 voice / image / PDF to text
  lang.py                   en / hi / hinglish detection
  policy.py                 per-intent guardrail resolution
  intent.py                 two-stage intent classification
  pipeline.py               the deterministic decision flow
  loop.py, tools.py         reasoning engines, agent loop, tool registry
  memory.py                 long-term memory, semantic dedupe
  guard.py                  outgoing-reply guard (rules + SIE)
  rules.py, normalize.py    overdue checks, invoice matching, amounts, dates
  templates.py              approved replies in en / hi / hinglish
  approvals.py, oracle.py   batch queue and audit; offline stand-in for SIE

data/
  policy.yaml               guardrails: defaults + per-intent overrides
  intent_descriptions.yaml  stage-2 descriptions (the main tuning dial)
  intents.json              stage-1 example phrases
  ledger.json               SAMPLE contacts, projects, tasks, invoices
  messages.json             20 labelled sample messages (tuning set)
  holdout.json              24 labelled messages never used for tuning
  media/                    a voice note, a screenshot and two PDFs, all synthetic
  owner.json                the original config format, still supported

var/                        live state (gitignored: real people's messages)
```

The files in `data/media/` were generated for testing: the voice note with
macOS text-to-speech, the screenshot and PDFs with Python. No real person's
data is in this repository.

## Licence

[MIT](LICENSE). Copyright (c) 2026 Ishmeet Singh Sodhi.
