"""Business rules. Plain code on purpose: a model must never decide what needs approval."""
from datetime import date
from .normalize import find_month

OPEN = ("open", "overdue")

def _d(s): return date.fromisoformat(s)

def days_overdue(inv: dict, as_of: str) -> int:
    return max(0, (_d(as_of) - _d(inv["due"])).days) if inv["status"] in OPEN else 0

def client_overdue(ledger: dict, client_id: str, as_of: str, limit_days: int) -> dict | None:
    """Worst invoice overdue by more than limit_days, else None."""
    worst = None
    for inv in ledger["invoices"]:
        if inv["client_id"] != client_id: continue
        d = days_overdue(inv, as_of)
        if d > limit_days and (worst is None or d > worst["days"]):
            worst = {"invoice_id": inv["id"], "days": d, "amount": inv["amount"]}
    return worst

def match_invoice(ledger: dict, client_id: str, text: str, amounts: list[int], use_month: bool = False) -> dict:
    """Invoices are matched by rules (amount / month / only-one-open), not embeddings:
    exact numbers are what rules are good at. Paid invoices never match a payment."""
    mine = [i for i in ledger["invoices"] if i["client_id"] == client_id]
    openi = [i for i in mine if i["status"] in OPEN]
    out = lambda status, ids, method, **kw: {"status": status, "id": ids[0] if status == "matched" else None,
                                              "candidates": ids, "method": method, **kw}
    exact = [i["id"] for i in openi if i["amount"] in amounts]
    if len(exact) == 1: return out("matched", exact, "amount_exact", confidence=1.0, partial=False)
    if len(exact) > 1:  return out("ambiguous", exact, "amount_exact")
    if use_month:
        m = find_month(text)
        if m:
            by_month = [i["id"] for i in mine if _d(i["issued"]).month == m]
            if len(by_month) == 1: return out("matched", by_month, "issue_month", confidence=0.9)
            if len(by_month) > 1:  return out("ambiguous", by_month, "issue_month")
    if len(openi) == 1:
        partial = bool(amounts) and amounts[0] < openi[0]["amount"]
        return out("matched", [openi[0]["id"]], "only_open_invoice", confidence=0.8, partial=partial)
    if len(openi) > 1: return out("ambiguous", [i["id"] for i in openi], "multiple_open")
    return out("no_match", [], "none")
