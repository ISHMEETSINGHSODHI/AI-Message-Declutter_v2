"""Two-stage intent classification on SIE.

    stage 1  SIE encode   - cosine against the example phrases in
                            data/intents.json, keeps the top `shortlist_k`
    stage 2  SIE score    - the cross-encoder reads the message against the
                            shortlisted descriptions in
                            data/intent_descriptions.yaml and picks the winner

Stage 1 alone is weak here: on short Hinglish messages bge-m3 cosine scores
bunch into roughly 0.53-0.75, so the top two intents are routinely within 0.01
of each other and the correct intent can sit at rank 4 or 5. Stage 1 is
therefore used only for recall (narrow 14 -> 5) and stage 2 for the decision.

`margin` is the gap between the best and second-best candidate at whichever
stage made the call. agent/pipeline.py refuses to act when it is below the
intent's `intent_min_margin` in data/policy.yaml, which is what keeps a
near-tie from turning into a confident wrong action.
"""
from __future__ import annotations

import json
import pathlib

import numpy as np
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROTO_PATH = ROOT / "data" / "intents.json"
DESC_PATH = ROOT / "data" / "intent_descriptions.yaml"


class IntentClassifier:
    def __init__(self, embed_fn, rerank_fn=None, proto_path=None, desc_path=None,
                 shortlist_k: int = 5):
        self.embed = embed_fn
        self.rerank = rerank_fn
        self.shortlist_k = shortlist_k

        self.protos: dict[str, list[str]] = json.loads(
            pathlib.Path(proto_path or PROTO_PATH).read_text(encoding="utf-8"))
        self._flat = [(k, p) for k, ps in self.protos.items() for p in ps]

        d = pathlib.Path(desc_path or DESC_PATH)
        cfg = yaml.safe_load(d.read_text(encoding="utf-8")) if d.exists() else {}
        self.descriptions: dict[str, str] = (cfg.get("descriptions") or {})
        self.instruction: str | None = cfg.get("instruction")

        missing = set(self.protos) - set(self.descriptions)
        if self.descriptions and missing:
            # Not fatal: such an intent simply cannot win stage 2.
            self.missing_descriptions = sorted(missing)
        else:
            self.missing_descriptions = []

    # ------------------------------------------------------------- stage one
    def shortlist(self, text: str, allowed: set[str] | None = None) -> list[tuple[str, float]]:
        """Best cosine per intent, high to low. One SIE call for the message;
        the prototypes are served from cache after the first run."""
        vecs = self.embed([p for _, p in self._flat])
        q = self.embed([text])[0]
        sims = vecs @ q
        best: dict[str, float] = {}
        for (k, _), s in zip(self._flat, sims):
            if allowed is None or k in allowed:
                best[k] = max(best.get(k, -1.0), float(s))
        return sorted(best.items(), key=lambda x: -x[1])

    # ------------------------------------------------------------- stage two
    def _rerank_stage(self, text: str, names: list[str]) -> list[tuple[str, float]] | None:
        cands = [{"id": n, "text": self.descriptions[n]} for n in names if n in self.descriptions]
        if self.rerank is None or len(cands) < 2:
            return None
        try:
            rr = self.rerank(text, cands, instruction=self.instruction)
        except Exception:                                        # noqa: BLE001
            return None     # reranker unavailable: fall back to the stage 1 order
        # Raw cross-encoder scores are not on a fixed scale, so normalise them
        # into shares of the total. That makes `margin` mean the same thing
        # whichever stage decided, and keeps policy thresholds interpretable.
        total = sum(r["rerank_score"] for r in rr) or 1.0
        return [(r["id"], r["rerank_score"] / total) for r in rr]

    # ----------------------------------------------------------------- main
    def classify(self, text: str, allowed: set[str] | None = None,
                 use_rerank: bool = True) -> dict:
        ranked = self.shortlist(text, allowed)
        if not ranked:
            return {"intent": "unclear", "confidence": 0.0, "margin": 0.0,
                    "top3": [], "stage": "none", "source": "sie_embeddings"}

        stage = "embed"
        stage1 = [(k, round(v, 4)) for k, v in ranked[:self.shortlist_k]]

        if use_rerank and self.rerank is not None and len(ranked) > 1:
            names = [k for k, _ in ranked[:self.shortlist_k]]
            rr = self._rerank_stage(text, names)
            if rr:
                ranked, stage = rr, "embed+rerank"

        top = ranked[0]
        second = ranked[1] if len(ranked) > 1 else (None, 0.0)
        return {
            "intent": top[0],
            "confidence": round(float(top[1]), 4),
            "margin": round(float(top[1] - second[1]), 4),
            "top3": [(k, round(float(v), 4)) for k, v in ranked[:3]],
            "stage": stage,
            "shortlist": stage1,
            "source": "sie_embeddings" if stage == "embed" else "sie_embeddings+sie_reranker",
        }
