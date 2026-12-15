"""Replay user-authored facts from the working famed.db into an isolated rebuild.

famed.db is the only store of user-authored facts (ADR-045): dated updates and
corrections as ``lab_results``/``medications`` rows, plus the ``famed.user_facts``
tables. After retained sources are replayed, this stage copies those facts from
the working DB, applies their effects (superseding exact lower-authority
medication copies, re-partitioning refuted history facts) and refreshes the
affected reports, as one atomic overlay.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from famed.dependent_reports import (
    refresh_fhir_dependent_export,
    refresh_lab_dependent_reports,
    refresh_medication_dependent_reports,
)
from famed.history_sync import (
    apply_history_refutations,
    write_medical_history_summary_report,
)
from famed.medication_sync import (
    medication_conflict_axis_value_is_stated,
    pending_medication_conflict_axes,
    record_medication_conflict_resolution_events,
    remove_redundant_lower_authority_medications,
    write_current_medications_report,
    write_medication_conflicts_report,
)
from famed.reprocess_sources import (
    ReprocessError,
    restore_person_vault_tree,
    snapshot_person_vault_tree,
)
from famed.storage_contract import (
    AUDIT_USER_FACT_CORRECTED,
    STATE_PROCESSED,
    log_audit_event,
)
from famed.user_facts import USER_FACT_TABLES, ensure_user_fact_tables


@dataclass(frozen=True)
class UserRow:
    category: str
    values: dict[str, Any]


@dataclass(frozen=True)
class AuthorityReplaySummary:
    update_rows: int
    correction_rows: int
    history_update_rows: int
    refutations: int
    affected_person_ids: tuple[str, ...]


_LAB_COLUMNS = (
    "id",
    "person_id",
    "loinc_code",
    "test_name",
    "value",
    "value_text",
    "unit",
    "reference_range_low",
    "reference_range_high",
    "observed_at",
    "source_type",
    "source_path",
    "created_at",
    "loinc_code_origin",
)
_MEDICATION_COLUMNS = (
    "id",
    "person_id",
    "rxnorm_cui",
    "medication_name",
    "dose",
    "frequency",
    "start_date",
    "end_date",
    "status",
    "source_path",
    "created_at",
    "medication_type",
    "source_type",
)
_TABLES = {
    "labs": ("lab_results", _LAB_COLUMNS),
    "medications": ("medications", _MEDICATION_COLUMNS),
}


def _read_source(source_db: Path) -> tuple[list[UserRow], dict[str, list[dict[str, Any]]]]:
    """Read user rows (updates before corrections) and the user-fact tables.

    Table rows are keyed by column name, so a source created before a column
    was added still copies into the current schema.
    """
    rows: list[UserRow] = []
    tables: dict[str, list[dict[str, Any]]] = {}
    try:
        with sqlite3.connect(f"file:{source_db}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            for category, (table, columns) in _TABLES.items():
                cursor = conn.execute(
                    f"SELECT {', '.join(columns)} FROM {table} "
                    "WHERE source_type IN ('user_update', 'user_correction') "
                    "ORDER BY source_type DESC, person_id, id"
                )
                rows.extend(UserRow(category, dict(row)) for row in cursor.fetchall())
            existing = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            for table in USER_FACT_TABLES:
                tables[table] = (
                    [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
                    if table in existing
                    else []
                )
    except sqlite3.Error as exc:
        raise ReprocessError(
            f"cannot read user-authored facts from source database: {exc}"
        ) from exc
    legacy = sorted(
        path for r in rows if (path := str(r.values["source_path"])).startswith("Records/")
    )
    if legacy:
        raise ReprocessError(
            "source database still cites legacy user-fact notes "
            f"({legacy[0]}); run scripts/setup.py on it to migrate them first"
        )
    rows.sort(key=lambda row: row.values["source_type"] != "user_update")
    return rows, tables


def _row_is_current(conn: sqlite3.Connection, row: UserRow) -> bool:
    table, columns = _TABLES[row.category]
    current = conn.execute(
        f"SELECT {', '.join(columns)} FROM {table} WHERE id = ?", (row.values["id"],)
    ).fetchone()
    return current == tuple(row.values[column] for column in columns)


def _upsert(conn: sqlite3.Connection, row: UserRow) -> None:
    table, columns = _TABLES[row.category]
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{column} = excluded.{column}" for column in columns if column != "id")
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        tuple(row.values[column] for column in columns),
    )


def _resolve_medication_contradiction(conn: sqlite3.Connection, medication: dict[str, Any]) -> None:
    """Record, as the live update did, that this row resolves a pending contradiction."""
    person_id = str(medication["person_id"])
    name = str(medication["medication_name"])
    medication_type = str(medication["medication_type"] or "prescription")
    pending = pending_medication_conflict_axes(
        conn, person_id=person_id, medication_name=name, medication_type=medication_type
    )
    stated = {
        axis
        for axis in ("dose", "frequency")
        if medication_conflict_axis_value_is_stated(axis, medication.get(axis))
    }
    if pending and pending <= stated:
        record_medication_conflict_resolution_events(
            conn,
            person_id=person_id,
            medication_name=name,
            medication_type=medication_type,
            resolved_dose=medication.get("dose"),
            resolved_frequency=medication.get("frequency"),
            actor="user",
            reason="dated authoritative medication update replayed during isolated rebuild",
        )


def replay_authority_overlays(
    *,
    source_db: Path,
    target_vault: Path,
    conn: sqlite3.Connection,
) -> AuthorityReplaySummary:
    """Copy every user-authored fact from *source_db* into the rebuild as one overlay."""
    rows, tables = _read_source(source_db)
    lab_person_ids = {str(r.values["person_id"]) for r in rows if r.category == "labs"}
    medication_person_ids = {
        str(r.values["person_id"]) for r in rows if r.category == "medications"
    }
    history_person_ids = {str(values["person_id"]) for values in tables["user_history_updates"]}
    refutation_person_ids = {str(values["person_id"]) for values in tables["history_refutations"]}
    # Lab source remarks render in lab-results.md, so their people refresh lab reports.
    lab_person_ids |= {str(values["person_id"]) for values in tables["lab_source_remarks"]}
    affected_person_ids = (
        lab_person_ids | medication_person_ids | history_person_ids | refutation_person_ids
    )
    snapshots = {
        person_id: snapshot_person_vault_tree(target_vault, person_id)
        for person_id in affected_person_ids
    }

    conn.execute("SAVEPOINT authority_overlay")
    try:
        ensure_user_fact_tables(conn)
        for row in rows:
            is_medication_update = (
                row.category == "medications" and row.values["source_type"] == "user_update"
            )
            changed = not _row_is_current(conn, row)
            if is_medication_update:
                _resolve_medication_contradiction(conn, row.values)
            _upsert(conn, row)
            if is_medication_update:
                remove_redundant_lower_authority_medications(conn, row.values)
            elif changed and row.values["source_type"] == "user_correction":
                log_audit_event(
                    conn,
                    event_type=AUDIT_USER_FACT_CORRECTED,
                    subject_type="lab_result" if row.category == "labs" else "medication",
                    subject_id=str(row.values["person_id"]),
                    source_path=row.values.get("source_path"),
                    status=STATE_PROCESSED,
                    message="active user correction replayed during isolated rebuild",
                )
        for table, table_rows in tables.items():
            if table_rows:
                columns = list(table_rows[0])
                conn.executemany(
                    f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _ in columns)})",
                    [tuple(row[column] for column in columns) for row in table_rows],
                )

        for person_id in sorted(refutation_person_ids):
            apply_history_refutations(conn, person_id)
        for person_id in sorted(lab_person_ids):
            refresh_lab_dependent_reports(conn, target_vault, person_id)
        for person_id in sorted(medication_person_ids):
            write_current_medications_report(target_vault, person_id, conn)
            write_medication_conflicts_report(conn, target_vault, person_id)
            refresh_medication_dependent_reports(conn, target_vault, person_id)
            if person_id not in lab_person_ids:
                refresh_fhir_dependent_export(conn, target_vault, person_id)
        for person_id in sorted(history_person_ids | refutation_person_ids):
            write_medical_history_summary_report(conn, target_vault, person_id)
    except Exception:
        conn.execute("ROLLBACK TO authority_overlay")
        conn.execute("RELEASE authority_overlay")
        for person_id, snapshot in snapshots.items():
            restore_person_vault_tree(target_vault, person_id, snapshot)
        raise
    conn.execute("RELEASE authority_overlay")
    conn.commit()
    return AuthorityReplaySummary(
        update_rows=sum(r.values["source_type"] == "user_update" for r in rows),
        correction_rows=sum(r.values["source_type"] == "user_correction" for r in rows),
        history_update_rows=len(tables["user_history_updates"]),
        refutations=len(tables["history_refutations"]),
        affected_person_ids=tuple(sorted(affected_person_ids)),
    )
