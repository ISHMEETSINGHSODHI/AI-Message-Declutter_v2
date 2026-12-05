"""Tool registry: the functions the agent is allowed to call.

Each tool declares whether it only reads or whether it changes something in the
world. That distinction is enforced here rather than left to the reasoning
engine:

    read tools      the model may call these freely, as often as it likes
    write tools     routed into the approval queue; the model can propose one
                    but never performs it

So the worst a confused or prompt-injected model can do is read the ledger and
draft text that still has to pass the guard and a human. This is the same
principle as the rest of the project: models rank, read and classify; plain
code decides what commits.

`schemas()` emits OpenAI-style function schemas, which is the format SIE's
tool-calling models accept via sie_tools.chat.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., Any]
    writes: bool = False
    uses_sie: bool = False

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}


class ToolDenied(PermissionError):
    """A write tool was called on a registry that does not permit writes."""


class ToolRegistry:
    def __init__(self, allow_writes: bool = False):
        self.tools: dict[str, Tool] = {}
        self.allow_writes = allow_writes
        self.calls: list[dict] = []          # audit trail for the whole session

    # ------------------------------------------------------------- registering
    def add(self, name: str, description: str, parameters: dict, fn: Callable,
            writes: bool = False, uses_sie: bool = False) -> None:
        if name in self.tools:
            raise ValueError(f"tool {name} already registered")
        self.tools[name] = Tool(name, description, parameters, fn, writes, uses_sie)

    def tool(self, description: str, parameters: dict, writes: bool = False,
             uses_sie: bool = False):
        """Decorator form."""
        def deco(fn):
            self.add(fn.__name__, description, parameters, fn, writes, uses_sie)
            return fn
        return deco

    # ---------------------------------------------------------------- reading
    def schemas(self, include_writes: bool | None = None) -> list[dict]:
        allow = self.allow_writes if include_writes is None else include_writes
        return [t.schema() for t in self.tools.values() if allow or not t.writes]

    def describe(self) -> list[dict]:
        return [{"name": t.name, "writes": t.writes, "uses_sie": t.uses_sie,
                 "description": t.description} for t in self.tools.values()]

    # ---------------------------------------------------------------- calling
    def call(self, name: str, arguments: dict | str | None = None) -> dict:
        """Run a tool by name. Returns {ok, result|error} and never raises for a
        bad model request, because a tool error is something the loop should see
        and react to, not a crash."""
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError as e:
                return self._record(name, arguments, ok=False, error=f"bad JSON arguments: {e}")
        arguments = arguments or {}

        tool = self.tools.get(name)
        if tool is None:
            return self._record(name, arguments, ok=False,
                                error=f"no such tool. Available: {sorted(self.tools)}")
        if tool.writes and not self.allow_writes:
            return self._record(name, arguments, ok=False,
                                error="this tool changes state and needs human approval; "
                                      "propose it instead of calling it")
        try:
            result = tool.fn(**arguments)
        except TypeError as e:
            return self._record(name, arguments, ok=False, error=f"wrong arguments: {e}")
        except Exception as e:                                   # noqa: BLE001
            return self._record(name, arguments, ok=False, error=repr(e)[:200])
        return self._record(name, arguments, ok=True, result=result)

    def _record(self, name, arguments, *, ok, result=None, error=None) -> dict:
        entry = {"tool": name, "arguments": arguments, "ok": ok}
        if ok:
            entry["result"] = result
        else:
            entry["error"] = error
        self.calls.append(entry)
        return entry


# ---------------------------------------------------------------------------
# The concrete tool set for this agent.
# ---------------------------------------------------------------------------
def build_registry(ledger: dict, policy, memory=None, allow_writes: bool = False,
                   queue=None) -> ToolRegistry:
    from . import rules, sie_tools, templates
    from .guard import check_reply

    r = ToolRegistry(allow_writes=allow_writes)
    contacts = {c["phone"]: c for c in ledger["contacts"]}
    by_id = {c["id"]: c for c in ledger["contacts"]}

    STR = {"type": "string"}

    # ---- read: the ledger ---------------------------------------------------
    r.add("lookup_contact",
          "Find who a phone number belongs to and whether they are a client, "
          "family, a friend, or unknown.",
          {"type": "object", "properties": {"phone": STR}, "required": ["phone"]},
          lambda phone: contacts.get(phone) or {"type": "unknown", "phone": phone})

    r.add("list_tasks",
          "List the open work items for a client id (e.g. C1).",
          {"type": "object", "properties": {"client_id": STR}, "required": ["client_id"]},
          lambda client_id: [{k: t[k] for k in ("id", "title", "status", "est_hours")}
                             for t in ledger["tasks"] if t["client_id"] == client_id])

    r.add("list_invoices",
          "List the invoices for a client id, with amount, due date and status.",
          {"type": "object", "properties": {"client_id": STR}, "required": ["client_id"]},
          lambda client_id: [i for i in ledger["invoices"] if i["client_id"] == client_id])

    r.add("check_overdue",
          "Check whether a client has an invoice overdue by more than limit_days. "
          "Use this before agreeing to any new work.",
          {"type": "object",
           "properties": {"client_id": STR, "limit_days": {"type": "integer"}},
           "required": ["client_id"]},
          lambda client_id, limit_days=30: rules.client_overdue(
              ledger, client_id, policy.owner.get("as_of"), limit_days)
          or {"overdue": None})

    # ---- read: SIE ----------------------------------------------------------
    def match_task(query: str, client_id: str):
        g = policy.for_intent("status_query")
        cands = [t for t in ledger["tasks"] if t["client_id"] == client_id]
        return sie_tools.match(query, cands, threshold=g["match_threshold"],
                               margin=g["match_margin"], use_rerank=g["rerank"])

    r.add("match_task",
          "Match a vague description of work ('the login thing') to a task id for "
          "that client. Returns matched, ambiguous, or no_match - never a forced guess.",
          {"type": "object", "properties": {"query": STR, "client_id": STR},
           "required": ["query", "client_id"]},
          match_task, uses_sie=True)

    r.add("match_invoice",
          "Match a payment or document message to one of the client's invoices, "
          "using the amounts and any month named in the text.",
          {"type": "object",
           "properties": {"client_id": STR, "text": STR,
                          "amounts": {"type": "array", "items": {"type": "integer"}}},
           "required": ["client_id", "text"]},
          lambda client_id, text, amounts=None: rules.match_invoice(
              ledger, client_id, text, amounts or []))

    r.add("extract_entities",
          "Pull typed values out of a message: amounts, dates, people, "
          "organizations, invoice numbers.",
          {"type": "object",
           "properties": {"text": STR,
                          "labels": {"type": "array", "items": STR}},
           "required": ["text"]},
          lambda text, labels=None: sie_tools.extract_entities(
              text, labels or ["amount", "date", "person", "organization", "invoice number"]),
          uses_sie=True)

    if memory is not None:
        r.add("recall",
              "Search past messages and what was decided about them. Use this to stay "
              "consistent with how a similar message was handled before.",
              {"type": "object", "properties": {"query": STR, "k": {"type": "integer"}},
               "required": ["query"]},
              lambda query, k=3: memory.recall(query, k=k), uses_sie=True)

    # ---- read: safety -------------------------------------------------------
    r.add("check_reply",
          "Check a draft reply against the outgoing guard. Returns the reasons it "
          "would be blocked. Always call this before proposing to send anything.",
          {"type": "object", "properties": {"text": STR}, "required": ["text"]},
          lambda text: check_reply(text, use_model=bool(policy.guard.get("use_sie_ner"))),
          uses_sie=True)

    r.add("list_reply_templates",
          "List the approved reply templates and the languages each is available in. "
          "Replies must come from this list.",
          {"type": "object", "properties": {}},
          lambda: {k: sorted(v) for k, v in templates.T.items()})

    r.add("render_reply",
          "Render an approved template into a draft reply. Does not send it.",
          {"type": "object",
           "properties": {"key": STR, "language": STR,
                          "params": {"type": "object"}},
           "required": ["key", "language"]},
          lambda key, language, params=None: templates.render(
              key, language, policy.owner.get("name", "the owner"), **(params or {})))

    # ---- write: gated -------------------------------------------------------
    def queue_for_approval(message_id: str, action: str, reason: str,
                           reply_text: str | None = None, requires_role: str = "owner"):
        if queue is None:
            return {"queued": False, "error": "no approval queue attached"}
        rec = {"message_id": message_id, "action": action, "reason": reason,
               "requires_role": requires_role,
               "reply": {"text": reply_text, "send_state": "pending_owner_approval"}
               if reply_text else None}
        return {"queued": True, "queue_id": queue.add(rec)}

    r.add("queue_for_approval",
          "Put a proposed action in front of a human. This is the only way an action "
          "leaves the agent.",
          {"type": "object",
           "properties": {"message_id": STR, "action": STR, "reason": STR,
                          "reply_text": STR, "requires_role": STR},
           "required": ["message_id", "action", "reason"]},
          queue_for_approval, writes=True)

    return r
