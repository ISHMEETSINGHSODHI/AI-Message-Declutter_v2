# Architecture

Why the pieces are arranged this way, and how to extend each one.

---

## The one idea

**Models rank, read and classify. Plain code decides what commits.**

A model deciding "this looks like a status query, confidence 0.91" is doing
something it is good at. A model deciding "this client's work can start despite
a 51-day overdue invoice" is doing something it has no business doing. The split
runs through the whole codebase:

| SIE decides | Plain code decides |
|---|---|
| What the message is about (`intent.py`) | Whether a sender is a known client (`pipeline.py`) |
| Which task it refers to (`sie_tools.match`) | Which invoice an exact amount matches (`rules.py`) |
| What values are in the text (`extract_entities`) | Whether an invoice is overdue (`rules.py`) |
| Whether a draft leaks PII (`guard.model_guard`) | Whether a draft may be sent at all (`guard.rule_guard`) |
| What an unusual message is asking for (`loop.LLMEngine`) | Who has to approve it (`approvals.py`) |

The right column is auditable, testable without a network, and cannot be talked
out of its position by a cleverly worded message.

---

## Request path

```
data/messages.json  or  a WhatsApp webhook
        │
        ▼
ingest.prepare ─────────── voice → SIE ASR, photo/pdf → SIE OCR
        │
        ▼
Pipeline.process
        │
        ├─ exact dedupe ── (phone, text, timestamp)
        ├─ semantic dedupe ─ memory.find_duplicate   SIE embeddings
        │
        ├─ _classify ───── rule shortcuts (UPI ref, Scope: field)
        │                  intent.classify           SIE encode → SIE score
        │                  margin floor from policy.for_intent(...)
        │
        ├─ _extract ────── regex normalisers + SIE NER
        │
        ├─ checks ──────── rules.client_overdue      plain code
        │
        ├─ matching ────── sie_tools.match           SIE encode (+ rerank)
        │                  rules.match_invoice       plain code, exact amounts
        │
        ├─ _reply ──────── templates.render
        │                  guard.check_reply         regex floor + SIE PII
        │
        └─ done ────────── ApprovalQueue + Audit     plain code
```

Each stage can only narrow what happens next. There is no path where a later
stage grants a permission an earlier one withheld.

---

## Modules

### `policy.py` — the guardrail layer

`Policy.for_intent(name)` merges `defaults` with that intent's overrides and
caches the result. Everything that constrains the agent reads through it, so
the answer to "what is this allowed to do?" is one YAML file rather than a code
trace.

Three deliberate choices:

- **Validation at load, not at use.** A typo'd guardrail name raises
  `PolicyError` when the file loads. The alternative — ignoring an unknown key —
  means someone believes they set a limit that was never applied.
- **`_overridden` is carried on every resolved policy.** The UI and the audit
  record can show whether a value came from the default or from an override,
  which is the first thing you want to know when behaviour surprises you.
- **The legacy format still works.** `Policy.from_owner_dict` reproduces the
  original `owner.json` behaviour exactly, which is what makes the before/after
  numbers in the README comparable rather than a claim.

**To extend:** add the key to `defaults` in `policy.yaml` and to `OVERRIDABLE`
in `policy.py`. If it is an enum, add it to `_VALID` so bad values are caught at
load. Then read it in `pipeline.py` via `g["your_key"]`.

### `intent.py` — two stages, for a specific reason

Stage 1 (embeddings) is used **only for recall**: narrow 14 intents to 5. Stage 2
(cross-encoder) makes the decision.

This is not the obvious design, and the reason is measured. On short Hinglish
messages `bge-m3` cosine scores compress into roughly 0.53–0.75. The top two
intents were routinely within 0.01, and the correct intent sometimes sat at rank
4 or 5 — so a nearest-prototype decision was close to a coin flip while
*looking* confident at 0.59. Stage-1 recall@5 is 20/20, which is what makes the
narrowing safe.

Cross-encoder scores are normalised into shares of the total so that `margin`
means the same thing whichever stage decided. That keeps one policy threshold
interpretable across both.

**To extend:** phrases in `intents.json` improve recall; descriptions in
`intent_descriptions.yaml` improve the decision. Measure with
`tests/eval_intent.py` and read recall@k before accuracy.

### `sie_tools.py` — one chokepoint

Every SIE call goes through `_call()`, which gives one place for retries, timing,
credit accounting and failure messages. That is why `stats.table()` can report
p50/p95 and credits per model without instrumentation scattered through the
codebase.

Two caches: an in-process dict and an `.npz` on disk. The prototypes and task
text are stable, so the second run of the sample inbox makes **zero** embedding
calls.

`rerank()` passes explicit ids to SIE and matches results back by id, raising if
anything is unaccounted for. The earlier version parsed `item-<n>` out of the
response and would have silently misaligned candidates if that format changed.

**To extend:** add a function that wraps `_call(model, lambda: ...)`. Do not call
`get_client()` directly from anywhere else, or that call becomes invisible to
the stats and the retry logic.

### `guard.py` — ordered layers

```
rule_guard(text)   regex. deterministic, offline, free. THE FLOOR.
model_guard(text)  SIE pii-redact (phones, emails, UPI ids) + GLiNER
                   (money written in words). may only ADD reasons.
```

An earlier version used pii-redact alone and claimed it caught spelled-out
money. It does not tag money at all; that claim came from a GLiNER result
being attributed to the wrong model. GLiNER now covers it (0.65 on "fifteen
thousand rupees"), with no false blocks across all 33 template renders.

The ordering is the safety property. A rule hit always blocks. If SIE is
unreachable, `model_guard` returns `ok: False`, the rule verdict stands, and the
degradation is recorded so it shows up in the audit log rather than silently
making the agent more permissive. `tests/test_memory_guard.py` asserts both
directions by injecting a permissive model and a broken one.

**To extend:** add a regex to `rule_guard` for a hard rule; add a label to
`_PII_RISK` to map a new SIE entity type onto a block reason.

### `memory.py` — the part that survives

Short-term memory is the record the pipeline builds for one message. Long-term
is embeddings on disk plus a JSON sidecar.

It earns its place on dedupe. The pipeline's exact check is
`(phone, text, received_at)` — it only catches a byte-identical resend at the
identical timestamp, which is an artefact of the fixture data rather than
something that happens. Clients resend reworded, and that should not open a
second approval item. `find_duplicate` is scoped to the same sender and a time
window, because the same sentence from a different client, or the same question
next month, is genuinely new.

**To extend:** the interface is `remember_message`, `find_duplicate`, `recall`.
Swap the class for a real vector database when the ledger outgrows a `.npz`;
nothing else needs to change.

### `tools.py` and `loop.py` — the agent proper

The registry enforces read/write at the boundary. `allow_writes=False` means
write tools are not even in the schema list handed to the model, and are refused
if the model asks for one by name anyway.

`LLMEngine` treats reaching for a write tool as the **conclusion**: the model has
decided what it wants to happen, so the loop captures that as the proposal and
stops. An earlier version let it argue with the refusal until it ran out of
steps, which read as a failure when it was actually correct behaviour.

`AgentLoop.escalate_to` is the useful configuration: rules first, LLM second.
The rule path costs 4–5 credits per text message and handles the 14 known
intents. The LLM path cost 251 and 298 credits on the two messages measured,
about 70 times more, and handles what the rules have no branch for. Running the
expensive one on everything wastes both.

**To extend:** register tools with `writes=True` for anything that changes state.
A new reasoning engine needs one method, `run(message) -> dict`.

### `oracle.py` — why offline mode exists

Returns the labels from `messages.json` in exactly the shape `sie_tools` returns,
including the `stage` field. The pipeline therefore cannot accidentally depend on
something only the real implementation provides. This is what lets the whole
decision layer be tested with no key and no network.

---

## The live path: `server.py`, `live.py`, `whatsapp.py`, `store.py`

```
POST /webhook
  verify X-Hub-Signature-256 ─── refuse on mismatch, 500 if no app secret
  parse_webhook ──────────────── Meta payload → the messages.json shape
  store.claim_inbound ────────── INSERT OR IGNORE on WhatsApp's message id
  200 to Meta
        │ background
        ▼
LiveAgent.handle
  _read    (no lock)  download media → ingest: SIE Whisper / OCR / docling
  _decide  (lock)     reload config if changed → detect language
                      → Pipeline.process → auto-send, or store.enqueue
Responder.approve (UI)
  role check → 24 h window check → store.claim (pending→sending) → send
  → store.finish, or hand back to pending on a transient failure
status webhooks → store.outbound_status (sent / delivered / read / failed)
```

Decisions worth knowing before changing any of it:

- **Persist, then acknowledge.** Meta retries anything that is not a fast 200,
  and keeps retrying for 7 days. So the message is written to SQLite first, the
  200 goes back, and the slow SIE work happens after. `recover()` re-runs
  anything stuck at `received`, which covers a crash in between.
- **The message id is the dedupe key.** Retries are routine, not exceptional.
  The pipeline's own `(phone, text, timestamp)` check is cleared after every
  message in live mode because the store does this job properly.
- **Reading runs outside the lock.** OCR took 169 s on one cold start. The
  pipeline is not thread-safe, so deciding is serialised, but one slow
  screenshot should not stall the text messages behind it.
- **Every failure becomes a queue item.** A download error, an unreadable file
  or an exception in the pipeline is held for the owner with the reason. There
  is no code path that drops a message without a trace.
- **Approval is compare-and-set.** `store.claim` moves an item from `pending`
  to `sending` in one UPDATE, so two open browser tabs cannot both send it.
- **The window is checked before sending, not discovered after.** It runs
  from the sender's *latest* message, which can reopen it for an older item.
- **Config reloads on mtime.** The Guardrails tab writes `policy.yaml` while
  the server runs; without the reload, the UI would show one set of limits
  and the server would enforce another.
- **Simulated and real state never mix.** The simulator writes `var/sim.db`
  and its own memory. The batch demo's memory lives in `.cache/`. The live
  agent's memory lives in `var/memory`, because the sample messages share
  phone numbers with the simulator and a real inbox must not be deduped
  against made-up history. And a simulated inbox can never send, whatever
  `.env` says.

---

## Testing

| | Needs a key | Tests |
|---|---|---|
| `tests/run_all.py` | no | all five offline files |
| `test_offline.py` | no | normalisers, match logic, fixtures |
| `test_pipeline_offline.py` | no | 20 messages → expected actions, roles |
| `test_policy.py` | no | resolution, validation, legacy bridge, tool permissions, approval authority |
| `test_memory_guard.py` | no | dedupe, recall, persistence, guard layering, all templates |
| `test_live.py` | no | signatures, handshake, parsing, retries, window, approvals, recovery, reload |
| `eval_holdout.py` | yes | **accuracy on messages never tuned on**; wrong-and-autonomous count |
| `eval_intent.py` | yes | intent accuracy, stage-1 recall, margin behaviour |
| `eval_match.py` | yes | task matching |
| `eval_pipeline.py` | yes | end-to-end against labels (the tuning set) |
| `smoke_sie.py` | yes | every configured model responds |
| `tools/simulate_webhook.py` | yes | the live path end to end, real SIE and media |

The split matters: the offline tests assert *logic* and must stay deterministic.
The evals measure *model quality* and will drift as models change. Do not merge
them, or a model regression starts looking like a broken build.

---

## Things worth fixing next

- **Read the owner's phone replies.** With coexistence, Meta sends copies of
  what the owner types in the WhatsApp Business app on the
  `smb_message_echoes` field. The parser ignores that field today, so the
  owner has to click "I replied myself". Matching echoes to pending items would
  close them automatically.
- **Templates for after 24 hours.** Once the window closes, the only option is
  an approved template message. The agent marks the item `window_closed` and
  stops; it could offer a pre-approved "Dev will get back to you" template.
- **A login for the UI.** The role picker is a label, not authentication.
- **The ledger is a hand-edited JSON file**, matched by phone number only, so
  username-only senders are always unknown. A small contacts table keyed on
  both phone and BSUID would fix both.
- **`Memory` grows by `np.vstack` per message,** which copies the whole matrix
  each time. Fine for thousands of messages, slow for hundreds of thousands.
- **The Hinglish numeral gap in the guard.** "pandrah hazaar" passes both
  layers. Latent while replies are fixed templates.
- **`guard.block_on` in `policy.yaml` is not read.** The list documents the
  reasons but does not configure them.
- **One process only.** The lock is in-process; multiple uvicorn workers would
  run two pipelines against one SQLite file without coordination.
