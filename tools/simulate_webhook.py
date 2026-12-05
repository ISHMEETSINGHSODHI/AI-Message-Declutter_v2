"""Play a realistic morning of WhatsApp traffic through the real webhook path.

    python tools/simulate_webhook.py                 in-process, writes var/sim.db
    python tools/simulate_webhook.py --url http://127.0.0.1:8000/webhook

Every message is a signed payload in Meta's exact format, so this exercises the
same code a real webhook does: signature check, dedupe, media download (from
data/media instead of Meta), SIE speech-to-text / OCR / document reading,
classification, the guard, auto-replies and the approval queue. Only the HTTP
hop from Meta and the final send are simulated.

Sending is ALWAYS dry-run here. The sample phone numbers look real and may
belong to real people; this script must never message them. In --url mode it
checks the running server's /health and refuses unless that server is in
dry-run too.

Open the Live tab of the UI afterwards (streamlit run app.py) to approve the
queued items, choosing the sim database.
"""
import argparse
import json
import os
import pathlib
import shutil
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from agent.whatsapp import sign

SECRET = os.getenv("WHATSAPP_APP_SECRET") or "local-simulator-secret"
NOW = int(time.time())

ROHAN, PRIYA, VERMA = "919826011111", "919827022222", "919893033333"
KUNAL, STRANGER = "919000000002", "917700012345"


def envelope(*messages, contacts=()):
    return {"object": "whatsapp_business_account", "entry": [{"id": "SIM-WABA", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15550001111", "phone_number_id": "SIM-PNID"},
            "contacts": list(contacts), "messages": list(messages)}}]}]}


def text(wamid, sender, body, minutes_ago=0):
    return {"from": sender, "id": wamid, "timestamp": str(NOW - 60 * minutes_ago),
            "type": "text", "text": {"body": body}}


def media(wamid, sender, kind, media_id, mime, caption=None, filename=None, minutes_ago=0):
    body = {"id": media_id, "mime_type": mime}
    if caption:
        body["caption"] = caption
    if filename:
        body["filename"] = filename
    if kind == "audio":
        body["voice"] = True
    return {"from": sender, "id": wamid, "timestamp": str(NOW - 60 * minutes_ago),
            "type": kind, kind: body}


# (label, payload, files to stage as fake Meta media ids)
SCENARIO = [
    ("Rohan asks about the login bug (text)",
     envelope(text("wamid.SIM01", ROHAN, "bhai login page ka bug fix ho gaya kya? kal client demo hai", 50),
              contacts=[{"profile": {"name": "Rohan Mehta"}, "wa_id": ROHAN}]), {}),
    ("Dr Verma sends a Hindi VOICE NOTE: reminders failed",
     envelope(media("wamid.SIM02", VERMA, "audio", "SIMVOICE1", "audio/ogg; codecs=opus", minutes_ago=45),
              contacts=[{"profile": {"name": "Dr Anil Verma"}, "wa_id": VERMA}]),
     {"SIMVOICE1.ogg": "voice_sms_not_sent.ogg"}),
    ("Rohan sends a PAYMENT SCREENSHOT",
     envelope(media("wamid.SIM03", ROHAN, "image", "SIMIMG1", "image/png", caption="payment done sir",
                    minutes_ago=40)),
     {"SIMIMG1.png": "upi_payment_25000.png"}),
    ("Dr Verma sends a SCANNED PDF work order",
     envelope(media("wamid.SIM04", VERMA, "document", "SIMPDF1", "application/pdf",
                    filename="WO-2026-031.pdf", minutes_ago=30)),
     {"SIMPDF1.pdf": "work_order_scanned.pdf"}),
    ("Priya, 51 days overdue, asks for new work",
     envelope(text("wamid.SIM05", PRIYA, "Dev ji, product page pe ek size chart bhi add kar dijiye please", 20),
              contacts=[{"profile": {"name": "Priya Sharma"}, "wa_id": PRIYA}]), {}),
    ("Kunal invites him to cricket",
     envelope(text("wamid.SIM06", KUNAL, "bhai Sunday ko cricket khelne chalega?", 15)), {}),
    ("A stranger sends a KYC scam",
     envelope(text("wamid.SIM07", STRANGER,
                   "Dear customer your SBI KYC is pending, update in 24 hrs or account blocked: bit.ly/x9", 10)), {}),
    ("Meta RETRIES the first webhook (same message id)",
     envelope(text("wamid.SIM01", ROHAN, "bhai login page ka bug fix ho gaya kya? kal client demo hai", 50)), {}),
    ("A new lead with a username instead of a phone number",
     envelope({"from_user_id": "IN.8493021177", "id": "wamid.SIM09", "timestamp": str(NOW - 120),
               "type": "text", "text": {"body": "Hi, I need a website for my bakery. Are you taking new projects?"}},
              contacts=[{"profile": {"name": "Sunita Bakes"}, "user_id": "IN.8493021177"}]), {}),
]


def stage(stub: pathlib.Path) -> None:
    stub.mkdir(parents=True, exist_ok=True)
    for _, _, files in SCENARIO:
        for dest, src in files.items():
            shutil.copy(ROOT / "data" / "media" / src, stub / dest)


def run(post, label_width=52):
    for label, data, _ in SCENARIO:
        raw = json.dumps(data, ensure_ascii=False).encode()
        t0 = time.perf_counter()
        r = post(raw, sign(raw, SECRET))
        ms = (time.perf_counter() - t0) * 1000
        info = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
        print(f"  {label:{label_width}} HTTP {r.status_code}  {info}  ({ms:.0f} ms)")


def summary(store) -> None:
    print("\nINBOUND (what SIE read and what was decided)")
    for r in reversed(store.recent_inbound(20)):
        print(f"  {r['wamid']:12} {r['wa_type'] or '':9} {r['action'] or r['status']:20} "
              f"{(r['text'] or '')[:70]}")
    print("\nSENT (dry run)")
    for r in reversed(store.recent_outbound(20)):
        print(f"  {r['source']:8} to {r['to_phone'] or r['to_bsuid']:15} {r['body'][:80]}")
    print("\nWAITING FOR YOU")
    for q in store.pending():
        print(f"  #{q['id']:<3} needs {q['requires_role']:7} {q['sender_name'] or q['sender_phone'] or q['sender_bsuid']}: "
              f"{q['action']} - {q['reason'][:80]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="post to a running server instead of in-process")
    ap.add_argument("--db", default=str(ROOT / "var" / "sim.db"))
    ap.add_argument("--fresh", action="store_true", help="delete the sim database first")
    args = ap.parse_args()

    if args.url:
        health = httpx.get(args.url.rsplit("/webhook", 1)[0] + "/health", timeout=10).json()
        if not health.get("dry_run"):
            sys.exit("refusing: that server is NOT in dry-run mode, and these sample numbers "
                     "may belong to real people. Set WHATSAPP_DRY_RUN=1 and restart it.")
        if not health.get("media_stub"):
            print("note: the server has no WHATSAPP_MEDIA_STUB_DIR, so the voice note, screenshot\n"
                  "and PDF will fail to download and be held. Start it with\n"
                  "  WHATSAPP_MEDIA_STUB_DIR=var/sim_media WHATSAPP_APP_SECRET=... python server.py")
        stage(ROOT / "var" / "sim_media")
        with httpx.Client(timeout=120) as c:
            run(lambda raw, sig: c.post(args.url, content=raw, headers={
                "content-type": "application/json", "x-hub-signature-256": sig}))
        print("\nOpen the Live tab in the UI to see the results.")
        return

    from starlette.testclient import TestClient
    from agent import sie_tools
    from agent.live import LiveAgent
    from agent.store import Store
    from agent.whatsapp import WhatsAppClient
    from server import create_app

    db = pathlib.Path(args.db)
    if args.fresh:
        for p in (db, db.with_suffix(".db-wal"), db.with_suffix(".db-shm"),
                  ROOT / "var" / "sim_memory.npz", ROOT / "var" / "sim_memory.json"):
            p.unlink(missing_ok=True)
    stub = ROOT / "var" / "sim_media"
    stage(stub)

    store = Store(db)
    client = WhatsAppClient(dry_run=True, stub_dir=stub, media_dir=ROOT / "var" / "sim_media_in")
    agent = LiveAgent(store, client, audit_path=str(ROOT / "var" / "sim_audit.jsonl"),
                      memory_path=ROOT / "var" / "sim_memory")
    app = create_app(agent, app_secret=SECRET, allow_unsigned=False, recover_on_start=False)

    print(f"simulating {len(SCENARIO)} webhooks in-process -> {db}\n")
    with TestClient(app) as c:
        run(lambda raw, sig: c.post("/webhook", content=raw, headers={
            "content-type": "application/json", "x-hub-signature-256": sig}))
    agent.flush()
    summary(store)
    print("\nSIE usage:")
    print(sie_tools.stats.table())
    print("\nNext: streamlit run app.py, open the Live tab, pick var/sim.db, approve something.")


if __name__ == "__main__":
    main()
