"""Approval queue + audit log. Anything that commits money, or that a rule held, waits here."""
import json, pathlib, itertools
from collections import deque
from datetime import datetime, timezone

RANK = {"owner": 1, "manager": 2}

class Audit:
    """JSONL audit log. Batch runs start a fresh file (append=False); the live
    server appends so history survives restarts, and keeps only the most recent
    events in memory so a long-running process does not grow without bound."""
    def __init__(self, path: str | None = None, append: bool = False, keep: int | None = None):
        self.path = pathlib.Path(path) if path else None
        self.events = deque(maxlen=keep) if keep else []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not append: self.path.write_text("")
    def log(self, event: str, **data):
        e = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **data}
        self.events.append(e)
        if self.path:
            with self.path.open("a", encoding="utf-8") as f: f.write(json.dumps(e, ensure_ascii=False) + "\n")

class ApprovalQueue:
    def __init__(self, audit: Audit):
        self.audit, self.items, self._n = audit, {}, itertools.count(1)

    def add(self, record: dict) -> str:
        iid = f"Q{next(self._n):03d}"
        self.items[iid] = {"id": iid, "message_id": record["message_id"], "action": record["action"],
                           "reason": record["reason"], "requires_role": record["requires_role"],
                           "reply": record.get("reply"), "status": "pending"}
        self.audit.log("queued", item=iid, message=record["message_id"], action=record["action"], reason=record["reason"])
        return iid

    def decide(self, iid: str, approve: bool, by: str, role: str) -> dict:
        it = self.items[iid]
        if it["status"] != "pending":
            return {"ok": False, "error": "already_decided"}
        if approve and RANK[role] < RANK[it["requires_role"]]:
            self.audit.log("approval_denied", item=iid, by=by, role=role, needs=it["requires_role"])
            return {"ok": False, "error": f"needs_{it['requires_role']}"}
        it["status"] = "approved" if approve else "rejected"
        if it["reply"]:
            it["reply"]["send_state"] = "sent_after_approval" if approve else "discarded"
        self.audit.log("approved" if approve else "rejected", item=iid, by=by, role=role)
        return {"ok": True}
