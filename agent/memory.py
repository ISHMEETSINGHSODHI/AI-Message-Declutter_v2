"""Long-term memory, backed by SIE embeddings.

Short-term memory is the record the pipeline builds for one message. This is the
part that survives between runs: every processed message is embedded once and
kept on disk with what the agent decided about it.

Two things use it:

  find_duplicate(msg)  Semantic dedupe. The exact-match check in the pipeline
                       only catches a byte-identical resend at the identical
                       timestamp. Clients resend reworded ("wo fix hua kya
                       bhai?" after "bhai wo fix hua?"), and that should not
                       open a second approval item. Cosine above
                       `dedupe_threshold` inside `dedupe_window_hours` counts
                       as the same message.

  recall(query)        "Has this come up before, and what did we decide?"
                       Returns past decisions for similar messages, which is
                       what gives the owner consistency across weeks.

Storage is a .npz of unit-normalised vectors plus a JSON sidecar of metadata,
under `memory.path` in data/policy.yaml. Small, inspectable, and no database to
run. Swap this class for a real vector DB when the ledger outgrows it; the
three methods above are the whole interface.
"""
from __future__ import annotations

import json
import pathlib
from datetime import datetime, timedelta

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _parse_ts(s: str | None):
    """Naive local time, whatever came in. Fixture timestamps are naive and
    webhook ones may carry an offset; subtracting one from the other raises."""
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


class Memory:
    def __init__(self, cfg: dict | None = None, embed_fn=None):
        cfg = cfg or {}
        self.path = pathlib.Path(cfg.get("path") or (ROOT / ".cache" / "memory"))
        self.dedupe_threshold = float(cfg.get("dedupe_threshold", 0.95))
        self.dedupe_window = timedelta(hours=float(cfg.get("dedupe_window_hours", 24)))
        self.recall_k = int(cfg.get("recall_k", 3))
        self.recall_min_score = float(cfg.get("recall_min_score", 0.45))

        if embed_fn is None:
            from . import sie_tools
            embed_fn = sie_tools.embed
        self.embed = embed_fn

        self.vecs: np.ndarray | None = None
        self.meta: list[dict] = []
        self.load()

    # ------------------------------------------------------------- persistence
    def load(self) -> None:
        vp, mp = self.path.with_suffix(".npz"), self.path.with_suffix(".json")
        if not (vp.exists() and mp.exists()):
            return
        try:
            self.vecs = np.load(vp, allow_pickle=False)["vecs"]
            self.meta = json.loads(mp.read_text(encoding="utf-8"))
            if len(self.meta) != len(self.vecs):       # inconsistent pair, start clean
                self.vecs, self.meta = None, []
        except Exception:                                        # noqa: BLE001
            self.vecs, self.meta = None, []

    def save(self) -> pathlib.Path | None:
        if self.vecs is None or not len(self.meta):
            return None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.path.with_suffix(".npz"), vecs=self.vecs)
        self.path.with_suffix(".json").write_text(
            json.dumps(self.meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return self.path

    def clear(self) -> None:
        self.vecs, self.meta = None, []
        for suffix in (".npz", ".json"):
            self.path.with_suffix(suffix).unlink(missing_ok=True)

    def __len__(self) -> int:
        return len(self.meta)

    # ------------------------------------------------------------------ write
    def _append(self, vec: np.ndarray, meta: dict) -> None:
        v = vec.reshape(1, -1)
        self.vecs = v if self.vecs is None else np.vstack([self.vecs, v])
        self.meta.append(meta)

    def remember_message(self, msg: dict, record: dict) -> None:
        """Store a processed message and the decision taken on it."""
        if any(m.get("message_id") == msg["id"] for m in self.meta):
            return
        vec = self.embed([msg["text"]])[0]
        self._append(vec, {
            "message_id": msg["id"],
            "sender_phone": msg["sender_phone"],
            "received_at": msg.get("received_at"),
            "text": msg["text"],
            "intent": (record.get("intent") or {}).get("intent"),
            "action": record.get("action"),
            "reason": record.get("reason"),
            "match_id": (record.get("match") or {}).get("id"),
        })

    def remember(self, text: str, kind: str = "note", **meta) -> None:
        """Free-form note, e.g. an owner decision worth remembering."""
        vec = self.embed([text])[0]
        self._append(vec, {"text": text, "kind": kind, **meta})

    # ------------------------------------------------------------------- read
    def _scored(self, query: str) -> list[tuple[float, dict]]:
        if self.vecs is None or not len(self.meta):
            return []
        q = self.embed([query])[0]
        sims = self.vecs @ q
        return sorted(zip(sims.tolist(), self.meta), key=lambda x: -x[0])

    def find_duplicate(self, msg: dict) -> dict | None:
        """The same message arriving twice, reworded or resent.

        Scoped to the same sender and to `dedupe_window_hours`, because the same
        sentence from a different client, or the same question a month later, is
        a genuinely new message.
        """
        now = _parse_ts(msg.get("received_at"))
        for score, m in self._scored(msg["text"]):
            if score < self.dedupe_threshold:
                break
            if m.get("message_id") == msg["id"]:
                continue
            if m.get("sender_phone") != msg.get("sender_phone"):
                continue
            then = _parse_ts(m.get("received_at"))
            if now and then and abs(now - then) > self.dedupe_window:
                continue
            return {"message_id": m.get("message_id"), "score": float(score), "text": m["text"],
                    "action": m.get("action"), "reason": m.get("reason")}
        return None

    def recall(self, query: str, k: int | None = None,
               min_score: float | None = None) -> list[dict]:
        """Similar past messages and what was decided about them."""
        k = self.recall_k if k is None else k
        floor = self.recall_min_score if min_score is None else min_score
        out = []
        for score, m in self._scored(query):
            if score < floor or len(out) >= k:
                break
            out.append({**m, "score": round(float(score), 4)})
        return out
