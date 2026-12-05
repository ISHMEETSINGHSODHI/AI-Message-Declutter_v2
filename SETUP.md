# Setup, and running this on a real inbox

Two parts. The first gets the demo running in about five minutes. The second is
what changes when real messages and real money are involved.

---

## 1. Local setup

### Prerequisites

Python 3.11 or newer (developed on 3.13) and a SIE API key from the
[SIE console](https://superlinked.com/docs/quickstart).

### Install

```bash
git clone <your-repo> && cd infer-a-thon-agent
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### Configure

```bash
cp .env.example .env
```

Open `.env` and set `SIE_API_KEY`. Everything else has a working default.

`.env` is gitignored. Keep it that way — a key in git history is a key you have
to rotate.

### Check SIE is reachable

```bash
python tests/smoke_sie.py
```

This exercises encode, match, score and extract against each configured model
and names the one that failed if any did. Run it before anything else; most
"the agent is broken" turns out to be a model id that is not in your catalogue.

To see what your account can actually reach:

```bash
python -c "from agent.sie_tools import get_client; \
print('\n'.join(sorted(m['name'] for m in get_client().list_models())))"
```

### Run

```bash
streamlit run app.py              # the interface, on http://localhost:8501
python run_demo.py                # batch the 20 sample messages
python run_demo.py --offline      # same, no API key, no credits spent
python tests/run_all.py           # all offline tests
```

Offline mode answers from the labels in `data/messages.json`. It proves the
rules, the policy layer and the approval queue; it does not exercise SIE. Use it
to demo the decision logic without spending credits, and `--offline` in CI.

---

## 2. Making it yours

Four files, in the order you will want to touch them. None of this is code.

### `data/ledger.json` — who and what you work on

Contacts, projects, tasks and invoices. `type` on a contact (`client`, `family`,
`friend`) decides which intents are even considered for a sender, so get it
right.

The `text` field on a task is what messages are matched against. Write it the
way clients talk, not the way your project tracker does:

```json
{
  "id": "T101",
  "title": "Login page bug fix",
  "text": "Login page bug fix. sign in problem, login page ka bug, password reset error"
}
```

Those aliases are doing real work. A task whose `text` is only its formal title
will not match "sign in nahi ho raha".

### `data/policy.yaml` — what the agent may do

Start from `defaults`, then override per intent. See the Guardrails tab in the
UI, or edit directly and run `python tests/test_policy.py`.

The settings that matter most on a real inbox:

| | |
|---|---|
| `auto_reply` | Start with `false` everywhere. Turn it on per intent once you have watched that intent behave for a week. |
| `intent_min_margin` | How close the top two intents may be before the agent refuses to act. Raise it for anything irreversible. |
| `requires_role` / `approval_over_inr` | Who can approve what, and above which rupee amount it has to be you. |
| `overdue_days_limit` | How long a client can be overdue before new work is held. Per intent, so a work order can be stricter than a question. |

### `data/intents.json` and `data/intent_descriptions.yaml` — what it recognises

Adding an intent means adding to both:

1. `intents.json` — five or six example phrases, in the languages your clients
   actually write in. These feed the embedding shortlist (stage 1).
2. `intent_descriptions.yaml` — one description of what the sender wants. This
   feeds the cross-encoder (stage 2) and is where most accuracy comes from.
3. `policy.yaml` — a block under `intents:` saying what the agent may do about
   it.

Then measure:

```bash
python tests/eval_intent.py
```

Look at **stage-1 recall@5** first. If the right intent is not in the shortlist,
no amount of description tuning helps — add more example phrases or raise
`shortlist_k`. Only once recall is 20/20 is it worth editing descriptions.

Write descriptions contrastively: say what separates this intent from the one it
gets confused with. And keep a sibling intent's vocabulary out of them. Putting
"by tomorrow" under `payment_promise` pulled in every message that mentioned a
deadline, which cost three correct answers.

### `agent/templates.py` — what it is allowed to say

11 templates, each in English, Hindi and Hinglish. No template contains an
amount, a price or a date, and `tests/test_memory_guard.py` enforces that by
rendering all of them through the guard.

If you add one, run the offline tests. A template that trips the guard is
blocked at send time, which looks like a mysterious silence rather than an error.

---

## 3. Connecting a real WhatsApp number

You need the WhatsApp Business Cloud API (Meta directly, or Twilio / Gupshup /
AiSensy as a BSP). A personal WhatsApp account cannot do this, and automating
one gets the number banned.

### Shape of it

```
WhatsApp Cloud API ──webhook──► your HTTPS endpoint
                                      │
                                      ▼
                             ingest.prepare(msg)      voice/image → text (SIE)
                                      │
                                      ▼
                             Pipeline.process(msg)    intent, match, guard
                                      │
                         ┌────────────┴────────────┐
                         ▼                         ▼
                   auto_reply                 approval queue
                   send via API            owner approves, then send
```

### A minimal webhook

```python
import os, json
from fastapi import FastAPI, Request, HTTPException
from agent.pipeline import Pipeline
from agent.policy import Policy
from agent.memory import Memory
from agent.ingest import prepare

app = FastAPI()
policy = Policy.load()
ledger = json.load(open("data/ledger.json"))
memory = Memory(policy.memory)
pipe = Pipeline(ledger, policy, audit_path="out/audit.jsonl", memory=memory)

@app.post("/webhook")
async def webhook(request: Request):
    if request.headers.get("x-hub-signature-256") != expected_signature(await request.body()):
        raise HTTPException(401)                     # verify before you trust it

    msg = to_internal_format(await request.json())   # see the field mapping below
    record = pipe.process(prepare(msg))

    reply = record.get("reply")
    if reply and reply["send_state"] == "auto_send":
        send_whatsapp(msg["sender_phone"], reply["text"])
    # everything else is already in pipe.queue, waiting for a human

    return {"ok": True}
```

Map their payload to the shape in `data/messages.json`:

| Internal | WhatsApp Cloud API |
|---|---|
| `id` | `messages[0].id` |
| `sender_phone` | `messages[0].from` (add the `+`) |
| `text` | `messages[0].text.body` |
| `modality` | `messages[0].type` → `text`/`voice`/`photo`/`pdf` |
| `media_file` | download `messages[0].{audio,image,document}.id`, save, pass the path |
| `received_at` | `messages[0].timestamp` as ISO 8601 |
| `language` | detect, or default to your most common |

### Before you point it at a real number

- **Verify the webhook signature.** Without it anyone can POST you a message
  claiming to be a client.
- **Reply inside the 24-hour window.** Outside it, WhatsApp only allows
  pre-approved template messages. The approval queue can easily sit longer than
  a day, so handle the expiry rather than discovering it.
- **Turn `auto_reply` off everywhere for the first week.** Watch the digest, see
  what it *would* have sent, then enable one intent at a time.
- **Replace `as_of` in `policy.yaml` with the real date.** It is pinned to
  `2026-12-05` for the sample data, and every overdue calculation depends on it.
- **Move the ledger to a database.** `ledger.json` is fine for a demo and wrong
  for concurrent webhook calls.
- **Persist the approval queue.** `ApprovalQueue` is in-memory, so a restart
  loses anything pending.
- **Keep `out/audit.jsonl`.** It is the only record of why the agent did what it
  did, and the first thing you will want when a client disputes something. Note
  that `Audit` truncates the file on construction — append instead if you are
  running a long-lived process.
- **Rate-limit per sender.** A loop between two bots is expensive in credits.

### Cost

Measured on the sample inbox: roughly **2 SIE credits per message** on the rule
path, about **40** on the LLM path. For a 50-message day that is ~100 credits if
you stay on rules, which is why `run_agent.py` defaults to rules and only
escalates when the classifier's margin was too thin to act on.

The embedding cache (`.cache/`) means prototypes and task text are encoded once,
not per message — the second run of the sample inbox makes zero embedding calls.
Keep the cache directory between runs.

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| `SIE <model> failed after 3 attempts` | Model not in your catalogue, or cold start longer than the retry window. Check `list_models()`. |
| Intent accuracy much worse than the README | Check `SIE_RERANK_MODEL`. The 0.6B reranker scores 9/20 against the 4B's 19/20. |
| Everything comes back `hold` with "intent not clear enough" | `intent_min_margin` too high for your messages, or stage-1 recall is missing the right intent. Run `tests/eval_intent.py`. |
| Replies silently `blocked_by_guard` | The template contains an amount, price or date. Run `tests/test_memory_guard.py`. |
| `no such tool` from the LLM engine | The model proposed a tool that is not registered. Harmless, it is told and retries. |
| First run slow, later runs fast | Serverless cold start plus a cold embedding cache. Expected. |
