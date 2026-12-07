# Setup, and running this on a real WhatsApp number

Four stages. Each one works before you start the next, so you can stop at any
point with something running.

1. Local setup with SIE (5 minutes)
2. The full path without Meta, using the simulator (5 minutes)
3. A real WhatsApp test number, dry run, then live (about an hour)
4. Your own number, for daily use

Meta details here were checked against their developer docs in December 2026.
Meta changes these often; where a step disagrees with their dashboard, trust
the dashboard.

---

## 1. Local setup

A SIE API key from the [SIE console](https://superlinked.com/docs/quickstart).
`setup.sh` installs everything else (uv, Python 3.13 and the dependencies).

```bash
./setup.sh                        # one time; creates .venv and .env
# then set SIE_API_KEY in .env
source .venv/bin/activate         # Windows: .venv\Scripts\activate
python tests/smoke_sie.py         # every model answers, or names the one that didn't
python tests/run_all.py           # offline tests, no key needed
```

Without uv: Python 3.12 or newer, then `python -m venv venv`,
`source venv/bin/activate`, `pip install -r requirements.txt`.

`.env` is gitignored. Keep it that way: a key in git history has to be rotated.

---

## 2. The full path, without Meta

```bash
python tools/simulate_webhook.py --fresh
streamlit run app.py              # open the Live inbox tab, pick sim.db
```

The simulator sends nine webhooks in Meta's exact format, signed the way Meta
signs them: a text, a Hindi voice note, a UPI screenshot, a scanned PDF work
order, an overdue client asking for new work, a friend's invite, a scam, a
retried webhook and a sender with a username instead of a phone number. They go
through the same code a real webhook does, including real SIE calls. Only the
download from Meta (files come from `data/media/`) and the final send are
simulated.

In the Live inbox tab, try approving the work order as `owner`: it is refused,
because Rs 30,000 is over the limit and needs the manager.

The simulator always runs in dry-run mode and cannot be switched off. The
sample phone numbers look real and may belong to real people.

---

## 3. A real WhatsApp test number

Meta gives every developer app a free test business number. You can message it
from your own phone and have the agent answer you.

### 3.1 Create the Meta app

1. Go to the [Meta App Dashboard](https://developers.facebook.com/apps), click
   **Create App**, choose the **Connect with customers through WhatsApp** use
   case, and pick or create a business portfolio.
2. In **API Setup**, note the test number's **Phone number ID** (an id, not the
   phone number itself).
3. Add your own phone number as a recipient and send yourself the test message.
   Reply to it from your phone: that opens the 24-hour window the agent needs.

### 3.2 Get a token that does not expire in an hour

The dashboard's temporary token is fine for a first try and expires quickly.
For anything longer, in [Business Settings](https://business.facebook.com/latest/settings)
→ **System users**: create one, assign it your app and WhatsApp account with
full control, and generate a token with `whatsapp_business_messaging` and
`whatsapp_business_management` (plus `business_management`).

### 3.3 Fill in `.env`

```bash
WHATSAPP_TOKEN=EAAG...                 # the system-user token
WHATSAPP_PHONE_NUMBER_ID=1234567890    # from API Setup
WHATSAPP_APP_SECRET=abc123...          # App settings > Basic > App secret
WHATSAPP_VERIFY_TOKEN=pick-any-long-random-string
WHATSAPP_DRY_RUN=1                     # keep this for now
```

The app secret is what lets the server prove a webhook came from Meta. Without
it the server refuses every POST.

### 3.4 Run the server and give it a public HTTPS address

```bash
python server.py                                   # listens on 127.0.0.1:8000
cloudflared tunnel --url http://127.0.0.1:8000     # in a second terminal
```

`cloudflared` (from Cloudflare, `brew install cloudflared`) prints an
`https://...trycloudflare.com` address without needing an account. ngrok works
too. Meta requires a valid TLS certificate and rejects self-signed ones, so a
plain IP address will not work.

Check it from outside: `curl https://<your-address>/health` should say
`"dry_run": true`.

### 3.5 Point Meta at it

In the App Dashboard → **Use cases** → **Customize** → **Configuration**:

- **Callback URL:** `https://<your-address>/webhook`
- **Verify token:** the same `WHATSAPP_VERIFY_TOKEN` as in `.env`

Meta calls the URL straight away. If the server answers correctly the panel
saves; if not, check the server log for a 403 (token mismatch). Then
**subscribe to the `messages` field**. Without that subscription nothing
arrives.

### 3.6 Talk to it

Send the test number a message from your phone, for example
"bhai login page ka bug fix ho gaya kya?", then open the Live inbox tab and
choose `agent.db`. You should see it within a few seconds (the first SIE call
after a quiet period can take longer). Try a voice note too.

You will show up as an **unknown sender**, so everything is held for approval.
To see the client flows, add yourself to `data/ledger.json` as a contact with
`"type": "client"`, your number in `+91...` form, and give yourself a task or
an invoice. The server picks up ledger edits on the next message.

### 3.7 Go live

When the drafts look right in dry run, set `WHATSAPP_DRY_RUN=0` and restart the
server. Approving in the Live tab now sends a real message. Delivery receipts
come back through the same webhook, so the "Sent replies" panel shows
`sent`, `delivered` and `read`, or `failed` with Meta's error code.

---

## 4. Your own number, for daily use

The test number is only for testing. For real use there are two routes.

**A new number just for the agent.** Register it on the Cloud API from the
same app. Simple, but that number then works only through the API, not in the
WhatsApp app on your phone, and your clients have to message it instead of your
usual number.

**Keep your existing number ("coexistence").** Meta now lets a number stay in
the WhatsApp Business app on your phone *and* be connected to the API, with
chats mirrored between them. You keep replying from your phone as usual; the
agent sees the same messages. Per Meta's docs:

- the number must be in the **WhatsApp Business app** (not personal WhatsApp),
  version 2.24.17 or later;
- onboarding goes through Embedded Signup by a Meta Tech Provider or Solution
  Partner, so in practice you connect through a provider (a "BSP") that
  supports coexistence, and configure it to forward webhooks to this server;
- after connecting, group chats are not synced, broadcast lists are disabled,
  and disappearing and view-once messages are turned off for 1:1 chats.

When you reply from your phone, click **I replied myself** on the queue item so
it leaves your queue. (The agent does not yet read those phone replies itself;
see ARCHITECTURE.md.)

### Before real clients use it

- **Set `as_of: null`** in `data/policy.yaml`. It is pinned to 2026-12-05 for the
  sample data, and every overdue check depends on it.
- **Replace `data/ledger.json`** with your real clients, tasks and invoices. Write
  each task's `text` the way clients talk about it ("login wala bug", "excel
  report"), not the way your project tracker names it.
- **Turn `auto_reply` off everywhere for the first week.** Watch what it would
  have sent, then enable one intent at a time.
- **Add a payment method in Meta's Billing Hub** (see costs below). Without one,
  replies stop being delivered once the monthly free allowance is used.
- **Keep `var/` private and backed up.** It holds every message, voice note and
  screenshot your clients sent. It is gitignored; do not change that.
- **Keep the UI on this machine.** It has no login and can send messages.
  `.streamlit/config.toml` binds it to 127.0.0.1; to use it from your phone,
  put it behind something with authentication rather than exposing it.
- **Run one server process.** The agent's lock is in-process, so do not start
  uvicorn with multiple workers.

---

## Costs

**WhatsApp (Meta).** Receiving messages is free. Since 1 October 2026, Meta
charges for *service messages*, the free-form replies sent inside the 24-hour
window, after the first 1,000 per business number per month. Every reply this
agent sends is a service message. A freelancer sending 30 replies a day stays
inside the free 1,000; rates beyond that are on Meta's
[pricing page](https://developers.facebook.com/docs/whatsapp/pricing).

**SIE.** Measured with SIE's own credit counts, warm cache:

| Message | Credits |
|---|---|
| Text, rule path | 4–5 |
| Voice note | +22 (Whisper) |
| Screenshot | +36 (OCR) |
| PDF | +40 (docling) |
| LLM agent path | 251 and 298 on the two messages measured |

The embedding cache (`.cache/`) means task descriptions and intent examples are
encoded once, not per message. Keep that directory between runs.

---

## Making it yours

### `data/policy.yaml`: what the agent may do

| Setting | What it controls |
|---|---|
| `auto_reply` | Whether the agent may send without you. Start with `false`. |
| `intent_min_margin` | How close the top two intents may be before it refuses to act. Raise it for anything irreversible. |
| `requires_role`, `approval_over_inr` | Who approves what, and above which amount the manager must. |
| `overdue_days_limit` | How overdue a client can be before new work is held. Per intent. |

Edit in the Guardrails tab or by hand, then run `python tests/test_policy.py`.

### `data/intents.json` and `data/intent_descriptions.yaml`: what it recognises

To add an intent, add five or six example phrases to `intents.json` (in the
languages your clients write), one description to `intent_descriptions.yaml`,
and a block under `intents:` in `policy.yaml`.

Write descriptions to separate an intent from the one it gets confused with,
and keep a neighbouring intent's words out of them: putting "by tomorrow" under
`payment_promise` once pulled in every message that mentioned a deadline.

Measure on messages you did not tune on. `tests/eval_holdout.py` reads
`data/holdout.json`; make your own from real chats, and once you have tuned
against a file, it no longer counts as a holdout.

### `agent/templates.py`: what it is allowed to say

11 templates in English, Hindi and Hinglish, none containing an amount, price
or date. `tests/test_memory_guard.py` renders all of them through the guard. A
template that trips the guard is blocked at send time, which looks like silence
rather than an error, so run the tests after adding one.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Meta will not save the callback URL | Server not reachable over HTTPS, or `WHATSAPP_VERIFY_TOKEN` differs. Look for a 403 in the server log. |
| URL saved but nothing arrives | Not subscribed to the `messages` webhook field. |
| Every POST gets 401 | `WHATSAPP_APP_SECRET` is wrong, or is the token instead of the app secret. |
| Every POST gets 500 | `WHATSAPP_APP_SECRET` is not set at all. |
| Send fails with code 131047 | More than 24 hours since the sender's last message. WhatsApp only allows an approved template now. |
| Send fails with 131026 | The recipient cannot receive (not on WhatsApp, or an old app). |
| Voice notes held as "could not download" | Token lacks permission or expired. |
| A message took minutes | SIE serverless cold start. Later calls are fast. |
| Intent accuracy much worse than the README | Check `SIE_RERANK_MODEL`: the 0.6B reranker scores 9/20 against the 4B's 19/20. |
| Everything held as "intent not clear enough" | `intent_min_margin` too high for your messages. Run `tests/eval_holdout.py`. |
