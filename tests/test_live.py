"""The live WhatsApp path, end to end, with no network and no API key.

    python tests/test_live.py

Covers webhook signatures, the verification handshake, payload parsing
(text, voice, image, document, reactions, statuses, username-only senders),
idempotency under Meta's retries, the 24-hour window, approval roles,
crash recovery, and dry-run sending. SIE is replaced by the label-driven
oracle, so this checks the plumbing, never model quality.
"""
import json
import pathlib
import sys
import tempfile
from datetime import datetime, timedelta

root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from starlette.testclient import TestClient

from agent.lang import detect
from agent.live import LiveAgent, Responder
from agent.oracle import oracle_deps
from agent.store import Store
from agent.whatsapp import WhatsAppClient, parse_webhook, sign, verify_signature
from server import create_app

ok = 0


def check(label, cond):
    global ok
    assert cond, f"FAILED: {label}"
    ok += 1


SECRET, VERIFY = "test-app-secret", "test-verify-token"
M = json.loads((root / "data" / "messages.json").read_text(encoding="utf-8"))
NOW = int(datetime.now().timestamp())


def payload(*messages, statuses=(), contacts=()):
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15550001111", "phone_number_id": "PNID"},
            "contacts": list(contacts), "messages": list(messages), "statuses": list(statuses)}}]}]}


def text_msg(wamid, sender, body, ts=NOW):
    return {"from": sender, "id": wamid, "timestamp": str(ts), "type": "text", "text": {"body": body}}


# ------------------------------------------------------------------ signatures
body = b'{"a":1}'
check("a correct signature verifies", verify_signature(body, sign(body, SECRET), SECRET))
check("a wrong secret fails", not verify_signature(body, sign(body, "other"), SECRET))
check("a tampered body fails", not verify_signature(b'{"a":2}', sign(body, SECRET), SECRET))
check("a missing header fails", not verify_signature(body, None, SECRET))
check("an unset secret never verifies", not verify_signature(body, sign(body, ""), ""))

# --------------------------------------------------------------------- parsing
p = parse_webhook(payload(
    text_msg("wamid.T1", "919826011111", "bhai login ka bug fix hua?"),
    {"from": "919893033333", "id": "wamid.V1", "timestamp": str(NOW), "type": "audio",
     "audio": {"mime_type": "audio/ogg; codecs=opus", "id": "MEDIA1", "voice": True}},
    {"from": "919826011111", "id": "wamid.I1", "timestamp": str(NOW), "type": "image",
     "image": {"mime_type": "image/png", "id": "MEDIA2", "caption": "payment done"}},
    {"from": "919893033333", "id": "wamid.D1", "timestamp": str(NOW), "type": "document",
     "document": {"mime_type": "application/pdf", "id": "MEDIA3", "filename": "wo.pdf"}},
    {"from": "919826011111", "id": "wamid.R1", "timestamp": str(NOW), "type": "reaction",
     "reaction": {"message_id": "wamid.X", "emoji": "👍"}},
    {"from_user_id": "IN.123456789", "id": "wamid.U1", "timestamp": str(NOW), "type": "text",
     "text": {"body": "hello"}},
    statuses=[{"id": "wamid.OUT1", "status": "delivered", "recipient_id": "919826011111",
               "timestamp": str(NOW)}],
    contacts=[{"profile": {"name": "Rohan"}, "wa_id": "919826011111"}]))
by = {m["id"]: m for m in p["messages"]}
check("five messages parsed, the reaction ignored", len(p["messages"]) == 5 and len(p["ignored"]) == 1)
check("phone normalised to E.164", by["wamid.T1"]["sender_phone"] == "+919826011111")
check("profile name attached", by["wamid.T1"]["sender_name"] == "Rohan")
check("audio becomes a voice message", by["wamid.V1"]["modality"] == "voice")
check("voice media id kept", by["wamid.V1"]["media"]["id"] == "MEDIA1")
check("image caption kept apart from text",
      by["wamid.I1"]["caption"] == "payment done" and by["wamid.I1"]["text"] == "")
check("a PDF is a pdf", by["wamid.D1"]["modality"] == "pdf")
check("a username-only sender keeps their BSUID",
      by["wamid.U1"]["sender_phone"] is None and by["wamid.U1"]["sender_bsuid"] == "IN.123456789")
check("delivery status parsed", p["statuses"][0]["status"] == "delivered")
check("other webhook fields are ignored",
      parse_webhook({"object": "whatsapp_business_account", "entry": [{"changes": [
          {"field": "smb_message_echoes", "value": {"messages": [text_msg("e", "9", "x")]}}]}]})
      ["messages"] == [])
check("non-WhatsApp payloads are ignored", parse_webhook({"object": "page"})["messages"] == [])

# -------------------------------------------------------------------- language
check("Devanagari is Hindi", detect("आज का reminder SMS नहीं गया") == "hi")
check("Hinglish is Hinglish", detect("bhai payment kar diya hai") == "hinglish")
check("English is English", detect("Please send the invoice copy") == "en")
check("short English is not Hinglish", detect("Payment done, thanks") == "en")

# ------------------------------------------------------------- server, in full
with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    store = Store(td / "agent.db")
    client = WhatsAppClient(token="", phone_number_id="", dry_run=True, stub_dir=td / "stub")
    agent = LiveAgent(store, client, deps=oracle_deps(M), audit_path=str(td / "audit.jsonl"))
    app = create_app(agent, verify_token=VERIFY, app_secret=SECRET, allow_unsigned=False,
                     recover_on_start=False)

    def post(c, data):
        raw = json.dumps(data).encode()
        return c.post("/webhook", content=raw, headers={"content-type": "application/json",
                                                        "x-hub-signature-256": sign(raw, SECRET)})

    with TestClient(app) as c:
        r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                      "hub.challenge": "12345"})
        check("handshake echoes the challenge", r.status_code == 200 and r.text == "12345")
        r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "wrong",
                                      "hub.challenge": "12345"})
        check("handshake with the wrong token is refused", r.status_code == 403)

        m01 = next(m for m in M if m["id"] == "m01")      # client status query
        m13 = next(m for m in M if m["id"] == "m13")      # friend invite: auto-replied
        m11 = next(m for m in M if m["id"] == "m11")      # spam: blocked
        raw = json.dumps(payload(text_msg("wamid.A", m01["sender_phone"][1:], m01["text"]))).encode()
        r = c.post("/webhook", content=raw, headers={"x-hub-signature-256": sign(raw, "forged")})
        check("a forged signature is refused", r.status_code == 401)
        check("nothing was stored from it", store.counts()["inbound"] == 0)

        r = post(c, payload(text_msg("wamid.A", m01["sender_phone"][1:], m01["text"])))
        check("a signed message is accepted", r.status_code == 200 and r.json()["new"] == 1)
        r = post(c, payload(text_msg("wamid.A", m01["sender_phone"][1:], m01["text"])))
        check("Meta's retry of the same message is a no-op",
              r.json()["new"] == 0 and r.json()["duplicates"] == 1)

        q = store.pending()
        check("the client's status query is queued exactly once", len(q) == 1)
        check("queued with the pipeline's reason", "matched T101" in q[0]["reason"])
        check("a draft waits for approval", q[0]["draft_state"] == "pending_owner_approval")
        check("nothing was sent", store.counts()["outbound"] == 0)

        post(c, payload(text_msg("wamid.B", m13["sender_phone"][1:], m13["text"])))
        out = store.recent_outbound()
        check("the friend's invite is auto-replied", len(out) == 1 and out[0]["source"] == "auto")
        check("the auto-reply is a dry run", out[0]["status"] == "dry_run")
        check("and quotes the message it answers", out[0]["reply_to"] == "wamid.B")
        check("auto-replies are not queued", len(store.pending()) == 1)

        post(c, payload(text_msg("wamid.C", m11["sender_phone"][1:], m11["text"])))
        check("spam is neither sent nor queued",
              len(store.recent_outbound()) == 1 and len(store.pending()) == 1)

        # media that cannot be downloaded reaches the owner instead of vanishing
        post(c, payload({"from": "919893033333", "id": "wamid.V2", "timestamp": str(NOW),
                         "type": "audio", "audio": {"id": "NOPE", "mime_type": "audio/ogg"}}))
        held = [x for x in store.pending() if x["wamid"] == "wamid.V2"]
        check("an unreadable voice note is held for the owner",
              held and held[0]["action"] == "hold" and "download" in held[0]["reason"])

        # delivery statuses update the outbound log
        wamid = store.recent_outbound()[0]["wamid"]
        post(c, payload(statuses=[{"id": wamid, "status": "delivered", "recipient_id": "x",
                                   "timestamp": str(NOW)}]))
        check("a delivery receipt updates the outbound row",
              store.recent_outbound()[0]["status"] == "delivered")

        h = c.get("/health").json()
        check("health reports dry-run", h["dry_run"] is True and h["signature_check"] is True)

    # ------------------------------------------------------------- approvals
    resp = Responder(store, client)
    item = next(x for x in store.pending() if x["wamid"] == "wamid.A")
    r = resp.approve(item["id"], "asha", "manager")
    check("a manager may approve an owner item (manager outranks owner)", r["ok"])
    check("approval sends and records it",
          store.get(item["id"])["status"] == "sent" and store.recent_outbound()[0]["source"] == "approved")
    check("approving twice is refused", not resp.approve(item["id"], "dev", "owner")["ok"])

    # an edited reply is sent as edited
    qid = store.enqueue({"id": "wamid.E", "sender_phone": "+919826011111", "text": "x",
                         "received_at": datetime.now().isoformat(timespec="seconds")},
                        {"requires_role": "manager", "reply": {"text": "draft", "send_state": "x"}})
    check("the owner cannot approve a manager-only item",
          resp.approve(qid, "dev", "owner")["error"] == "needs the manager")
    r = resp.approve(qid, "asha", "manager", text="Edited by a human")
    check("an edited reply is sent as edited", store.get(qid)["sent_text"] == "Edited by a human")

    # the 24-hour window
    old = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
    qid = store.enqueue({"id": "wamid.OLD", "sender_phone": "+919000000099", "text": "x",
                         "received_at": old}, {"reply": {"text": "late", "send_state": "x"}})
    w = resp.window(store.get(qid))
    check("a 30-hour-old message has a closed window", not w["open"])
    r = resp.approve(qid, "dev", "owner")
    check("approving after the window closes is refused, not attempted",
          not r["ok"] and store.get(qid)["status"] == "window_closed")

    # reject / handled
    qid = store.enqueue({"id": "wamid.F", "sender_phone": "+919826011111", "text": "x",
                         "received_at": datetime.now().isoformat()}, {})
    check("reject closes the item", resp.reject(qid, "dev", "owner")["ok"]
          and store.get(qid)["status"] == "rejected")
    qid = store.enqueue({"id": "wamid.G", "sender_phone": "+919826011111", "text": "x",
                         "received_at": datetime.now().isoformat()}, {})
    check("'I replied myself' closes the item", resp.mark_handled(qid, "dev", "owner")["ok"])

    # editing the policy while the server runs takes effect on the next message
    import shutil
    import time
    pol, led = td / "policy.yaml", td / "ledger.json"
    shutil.copy(root / "data" / "policy.yaml", pol)
    shutil.copy(root / "data" / "ledger.json", led)
    a2 = LiveAgent(Store(td / "reload.db"), client, policy_path=pol, ledger_path=led,
                   deps=oracle_deps(M), audit_path=str(td / "a2.jsonl"))
    m12 = next(m for m in M if m["id"] == "m12")            # family chitchat: auto-replied
    def family(wamid):
        return {"id": wamid, "sender_phone": m12["sender_phone"], "text": m12["text"],
                "modality": "text", "received_at": datetime.now().isoformat(timespec="seconds")}
    a2.store.claim_inbound(family("wamid.R1"))
    check("before the edit, chitchat is auto-replied", a2.handle(family("wamid.R1"))["sent"])
    time.sleep(0.05)
    pol.write_text(pol.read_text(encoding="utf-8").replace(
        "  chitchat:\n    lane: unofficial\n    auto_reply: true",
        "  chitchat:\n    lane: unofficial\n    auto_reply: false"), encoding="utf-8")
    a2.store.claim_inbound(family("wamid.R2"))
    r2 = a2.handle(family("wamid.R2"))
    check("after the edit, the same message waits for a human, no restart",
          not r2["sent"] and r2["queued"])

    # crash recovery: claimed but never processed
    store.claim_inbound({"id": "wamid.CRASH", "sender_phone": m01["sender_phone"],
                         "text": m01["text"], "modality": "text",
                         "received_at": datetime.now().isoformat(timespec="seconds")})
    check("an unprocessed message is found on restart", len(store.unfinished()) == 1)
    check("and processed by recover()", agent.recover() == 1 and store.unfinished() == [])

    # a crash inside the agent still reaches the owner
    def boom(*a, **k):
        raise RuntimeError("simulated SIE outage")
    agent.pipeline.deps["classify"] = boom
    store.claim_inbound({"id": "wamid.BOOM", "sender_phone": "+919826011111", "text": "kuch bhi",
                         "modality": "text", "received_at": datetime.now().isoformat()})
    agent.handle(json.loads(store._rows("SELECT msg_json FROM inbound WHERE wamid='wamid.BOOM'")[0]["msg_json"]))
    boom_items = [x for x in store.pending() if x["wamid"] == "wamid.BOOM"]
    check("an agent failure becomes a held queue item",
          boom_items and "simulated SIE outage" in boom_items[0]["reason"])

# --------------------------------------------------------------- dry-run client
c = WhatsAppClient(token="", phone_number_id="", dry_run=True)
r = c.send_text("hi", to="+919826011111", reply_to="wamid.X")
check("dry run never needs credentials", r["ok"] and r["dry_run"])
check("dry run shows the exact payload", r["payload"]["to"] == "+919826011111"
      and r["payload"]["context"] == {"message_id": "wamid.X"})
r = c.send_text("hi", recipient="IN.123")
check("username-only senders are addressed by BSUID",
      r["payload"]["recipient"] == "IN.123" and "to" not in r["payload"])
live = WhatsAppClient(token="", phone_number_id="", dry_run=False)
check("live mode without credentials refuses to send", not live.send_text("hi", to="+91")["ok"])

print(f"OK: {ok} checks - signatures, handshake, parsing, idempotency, auto-reply, "
      f"approvals, 24h window, recovery, failures, dry run")
