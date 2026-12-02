"""Bank transaction identity, statement overlap, and frozen evidence capture."""
from __future__ import annotations

import re
import sqlite3
from typing import Any


def _txn_key(row: dict[str, Any]) -> tuple:
    """Identity of a bank transaction across statements. With a reference the reference decides;
    without one the narration does. Used only *across* statements: two identical rows inside one
    statement are two real postings until a person says otherwise."""
    reference = (row.get("reference") or "").strip().upper()
    narration = "" if reference else " ".join((row.get("narration") or "").lower().split())
    return (row["txn_date"], int(row["amount_cents"]), row["direction"], reference, narration)


def overlapping_rows(db: sqlite3.Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    known = {}
    for r in db.execute("SELECT statement_id, row_no, txn_date, amount_cents, direction, reference, narration FROM p6_bank_rows ORDER BY rowid"):
        known.setdefault(_txn_key(dict(r)), dict(r))
    return [{"row_no": row["row_no"], "statement_id": known[_txn_key(row)]["statement_id"], "same_as_row": known[_txn_key(row)]["row_no"]}
            for row in rows if _txn_key(row) in known]


def credit_rows(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Credit rows from every statement. When statements overlap (e.g. a monthly PDF and a quarterly
    CSV), the row from the statement imported first is used and the later copy is ignored, so one
    receipt is never counted twice."""
    rows, first_owner = [], {}
    for r in db.execute("SELECT r.*, s.sha256 AS statement_sha256 FROM p6_bank_rows r JOIN p6_bank_statements s USING(statement_id) WHERE r.direction='credit' ORDER BY s.rowid, r.row_no"):
        row = dict(r)
        owner = first_owner.setdefault(_txn_key(row), row["statement_id"])
        if owner == row["statement_id"]:
            rows.append(row)
    return rows


def capture_bank_evidence(db: sqlite3.Connection, invoices: list[dict[str, Any]]) -> dict[str, Any]:
    """Freeze statement versions and candidate credits without retaining bank narration."""
    statements = [dict(row) for row in db.execute(
        "SELECT statement_id, sha256 FROM p6_bank_statements ORDER BY rowid"
    )]
    statement_ids = {row["statement_id"] for row in statements}
    invoices_by_bill: dict[str, list[str]] = {}
    for invoice in invoices:
        bill = invoice["bill_no"].strip().casefold()
        if bill:
            invoices_by_bill.setdefault(bill, []).append(invoice["invoice_id"])

    credits: dict[str, list[dict[str, Any]]] = {}
    for row in credit_rows(db):
        if row["statement_id"] not in statement_ids:
            continue
        tokens = set(re.findall(r"[\w]+(?:[./-][\w]+)*", row["narration"].casefold()))
        tokens.add(row["reference"].strip().casefold())
        invoice_ids = sorted({invoice_id for token in tokens for invoice_id in invoices_by_bill.get(token, [])})
        for invoice_id in invoice_ids:
            credit = {key: row[key] for key in ("statement_id", "row_no", "row_hash", "txn_date", "amount_cents")}
            credit["ambiguous"] = len(invoice_ids) > 1
            credits.setdefault(invoice_id, []).append(credit)
    return {"statements": statements, "credits": credits}
