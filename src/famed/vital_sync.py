#!/usr/bin/env python3
"""Vital-sign candidate canonicalization and famed.db persistence (ADR-045)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from famed.clinical_interpreter import CandidateVitalFact, InterpreterFactExtraction
from famed.import_labs import (
    display_source_file_name,
    retain_processed_source,
    source_stem_without_redundant_date_prefix,
)
from famed.lab_sync import log_ingestion_event, source_file_checksum
from famed.record_tables import VITAL_COLUMNS, ensure_record_tables, replace_source_vitals
from famed.storage_contract import (
    AUDIT_VITAL_IMPORT_NEEDS_REVIEW,
    STATE_PROCESSED,
    log_audit_event,
)


class VitalSyncError(ValueError):
    """Raised when vital candidates cannot be safely persisted."""


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split()).strip()
    return normalized or None


def _validate_optional_iso_date(
    value: str | None, field_name: str, source_label: str
) -> str | None:
    normalized = _normalize_optional_text(value)
    if normalized is None:
        return None
    try:
        datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VitalSyncError(
            f"{field_name} must be an ISO date or datetime in {source_label}, got: {value!r}"
        ) from exc
    return normalized


def canonicalize_candidate_vital_facts(
    extraction: InterpreterFactExtraction,
    source_label: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for fact in extraction.facts:
        if not isinstance(fact, CandidateVitalFact):
            continue
        rows.append(
            {
                "person_id": extraction.person_id,
                "vital_name": fact.vital_name,
                "value": fact.value,
                "unit": _normalize_optional_text(fact.unit),
                "reference_range_low": fact.reference_range_low,
                "reference_range_high": fact.reference_range_high,
                "observed_at": _validate_optional_iso_date(
                    fact.observed_at, "observed_at", source_label
                ),
                "confidence": fact.confidence,
                "evidence_snippet": _normalize_optional_text(fact.evidence_snippet),
            }
        )

    if not rows:
        raise VitalSyncError(f"no vital facts found in {source_label}")
    return rows


def vital_document_date(
    rows: list[dict[str, Any]],
    document_date: str | None,
    source_label: str,
) -> str | None:
    normalized_document_date = _validate_optional_iso_date(
        document_date, "document_date", source_label
    )
    if normalized_document_date:
        return normalized_document_date.split("T", 1)[0]
    dates = [str(row["observed_at"]).split("T", 1)[0] for row in rows if row.get("observed_at")]
    return min(dates) if dates else None


def processed_vital_source_path(
    processed_root: Path,
    person_id: str,
    document_date: str | None,
    source_file: Path,
) -> Path:
    date_prefix = document_date or "undated"
    source_stem = source_stem_without_redundant_date_prefix(source_file.stem, document_date)
    return (
        processed_root
        / person_id
        / "Vitals"
        / f"{date_prefix}-{source_stem}{source_file.suffix.lower()}"
    )


def retain_vital_source_for_import(
    root: Path,
    processed_root: Path,
    person_id: str,
    document_date: str | None,
    source_file: Path,
) -> tuple[str, str]:
    checksum = source_file_checksum(source_file)
    processed_source = processed_vital_source_path(
        processed_root, person_id, document_date, source_file
    )
    processed_source = retain_processed_source(source_file, processed_source, checksum)
    return checksum, str(processed_source.relative_to(root))


def _stored_text(value: Any) -> str | None:
    """Vital cells are text in famed.db; a blank value is stored as NULL."""
    if value is None:
        return None
    return str(value).replace("\n", " ").strip() or None


def _replace_vitals_for_source_path(
    conn: sqlite3.Connection,
    *,
    person_id: str,
    source_path: str,
    source_file_name: str,
    document_date: str | None,
    rows: list[dict[str, Any]],
) -> None:
    """Replace the vitals one retained source holds, so a re-import is idempotent."""
    if not rows:
        raise VitalSyncError("at least one vital item is required")
    if {row["person_id"] for row in rows} != {person_id}:
        raise VitalSyncError(f"all vital items must belong to person_id {person_id!r}")
    ensure_record_tables(conn)
    replace_source_vitals(
        conn,
        source_path,
        [
            (
                source_path,
                ordinal,
                person_id,
                source_file_name,
                document_date,
                "needs_review",
                *(_stored_text(row.get(name)) for name in VITAL_COLUMNS[6:]),
            )
            for ordinal, row in enumerate(rows)
        ],
    )


def persist_vital_rows(
    *,
    conn: sqlite3.Connection,
    person_id: str,
    source_file: Path,
    processed_source_path: str,
    checksum: str,
    source_type: str,
    rows: list[dict[str, Any]],
    document_date: str | None,
    source_file_name: str | None = None,
) -> None:
    _replace_vitals_for_source_path(
        conn,
        person_id=person_id,
        source_path=processed_source_path,
        source_file_name=source_file_name or display_source_file_name(source_file, document_date),
        document_date=document_date,
        rows=rows,
    )
    message = f"stored {len(rows)} vital row(s) for review"
    log_ingestion_event(
        conn,
        source_type=source_type,
        source_path=processed_source_path,
        source_checksum=checksum,
        status=STATE_PROCESSED,
        message=message,
    )
    log_audit_event(
        conn,
        event_type=AUDIT_VITAL_IMPORT_NEEDS_REVIEW,
        subject_type="vitals",
        subject_id=person_id,
        source_path=processed_source_path,
        status=STATE_PROCESSED,
        message=message,
    )
