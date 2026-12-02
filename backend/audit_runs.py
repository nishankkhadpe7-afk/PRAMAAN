"""P3 deterministic audit checks, sampling, and evidence-request loop."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import app as p1
from . import audit_datasets
from .audit_rules import calculate, parse_date, readable_date
from .bank_evidence import capture_bank_evidence
from .upload_safety import UploadSafetyError, content_type, decode_base64

router = APIRouter(prefix="/p3", tags=["P3 audit, sampling, evidence requests"])
RULESET_PATH = Path(__file__).with_name("p3_ruleset.yaml")
SAMPLER_VERSION = "p3-hash-ranked-v1"
# Code identity of the deterministic engine; a cached reproduction verdict is valid only for it (H7).
ENGINE_FINGERPRINT = p1.digest(b"".join(Path(__file__).with_name(name).read_bytes() for name in ("audit_runs.py", "audit_rules.py", "audit_crypto.py", "app.py")))


def db_open() -> sqlite3.Connection:
    db = p1.connect()
    from .security import identity
    if identity.get() is not None:
        return db
    from .sales_records import init_p2
    init_p2(db)
    audit_datasets.init_dataset(db)
    db.executescript("""
      CREATE TABLE IF NOT EXISTS p3_audit_runs(run_id TEXT PRIMARY KEY, snapshot_hash TEXT NOT NULL, snapshot_json TEXT NOT NULL, ruleset_json TEXT NOT NULL, ruleset_version TEXT NOT NULL, sampler_version TEXT NOT NULL, sampling_seed TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL, result_json TEXT NOT NULL, rerun_of TEXT);
      CREATE TABLE IF NOT EXISTS p3_audit_labels(run_id TEXT PRIMARY KEY REFERENCES p3_audit_runs(run_id), audit_name TEXT NOT NULL, selected_upload_id TEXT);
      CREATE TABLE IF NOT EXISTS p3_samples(run_id TEXT NOT NULL, sheet TEXT NOT NULL, item_no INTEGER NOT NULL, object_ref TEXT NOT NULL, stratum TEXT NOT NULL, selection_reason TEXT NOT NULL, random_draw TEXT, inclusion_probability REAL, PRIMARY KEY(run_id,sheet,object_ref));
      CREATE TABLE IF NOT EXISTS p3_draws(run_id TEXT NOT NULL, sheet TEXT NOT NULL, object_ref TEXT NOT NULL, draw TEXT NOT NULL, rank INTEGER NOT NULL, selected INTEGER NOT NULL, PRIMARY KEY(run_id,sheet,object_ref));
      CREATE TABLE IF NOT EXISTS p3_evidence_requests(request_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, sheet TEXT NOT NULL, sample_ref TEXT NOT NULL, object_type TEXT NOT NULL, required_docs TEXT NOT NULL, uploaded_docs TEXT NOT NULL, status TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS p3_run_verifications(run_id TEXT NOT NULL REFERENCES p3_audit_runs(run_id), result_sha TEXT NOT NULL, snapshot_hash TEXT NOT NULL, engine TEXT NOT NULL, verified_at TEXT NOT NULL, PRIMARY KEY(run_id,result_sha,snapshot_hash,engine));
      CREATE TABLE IF NOT EXISTS p3_evidence(evidence_id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES p3_evidence_requests(request_id), object_type TEXT NOT NULL, object_id TEXT NOT NULL, document_type TEXT NOT NULL, sha256 TEXT NOT NULL, content_type TEXT NOT NULL, controller TEXT NOT NULL, acquisition_channel TEXT NOT NULL, independently_verified INTEGER NOT NULL DEFAULT 0, verification_method TEXT);
      CREATE TRIGGER IF NOT EXISTS p3_samples_no_update BEFORE UPDATE ON p3_samples BEGIN SELECT RAISE(ABORT,'samples are immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_samples_no_delete BEFORE DELETE ON p3_samples BEGIN SELECT RAISE(ABORT,'samples are immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_draws_no_update BEFORE UPDATE ON p3_draws BEGIN SELECT RAISE(ABORT,'sampling draws are immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_draws_no_delete BEFORE DELETE ON p3_draws BEGIN SELECT RAISE(ABORT,'sampling draws are immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_requests_no_delete BEFORE DELETE ON p3_evidence_requests BEGIN SELECT RAISE(ABORT,'evidence requests are retained'); END;
      CREATE TRIGGER IF NOT EXISTS p3_evidence_no_update BEFORE UPDATE ON p3_evidence BEGIN SELECT RAISE(ABORT,'received evidence is immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_evidence_no_delete BEFORE DELETE ON p3_evidence BEGIN SELECT RAISE(ABORT,'received evidence is immutable'); END;
      CREATE TABLE IF NOT EXISTS p3_document_reads(evidence_id TEXT PRIMARY KEY REFERENCES p3_evidence(evidence_id), parser TEXT NOT NULL, read_json TEXT NOT NULL, read_hash TEXT NOT NULL);
      CREATE TRIGGER IF NOT EXISTS p3_document_reads_no_update BEFORE UPDATE ON p3_document_reads BEGIN SELECT RAISE(ABORT,'document reads are immutable'); END;
      CREATE TRIGGER IF NOT EXISTS p3_document_reads_no_delete BEFORE DELETE ON p3_document_reads BEGIN SELECT RAISE(ABORT,'document reads are immutable'); END;
      -- Document versions: a corrected file is a new evidence row; this table links it to the one it
      -- replaces (each version can be replaced once, so the history is a single chain).
      CREATE TABLE IF NOT EXISTS p3_evidence_versions(new_evidence_id TEXT PRIMARY KEY REFERENCES p3_evidence(evidence_id), replaces_evidence_id TEXT NOT NULL UNIQUE REFERENCES p3_evidence(evidence_id), reason TEXT NOT NULL, replaced_by TEXT NOT NULL, replaced_at TEXT NOT NULL);
      CREATE TRIGGER IF NOT EXISTS p3_evidence_versions_no_update BEFORE UPDATE ON p3_evidence_versions BEGIN SELECT RAISE(ABORT,'document versions are append-only'); END;
      CREATE TRIGGER IF NOT EXISTS p3_evidence_versions_no_delete BEFORE DELETE ON p3_evidence_versions BEGIN SELECT RAISE(ABORT,'document versions are append-only'); END;
      -- A human reviewer's record of what a document field says (for OCR, ambiguous or unread fields).
      CREATE TABLE IF NOT EXISTS p3_field_verifications(verification_id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES p3_evidence(evidence_id), field TEXT NOT NULL, value_json TEXT NOT NULL, note TEXT NOT NULL, verified_by TEXT NOT NULL, verified_at TEXT NOT NULL);
      CREATE TRIGGER IF NOT EXISTS p3_field_verifications_no_update BEFORE UPDATE ON p3_field_verifications BEGIN SELECT RAISE(ABORT,'field verifications are append-only'); END;
      CREATE TRIGGER IF NOT EXISTS p3_field_verifications_no_delete BEFORE DELETE ON p3_field_verifications BEGIN SELECT RAISE(ABORT,'field verifications are append-only'); END;
      -- UI-11: why a follow-up request (sheet 'custom' or 'agent_followup') was raised, and by whom.
      CREATE TABLE IF NOT EXISTS p3_request_reasons(request_id TEXT PRIMARY KEY REFERENCES p3_evidence_requests(request_id), reason TEXT NOT NULL, requested_by TEXT NOT NULL, requested_at TEXT NOT NULL);
      CREATE TRIGGER IF NOT EXISTS p3_request_reasons_no_update BEFORE UPDATE ON p3_request_reasons BEGIN SELECT RAISE(ABORT,'request reasons are append-only'); END;
      CREATE TRIGGER IF NOT EXISTS p3_request_reasons_no_delete BEFORE DELETE ON p3_request_reasons BEGIN SELECT RAISE(ABORT,'request reasons are append-only'); END;
    """)
    from .investigation_agent import init_p6
    init_p6(db)
    return db


def load_ruleset() -> dict[str, Any]:
    try:
        value = json.loads(RULESET_PATH.read_text(encoding="utf-8"))
        if not value.get("version") or value.get("sampler_version") != SAMPLER_VERSION:
            raise ValueError("ruleset version or sampler version missing/unsupported")
        sales = value["sales_tod"]
        if not (25 <= int(sales["minimum"]) <= int(sales["target"]) <= int(sales["maximum"]) <= 35):
            raise ValueError("Sales TOD range must be within 25–35")
        if sales["high_value_threshold_classification"] != "synthetic_test_only" or Decimal(str(sales["high_value_threshold_inr"])) <= 0:
            raise ValueError("Sales TOD high-value threshold must be positive and test-only")
        if value["credit_note_tod"]["threshold_classification"] != "synthetic_test_only" or Decimal(str(value["credit_note_tod"]["high_value_threshold_inr"])) <= 0:
            raise ValueError("credit-note high-value threshold must be positive and test-only")
        if value["document_comparison"]["classification"] != "synthetic_test_only":
            raise ValueError("document comparison tolerances must be labeled test-only")
        for field in ("taxable_value_tolerance_inr", "quantity_tolerance"):
            if Decimal(str(value["document_comparison"][field])) < 0:
                raise ValueError(f"document comparison {field} cannot be negative")
        conc = value["period_end_concentration"]
        if int(conc["window_days"]) < 1 or int(conc["minimum_history_months"]) < 1 or Decimal(str(conc["multiple_threshold"])) <= 0 or conc["classification"] != "synthetic_test_only":
            raise ValueError("period-end concentration settings must be positive and test-only")
        if conc["amount_basis"] != "gross_amount":
            raise ValueError("period-end concentration amount basis must be explicit")
        split = value["transaction_splitting"]
        if int(split["window_days"]) < 1 or split["classification"] != "synthetic_test_only" or split["amount_basis"] != "gross_amount":
            raise ValueError("transaction-splitting window must be positive and test-only")
        if value["pricing"]["mapping_classification"] != "synthetic_test_only" or not isinstance(value["pricing"]["hsn_to_item_code"], dict):
            raise ValueError("price mappings must be explicit and test-only")
        if Decimal(str(value["pricing"]["unit_price_tolerance_inr"])) < 0:
            raise ValueError("price unit tolerance cannot be negative")
        t11 = value["t11"]
        if t11["classification"] != "synthetic_test_only":
            raise ValueError("T11 physical-plausibility parameters must be labeled test-only")
        if Decimal(str(t11["max_road_speed_kmph"])) <= 0 or Decimal(str(t11["speed_tolerance_kmph"])) < 0:
            raise ValueError("T11 speed bounds must be positive with a non-negative tolerance")
        if not isinstance(t11["verified_time_sources"], list):
            raise ValueError("T11 verified_time_sources must be a list")
        t13 = value["t13"]
        if t13["key_classification"] not in {"DEMO_IRP_TEST_ONLY", "OFFICIAL_IRP"}:
            raise ValueError("T13 key_classification must be DEMO_IRP_TEST_ONLY or OFFICIAL_IRP")
        if not isinstance(t13.get("trusted_public_key_b64", ""), str) or not t13.get("key_id"):
            raise ValueError("T13 trusted key id and public key (string, may be empty) are required")
        if int(t13["backdating_risk_days"]) < 0:
            raise ValueError("T13 backdating_risk_days cannot be negative")
        return value
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"invalid P3 ruleset: {exc}") from exc


class AuditRunIn(BaseModel):
    period_start: str
    period_end: str
    # H1: omit to let the server draw an unpredictable seed. A supplied seed is only for
    # deliberately re-performing a documented selection and is recorded as such.
    sampling_seed: str | None = Field(default=None, min_length=16, max_length=200)
    audit_name: str | None = Field(default=None, min_length=3, max_length=120)
    upload_id: str | None = None

    @field_validator("audit_name")
    @classmethod
    def readable_name(cls, value):
        if value is not None:
            value = value.strip()
            if len(value) < 3 or any(ord(char) < 32 for char in value):
                raise ValueError("audit name must contain at least three printable characters")
        return value


def default_audit_name(period_start, period_end):
    start, end = parse_date(period_start), parse_date(period_end)
    if start.month == 4 and start.day == 1 and end == date(start.year + 1, 3, 31):
        return f"Revenue audit - FY {start.year}-{str(end.year)[-2:]}"
    return f"Revenue audit - {start:%d %b %Y} to {end:%d %b %Y}"


def run_details(db, run_id, period_start, period_end):
    label = db.execute("SELECT audit_name,selected_upload_id FROM p3_audit_labels WHERE run_id=?", (run_id,)).fetchone()
    if label:
        return dict(label)
    number = db.execute("SELECT COUNT(*) FROM p3_audit_runs WHERE rowid <= (SELECT rowid FROM p3_audit_runs WHERE run_id=?)", (run_id,)).fetchone()[0]
    return {"audit_name": default_audit_name(period_start, period_end) + f" - Snapshot {number}", "selected_upload_id": None}


def selected_register(snapshot, upload_id=None):
    registers = snapshot.get("register_uploads", [])
    if upload_id:
        register = next((r for r in registers if r["upload_id"] == upload_id), None)
        if register is None:
            raise HTTPException(404, "register not in snapshot")
        return register
    return registers[-1] if registers else None


class EvidenceUploadIn(BaseModel):
    evidence_id: str
    document_type: str
    content_base64: str
    content_type: str = "application/octet-stream"
    controller: str
    acquisition_channel: str


@router.post("/datasets/import")
def import_fixture_dataset() -> dict[str, Any]:
    db = db_open()
    try:
        result = audit_datasets.import_endpoint(audit_datasets.DATA_DIR, db, p1.VAULT)
        return result
    finally:
        db.close()


def _dataset_rows(db: sqlite3.Connection) -> tuple[str | None, dict[str, list[dict[str, Any]]]]:
    dataset = db.execute("SELECT dataset_id FROM p3_dataset_imports ORDER BY imported_at DESC,dataset_id DESC LIMIT 1").fetchone()
    if not dataset:
        return None, {}
    dataset_id = dataset["dataset_id"]
    grouped: dict[str, list[dict[str, Any]]] = {name: [] for name in audit_datasets.TABLES}
    for row in db.execute("SELECT file_name,record_json FROM p3_dataset_rows WHERE dataset_id=? ORDER BY file_name,row_no", (dataset_id,)):
        grouped[row["file_name"]].append(json.loads(row["record_json"]))
    return dataset_id, grouped


def new_sampling_seed() -> str:
    """Unpredictable 128-bit seed; the auditee cannot pre-compute the hash-ranked selection."""
    return "srv-" + secrets.token_hex(16)


def snapshot_like(db: sqlite3.Connection, reference: dict[str, Any]) -> dict[str, Any]:
    """Build the current snapshot in the same shape as ``reference`` so a run frozen before
    vault-referenced registers (H7) is not reported as changed merely because of the format."""
    legacy = any("source_base64" in r for r in reference.get("register_uploads", []))
    return build_snapshot(db, inline_sources=legacy, include_bank="bank_evidence" in reference)


def build_snapshot(db: sqlite3.Connection, inline_sources: bool = False, include_bank: bool = True) -> dict[str, Any]:
    dataset_id, source_rows = _dataset_rows(db)
    dataset_manifest = None
    if dataset_id:
        dataset = db.execute("SELECT manifest_sha256,dataset_version FROM p3_dataset_imports WHERE dataset_id=?", (dataset_id,)).fetchone()
        dataset_manifest = {"dataset_id": dataset_id, "manifest_sha256": dataset["manifest_sha256"], "dataset_version": dataset["dataset_version"], "files": [dict(row) for row in db.execute("SELECT file_name,sha256,byte_count,row_count FROM p3_dataset_files WHERE dataset_id=? ORDER BY file_name", (dataset_id,))]}
    invoices = []
    query = """
      SELECT i.*,o.customer_id,o.order_date,c.name customer_name,c.gstin,
             d.dispatch_id,d.dispatch_date,d.vehicle_no
      FROM p2_invoices i
      JOIN p2_sales_orders o USING(order_id)
      JOIN p2_customers c USING(customer_id)
      LEFT JOIN p2_dispatches d USING(dispatch_id)
      ORDER BY i.invoice_date,i.invoice_id
    """
    for row in db.execute(query):
        record = dict(row)
        record["journal_lines"] = [dict(line) for line in db.execute("SELECT j.journal_id,j.reverses,l.line_no,l.account,l.debit_cents,l.credit_cents FROM p2_journals j JOIN p2_journal_lines l USING(journal_id) WHERE j.invoice_id=? ORDER BY j.journal_id,l.line_no", (row["invoice_id"],))]
        invoices.append(record)
    dispatch_by_invoice = {row["invoice_id"]: row for row in source_rows.get("dispatches.csv", [])}
    journals_by_invoice: dict[str, list[dict[str, Any]]] = {}
    for line in source_rows.get("journal_entries.csv", []):
        if line["invoice_id"]:
            journals_by_invoice.setdefault(line["invoice_id"], []).append(line)
    p2_by_id = {row["invoice_id"]: row for row in invoices}

    def cents(value: Any) -> int:
        return int(Decimal(str(value)) * 100)
    for source in source_rows.get("invoices.csv", []):
        books = p2_by_id.get(source["invoice_id"])
        if books is not None:
            # A detail row may describe an invoice already in the books (an ERP export carrying
            # quantity, HSN and the tax split) only if it agrees on number, date and amount.
            # Any disagreement is still refused: the books are never silently overridden.
            if (books["bill_no"], books["invoice_date"], books["gross_cents"]) != (source["bill_no"], source["invoice_date"], cents(source["gross_amount"])):
                raise HTTPException(409, f"P3 fixture invoice ID collides with P2 invoice {source['invoice_id']}")
            books.update({"quantity": source["quantity"], "hsn_code": source["hsn_code"], "detail_source": "dataset"})
            continue
        dispatch = dispatch_by_invoice.get(source["invoice_id"], {})
        invoices.append({
            "invoice_id": source["invoice_id"], "bill_no": source["bill_no"], "invoice_date": source["invoice_date"],
            "customer_id": source["customer_id"], "customer_name": source["customer_name"], "gstin": source["buyer_gstin"],
            "gross_cents": cents(source["gross_amount"]), "net_cents": cents(source["taxable_amount"]),
            "tax_cents": cents(Decimal(source["cgst"]) + Decimal(source["sgst"]) + Decimal(source["igst"])),
            "quantity": source["quantity"], "hsn_code": source["hsn_code"], "dispatch_id": dispatch.get("dispatch_id"),
            "dispatch_date": dispatch.get("dispatch_date"), "vehicle_no": dispatch.get("vehicle_no"),
            "journal_lines": journals_by_invoice.get(source["invoice_id"], []), "fixture_source": True,
        })
    credit_notes = [dict(row) for row in db.execute("SELECT n.*,i.bill_no,i.invoice_date,o.customer_id FROM p2_credit_notes n JOIN p2_invoices i USING(invoice_id) JOIN p2_sales_orders o USING(order_id) ORDER BY n.credit_date,n.credit_note_id")]
    p2_evidence = [dict(row) for row in db.execute("SELECT * FROM p2_evidence ORDER BY evidence_id")]
    # A replaced document stays in the vault and in older snapshots; new snapshots use the current version.
    p3_evidence = [dict(row) for row in db.execute("SELECT * FROM p3_evidence WHERE evidence_id NOT IN (SELECT replaces_evidence_id FROM p3_evidence_versions) ORDER BY evidence_id")]
    versions = [dict(row) for row in db.execute("SELECT * FROM p3_evidence_versions ORDER BY new_evidence_id")]
    related_upload = db.execute("SELECT upload_id,sha256,period,parsed_json FROM p2_related_party_uploads ORDER BY rowid DESC LIMIT 1").fetchone()
    related = None if related_upload is None else {"upload_id": related_upload["upload_id"], "sha256": related_upload["sha256"], "period": related_upload["period"], "records": json.loads(related_upload["parsed_json"])}
    from .workpapers import capture_registers
    registers = capture_registers(db, inline_sources)
    snapshot = {"invoices": invoices, "credit_notes": credit_notes, "p2_evidence": p2_evidence, "p3_evidence": p3_evidence, **({"p3_evidence_versions": versions} if versions else {}), "related_party_upload": related, "dataset_id": dataset_id, "dataset_manifest": dataset_manifest, "source_data": source_rows, "synthetic_fixture": bool(dataset_id), **({"register_uploads": registers} if registers else {})}
    if include_bank:
        snapshot["bank_evidence"] = capture_bank_evidence(db, invoices)
    return snapshot


# Documents an auditor (or, after human confirmation, the agent) may ask the client for.
REQUESTABLE_DOCUMENTS = ("invoice", "e_way_bill", "lorry_receipt", "proof_of_delivery", "credit_note",
                         "return_support", "payment_receipt", "bank_advice")


def received_documents(db: sqlite3.Connection, object_type: str, object_id: str, wanted: list[str]) -> list[str]:
    """UI-03: document types the client has already supplied for this record.

    One upload answers every audit that asks for the same document, so a new request starts with
    what is already held instead of asking the client again.
    """
    held = {r["document_type"] for r in db.execute("SELECT DISTINCT document_type FROM p3_evidence WHERE object_type=? AND object_id=?", (object_type, object_id))}
    return sorted(held & set(wanted))


def request_status(required: list[str], uploaded: list[str]) -> str:
    return "fulfilled" if set(required) <= set(uploaded) else "partially_fulfilled" if uploaded else "pending"


def request_reasons(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {r["request_id"]: {"reason": r["reason"], "requested_by": r["requested_by"], "requested_at": r["requested_at"]}
            for r in db.execute("SELECT * FROM p3_request_reasons")}


def save_run(db: sqlite3.Connection, snapshot: dict[str, Any], period_start: str, period_end: str, seed: str, ruleset: dict[str, Any], rerun_of: str | None = None) -> dict[str, Any]:
    snapshot_json = p1.canonical(snapshot).decode()
    snapshot_hash = p1.digest(snapshot_json.encode())
    ruleset_json = p1.canonical(ruleset).decode()
    run_id = "P3-" + p1.digest(p1.canonical([snapshot_hash, seed, ruleset["version"], ruleset_json, ruleset["sampler_version"], period_start, period_end]))[:18]
    result, samples, draws = calculate(snapshot, period_start, period_end, seed, ruleset, run_id)
    inserted = db.execute("INSERT OR IGNORE INTO p3_audit_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)", (run_id, snapshot_hash, snapshot_json, ruleset_json, ruleset["version"], ruleset["sampler_version"], seed, period_start, period_end, p1.canonical(result).decode(), rerun_of)).rowcount
    if not inserted:
        # B5: the identical run already exists; its samples, draws and requests are immutable.
        return result
    for index, sample in enumerate(samples, 1):
        db.execute("INSERT INTO p3_samples VALUES(?,?,?,?,?,?,?,?)", (run_id, sample["sheet"], index, sample["object_ref"], sample["stratum"], sample["selection_reason"], sample["random_draw"], sample["inclusion_probability"]))
    for draw in draws:
        db.execute("INSERT INTO p3_draws VALUES(?,?,?,?,?,?)", (run_id, draw["sheet"], draw["object_ref"], draw["draw"], draw["rank"], draw["selected"]))
    prefilled_requests = prefilled_documents = 0
    for sample in samples:
        docs = ruleset["evidence_requests"][sample["sheet"]]
        request_id = "ER-" + p1.digest(p1.canonical([run_id, sample["sheet"], sample["object_ref"]]))[:16]
        # UI-03: a rerun (or a second audit of the same sale) links the documents already received.
        held = received_documents(db, sample["object_type"], sample["object_ref"], docs)
        inserted = db.execute("INSERT OR IGNORE INTO p3_evidence_requests VALUES(?,?,?,?,?,?,?,?)", (request_id, run_id, sample["sheet"], sample["object_ref"], sample["object_type"], p1.canonical(docs).decode(), p1.canonical(held).decode(), request_status(docs, held))).rowcount
        if inserted and held:
            prefilled_requests += 1
            prefilled_documents += len(held)
    p1.log_event(db, "auditor-demo", "p3_audit_run_created", run_id, {"snapshot_hash": snapshot_hash, "sampling_seed": seed, "ruleset_version": ruleset["version"], "sampler_version": ruleset["sampler_version"]})
    if prefilled_documents:
        p1.log_event(db, "auditor-demo", "evidence_requests_prefilled", run_id, {"requests": prefilled_requests, "documents": prefilled_documents, "basis": "documents already received for the same record and document type"})
    return result


@router.post("/audit-runs")
def create_audit_run(payload: AuditRunIn) -> dict[str, Any]:
    start, end = parse_date(payload.period_start), parse_date(payload.period_end)
    if start > end:
        raise HTTPException(422, "period_start must not follow period_end")
    ruleset = load_ruleset()
    db = db_open()
    try:
        snapshot = build_snapshot(db)
        register = selected_register(snapshot, payload.upload_id)
        seed = payload.sampling_seed or new_sampling_seed()
        result = save_run(db, snapshot, payload.period_start, payload.period_end, seed, ruleset)
        if any(r["source_integrity"] != "VALID" for r in snapshot.get("register_uploads", [])):
            raise HTTPException(409, "source register integrity failure")
        name = payload.audit_name or default_audit_name(payload.period_start, payload.period_end)
        db.execute("INSERT OR IGNORE INTO p3_audit_labels VALUES(?,?,?)", (result["run_id"], name, register["upload_id"] if register else None))
        p1.log_event(db, "auditor", "audit_named", result["run_id"], {"audit_name": name, "selected_upload_id": register["upload_id"] if register else None})
        db.commit()
        return result
    finally:
        db.close()


@router.post("/audit-runs/{run_id}/reproduce")
def reproduce_audit_run(run_id: str) -> dict[str, Any]:
    db = db_open()
    try:
        run = db.execute("SELECT * FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404, "P3 audit run not found")
        snapshot, ruleset = json.loads(run["snapshot_json"]), json.loads(run["ruleset_json"])
        rebuilt, _, _ = calculate(snapshot, run["period_start"], run["period_end"], run["sampling_seed"], ruleset, run_id)
        stored = json.loads(run["result_json"])
        return {"run_id": run_id, "identical": rebuilt == stored, "result": rebuilt}
    finally:
        db.close()


@router.post("/audit-runs/{run_id}/rerun")
def rerun_audit(run_id: str) -> dict[str, Any]:
    ruleset = load_ruleset()
    db = db_open()
    try:
        prior = db.execute("SELECT * FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone()
        if not prior:
            raise HTTPException(404, "P3 audit run not found")
        snapshot = build_snapshot(db)
        details = run_details(db, run_id, prior["period_start"], prior["period_end"])
        result = save_run(db, snapshot, prior["period_start"], prior["period_end"], prior["sampling_seed"], ruleset, rerun_of=run_id)
        if any(r["source_integrity"] != "VALID" for r in snapshot.get("register_uploads", [])):
            raise HTTPException(409, "source register integrity failure")
        db.execute("INSERT OR IGNORE INTO p3_audit_labels VALUES(?,?,?)", (result["run_id"], details["audit_name"], details["selected_upload_id"]))
        db.commit()
        return result
    finally:
        db.close()


@router.get("/audit-runs/{run_id}/evidence-requests")
def list_evidence_requests(run_id: str) -> dict[str, Any]:
    db = db_open()
    try:
        if not db.execute("SELECT 1 FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone():
            raise HTTPException(404, "P3 audit run not found")
        from .security import identity
        caller = identity.get()
        # Auditors also learn which received documents are already inside this frozen snapshot.
        in_snapshot = None
        if caller and caller.get("role") == "auditor":
            in_snapshot = {e["evidence_id"] for e in json.loads(db.execute("SELECT snapshot_json FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone()["snapshot_json"])["p3_evidence"]}
        reads = {r["evidence_id"]: json.loads(r["read_json"]) for r in db.execute("SELECT evidence_id,read_json FROM p3_document_reads")}
        invoices: dict[str, Any] = {}
        register_ctx = None
        verifications = field_verifications(db) if in_snapshot is not None else {}
        if in_snapshot is not None:
            # Auditors compare what the PDF says with the invoice in this frozen snapshot, and with the
            # sales-register rows for the same bill number (cross-document check).
            snapshot = json.loads(db.execute("SELECT snapshot_json FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone()["snapshot_json"])
            invoices = {i["invoice_id"]: i for i in snapshot.get("invoices", [])}
            label = db.execute("SELECT selected_upload_id FROM p3_audit_labels WHERE run_id=?", (run_id,)).fetchone()
            try:
                register_ctx = {"register": selected_register(snapshot, label["selected_upload_id"] if label else None) or {"rows": []}}
            except HTTPException:
                register_ctx = None
        versions = evidence_versions(db)
        reasons = request_reasons(db)
        requests = []
        for row in db.execute("SELECT * FROM p3_evidence_requests WHERE run_id=? ORDER BY sheet,sample_ref", (run_id,)):
            item = {**dict(row), **reasons.get(row["request_id"], {})}
            item["required_docs"] = json.loads(item["required_docs"])
            item["uploaded_docs"] = json.loads(item["uploaded_docs"])
            item["evidence"] = [{**dict(r), **versions.get(r["evidence_id"], {"version": 1}), **({"in_snapshot": r["evidence_id"] in in_snapshot} if in_snapshot is not None else {}), **_document_read_view(reads.get(r["evidence_id"]), invoices.get(item["sample_ref"]) if in_snapshot is not None else None, in_snapshot is not None, verifications.get(r["evidence_id"]), _register_rows(register_ctx, invoices.get(item["sample_ref"])))} for r in db.execute("SELECT evidence_id,document_type,sha256,content_type,controller,acquisition_channel,independently_verified FROM p3_evidence WHERE object_id=? AND object_type=? ORDER BY evidence_id", (item["sample_ref"], item["object_type"]))]
            requests.append(item)
        return {"run_id": run_id, "requests": requests}
    finally:
        db.close()


class CustomRequestsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invoice_ids: list[str] = Field(min_length=1, max_length=200)
    documents: list[str] = Field(min_length=1, max_length=len(REQUESTABLE_DOCUMENTS))
    reason: str = Field(min_length=3, max_length=500)


@router.post("/audit-runs/{run_id}/evidence-requests")
def create_evidence_requests(run_id: str, payload: CustomRequestsIn) -> dict[str, Any]:
    """UI-11: a human reviewer asks the client for documents on one or many invoices of a run.

    Sending a request to the client is a decision, so it needs the human-review sign-in (agents
    and ordinary auditor sessions propose through /p6/runs/{run}/actions instead). The run's
    snapshot, samples and findings are not changed.
    """
    from .security import identity
    caller = identity.get()
    if not caller or caller["role"] != "auditor" or not caller.get("human") or caller.get("channel") == "mcp":
        raise HTTPException(403, "human review capability required")
    docs, reason = sorted(set(payload.documents)), payload.reason.strip()
    if not set(docs) <= set(REQUESTABLE_DOCUMENTS):
        raise HTTPException(422, "documents must be from: " + ", ".join(REQUESTABLE_DOCUMENTS))
    if len(reason) < 3:
        raise HTTPException(422, "a reason is required")
    invoice_ids = list(dict.fromkeys(payload.invoice_ids))
    db = db_open()
    try:
        run = db.execute("SELECT snapshot_json FROM p3_audit_runs WHERE run_id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404, "P3 audit run not found")
        known = {i["invoice_id"] for i in json.loads(run["snapshot_json"]).get("invoices", [])}
        unknown = [i for i in invoice_ids if i not in known]
        if unknown:
            raise HTTPException(422, "not in this run's frozen snapshot: " + ", ".join(unknown[:5]) + (f" and {len(unknown) - 5} more" if len(unknown) > 5 else ""))
        now = datetime.now(timezone.utc).isoformat()
        db.execute("BEGIN IMMEDIATE")
        created, already = [], []
        for invoice_id in invoice_ids:
            request_id = "ER-CU-" + p1.digest(p1.canonical([run_id, invoice_id, docs]))[:16]
            held = received_documents(db, "invoice", invoice_id, docs)
            status = request_status(docs, held)
            if not db.execute("INSERT OR IGNORE INTO p3_evidence_requests VALUES(?,?,?,?,?,?,?,?)", (request_id, run_id, "custom", invoice_id, "invoice", p1.canonical(docs).decode(), p1.canonical(held).decode(), status)).rowcount:
                already.append(request_id)
                continue
            db.execute("INSERT INTO p3_request_reasons VALUES(?,?,?,?)", (request_id, reason, caller["subject"], now))
            created.append({"request_id": request_id, "invoice_id": invoice_id, "required_docs": docs, "uploaded_docs": held, "status": status})
        if created:
            p1.log_event(db, caller["subject"], "evidence_requests_created", run_id, {"request_ids": [c["request_id"] for c in created], "documents": docs, "reason": reason, "human_requested": True})
        db.commit()
        return {"run_id": run_id, "documents": docs, "created": created, "already_requested": already}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


READABLE_DOCUMENTS = {"invoice"}


def read_document(db: sqlite3.Connection, evidence_id: str, document_type: str, content: bytes) -> dict[str, Any] | None:
    """Read fields from an invoice PDF when it arrives. The reading is stored once, never edited, and
    stays company-supplied: it helps the auditor compare, it does not verify anything."""
    if document_type not in READABLE_DOCUMENTS or not content.startswith(b"%PDF"):
        return None
    from .document_import import INVOICE_PDF_PARSER, DocumentReadError, read_invoice_pdf
    try:
        read = read_invoice_pdf(content)
    except DocumentReadError as exc:
        read = {"parser": INVOICE_PDF_PARSER, "error": str(exc)}
    except Exception as exc:  # a reader fault must never lose the uploaded evidence
        read = {"parser": INVOICE_PDF_PARSER, "error": f"the PDF could not be read ({type(exc).__name__})"}
    if "error" not in read:
        # The same invoice arriving twice (same file, or same invoice number on another sale) is
        # worth an auditor's attention; it is recorded with the reading, nothing is blocked.
        sha = p1.digest(content)
        duplicates = []
        for other in db.execute("SELECT e.evidence_id, e.object_id, e.sha256, r.read_json FROM p3_evidence e LEFT JOIN p3_document_reads r USING(evidence_id) WHERE e.evidence_id<>? AND e.document_type=? AND e.evidence_id NOT IN (SELECT replaces_evidence_id FROM p3_evidence_versions)", (evidence_id, document_type)):
            other_number = json.loads(other["read_json"]).get("invoice_number") if other["read_json"] else None
            if other["sha256"] == sha:
                duplicates.append({"evidence_id": other["evidence_id"], "object_id": other["object_id"], "reason": "identical file"})
            elif read.get("invoice_number") and other_number and re.sub(r"[^A-Z0-9]", "", other_number.upper()) == re.sub(r"[^A-Z0-9]", "", read["invoice_number"].upper()):
                duplicates.append({"evidence_id": other["evidence_id"], "object_id": other["object_id"], "reason": "same invoice number"})
        if duplicates:
            read["duplicates"] = duplicates[:20]
    body = p1.canonical(read)
    db.execute("INSERT INTO p3_document_reads VALUES(?,?,?,?)", (evidence_id, read["parser"], body.decode(), p1.digest(body)))
    return read


def _document_read_view(read: dict[str, Any] | None, invoice: dict[str, Any] | None, compare: bool,
                        verifications: dict[str, Any] | None = None, register_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not read:
        return {}
    from .document_import import compare_invoice, field_quality
    view: dict[str, Any] = {"document_read": read}
    if compare:
        view["document_comparison"] = compare_invoice(read, invoice, verifications, register_rows) if "error" not in read else {
            "status": "incomplete", "fields": [], "quality": field_quality(read, verifications)}
    return view


def _register_rows(ctx: dict[str, Any] | None, invoice: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if ctx is None or not invoice:
        return None
    from .investigation_agent import _register_rows_for
    return _register_rows_for(ctx, invoice["bill_no"])


def evidence_versions(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Per evidence id: version number, what it replaces / is replaced by, and why."""
    links = [dict(r) for r in db.execute("SELECT * FROM p3_evidence_versions ORDER BY rowid")]
    replaces = {l["new_evidence_id"]: l for l in links}
    replaced_by = {l["replaces_evidence_id"]: l["new_evidence_id"] for l in links}
    out: dict[str, dict[str, Any]] = {}
    for evidence_id in set(replaces) | set(replaced_by):
        version, cursor = 1, evidence_id
        while cursor in replaces:
            version += 1
            cursor = replaces[cursor]["replaces_evidence_id"]
        info: dict[str, Any] = {"version": version, "current": evidence_id not in replaced_by}
        if evidence_id in replaces:
            link = replaces[evidence_id]
            info["replaces"] = {"evidence_id": link["replaces_evidence_id"], "reason": link["reason"], "replaced_by": link["replaced_by"], "replaced_at": link["replaced_at"]}
        if evidence_id in replaced_by:
            info["superseded_by"] = replaced_by[evidence_id]
        out[evidence_id] = info
    return out


def field_verifications(db: sqlite3.Connection) -> dict[str, dict[str, dict[str, Any]]]:
    """Latest human verification per (evidence, field); earlier ones stay in the table and event log."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for r in db.execute("SELECT * FROM p3_field_verifications ORDER BY rowid"):
        out.setdefault(r["evidence_id"], {})[r["field"]] = {"value": json.loads(r["value_json"]), "note": r["note"], "verified_by": r["verified_by"],
                                                           "verified_at": r["verified_at"], "verification_id": r["verification_id"]}
    return out


@router.post("/evidence-requests/{request_id}/evidence")
def submit_requested_evidence(request_id: str, payload: EvidenceUploadIn) -> dict[str, Any]:
    db = db_open()
    try:
        request = db.execute("SELECT * FROM p3_evidence_requests WHERE request_id=?", (request_id,)).fetchone()
        if not request:
            raise HTTPException(404, "evidence request not found")
        required = json.loads(request["required_docs"])
        if payload.document_type not in required:
            raise HTTPException(422, "document_type is not part of this request")
        if payload.document_type in json.loads(request["uploaded_docs"]):
            raise HTTPException(409, "requested document type already uploaded")
        try:
            content = decode_base64(payload.content_base64, label="evidence")
            safe_content_type = content_type(payload.content_type)
        except UploadSafetyError as exc:
            raise HTTPException(422, "invalid or oversized evidence") from exc
        sha = p1.digest(content)
        object_id = request["sample_ref"]
        db.execute("INSERT INTO p3_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)", (payload.evidence_id, request_id, request["object_type"], object_id, payload.document_type, sha, safe_content_type, payload.controller, payload.acquisition_channel, 0, None))
        uploaded = sorted(json.loads(request["uploaded_docs"]) + [payload.document_type])
        status = "fulfilled" if set(required) <= set(uploaded) else "partially_fulfilled"
        db.execute("UPDATE p3_evidence_requests SET uploaded_docs=?,status=? WHERE request_id=?", (p1.canonical(uploaded).decode(), status, request_id))
        # The same sale is often sampled by several audit runs. One document satisfies every
        # open request for that object and document type, so the client uploads it only once.
        also_satisfied = []
        for sibling in db.execute("SELECT * FROM p3_evidence_requests WHERE sample_ref=? AND object_type=? AND request_id<>?", (object_id, request["object_type"], request_id)).fetchall():
            sibling_required, sibling_uploaded = json.loads(sibling["required_docs"]), json.loads(sibling["uploaded_docs"])
            if payload.document_type in sibling_required and payload.document_type not in sibling_uploaded:
                sibling_uploaded = sorted(sibling_uploaded + [payload.document_type])
                sibling_status = "fulfilled" if set(sibling_required) <= set(sibling_uploaded) else "partially_fulfilled"
                db.execute("UPDATE p3_evidence_requests SET uploaded_docs=?,status=? WHERE request_id=?", (p1.canonical(sibling_uploaded).decode(), sibling_status, sibling["request_id"]))
                also_satisfied.append(sibling["request_id"])
        p1.store_blob(content)
        document_read = read_document(db, payload.evidence_id, payload.document_type, content)
        p1.log_event(db, "client-demo", "evidence_request_fulfilled" if status == "fulfilled" else "evidence_received", request_id, {"document_type": payload.document_type, "sha256": sha, "independently_verified": False, "also_satisfied_requests": also_satisfied, **({"document_read": document_read.get("parser")} if document_read else {})})
        db.commit()
        return {"request_id": request_id, "evidence_id": payload.evidence_id, "sha256": sha, "uploaded_docs": uploaded, "required_docs": required, "status": status, "independently_verified": False, "also_satisfied_requests": also_satisfied, **({"document_read": document_read} if document_read else {})}
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "evidence_id already exists or request reference invalid") from exc
    finally:
        db.close()


class EvidenceReplaceIn(BaseModel):
    new_evidence_id: str = Field(min_length=1, max_length=120)
    content_base64: str = Field(min_length=1)
    content_type: str = "application/octet-stream"
    reason: str = Field(min_length=5, max_length=500)


@router.post("/evidence/{evidence_id}/replace")
def replace_evidence(evidence_id: str, payload: EvidenceReplaceIn) -> dict[str, Any]:
    """Submit a corrected document. The original row, file and SHA-256 are kept unchanged; the new file
    becomes a new evidence version linked to the one it replaces, with who, when and why. Frozen
    snapshots and their results are untouched; the next audit run uses the current version."""
    from datetime import timezone
    from .security import identity
    db = db_open()
    try:
        old = db.execute("SELECT * FROM p3_evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
        if not old:
            raise HTTPException(404, "evidence not found")
        newer = db.execute("SELECT new_evidence_id FROM p3_evidence_versions WHERE replaces_evidence_id=?", (evidence_id,)).fetchone()
        if newer:
            raise HTTPException(409, f"this document was already replaced by {newer['new_evidence_id']}; replace the latest version")
        try:
            content = decode_base64(payload.content_base64, label="evidence")
            safe_content_type = content_type(payload.content_type)
        except UploadSafetyError as exc:
            raise HTTPException(422, "invalid or oversized evidence") from exc
        sha = p1.digest(content)
        if sha == old["sha256"]:
            raise HTTPException(422, "the corrected file is identical to the current version")
        caller = identity.get()
        who = caller["subject"] if caller else "offline-admin"
        when = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO p3_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)", (payload.new_evidence_id, old["request_id"], old["object_type"], old["object_id"], old["document_type"],
                                                                         sha, safe_content_type, old["controller"], old["acquisition_channel"], 0, None))
        db.execute("INSERT INTO p3_evidence_versions VALUES(?,?,?,?,?)", (payload.new_evidence_id, evidence_id, payload.reason.strip(), who, when))
        p1.store_blob(content)
        document_read = read_document(db, payload.new_evidence_id, old["document_type"], content)
        version = evidence_versions(db)[payload.new_evidence_id]["version"]
        p1.log_import(db, who, "evidence_replaced", old["request_id"], {"replaces_evidence_id": evidence_id, "new_evidence_id": payload.new_evidence_id,
                                                                       "previous_sha256": old["sha256"], "sha256": sha, "document_type": old["document_type"],
                                                                       "object_id": old["object_id"], "version": version, "reason": payload.reason.strip(),
                                                                       "independently_verified": False})
        db.commit()
        return {"evidence_id": payload.new_evidence_id, "replaces_evidence_id": evidence_id, "version": version, "sha256": sha, "previous_sha256": old["sha256"],
                "replaced_by": who, "replaced_at": when, "independently_verified": False, **({"document_read": document_read} if document_read else {})}
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "the new evidence id already exists, or this document was replaced at the same moment") from exc
    finally:
        db.close()


class FieldVerificationIn(BaseModel):
    field: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=200)
    note: str = Field(min_length=3, max_length=500)


@router.post("/evidence/{evidence_id}/field-verifications")
def verify_document_field(evidence_id: str, payload: FieldVerificationIn) -> dict[str, Any]:
    """A human reviewer records what a document field actually says (after looking at the file). Needed
    for OCR-read, ambiguous or unread fields before they count. Append-only; the reading is unchanged."""
    from datetime import timezone
    from .document_import import parse_verified_value
    from .security import identity
    db = db_open()
    try:
        if not db.execute("SELECT 1 FROM p3_document_reads WHERE evidence_id=?", (evidence_id,)).fetchone():
            raise HTTPException(404, "no document reading for this evidence")
        try:
            value = parse_verified_value(payload.field, payload.value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        caller = identity.get()
        who = caller["subject"] if caller else "offline-admin"
        verification_id = "FV-" + secrets.token_hex(8)
        when = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO p3_field_verifications VALUES(?,?,?,?,?,?,?)", (verification_id, evidence_id, payload.field, p1.canonical(value).decode(), payload.note.strip(), who, when))
        p1.log_event(db, who, "document_field_verified", evidence_id, {"verification_id": verification_id, "field": payload.field, "value": value, "note": payload.note.strip()})
        db.commit()
        return {"verification_id": verification_id, "evidence_id": evidence_id, "field": payload.field, "value": value, "verified_by": who, "verified_at": when}
    finally:
        db.close()
