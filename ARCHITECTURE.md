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
model_guard(text)  SIE PII extraction. may only ADD reasons.
```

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
The rule path is ~2 credits and handles the 14 known intents at 20/20. The LLM
path is ~40 credits and handles what the rules have no branch for. Running the
expensive one on everything wastes both.

**To extend:** register tools with `writes=True` for anything that changes state.
A new reasoning engine needs one method, `run(message) -> dict`.

### `oracle.py` — why offline mode exists

Returns the labels from `messages.json` in exactly the shape `sie_tools` returns,
including the `stage` field. The pipeline therefore cannot accidentally depend on
something only the real implementation provides. This is what lets the whole
decision layer be tested with no key and no network.

---

## Testing

| | Needs a key | Tests |
|---|---|---|
| `tests/run_all.py` | no | all four offline files |
| `test_offline.py` | no | normalisers, match logic, fixtures |
| `test_pipeline_offline.py` | no | 20 messages → expected actions, roles |
| `test_policy.py` | no | resolution, validation, legacy bridge, tool permissions |
| `test_memory_guard.py` | no | dedupe, recall, persistence, guard layering, all templates |
| `eval_intent.py` | yes | intent accuracy, stage-1 recall, margin behaviour |
| `eval_match.py` | yes | task matching |
| `eval_pipeline.py` | yes | end-to-end against labels |
| `smoke_sie.py` | yes | every configured model responds |

The split matters: the offline tests assert *logic* and must stay deterministic.
The evals measure *model quality* and will drift as models change. Do not merge
them, or a model regression starts looking like a broken build.

---

## Things worth fixing next

- **`ApprovalQueue` is in-memory.** A restart loses anything pending. It needs a
  table before this handles real messages.
- **`Audit` truncates on construction.** Fine for a batch run, wrong for a
  long-lived webhook process.
- **`ledger.json` is read at startup and never reloaded.** Concurrent webhook
  calls need a database.
- **The Hinglish numeral gap in the guard.** `pandrah hazaar` passes both layers.
  Latent while templates are fixed; a real hole if replies become generated.
- **m04 is arguably mislabelled.** "Can you send the stock report as Excel by
  Monday?" is labelled `request` because a task exists for building that export,
  but `document_request` is a defensible reading. It is the only remaining intent
  miss and the action is correct either way.
- **`model_guard` ignores `guard.block_on` in `policy.yaml`.** The list is
  currently documentation rather than configuration.
