"""Dated user updates persisted as famed.db rows (REQ-024, ADR-005, ADR-045).

``fm-record-user-update`` records what the user states for a date:

* Medications → ``medications`` rows with ``source_type = 'user_update'``
* Labs        → ``lab_results`` rows with ``source_type = 'user_update'``
* History     → ``user_history_updates`` rows (``famed.user_facts``)

Lab and medication rows of one update share the ``source_path`` key
``user_update:<person_id>/<date>/<category>``; no vault note or retained file is
written, because famed.db is the only store of user-authored facts.

Same-day repeated updates to the same medication use snapshot semantics:
the later update overwrites the earlier entry for the same medication name.
Lab and history facts on the same date merge into that date's update.

Re-import paths treat rows whose ``source_type`` is ``'user_update'`` identically
to ``'user_correction'`` rows: non-interactive re-imports skip them and emit
``skipped_user_correction``; interactive re-imports surface the conflict.

The AI never calls these functions autonomously; they are invoked only after the
user has confirmed the proposed facts through the fm-record-user-update skill.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from famed.dependent_reports import (
    refresh_fhir_dependent_export,
    refresh_lab_dependent_reports,
    refresh_medication_dependent_reports,
)
from famed.history_sync import write_medical_history_summary_report
from famed.medication_sync import (
    fill_rxnorm_cuis,
    medication_conflict_axis_value_is_stated,
    medication_conflict_identity,
    medication_name_key,
    pending_medication_conflict_axes,
    record_medication_conflict_resolution_events,
    remove_redundant_lower_authority_medications,
    upsert_medication,
    write_current_medications_report,
    write_medication_conflicts_report,
)
from famed.person_sync import ensure_person_record_scaffold
from famed.reference_cache import load_rxnorm_index
from famed.reprocess_sources import ReprocessError
from famed.storage_contract import (
    AUDIT_USER_UPDATE_RECORDED,
    STATE_PROCESSED,
    log_audit_event,
)
from famed.user_facts import add_user_history_updates, user_update_source_key

_USER_UPDATE_SOURCE_TYPE = "user_update"


def _user_update_reference_root(vault_root: Path, reference_root: Path | None) -> Path:
    """Resolve reference storage without depending on the process working directory."""
    if reference_root is not None:
        return reference_root
    return vault_root.parent / "data" / "reference"


# ---------------------------------------------------------------------------
# Medication user-updates
# ---------------------------------------------------------------------------


def record_user_update_medications(
    person_id: str,
    date_str: str,
    medications: list[dict[str, Any]],
    vault_root: Path,
    conn: sqlite3.Connection,
    *,
    reference_root: Path | None = None,
    refresh_reports: bool = True,
) -> int:
    """Persist user-authored medication updates for *person_id* on *date_str*.

    Same-day snapshot semantics: when a medication with the same name key already
    exists in the same-date update, the existing DB row is updated with the new
    values rather than being skipped.

    Returns the number of new or changed rows (0 when no new facts are given).
    """
    if not medications:
        return 0
    medications = [dict(med) for med in medications]
    ensure_person_record_scaffold(vault_root, person_id)
    note_relative = user_update_source_key(person_id, date_str, "medications")

    medications_by_identity: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for med in medications:
        medication_name = str(med.get("medication_name") or "")
        identity = medication_conflict_identity(
            medication_name,
            str(med.get("medication_type") or "prescription"),
        )
        if not identity[0]:
            continue
        medications_by_identity.setdefault(identity, []).append(med)

    pending_updates: list[dict[str, Any]] = []
    for grouped_medications in medications_by_identity.values():
        med = grouped_medications[0]
        medication_name = str(med.get("medication_name") or "")
        medication_type = str(med.get("medication_type") or "prescription")
        pending_axes = pending_medication_conflict_axes(
            conn,
            person_id=person_id,
            medication_name=medication_name,
            medication_type=medication_type,
        )
        supplied_axes = frozenset(
            axis
            for axis, value in (("dose", med.get("dose")), ("frequency", med.get("frequency")))
            if medication_conflict_axis_value_is_stated(axis, value)
        )
        missing_axes = pending_axes - supplied_axes
        if missing_axes:
            missing_list = ", ".join(sorted(missing_axes))
            raise ReprocessError(
                "all pending medication conflict axes require explicit user values "
                f"before applying row-level authority; missing: {missing_list}"
            )
        if pending_axes and len(grouped_medications) != 1:
            raise ReprocessError(
                "a pending medication contradiction requires exactly one "
                "authoritative row for that medication"
            )
        if pending_axes:
            pending_updates.append(med)

    for med in pending_updates:
        record_medication_conflict_resolution_events(
            conn,
            person_id=person_id,
            medication_name=str(med.get("medication_name") or ""),
            medication_type=str(med.get("medication_type") or "prescription"),
            resolved_dose=med.get("dose"),
            resolved_frequency=med.get("frequency"),
            actor="user",
            reason=f"dated authoritative medication update on {date_str}",
        )

    existing = _query_user_update_medication_rows(conn, note_relative)
    existing_by_key: dict[str, dict[str, Any]] = {}
    for r in existing:
        key = _user_update_medication_key(r)
        existing_by_key[key] = r

    for med in medications:
        incoming_cui = str(med.get("rxnorm_cui") or "").strip()
        existing_row = existing_by_key.get(_user_update_medication_key(med))
        existing_cui = str(existing_row.get("rxnorm_cui") or "").strip() if existing_row else ""
        if not incoming_cui:
            med["rxnorm_cui"] = existing_cui or None
    fill_rxnorm_cuis(
        medications,
        load_rxnorm_index(_user_update_reference_root(vault_root, reference_root)),
    )

    updated = 0
    inserted = 0
    incoming_keys_by_name: dict[str, set[str]] = {}
    scheduled_names: set[str] = set()
    for med in medications:
        name_key = medication_name_key(med.get("medication_name"))
        if not name_key:
            continue
        incoming_keys_by_name.setdefault(name_key, set()).add(_user_update_medication_key(med))
        if _medication_period_is_dated(med):
            scheduled_names.add(name_key)
    for name_key, incoming_keys in incoming_keys_by_name.items():
        if len(incoming_keys) > 1:
            scheduled_names.add(name_key)

    for name_key in scheduled_names:
        incoming_keys = incoming_keys_by_name[name_key]
        for key, existing_row in list(existing_by_key.items()):
            if medication_name_key(existing_row.get("medication_name")) != name_key:
                continue
            if key in incoming_keys:
                continue
            _delete_user_update_medication_row(
                conn,
                note_relative,
                str(existing_row.get("medication_name") or ""),
                person_id,
                existing_row,
            )
            del existing_by_key[key]

    for med in medications:
        key = _user_update_medication_key(med)
        if key in existing_by_key:
            existing_row = existing_by_key[key]
            if _medication_update_changed(existing_row, med):
                db_name = existing_row.get("medication_name") or med.get("medication_name") or ""
                _update_user_update_medication_row(
                    conn, note_relative, db_name, med, person_id, existing_row
                )
                existing_row.update(med)
                updated += 1
            remove_redundant_lower_authority_medications(conn, existing_row)
            continue
        row_index = len(existing_by_key)
        row = _build_med_row_dict(med, person_id, note_relative, row_index)
        existing_by_key[key] = row
        upsert_medication(conn, row)
        remove_redundant_lower_authority_medications(conn, row)
        inserted += 1

    total_new = inserted + updated
    if total_new:
        log_audit_event(
            conn,
            event_type=AUDIT_USER_UPDATE_RECORDED,
            subject_type="medication",
            subject_id=person_id,
            source_path=note_relative,
            status=STATE_PROCESSED,
            message=(
                f"recorded {inserted} new + {updated} updated "
                f"user-update medication row(s) on {date_str}"
            ),
        )

    if refresh_reports:
        write_current_medications_report(vault_root, person_id, conn)
        write_medication_conflicts_report(conn, vault_root, person_id)
        refresh_medication_dependent_reports(conn, vault_root, person_id)
        refresh_fhir_dependent_export(conn, vault_root, person_id)

    return total_new


def _build_med_row_dict(
    med: dict[str, Any], person_id: str, note_relative: str, row_index: int
) -> dict[str, Any]:
    return {
        "person_id": person_id,
        "medication_name": med.get("medication_name", ""),
        "medication_type": med.get("medication_type", "prescription"),
        "rxnorm_cui": med.get("rxnorm_cui"),
        "dose": med.get("dose"),
        "frequency": med.get("frequency"),
        "start_date": med.get("start_date"),
        "end_date": med.get("end_date"),
        "status": med.get("status", "active"),
        "source_type": _USER_UPDATE_SOURCE_TYPE,
        "source_path": note_relative,
        "row_index": row_index,
    }


def _user_update_medication_key(med: dict[str, Any]) -> str:
    name_key = medication_name_key(med.get("medication_name"))
    if not _medication_period_is_dated(med):
        return name_key
    return "|".join(
        [
            name_key,
            str(med.get("start_date") or ""),
            str(med.get("end_date") or ""),
        ]
    )


def _medication_period_is_dated(med: dict[str, Any]) -> bool:
    return bool(med.get("start_date") or med.get("end_date"))


def _medication_update_changed(existing: dict[str, Any], incoming: dict[str, Any]) -> bool:
    fields = (
        "medication_name",
        "medication_type",
        "rxnorm_cui",
        "dose",
        "frequency",
        "status",
        "start_date",
        "end_date",
    )
    return any(
        str(existing.get(field) or "").strip() != str(incoming.get(field) or "").strip()
        for field in fields
    )


def _delete_user_update_medication_row(
    conn: sqlite3.Connection,
    source_path: str,
    med_name: str,
    person_id: str,
    med: dict[str, Any],
) -> None:
    conn.execute(
        """
        DELETE FROM medications
        WHERE source_path = ?
          AND source_type = ?
          AND person_id = ?
          AND medication_name = ?
          AND COALESCE(start_date, '') = ?
          AND COALESCE(end_date, '') = ?
        """,
        [
            source_path,
            _USER_UPDATE_SOURCE_TYPE,
            person_id,
            med_name,
            str(med.get("start_date") or ""),
            str(med.get("end_date") or ""),
        ],
    )


def _update_user_update_medication_row(
    conn: sqlite3.Connection,
    source_path: str,
    med_name: str,
    med: dict[str, Any],
    person_id: str,
    existing_row: dict[str, Any],
) -> None:
    updateable = [
        "medication_type",
        "dose",
        "frequency",
        "start_date",
        "end_date",
        "status",
        "rxnorm_cui",
    ]
    provided = [(c, med.get(c)) for c in updateable if c in med]
    if not provided:
        return
    set_clause = ", ".join(f"{c} = ?" for c, _ in provided)
    values = [v for _, v in provided]
    conn.execute(
        f"""
        UPDATE medications
        SET {set_clause}
        WHERE source_path = ?
          AND source_type = ?
          AND person_id = ?
          AND medication_name = ?
          AND COALESCE(start_date, '') = ?
          AND COALESCE(end_date, '') = ?
        """,
        values
        + [
            source_path,
            _USER_UPDATE_SOURCE_TYPE,
            person_id,
            med_name,
            str(existing_row.get("start_date") or ""),
            str(existing_row.get("end_date") or ""),
        ],
    )


def _query_user_update_medication_rows(
    conn: sqlite3.Connection,
    source_path: str,
) -> list[dict[str, Any]]:
    """Return existing user-update rows for *source_path* ordered by insertion order."""
    cursor = conn.execute(
        """
        SELECT person_id, medication_name, medication_type, rxnorm_cui, dose,
               frequency, start_date, end_date, status, source_path
        FROM medications
        WHERE source_path = ? AND source_type = 'user_update'
        ORDER BY rowid
        """,
        (source_path,),
    )
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row, strict=True)) for row in cursor.fetchall()]


# ---------------------------------------------------------------------------
# Lab user-updates
# ---------------------------------------------------------------------------


def record_user_update_lab_facts(
    person_id: str,
    date_str: str,
    lab_facts: list[dict[str, Any]],
    vault_root: Path,
    conn: sqlite3.Connection,
    *,
    refresh_reports: bool = True,
) -> int:
    """Persist user-authored lab observations on *date_str* for *person_id*.

    Each fact requires at minimum ``test_name`` and ``observed_at``.
    Optional: ``value``, ``unit``, ``reference_range_low``,
    ``reference_range_high``, ``loinc_code``.

    Same-date dedup: a fact with the same ``(test_name, observed_at)`` that
    already exists in the same-date update is skipped.
    """
    if not lab_facts:
        return 0
    ensure_person_record_scaffold(vault_root, person_id)
    note_relative = user_update_source_key(person_id, date_str, "labs")

    existing = _query_user_update_lab_rows(conn, note_relative, person_id)
    existing_keys = {
        (r["test_name"].strip().lower(), str(r.get("observed_at", ""))) for r in existing
    }

    inserted = 0
    for fact in lab_facts:
        dedup_key = (
            str(fact.get("test_name", "")).strip().lower(),
            str(fact.get("observed_at", date_str)),
        )
        if dedup_key in existing_keys:
            continue
        _insert_lab_row(conn, fact, person_id, note_relative)
        existing_keys.add(dedup_key)
        inserted += 1

    if inserted:
        log_audit_event(
            conn,
            event_type=AUDIT_USER_UPDATE_RECORDED,
            subject_type="lab",
            subject_id=person_id,
            source_path=note_relative,
            status=STATE_PROCESSED,
            message=f"recorded {inserted} user-update lab row(s) on {date_str}",
        )

    if inserted and refresh_reports:
        refresh_lab_dependent_reports(conn, vault_root, person_id)

    return inserted


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _insert_lab_row(
    conn: sqlite3.Connection,
    fact: dict[str, Any],
    person_id: str,
    source_path: str,
) -> None:
    row_id = str(uuid.uuid4())
    raw_value = fact.get("value")
    value = _to_float(raw_value)
    value_text = str(fact.get("value_text") or raw_value or "").strip()
    ref_low = _to_float(fact.get("reference_range_low"))
    ref_high = _to_float(fact.get("reference_range_high"))
    conn.execute(
        """
        INSERT INTO lab_results
          (id, person_id, loinc_code, test_name, value, value_text, unit,
           reference_range_low, reference_range_high, observed_at,
           source_type, source_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row_id,
            person_id,
            fact.get("loinc_code"),
            fact.get("test_name", ""),
            value,
            value_text or None,
            fact.get("unit"),
            ref_low,
            ref_high,
            fact.get("observed_at", date.today().isoformat()),
            _USER_UPDATE_SOURCE_TYPE,
            source_path,
        ),
    )


def _query_user_update_lab_rows(
    conn: sqlite3.Connection,
    source_path: str,
    person_id: str,
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """
        SELECT test_name, value, value_text, unit, reference_range_low, reference_range_high,
               observed_at, loinc_code
        FROM lab_results
        WHERE source_path = ? AND source_type = ? AND person_id = ?
        ORDER BY rowid
        """,
        (source_path, _USER_UPDATE_SOURCE_TYPE, person_id),
    )
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row, strict=True)) for row in cursor.fetchall()]


# ---------------------------------------------------------------------------
# History user-updates
# ---------------------------------------------------------------------------


def record_user_update_history_facts(
    person_id: str,
    date_str: str,
    history_facts: list[dict[str, Any]],
    vault_root: Path,
    conn: sqlite3.Connection,
    *,
    refresh_reports: bool = True,
) -> int:
    """Persist user-authored history facts on *date_str* for *person_id*.

    Each fact requires ``description``; optional: ``category``, ``date``,
    ``details``. A fact whose normalized description that date's update already
    holds is skipped. The facts are stored in ``user_history_updates`` and shown
    in ``medical-history-summary.md``.
    """
    if not history_facts:
        return 0
    ensure_person_record_scaffold(vault_root, person_id)
    inserted = add_user_history_updates(conn, person_id, date_str, history_facts)
    if inserted:
        log_audit_event(
            conn,
            event_type=AUDIT_USER_UPDATE_RECORDED,
            subject_type="history",
            subject_id=person_id,
            source_path=user_update_source_key(person_id, date_str, "history"),
            status=STATE_PROCESSED,
            message=f"recorded {inserted} user-update history fact(s) on {date_str}",
        )
        if refresh_reports:
            write_medical_history_summary_report(conn, vault_root, person_id)
    return inserted
