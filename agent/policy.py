"""Per-intent guardrail resolution.

One job: given an intent name, return the effective guardrails for it.
`data/policy.yaml` holds `defaults` plus optional `intents.<name>` overrides;
this merges them so the rest of the agent never has to know which level a value
came from.

    p = Policy.load()
    g = p.for_intent("work_order")
    g["approval_over_inr"]   # 20000  (from the override)
    g["may_quote_price"]     # False  (from defaults)

Everything that constrains the agent is read through here, so a reviewer can
answer "what is this allowed to do?" by reading one YAML file.

The older data/owner.json layout is still accepted (Policy.from_owner_dict) so
existing scripts and tests keep working.
"""
from __future__ import annotations

import copy
import pathlib
from datetime import date
from typing import Any

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "data" / "policy.yaml"

# Keys a per-intent block may override. Anything else in an intent block is a
# typo, and we would rather say so than silently ignore a guardrail someone
# believed they had set.
OVERRIDABLE = {
    "lane", "auto_reply", "auto_clarify", "requires_role",
    "may_commit_money", "may_commit_calendar", "may_quote_price",
    "intent_min_score", "intent_min_margin", "on_low_confidence",
    "match_target", "match_threshold", "match_margin", "rerank", "on_no_match",
    "checks", "approval_over_inr", "escalate", "overdue_days_limit",
}

_VALID = {
    "lane": {"official", "unofficial"},
    "requires_role": {"owner", "manager"},
    "match_target": {"task", "invoice", "none"},
    "on_low_confidence": {"hold", "queue_for_owner", "ask_sender"},
    "on_no_match": {"hold", "queue_for_owner", "ask_sender"},
}


class PolicyError(ValueError):
    """Raised for a malformed policy file, at load time rather than mid-run."""


class Policy:
    def __init__(self, raw: dict[str, Any], source: str | None = None):
        self.raw = raw
        self.source = source
        self.owner: dict = raw.get("owner") or {}
        self.defaults: dict = raw.get("defaults") or {}
        self.intents: dict = raw.get("intents") or {}
        self.guard: dict = raw.get("guard") or {}
        self.memory: dict = raw.get("memory") or {}
        self._validate()
        self._cache: dict[str, dict] = {}

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, path: str | pathlib.Path | None = None) -> "Policy":
        p = pathlib.Path(path or DEFAULT_PATH)
        if not p.exists():
            raise PolicyError(f"no policy file at {p}")
        return cls(yaml.safe_load(p.read_text(encoding="utf-8")) or {}, source=str(p))

    @classmethod
    def from_owner_dict(cls, owner: dict) -> "Policy":
        """Translate the original data/owner.json shape into a Policy.

        Keeps run_demo.py, the eval scripts and the offline tests working
        unchanged. The old file had no per-intent layer, so every intent simply
        resolves to the same defaults.
        """
        g = owner.get("guardrails", {})
        lanes, hold, match = g.get("lanes", {}), g.get("hold_rules", {}), g.get("match", {})
        un, off = lanes.get("unofficial", {}), lanes.get("official", {})
        defaults = {
            "lane": "official",
            "auto_reply": False,
            "auto_clarify": off.get("auto_clarify", True),
            "requires_role": "owner",
            "may_commit_money": False,
            "may_commit_calendar": False,
            "may_quote_price": not hold.get("never_quote_price_in_auto_reply", True),
            "intent_min_score": g.get("intent_min_score", 0.40),
            "intent_min_margin": 0.0,          # the old config had no margin floor
            "on_low_confidence": "queue_for_owner",
            "match_target": "none",
            "match_threshold": match.get("threshold", 0.50),
            "match_margin": match.get("margin", 0.04),
            "rerank": False,
            "on_no_match": "queue_for_owner",
            "checks": [],
            "approval_over_inr": 0,
            "escalate": False,
        }
        overdue = hold.get("overdue_days_limit", 30)
        intents = {
            # unofficial lane
            "chitchat": {"lane": "unofficial", "auto_reply": un.get("auto_reply", True)},
            "invite": {"lane": "unofficial", "auto_reply": un.get("auto_reply", True),
                       "may_commit_calendar": un.get("may_commit_calendar", False)},
            "money_request": {"lane": "unofficial", "auto_reply": False,
                              "may_commit_money": un.get("may_commit_money", False)},
            "spam": {"lane": "unofficial", "auto_reply": False},
            "group_announcement": {"lane": "unofficial", "auto_reply": False},
            # official lane: these were the hard-coded TASK_INTENTS / invoice
            # intents in the original pipeline, reproduced here so the legacy
            # config keeps behaving exactly as it did.
            "status_query": {"match_target": "task"},
            "request": {"match_target": "task", "checks": ["overdue_invoice"],
                        "overdue_days_limit": overdue, "on_no_match": "hold"},
            "urgent_bug": {"match_target": "task", "escalate": True},
            "work_order": {"match_target": "task", "checks": ["overdue_invoice"],
                           "overdue_days_limit": overdue,
                           "approval_over_inr": hold.get("manager_approval_over_inr", 0)},
            "payment_proof": {"match_target": "invoice"},
            "payment_promise": {"match_target": "invoice"},
            "document_request": {"match_target": "invoice"},
            "price_question": {"match_target": "invoice"},
        }
        raw = {
            "owner": {"name": owner.get("name"), "as_of": owner.get("as_of"),
                      "reply_language": g.get("reply_language", "match_sender")},
            "defaults": defaults,
            "intents": intents,
            # carried through so legacy callers still see their own limits
            "hold_rules": hold,
            "guard": {"use_sie_ner": False},
            "memory": {"enabled": False},
        }
        return cls(raw, source="owner.json (legacy)")

    @classmethod
    def coerce(cls, obj) -> "Policy":
        """Accept a Policy, a policy-shaped dict, or a legacy owner dict."""
        if isinstance(obj, Policy):
            return obj
        if isinstance(obj, dict):
            return cls.from_owner_dict(obj) if "guardrails" in obj else cls(obj)
        raise PolicyError(f"cannot read a policy from {type(obj).__name__}")

    # -------------------------------------------------------------- validate
    def _validate(self) -> None:
        if not self.defaults:
            raise PolicyError("policy has no `defaults` block")
        for name, over in self.intents.items():
            if over is None:
                continue
            if not isinstance(over, dict):
                raise PolicyError(f"intents.{name} must be a mapping, got {type(over).__name__}")
            unknown = set(over) - OVERRIDABLE
            if unknown:
                raise PolicyError(
                    f"intents.{name} sets unknown guardrail(s) {sorted(unknown)}. "
                    f"Allowed: {sorted(OVERRIDABLE)}"
                )
        for scope, block in [("defaults", self.defaults)] + [
            (f"intents.{k}", v or {}) for k, v in self.intents.items()
        ]:
            for key, allowed in _VALID.items():
                if key in block and block[key] not in allowed:
                    raise PolicyError(
                        f"{scope}.{key} is {block[key]!r}, expected one of {sorted(allowed)}"
                    )

    # ----------------------------------------------------------------- read
    def for_intent(self, intent: str) -> dict:
        """Effective guardrails for `intent`: defaults with its overrides applied."""
        if intent not in self._cache:
            g = copy.deepcopy(self.defaults)
            g.update(copy.deepcopy(self.intents.get(intent) or {}))
            g["intent"] = intent
            g["_overridden"] = sorted(self.intents.get(intent) or {})
            self._cache[intent] = g
        return self._cache[intent]

    def today(self) -> str:
        """The date overdue maths runs against. `owner.as_of` pins it, which
        the sample data needs; leave it null in production to use the real date.
        Accepts a quoted string or a YAML date."""
        v = self.owner.get("as_of")
        return str(v) if v else date.today().isoformat()

    def lane_of(self, intent: str) -> str:
        return self.for_intent(intent)["lane"]

    def known_intents(self) -> list[str]:
        return sorted(self.intents)

    def intents_in_lane(self, lane: str) -> set[str]:
        return {i for i in self.intents if self.lane_of(i) == lane}

    def hold_rule(self, key: str, default=None):
        """Limits that are not per-intent (kept for the legacy owner.json path)."""
        return (self.raw.get("hold_rules") or {}).get(key, default)

    # ---------------------------------------------------------------- write
    def set_override(self, intent: str, key: str, value) -> None:
        """Used by the Streamlit guardrail editor. Validates before accepting."""
        if key not in OVERRIDABLE:
            raise PolicyError(f"{key} is not an overridable guardrail")
        if key in _VALID and value not in _VALID[key]:
            raise PolicyError(f"{key} must be one of {sorted(_VALID[key])}")
        self.intents.setdefault(intent, {})[key] = value
        self._cache.pop(intent, None)

    def clear_override(self, intent: str, key: str) -> None:
        if self.intents.get(intent, {}).pop(key, None) is not None:
            self._cache.pop(intent, None)

    def save(self, path: str | pathlib.Path | None = None) -> pathlib.Path:
        """Write back to YAML. Comments in the original file are not preserved."""
        p = pathlib.Path(path or DEFAULT_PATH)
        out = dict(self.raw)
        out["owner"], out["defaults"], out["intents"] = self.owner, self.defaults, self.intents
        out["guard"], out["memory"] = self.guard, self.memory
        p.write_text(yaml.safe_dump(out, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return p

    # ----------------------------------------------------------------- misc
    def diff_table(self) -> list[dict]:
        """Every per-intent override, for display in the UI or a review."""
        rows = []
        for intent in sorted(self.intents):
            for key, value in sorted((self.intents[intent] or {}).items()):
                rows.append({"intent": intent, "guardrail": key,
                             "default": self.defaults.get(key), "override": value})
        return rows

    def __repr__(self) -> str:
        return f"<Policy {self.source} defaults={len(self.defaults)} intents={len(self.intents)}>"
