"""Offline stand-in for SIE, driven by the labels in data/messages.json.

Lets the rules, the policy layer and the whole pipeline be exercised with no
API key and no network, which is what the test suite runs on. It proves the
decision logic, never the model quality: for that use tests/eval_*.py.
"""
import re


def oracle_deps(messages):
    by_text = {}
    for m in messages:
        by_text.setdefault(m["text"], m)
    tok = lambda s: set(re.findall(r"\w+", s.lower()))

    def classify(text, allowed=None, use_rerank=False):
        m = by_text[text]
        return {"intent": m["expected"]["intent"], "confidence": 0.9, "margin": 0.9,
                "top3": [(m["expected"]["intent"], 0.9)], "stage": "oracle",
                "source": "oracle"}

    def match(query, cands, *, threshold=0.5, margin=0.04, use_rerank=False, **_):
        """Mirrors sie_tools.match's return shape, including `stage`, so the
        pipeline cannot accidentally depend on something only the real one has.
        Thresholds are accepted and ignored: the labels decide the outcome."""
        m = by_text.get(query)
        ranked = sorted(cands, key=lambda c: -len(tok(query) & tok(c["text"])))
        cand_list = [{"id": c["id"], "score": 0.7} for c in ranked[:3]]
        if m is None:                       # a work-order scope segment
            return {"status": "matched", "id": ranked[0]["id"] if ranked else None,
                    "confidence": 0.7, "candidates": cand_list, "stage": "oracle"}
        st = m["expected"]["match_status"]
        if st == "matched":
            ids = m["expected"]["match_id"]
            ids = ids if isinstance(ids, list) else [ids]
            return {"status": "matched", "id": ids[0], "confidence": 0.7,
                    "candidates": [{"id": i, "score": 0.7} for i in ids], "stage": "oracle"}
        return {"status": st or "no_match", "id": None, "confidence": 0.5,
                "candidates": cand_list, "stage": "oracle"}

    return {"classify": classify, "match": match, "extract": lambda t: []}
