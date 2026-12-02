"""Deterministic investigation outcomes and validation of reported amounts."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any


def _cents(value: str, label: str) -> int:
    try:
        amount = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"{label} is not a number") from exc
    if not amount.is_finite() or amount.as_tuple().exponent < -2:
        raise ValueError(f"{label} must have at most two decimals")
    return int(amount * 100)


def rupees(cents: int | None) -> str | None:
    if cents is None:
        return None
    sign = "-" if cents < 0 else ""
    whole, paise = divmod(abs(int(cents)), 100)
    return f"{sign}{whole}.{paise:02d}"


# ---------------------------------------------------------------- F3: conflicts and outcome (deterministic)

def detect_conflicts(observations: dict[str, Any]) -> list[dict[str, Any]]:
    conflicts = []
    sources = observations.get("get_invoice_sources")
    bank = observations.get("match_bank_transactions")
    if sources and sources["register_amounts_disagree"]:
        conflicts.append({"type": "register_rows_disagree", "detail": "Two register rows for this bill carry different amounts.",
                          "records": [{"source": "register", **r} for r in sources["register_rows"]]})
    if bank and bank["match_status"] == "tie":
        conflicts.append({"type": "bank_match_tie", "detail": "More than one bank transaction fits equally well; the agent does not choose.",
                          "records": [{"source": "bank", "statement_id": c["statement_id"], "row_no": c["row_no"], "amount": c["amount"], "txn_date": c["txn_date"]} for c in bank["_matched"]]})
    if bank and bank["match_status"] in {"exact", "split", "partial"}:
        uncertain = [c for c in bank["_matched"] if c["party_band"] == "possible_match" and not c["reference_matches_bill"]]
        if uncertain:
            conflicts.append({"type": "party_possible_match", "detail": "The payer name only possibly matches the customer and the reference does not name the bill.",
                              "records": [{"source": "bank", "statement_id": c["statement_id"], "row_no": c["row_no"], "party_score": c["party_score"]} for c in uncertain]})
    if sources and bank and sources["_cents"]["variance"]:
        system, register = sources["_cents"]["system"], sources["_cents"]["register"][0]
        received = bank["_cents"]["received"]
        if bank["match_status"] in {"exact", "split"} and received not in {system, register}:
            pass  # cannot happen: exact/split equal the system amount by construction
        corroborates = {"system": received == system, "register": received == register} if bank["match_status"] in {"exact", "split", "partial"} else {"system": False, "register": False}
        if corroborates["system"] == corroborates["register"]:
            conflicts.append({"type": "register_vs_system", "detail": "The sales register and the invoice disagree, and the bank does not independently support either amount.",
                              "records": [{"source": "invoice", "amount": sources["system_gross"]}, {"source": "register", "amount": rupees(register)},
                                          {"source": "bank", "amount": bank["received"], "match_status": bank["match_status"]}]})
    return conflicts


def decide_outcome(observations: dict[str, Any], conflicts: list[dict[str, Any]], proposals: list[str], finished: bool) -> dict[str, Any]:
    sources, bank = observations.get("get_invoice_sources"), observations.get("match_bank_transactions")
    variance = sources["_cents"]["variance"] if sources else None
    gap = None
    if conflicts:
        status = "conflict"
    elif not finished and not (sources and bank):
        status = "budget_exhausted"
    elif sources and bank and not variance and bank["match_status"] in {"exact", "split"}:
        status = "explained"
    else:
        status = "unexplained"
        if sources and variance:
            gap = abs(variance)
        elif bank:
            gap = bank["_cents"]["target"] - bank["_cents"]["received"]
    if status == "unexplained" and proposals:
        status = "needs_confirmation"
    return {"status": status, "unexplained_amount": rupees(gap) if gap else None}


# ---------------------------------------------------------------- narrative validation

_AMOUNT = re.compile(r"(?:₹|rs\.?|inr)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)|\b([0-9]{1,3}(?:,[0-9]{2,3})+(?:\.[0-9]{1,2})?|[0-9]{4,}(?:\.[0-9]{1,2})?)\b", re.I)


def allowed_amounts(observations: dict[str, Any], extra: list[int]) -> set[int]:
    seen: set[int] = set(int(x) for x in extra if x is not None)
    def walk(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k in {"_refs", "_matched"}:
                    continue
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str) and re.fullmatch(r"-?[0-9]+\.[0-9]{2}", value):
            seen.add(abs(_cents(value, "amount")))
        elif isinstance(value, int) and not isinstance(value, bool):
            seen.add(abs(value))
    walk(observations)
    return seen


def invented_amounts(text: str, allowed: set[int]) -> list[str]:
    bad = []
    for match in _AMOUNT.finditer(text or ""):
        raw = match.group(1) or match.group(2)
        try:
            cents = abs(_cents(raw, "amount"))
        except ValueError:
            continue
        if cents not in allowed:
            # Plain integers like years or bill numbers are only flagged when written as money.
            if match.group(1) or "," in raw or "." in raw:
                bad.append(raw)
    return bad


def deterministic_summary(observations: dict[str, Any], outcome: dict[str, Any], conflicts: list[dict[str, Any]]) -> str:
    sources, bank = observations.get("get_invoice_sources"), observations.get("match_bank_transactions")
    parts = []
    if sources:
        parts.append(f"Invoice {sources['bill_no']} records gross INR {sources['system_gross']}.")
        if sources["register_vs_system_variance"]:
            parts.append(f"The sales register differs by INR {sources['register_vs_system_variance']}.")
        elif sources["register_agrees_with_invoice"]:
            parts.append("The sales register agrees with the invoice.")
    if bank and not bank["statements_searched"]:
        parts.append("No bank statement has been uploaded, so the payment could not be checked.")
    elif bank:
        parts.append({"exact": f"One bank credit of INR {bank['received']} matches the invoice amount.",
                      "split": f"Two bank credits sum to INR {bank['received']}, the invoice amount.",
                      "partial": f"Linked bank credits total INR {bank['received']}; INR {bank['unmatched_remainder']} is not traced to a payment.",
                      "tie": "Several bank credits fit equally well.",
                      "none": "No linked bank credit was found in the window."}[bank["match_status"]])
    if conflicts:
        parts.append("Sources conflict; escalated to the auditor without choosing between them.")
    elif outcome["status"] in {"unexplained", "needs_confirmation"}:
        parts.append("The difference remains unexplained; this is a review lead, not a conclusion.")
    elif outcome["status"] == "explained":
        parts.append("The sale is traced to a matching payment; the auditor still records the decision.")
    return " ".join(parts)
