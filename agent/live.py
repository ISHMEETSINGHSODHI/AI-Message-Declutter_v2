"""The live agent: a real WhatsApp message in, a reply or a queue item out.

    webhook -> store.claim_inbound -> 200 to Meta
                    |
                    v  (background)
            LiveAgent.handle
              download media -> SIE ASR / OCR / docling -> detect language
              -> Pipeline.process (SIE intent, matching, NER, guard)
              -> auto-reply now   OR   queue for a human
                    |
                    v
            Responder.approve (from the UI) -> WhatsApp -> outbound log
                    ^
            status webhooks update delivery: sent / delivered / read / failed

Two rules this module holds to:
  1. Nothing is dropped silently. A message that cannot be read, or that makes
     the agent crash, becomes a queue item saying so.
  2. Nothing is sent outside the rules. Auto-sends happen only for drafts the
     pipeline marked `auto_send`, which already passed the guard; everything
     else waits for a person, who must hold the required role.
"""
from __future__ import annotations

import json
import pathlib
import threading
from datetime import datetime, timedelta

from .approvals import RANK, Audit
from .guard import check_reply
from .pipeline import QUEUED, Pipeline
from .policy import Policy

ROOT = pathlib.Path(__file__).resolve().parents[1]
WINDOW = timedelta(hours=24)


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
class Responder:
    """Approve, reject or close queue items. Needs only the store and the
    WhatsApp client, so the UI can use it without loading any models."""

    def __init__(self, store, client):
        self.store = store
        self.client = client

    def window(self, item: dict, now: datetime | None = None) -> dict:
        """The 24-hour customer service window runs from the sender's latest
        message, not from the one this item is about."""
        last = _parse(self.store.last_inbound_at(item.get("sender_phone"), item.get("sender_bsuid"))
                      or item.get("received_at"))
        now = now or datetime.now()
        if last is None:
            return {"open": False, "hours_left": 0.0, "last": None}
        left = (last + WINDOW - now).total_seconds() / 3600
        return {"open": left > 0, "hours_left": round(max(left, 0.0), 1), "last": last.isoformat()}

    def approve(self, qid: int, by: str, role: str, text: str | None = None,
                now: datetime | None = None) -> dict:
        item = self.store.get(qid)
        if item is None:
            return {"ok": False, "error": "no such item"}
        if item["status"] != "pending":
            return {"ok": False, "error": f"already {item['status']}"}
        if RANK.get(role, 0) < RANK.get(item["requires_role"], 99):
            self.store.audit("approval_denied", queue_id=qid, by=by, role=role,
                             needs=item["requires_role"])
            return {"ok": False, "error": f"needs the {item['requires_role']}"}

        body = (text if text is not None else item.get("draft") or "").strip()
        if not body:
            return {"ok": False, "error": "nothing to send: write a reply first"}

        w = self.window(item, now)
        if not w["open"]:
            self.store.finish(qid, "window_closed", by, role,
                              error="24-hour window closed before approval")
            return {"ok": False, "error": "the 24-hour window has closed; WhatsApp only allows an "
                                          "approved template now, or reply from your phone"}

        if not self.store.claim(qid):
            return {"ok": False, "error": "someone else is already handling this"}

        res = self.client.send_text(body, to=item.get("sender_phone"),
                                    recipient=None if item.get("sender_phone") else item.get("sender_bsuid"),
                                    reply_to=item.get("wamid"))
        if res["ok"]:
            self.store.record_outbound(res["wamid"], item.get("sender_phone"), item.get("sender_bsuid"),
                                       body, "approved", queue_id=qid, reply_to=item.get("wamid"),
                                       dry_run=res.get("dry_run"),
                                       status="dry_run" if res.get("dry_run") else "accepted")
            self.store.finish(qid, "sent", by, role, sent_text=body, sent_wamid=res["wamid"])
            self.store.audit("sent_after_approval", queue_id=qid, by=by, role=role,
                             wamid=res["wamid"], dry_run=res.get("dry_run"),
                             edited=body != (item.get("draft") or ""))
            return {"ok": True, "wamid": res["wamid"], "dry_run": res.get("dry_run")}

        if res.get("window_closed"):
            self.store.finish(qid, "window_closed", by, role, error=res.get("error"))
        else:
            # transient: hand the item back so it can be retried
            self.store._x("UPDATE queue SET status='pending', error=? WHERE id=? AND status='sending'",
                          (res.get("error"), qid))
        self.store.audit("send_failed", queue_id=qid, code=res.get("code"), error=res.get("error"))
        return {"ok": False, "error": res.get("error") or "send failed"}

    def reject(self, qid: int, by: str, role: str) -> dict:
        ok = self.store.finish(qid, "rejected", by, role)
        if ok:
            self.store.audit("rejected", queue_id=qid, by=by, role=role)
        return {"ok": ok, "error": None if ok else "already decided"}

    def mark_handled(self, qid: int, by: str, role: str) -> dict:
        """The owner answered from their phone (coexistence) or offline."""
        ok = self.store.finish(qid, "handled", by, role)
        if ok:
            self.store.audit("handled_elsewhere", queue_id=qid, by=by, role=role)
        return {"ok": ok, "error": None if ok else "already decided"}


# ---------------------------------------------------------------------------
class LiveAgent:
    def __init__(self, store, client, policy_path=None, ledger_path=None, deps=None,
                 memory=None, audit_path=None, memory_path=None, save_every: int = 10):
        self.store = store
        self.client = client
        self.responder = Responder(store, client)
        self.policy_path = pathlib.Path(policy_path or ROOT / "data" / "policy.yaml")
        self.ledger_path = pathlib.Path(ledger_path or ROOT / "data" / "ledger.json")
        self.deps = deps
        self.audit = Audit(audit_path or str(ROOT / "var" / "audit.jsonl"), append=True, keep=500)
        self.save_every = save_every
        self._lock = threading.Lock()
        self._n = 0
        self._mtimes = None
        self.pipeline = None

        # Live memory is kept apart from the batch demo's (.cache/memory): the
        # sample messages share phone numbers with the simulator, and a real
        # inbox must never be deduped against made-up history.
        self.memory = memory
        if self.memory is None and deps is None:
            p = Policy.load(self.policy_path)
            if p.memory.get("enabled"):
                from .memory import Memory
                self.memory = Memory({**p.memory,
                                      "path": str(memory_path or ROOT / "var" / "memory")})
        self._reload(force=True)

    # ----------------------------------------------------------- config reload
    def _reload(self, force: bool = False) -> None:
        """Pick up edits to the policy or ledger without a restart. The
        Guardrails tab writes policy.yaml while the server is running; without
        this, the server would quietly keep enforcing the old limits."""
        mt = (self.policy_path.stat().st_mtime, self.ledger_path.stat().st_mtime)
        if not force and mt == self._mtimes:
            return
        policy = Policy.load(self.policy_path)
        ledger = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        self.pipeline = Pipeline(ledger, policy, self.deps, memory=self.memory, audit=self.audit)
        if self._mtimes is not None:
            self.store.audit("config_reloaded", policy=str(self.policy_path), ledger=str(self.ledger_path))
        self._mtimes = mt

    # ------------------------------------------------------------- inbound
    def handle_many(self, msgs: list[dict]) -> list[dict]:
        return [self.handle(m) for m in msgs]

    def handle(self, msg: dict) -> dict:
        """Reading a file runs OUTSIDE the lock; deciding runs inside it.

        Speech-to-text and OCR are the slow part, and a serverless cold start
        made one screenshot take 169 s in testing. Under a single lock that
        would stall every other message behind it. The pipeline itself (memory,
        dedupe state) is not thread-safe, so only that part is serialised."""
        try:
            msg, early = self._read(msg)
            if early is not None:
                return early
            with self._lock:
                return self._decide(msg)
        except Exception as e:                                   # noqa: BLE001
            err = repr(e)[:300]
            self.store.inbound_done(msg["id"], "failed", error=err)
            self.store.enqueue(msg, {"sender": {"name": msg.get("sender_name")}},
                               action="hold", reason=f"the agent failed on this message: {err}")
            self.store.audit("handle_failed", wamid=msg["id"], error=err)
            return {"ok": False, "error": err}
        finally:
            with self._lock:
                self._n += 1
                if self._n % self.save_every == 0:
                    self.flush()

    def _read(self, msg: dict) -> tuple[dict, dict | None]:
        """Media -> file -> text. Returns (msg, None) to continue, or
        (msg, result) when the message has been dealt with already."""
        from . import ingest

        # 1. media -> file
        if msg.get("media") and not msg.get("media_file"):
            try:
                msg["media_file"] = str(self.client.download_media(
                    msg["media"]["id"], msg["media"].get("mime_type")))
            except Exception as e:                               # noqa: BLE001
                why = repr(e)[:200]
                msg["text"] = msg.get("caption") or ""
                msg["ingest"] = {"source": "download_failed", "error": why}
                qid = self.store.enqueue(msg, {"sender": {"name": msg.get("sender_name")}},
                                         action="hold",
                                         reason=f"could not download this {msg.get('modality')}: {why}")
                self.store.inbound_done(msg["id"], "processed", {"action": "hold", "reason": why},
                                        text=msg["text"])
                return msg, {"ok": True, "queued": qid, "action": "hold"}

        # 2. file -> text, via SIE
        msg = ingest.prepare(msg)
        if not (msg.get("text") or "").strip():
            why = (msg.get("ingest") or {}).get("error") or "empty message"
            rec = {"sender": {"name": msg.get("sender_name")}}
            qid = self.store.enqueue(msg, rec, action="hold",
                                     reason=f"could not read this {msg.get('modality')}: {why}")
            self.store.inbound_done(msg["id"], "processed", {"action": "hold", "reason": why}, text="")
            return msg, {"ok": True, "queued": qid, "action": "hold"}
        return msg, None

    def _decide(self, msg: dict) -> dict:
        self._reload()
        from . import lang

        text = msg["text"].strip()
        msg["language"] = msg.get("language") or lang.detect(text)

        # 3. decide. Senders hiding their number behind a username have only a
        # BSUID; keep their identity distinct so memory never merges two of them.
        pmsg = {**msg, "sender_phone": msg.get("sender_phone") or f"bsuid:{msg.get('sender_bsuid')}"}
        rec = self.pipeline.process(pmsg)
        self.pipeline.queue.items.clear()   # the store is the real queue
        self.pipeline._seen.clear()         # wamid dedupe in the store replaces it

        # 4. act
        out = {"ok": True, "action": rec["action"], "sent": None, "queued": None}
        reply = rec.get("reply") or {}
        if reply.get("send_state") == "auto_send":
            res = self.client.send_text(reply["text"], to=msg.get("sender_phone"),
                                        recipient=None if msg.get("sender_phone") else msg.get("sender_bsuid"),
                                        reply_to=msg["id"])
            if res["ok"]:
                self.store.record_outbound(res["wamid"], msg.get("sender_phone"), msg.get("sender_bsuid"),
                                           reply["text"], "auto", reply_to=msg["id"],
                                           dry_run=res.get("dry_run"),
                                           status="dry_run" if res.get("dry_run") else "accepted")
                out["sent"] = res["wamid"]
            else:
                rec["reply"]["send_state"] = "pending_owner_approval"
                out["queued"] = self.store.enqueue(
                    msg, rec, reason=f"{rec['reason']} (auto-reply failed: {res.get('error')})")

        needs_human = rec["action"] in QUEUED or reply.get("send_state") in (
            "pending_owner_approval", "blocked_by_guard")
        if needs_human and out["queued"] is None:
            out["queued"] = self.store.enqueue(msg, rec)

        self.store.inbound_done(msg["id"], "processed", rec, text=text)
        return out

    # ------------------------------------------------------------- statuses
    def on_status(self, s: dict) -> None:
        err = "; ".join(f"{e.get('code')}: {e.get('title') or e.get('message')}"
                        for e in s.get("errors") or []) or None
        if not self.store.outbound_status(s["id"], s["status"], err, s.get("pricing")):
            self.store.audit("status_for_unknown_message", wamid=s["id"], status=s["status"])

    # ---------------------------------------------------------------- misc
    def recover(self) -> int:
        """Re-run anything that was claimed but never finished, e.g. because
        the process died between answering Meta and processing."""
        left = self.store.unfinished()
        for m in left:
            self.handle(m)
        if left:
            self.store.audit("recovered", count=len(left))
        return len(left)

    def flush(self) -> None:
        if self.deps is None:
            from . import sie_tools
            sie_tools.save_cache()
        if self.memory is not None:
            self.memory.save()

    def check_draft(self, text: str) -> dict:
        return check_reply(text, use_model=bool(self.pipeline.P.guard.get("use_sie_ner")))
