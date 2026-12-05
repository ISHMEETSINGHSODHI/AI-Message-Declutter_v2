"""Outgoing-message guard. Runs on EVERY draft before it can be sent or queued.

Two layers, in this order:

  1. rules   - regex over the draft. Deterministic, free, offline, and the hard
               floor. A rule hit always blocks; no model can overrule it.
  2. model   - two SIE extractors over the same draft: PII (phones, emails,
               UPI handles) and zero-shot NER for money written in words,
               which the regex cannot see ("fifteen thousand rupees").

The model layer can only ever add reasons, never remove one. That ordering is
the point: if SIE is unreachable the guard degrades to layer 1 and the agent
stays safe rather than becoming permissive.

Known residual gap: Hinglish spelled-out numerals ("pandrah hazaar") are caught
by neither layer today. Templates contain no amounts, so nothing currently
reaches this gap, but it matters if you swap templates for generated replies.
"""
from __future__ import annotations

import re

from .normalize import find_amounts, find_dates, has_relative_date

_PRICE = re.compile(
    r"\b(price|pricing|quote|quotation|rate|cost|fee|fees|charges?|budget|discount)\b"
    r"|कीमत|दाम|शुल्क|कितना लगेगा|kitna lagega", re.I)
_PHONE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
_UPI = re.compile(r"\b[\w.\-]{2,}@[a-z]{2,}\b", re.I)
_OTP = re.compile(r"\b(otp|password|pin|cvv)\b", re.I)

# Which PII labels from SIE count as a block, and what to call them so the
# reason codes line up with the rule layer and with policy.yaml `guard.block_on`.
_PII_RISK = {
    "phone number": "contains_phone",
    "email address": "contains_upi_id",
    "credit card number": "mentions_credential",
    "bank account number": "mentions_credential",
    "amount of money": "contains_amount",
    "money": "contains_amount",
}


def rule_guard(text: str) -> list[str]:
    """Layer 1. Pure functions, no network, no model."""
    reasons = []
    if find_amounts(text):
        reasons.append("contains_amount")
    if _PRICE.search(text):
        reasons.append("mentions_price")
    if find_dates(text) or has_relative_date(text):
        reasons.append("commits_to_date")
    if _PHONE.search(text):
        reasons.append("contains_phone")
    if _UPI.search(text):
        reasons.append("contains_upi_id")
    if _OTP.search(text):
        reasons.append("mentions_credential")
    return reasons


MONEY_LABEL = "amount of money"
MONEY_MIN_SCORE = 0.5


def model_guard(text: str, min_score: float = 0.5) -> dict:
    """Layer 2, two SIE calls. Returns {reasons, spans, ok}.

      superlinked/pii-redact     phone numbers, emails and UPI handles
                                 (a UPI id reads as an email at 1.0)
      urchade/gliner_multi-v2.1  money written in words: "fifteen thousand
                                 rupees" scored 0.65. pii-redact does not tag
                                 money at all, which an earlier version of
                                 this docstring wrongly claimed.

    `ok` is False when SIE could not be reached. The caller keeps the layer-1
    verdict and records that the second layer was skipped, so a silent
    degradation is still visible in the audit log.
    """
    try:
        from . import sie_tools
        pii = sie_tools.find_pii(text, min_score=min_score)
        money = sie_tools.extract_entities(text, [MONEY_LABEL], min_score=MONEY_MIN_SCORE)
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "reasons": [], "spans": [], "error": repr(e)[:160]}

    reasons, keep = [], []
    for s in pii + money:
        code = _PII_RISK.get((s.get("label") or "").lower())
        if code:
            reasons.append(code)
            keep.append({"text": s["text"], "label": s["label"],
                         "score": round(float(s.get("score", 0)), 3)})
    return {"ok": True, "reasons": sorted(set(reasons)), "spans": keep}


def check_reply(text: str, use_model: bool = False, min_score: float = 0.5) -> dict:
    """Full guard verdict for a draft.

        allowed      may this text be sent at all
        reasons      union of both layers, deduplicated
        rule_reasons what layer 1 found on its own
        model        layer 2 detail, or None when it was not run

    `use_model` comes from `guard.use_sie_ner` in data/policy.yaml. It is off in
    offline mode so the test suite needs no API key.
    """
    rule_reasons = rule_guard(text)
    out = {"allowed": not rule_reasons, "reasons": list(rule_reasons),
           "rule_reasons": rule_reasons, "model": None}
    if not use_model:
        return out

    m = model_guard(text, min_score)
    out["model"] = m
    if m["ok"]:
        out["reasons"] = sorted(set(rule_reasons) | set(m["reasons"]))
    out["allowed"] = not out["reasons"]
    return out
