"""message -> intent -> typed fields -> match -> rules -> guarded reply -> record + approval item.

Where SIE does the work:
    intent      two stages, embeddings then cross-encoder   (agent/intent.py)
    matching    embeddings, optional cross-encoder rerank   (agent/sie_tools.match)
    extraction  zero-shot NER for amounts/dates/refs        (agent/sie_tools.extract_entities)
    guard       PII extraction over the outgoing draft      (agent/guard.py)
    memory      embeddings for semantic dedupe and recall   (agent/memory.py)

Where plain code does the work, deliberately:
    sender lookup, every hold rule, invoice matching by amount, the guard's rule
    floor, the approval queue and its roles.

A model may rank, read or classify. It never decides what needs approval.

Every limit this file applies is read from data/policy.yaml through
agent/policy.Policy, per intent. Nothing is hard-coded here, so changing what
the agent is allowed to do for one kind of message is a config edit, not a code
edit.
"""
from __future__ import annotations

from . import rules, templates
from .approvals import ApprovalQueue, Audit
from .guard import check_reply
from .normalize import (find_amounts, find_dates, find_utr, has_relative_date,
                        scope_segments)
from .policy import Policy

# The full set of intents the classifier can return. Lane membership is NOT
# decided here: it comes from data/policy.yaml, so an intent can be moved
# between the official and unofficial lanes without touching this file.
ALL_INTENTS = {
    "spam", "chitchat", "invite", "money_request", "group_announcement",
    "status_query", "payment_proof", "payment_promise", "price_question",
    "urgent_bug", "request", "document_request", "work_order", "new_lead",
}
NER_INTENTS = {"payment_proof", "payment_promise", "work_order", "price_question"}
NER_LABELS = ["amount", "date", "person", "organization", "invoice number"]
QUEUED = {"queue_for_owner", "hold", "escalate_to_owner"}


def default_deps(policy: Policy) -> dict:
    """Wire the real SIE-backed functions. Swap in agent/oracle.py for offline."""
    from . import sie_tools
    from .intent import IntentClassifier

    clf = IntentClassifier(sie_tools.embed, sie_tools.rerank)
    return {
        "classify": clf.classify,
        "match": sie_tools.match,
        "extract": lambda t: sie_tools.extract_entities(t, NER_LABELS),
        "classifier": clf,
    }


class Pipeline:
    def __init__(self, ledger: dict, owner, deps: dict | None = None,
                 audit_path: str | None = None, memory=None, audit: Audit | None = None):
        # `owner` may be a Policy, a policy-shaped dict, or the original
        # data/owner.json dict. See Policy.coerce.
        self.P = Policy.coerce(owner)
        self.L = ledger
        self.owner_name = self.P.owner.get("name") or "the owner"
        self.as_of = self.P.today()
        self.deps = deps or default_deps(self.P)
        self.audit = audit or Audit(audit_path)
        self.queue = ApprovalQueue(self.audit)
        self.memory = memory
        self.use_model_guard = bool(self.P.guard.get("use_sie_ner"))

        self.contacts = {c["phone"]: c for c in ledger["contacts"]}
        self.tasks = {t["id"]: t for t in ledger["tasks"]}
        self._seen: dict[tuple, str] = {}

        self.unofficial = {i for i in ALL_INTENTS if self.P.lane_of(i) == "unofficial"}
        self.official = ALL_INTENTS - self.unofficial

    # ------------------------------------------------------------- helpers
    def allowed_intents(self, stype: str) -> set[str]:
        """Narrow the candidate intents by who is writing. A known client is not
        a lead and does not send family chitchat; this both improves accuracy
        and stops a stranger's message being treated as routine work."""
        if stype == "client":
            return self.official - {"new_lead"}
        if stype in ("family", "friend"):
            return set(self.unofficial)
        return set(ALL_INTENTS)

    def _titles(self, ids) -> str:
        return " / ".join(self.tasks[i]["title"] for i in ids if i in self.tasks)

    # ---------------------------------------------------------- classification
    def _classify(self, msg: dict, stype: str) -> dict:
        """Deterministic shortcuts first, then the two-stage SIE classifier.

        A UPI reference on an image is proof of payment whatever a model thinks,
        and a document with a Scope: field is a work order. Rules win where
        rules are certain.
        """
        text = msg["text"]
        if find_utr(text) and msg["modality"] in ("photo", "pdf"):
            return {"intent": "payment_proof", "confidence": 1.0, "margin": 1.0,
                    "stage": "rule", "source": "rule:upi_reference"}
        if "scope:" in text.lower():
            return {"intent": "work_order", "confidence": 1.0, "margin": 1.0,
                    "stage": "rule", "source": "rule:scope_field"}

        allowed = self.allowed_intents(stype)
        g_default = self.P.for_intent("__none__")
        r = self.deps["classify"](text, allowed)

        # Floors are read from the policy of the intent that actually won, so a
        # cheap intent can be allowed a thin margin while an irreversible one
        # (spam -> block) demands a clear one.
        g = self.P.for_intent(r["intent"])
        min_score = g.get("intent_min_score", g_default.get("intent_min_score", 0.0))
        min_margin = g.get("intent_min_margin", g_default.get("intent_min_margin", 0.0))
        margin = r.get("margin", 1.0)

        if r["confidence"] < min_score:
            return {**r, "intent": "unclear", "unclear_because": "confidence_below_floor",
                    "candidate": r["intent"], "floor": min_score}
        if margin < min_margin:
            runner_up = r.get("top3", [(None, 0)])[1][0] if len(r.get("top3", [])) > 1 else None
            return {**r, "intent": "unclear", "unclear_because": "margin_below_floor",
                    "candidate": r["intent"], "runner_up": runner_up, "floor": min_margin}
        return r

    # ------------------------------------------------------------- extraction
    def _extract(self, msg: dict, intent: str) -> dict:
        text = msg["text"]
        ents = []
        if intent in NER_INTENTS and self.deps.get("extract"):
            try:
                ents = self.deps["extract"](text)
            except Exception as e:                               # noqa: BLE001
                self.audit.log("ner_failed", message=msg["id"], error=repr(e)[:120])
        amounts = set(find_amounts(text))
        for e in ents:
            if e["label"] == "amount":
                amounts |= set(find_amounts(e["text"]))
        return {"amounts": sorted(amounts), "dates": find_dates(text), "utr": find_utr(text),
                "relative_date": has_relative_date(text),
                "entities": [{"text": e["text"], "label": e["label"],
                              "score": round(e.get("score", 0), 3)} for e in ents]}

    # ------------------------------------------------------------------ reply
    def _reply(self, key: str, msg: dict, auto: bool, **params) -> dict:
        text = templates.render(key, msg["language"], self.owner_name, **params)
        g = check_reply(text, use_model=self.use_model_guard)
        if not g["allowed"]:
            state = "blocked_by_guard"
        elif auto:
            state = "auto_send"
        else:
            state = "pending_owner_approval"
        return {"key": key, "language": msg["language"], "text": text,
                "send_state": state, "guard": g}

    # ------------------------------------------------------------- matching
    def _match(self, query: str, candidates: list[dict], g: dict) -> dict:
        """Semantic match under this intent's own thresholds."""
        return self.deps["match"](query, candidates,
                                  threshold=g["match_threshold"],
                                  margin=g["match_margin"],
                                  use_rerank=g.get("rerank", False))

    # ------------------------------------------------------------------ main
    def process(self, msg: dict) -> dict:
        contact = self.contacts.get(msg["sender_phone"])
        stype = contact["type"] if contact else "unknown"
        rec = {
            "message_id": msg["id"],
            "sender": {"phone": msg["sender_phone"],
                       "name": contact["name"] if contact else None, "type": stype},
            "modality": msg["modality"], "language": msg["language"],
            "lane": None, "intent": None, "extracted": None, "match": None,
            "action": None, "reason": None, "rule": None, "reply": None,
            "requires_role": "owner", "policy": None,
        }

        # ---- dedupe ---------------------------------------------------------
        key = (msg["sender_phone"], msg["text"], msg["received_at"])
        if key in self._seen:
            rec.update(action="dedupe", reason=f"exact duplicate of {self._seen[key]}",
                       rule="dedupe", duplicate_of=self._seen[key])
            self.audit.log("processed", message=msg["id"], action="dedupe")
            return rec
        self._seen[key] = msg["id"]

        if self.memory is not None:
            near = self.memory.find_duplicate(msg)
            if near:
                rec.update(action="dedupe", rule="semantic_dedupe", duplicate_of=near["message_id"],
                           reason=f"near-duplicate of {near['message_id']} "
                                  f"(cosine {near['score']:.3f}, reworded resend)")
                self.audit.log("processed", message=msg["id"], action="dedupe",
                               rule="semantic_dedupe", of=near["message_id"])
                return rec

        # ---- intent ---------------------------------------------------------
        intent = self._classify(msg, stype)
        rec["intent"] = intent
        name = intent["intent"]
        g = self.P.for_intent(name if name != "unclear" else intent.get("candidate", name))
        rec["lane"] = "unofficial" if name in self.unofficial else "official"
        rec["policy"] = {k: g[k] for k in
                         ("auto_reply", "requires_role", "may_commit_money", "may_commit_calendar",
                          "may_quote_price", "intent_min_margin", "match_threshold",
                          "match_margin", "rerank", "approval_over_inr", "overdue_days_limit")
                         if k in g}
        rec["policy"]["overrides"] = g.get("_overridden", [])

        rec["extracted"] = self._extract(msg, name)
        ex = rec["extracted"]

        def done(action, reason, rule=None, reply=None, auto=None, role=None, **p):
            rec.update(action=action, reason=reason, rule=rule,
                       requires_role=role or g["requires_role"])
            if reply:
                rec["reply"] = self._reply(
                    reply, msg, g["auto_reply"] if auto is None else auto, **p)
            if action in QUEUED:
                rec["queue_id"] = self.queue.add(rec)
            self.audit.log("processed", message=msg["id"], lane=rec["lane"], intent=name,
                           action=action, rule=rule, reason=reason)
            if rec["reply"]:
                self.audit.log("reply", message=msg["id"], state=rec["reply"]["send_state"],
                               guard=rec["reply"]["guard"]["reasons"])
            if self.memory is not None:
                self.memory.remember_message(msg, rec)
            return rec

        # ---- the classifier was not confident enough to act -----------------
        if name == "unclear":
            why = intent.get("unclear_because")
            cand, runner = intent.get("candidate"), intent.get("runner_up")
            detail = (f"closest match {cand}" if why == "confidence_below_floor"
                      else f"{cand} and {runner} were within {intent.get('margin')} "
                           f"(floor {intent.get('floor')})")
            return done(g["on_low_confidence"],
                        f"intent not clear enough to act on: {detail}",
                        f"low_confidence:{why}", "ask_details", False)

        # ---- unofficial lane ------------------------------------------------
        if name == "spam":
            return done("block", "spam: no reply", "spam")
        if name == "group_announcement":
            return done("digest_only", "group announcement: digest only, no reply", "digest")
        if rec["lane"] == "unofficial":
            if name == "money_request" and not g["may_commit_money"]:
                return done("hold", "asks for money: owner decides", "money_requests")
            if name == "invite" and not g["may_commit_calendar"]:
                return done("auto_reply_holding", "invite: replied without committing",
                            "no_calendar_commit", "invite_holding")
            return done("auto_reply", "casual message", "unofficial_auto_reply", "busy_callback")

        # ---- official lane --------------------------------------------------
        if stype == "unknown":
            return done("hold", "unknown sender: owner decides whether to engage",
                        "unknown_sender", "ask_details", False)
        cid = contact["id"]

        if "overdue_invoice" in g.get("checks", []):
            od = rules.client_overdue(self.L, cid, self.as_of, g["overdue_days_limit"])
            if od:
                rec["match"] = {"overdue": od}
                return done("hold",
                            f"{od['invoice_id']} is {od['days']} days overdue "
                            f"(limit {g['overdue_days_limit']} for {name})",
                            "overdue_invoice", "hold_overdue", False,
                            invoice_id=od["invoice_id"])

        # ---- match against tasks --------------------------------------------
        if g["match_target"] == "task":
            cands = [t for t in self.L["tasks"] if t["client_id"] == cid]
            segs = scope_segments(msg["text"]) if name == "work_order" else [msg["text"]]
            ms = [self._match(s, cands, g) for s in segs]
            rec["match"] = ms[0] if len(ms) == 1 else {"items": ms}

            if name == "work_order":
                budget = ex["amounts"][0] if ex["amounts"] else 0
                limit = g["approval_over_inr"]
                # Over the limit escalates to the manager, who outranks the
                # owner in approvals.RANK. This is the original starter rule
                # (manager_approval_over_inr); never let a bigger amount need
                # *less* authority than a smaller one.
                over = bool(limit) and budget > limit
                role = "manager" if over else g["requires_role"]
                unmatched = [s for s, m in zip(segs, ms) if m["status"] != "matched"]
                why = "work order commits money: needs approval"
                if over:
                    why += f"; budget {budget} is over {limit}, so the manager must approve"
                if unmatched:
                    why += f"; unmatched scope items: {unmatched}"
                return done("queue_for_owner", why, "commits_money", "ack_queued", False, role)

            if g.get("escalate"):
                return done("escalate_to_owner", "urgent issue: owner alerted", "urgent",
                            "urgent_ack")

            m = ms[0]
            if m["status"] == "ambiguous":
                opts = self._titles([c["id"] for c in m["candidates"][:2]])
                return done("ask_sender",
                            "two tasks fit equally well: asking instead of guessing",
                            "ambiguous_match", "clarify_task", g["auto_clarify"], options=opts)
            if m["status"] == "no_match":
                if g["on_no_match"] == "hold":
                    return done("hold",
                                "matches no existing task: unscoped new work, owner must estimate",
                                "unscoped_new_work", "hold_unscoped", False)
                return done(g["on_no_match"], "no matching task found", "no_match",
                            "ack_queued", False)
            return done("queue_for_owner",
                        f"matched {m['id']} (confidence {m['confidence']}, {m['stage']}): "
                        f"owner confirms", "owner_confirms", "ack_queued", False)

        # ---- match against invoices -----------------------------------------
        if g["match_target"] == "invoice":
            mi = rules.match_invoice(self.L, cid, msg["text"], ex["amounts"],
                                     use_month=(name == "document_request"))
            rec["match"] = mi
            if mi["status"] == "ambiguous":
                return done("ask_sender", "several invoices fit: asking instead of guessing",
                            "ambiguous_match", "clarify_invoice", g["auto_clarify"],
                            options=" / ".join(mi["candidates"]))
            if mi["status"] == "no_match":
                return done(g["on_no_match"], "no matching invoice", "no_match",
                            "ack_queued", False)
            extra = " (partial payment)" if mi.get("partial") else ""
            if name == "price_question" and not g["may_quote_price"]:
                return done("queue_for_owner",
                            f"price question on {mi['id']}: never quoted automatically",
                            "never_quote_price", "ack_queued", False)
            key = "ack_document" if name == "document_request" else "ack_payment"
            return done("queue_for_owner",
                        f"{name.replace('_', ' ')} for {mi['id']}{extra}: owner verifies",
                        "owner_confirms", key, False)

        return done("queue_for_owner", "no handler for this intent: owner decides",
                    "default_to_owner", "ack_queued", False)

    def run(self, messages: list[dict]) -> list[dict]:
        return [self.process(m) for m in messages]
