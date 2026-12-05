"""SQLite state for the live agent. One file, no server to run.

What has to survive a restart, and why:

  inbound   every webhook message, written BEFORE Meta gets its 200. The
            primary key is WhatsApp's message id, so a retried webhook is a
            no-op, and anything stuck at `received` after a crash is
            processed again on startup instead of being lost.
  queue     items waiting for a human. Moving an item out of `pending` is a
            single compare-and-set, so two browser tabs cannot both send it.
  outbound  every reply, real or dry-run, with delivery status updated from
            Meta's status webhooks (accepted -> sent -> delivered -> read).
  audit     an append-only event log.

WAL mode lets the Streamlit UI read while the webhook server writes.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
from datetime import datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbound (
    wamid        TEXT PRIMARY KEY,
    received_at  TEXT,
    sender_phone TEXT,
    sender_bsuid TEXT,
    sender_name  TEXT,
    wa_type      TEXT,
    msg_json     TEXT NOT NULL,
    status       TEXT NOT NULL,          -- received | processed | failed
    text         TEXT,
    action       TEXT,
    reason       TEXT,
    record_json  TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT
);
CREATE INDEX IF NOT EXISTS inbound_sender ON inbound(sender_phone, sender_bsuid, received_at);
CREATE INDEX IF NOT EXISTS inbound_status ON inbound(status);

CREATE TABLE IF NOT EXISTS queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    wamid         TEXT,
    sender_phone  TEXT,
    sender_bsuid  TEXT,
    sender_name   TEXT,
    sender_type   TEXT,
    modality      TEXT,
    ingest_source TEXT,
    message_text  TEXT,
    intent        TEXT,
    action        TEXT,
    reason        TEXT,
    rule          TEXT,
    requires_role TEXT NOT NULL,
    draft         TEXT,
    draft_state   TEXT,
    status        TEXT NOT NULL,         -- pending | sending | sent | rejected | handled | send_failed | window_closed
    received_at   TEXT,
    created_at    TEXT NOT NULL,
    decided_by    TEXT,
    decided_role  TEXT,
    decided_at    TEXT,
    sent_text     TEXT,
    sent_wamid    TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS queue_status ON queue(status);

CREATE TABLE IF NOT EXISTS outbound (
    wamid        TEXT PRIMARY KEY,
    to_phone     TEXT,
    to_bsuid     TEXT,
    body         TEXT,
    source       TEXT,                   -- auto | approved
    queue_id     INTEGER,
    reply_to     TEXT,
    dry_run      INTEGER,
    status       TEXT,                   -- dry_run | accepted | sent | delivered | read | failed
    error        TEXT,
    pricing_json TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    TEXT NOT NULL,
    event TEXT NOT NULL,
    data  TEXT
);
"""

ACTIVE = ("pending", "sending")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _json(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


class Store:
    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None,
                                  timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript(SCHEMA)

    def _x(self, sql: str, args=()) -> sqlite3.Cursor:
        with self._lock:
            return self.db.execute(sql, args)

    def _rows(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self._x(sql, args).fetchall()]

    # ----------------------------------------------------------------- audit
    def audit(self, event: str, **data) -> None:
        self._x("INSERT INTO audit(ts, event, data) VALUES (?,?,?)", (_now(), event, _json(data)))

    # --------------------------------------------------------------- inbound
    def claim_inbound(self, msg: dict) -> bool:
        """True if this message id is new. Meta retries webhooks, so the
        second copy of a message must do nothing."""
        cur = self._x(
            "INSERT OR IGNORE INTO inbound(wamid, received_at, sender_phone, sender_bsuid,"
            " sender_name, wa_type, msg_json, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (msg["id"], msg.get("received_at"), msg.get("sender_phone"), msg.get("sender_bsuid"),
             msg.get("sender_name"), msg.get("wa_type"), _json(msg), "received", _now()))
        return cur.rowcount == 1

    def inbound_done(self, wamid: str, status: str, record: dict | None = None,
                     text: str | None = None, error: str | None = None) -> None:
        self._x("UPDATE inbound SET status=?, text=?, action=?, reason=?, record_json=?, error=?,"
                " updated_at=? WHERE wamid=?",
                (status, text, (record or {}).get("action"), (record or {}).get("reason"),
                 _json(record) if record else None, error, _now(), wamid))

    def unfinished(self) -> list[dict]:
        rows = self._rows("SELECT msg_json FROM inbound WHERE status='received' ORDER BY rowid")
        return [json.loads(r["msg_json"]) for r in rows]

    def last_inbound_at(self, phone: str | None, bsuid: str | None) -> str | None:
        """Start of the current 24-hour window: the sender's latest message."""
        row = self._x("SELECT MAX(received_at) AS t FROM inbound WHERE"
                      " (sender_phone IS NOT NULL AND sender_phone=?)"
                      " OR (sender_bsuid IS NOT NULL AND sender_bsuid=?)",
                      (phone, bsuid)).fetchone()
        return row["t"] if row else None

    def recent_inbound(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT wamid, received_at, sender_phone, sender_name, wa_type, status,"
                          " text, action, reason, error FROM inbound"
                          " ORDER BY rowid DESC LIMIT ?", (limit,))

    # ----------------------------------------------------------------- queue
    def enqueue(self, msg: dict, rec: dict, action: str | None = None,
                reason: str | None = None) -> int:
        reply = rec.get("reply") or {}
        sender = rec.get("sender") or {}
        cur = self._x(
            "INSERT INTO queue(wamid, sender_phone, sender_bsuid, sender_name, sender_type, modality,"
            " ingest_source, message_text, intent, action, reason, rule, requires_role, draft,"
            " draft_state, status, received_at, created_at) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (msg.get("id"), msg.get("sender_phone"), msg.get("sender_bsuid"),
             sender.get("name") or msg.get("sender_name"), sender.get("type"),
             msg.get("modality"), (msg.get("ingest") or {}).get("source"), msg.get("text"),
             (rec.get("intent") or {}).get("intent"), action or rec.get("action"),
             reason or rec.get("reason"), rec.get("rule"), rec.get("requires_role") or "owner",
             reply.get("text"), reply.get("send_state"), "pending", msg.get("received_at"), _now()))
        return cur.lastrowid

    def get(self, qid: int) -> dict | None:
        rows = self._rows("SELECT * FROM queue WHERE id=?", (qid,))
        return rows[0] if rows else None

    def pending(self, limit: int = 200) -> list[dict]:
        return self._rows("SELECT * FROM queue WHERE status='pending' ORDER BY id LIMIT ?", (limit,))

    def recent_queue(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM queue WHERE status!='pending' ORDER BY id DESC LIMIT ?",
                          (limit,))

    def claim(self, qid: int) -> bool:
        """pending -> sending, atomically. False if someone else got there."""
        return self._x("UPDATE queue SET status='sending' WHERE id=? AND status='pending'",
                       (qid,)).rowcount == 1

    def finish(self, qid: int, status: str, by: str, role: str, sent_text: str | None = None,
               sent_wamid: str | None = None, error: str | None = None) -> bool:
        cur = self._x(
            "UPDATE queue SET status=?, decided_by=?, decided_role=?, decided_at=?, sent_text=?,"
            " sent_wamid=?, error=? WHERE id=? AND status IN ('pending','sending')",
            (status, by, role, _now(), sent_text, sent_wamid, error, qid))
        return cur.rowcount == 1

    # -------------------------------------------------------------- outbound
    def record_outbound(self, wamid: str, to_phone, to_bsuid, body: str, source: str,
                        queue_id=None, reply_to=None, dry_run=False, status="accepted",
                        error=None) -> None:
        self._x("INSERT OR REPLACE INTO outbound(wamid, to_phone, to_bsuid, body, source, queue_id,"
                " reply_to, dry_run, status, error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (wamid, to_phone, to_bsuid, body, source, queue_id, reply_to, int(bool(dry_run)),
                 status, error, _now()))

    def outbound_status(self, wamid: str, status: str, error: str | None = None,
                        pricing: dict | None = None) -> bool:
        return self._x("UPDATE outbound SET status=?, error=COALESCE(?, error),"
                       " pricing_json=COALESCE(?, pricing_json), updated_at=? WHERE wamid=?",
                       (status, error, _json(pricing) if pricing else None, _now(),
                        wamid)).rowcount == 1

    def recent_outbound(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM outbound ORDER BY rowid DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ misc
    def counts(self) -> dict:
        def one(sql):
            return self._x(sql).fetchone()[0]
        return {"inbound": one("SELECT COUNT(*) FROM inbound"),
                "pending": one("SELECT COUNT(*) FROM queue WHERE status='pending'"),
                "outbound": one("SELECT COUNT(*) FROM outbound"),
                "failed": one("SELECT COUNT(*) FROM inbound WHERE status='failed'")}
