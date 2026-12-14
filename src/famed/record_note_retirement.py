"""One-time removal of the Labs, Medications, Vitals, Immunizations and History record
notes (ADR-045).

Lab, medication and immunization facts live in famed.db; their vault notes were
side output. Vitals and History notes were authoritative and famed.db mirrored
them. This migration checks every note before anything is deleted:

- A hand-written line under a lab note's ``## Notes`` moves into
  ``lab_source_remarks`` as a panel remark for that note's person and source.
  A hand-written line on a medication note stops the migration with nothing
  deleted.
- Each table row is matched against famed.db. Unmatched rows are recorded in
  the audit log and preserved in the backup for source-backed recovery. An
  immunization row matches the stored event it would be merged into on import
  when the statuses agree; a merged event keeps one name for all its sources.
- A vitals note wins over its stored rows: rows famed.db lacks or holds
  differently are written from the note, and each replaced stored row is
  recorded in the audit log.
- A History note likewise wins over its stored record, keyed by retained
  source and event date. Body text the note writers did not generate (such as
  a legacy ``## History`` table) is recorded in the audit log. A History note
  without a source, filed under another person's folder, or sharing its key
  with another note stops the migration.
- Legacy medication review placeholders are moved into History unchanged.

One audit event per note. After the transaction commits, the folders are
copied under the backup directory, the Labs, Medications, Vitals and
Immunizations folders and the History record notes are deleted (History keeps
its index and review placeholders), and the person pages and record reports
are regenerated.
Re-running it finds nothing to do.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from famed.dependent_reports import (
    refresh_history_dependent_reports,
    refresh_lab_dependent_reports,
)
from famed.history_sync import write_medical_history_summary_report
from famed.immunization_sync import (
    immunization_event_key,
    immunization_row_id,
    normalize_vaccine_name,
)
from famed.lab_sync import write_category_index_note
from famed.medication_sync import write_current_medications_report
from famed.person_sync import (
    PersonSyncError,
    category_placeholder_note_path,
    load_person_display_name,
    load_person_from_note,
    write_person_note_idempotent,
)
from famed.record_tables import (
    VITAL_COLUMNS,
    ensure_record_tables,
    history_record_rows,
    replace_history_record,
    replace_source_vitals,
    stored_history_record_rows,
)
from famed.storage_contract import AUDIT_RECORD_NOTE_RETIRED, STATE_PROCESSED, log_audit_event
from famed.user_fact_migration import _split, _table_rows
from famed.user_facts import add_lab_source_remark

RETIRED_FOLDERS = ("Labs", "Medications", "Vitals", "Immunizations")
HISTORY_TEMPLATE = Path("Records/_person_id/History/_template.md")
# History note body sections the note writers generated from front matter or the source.
_GENERATED_HISTORY_SECTIONS = frozenset(
    {
        "Source Patient",
        "Narrative Sections",
        "Extracted Text",
        "Candidate Facts",
        "Review",
        "Accepted Structured Facts",
        "Refuted by User",
    }
)
# Vitals note table headers, in famed.db column order after the note metadata.
_VITAL_NOTE_HEADERS = (
    "vital_name",
    "value",
    "unit",
    "ref_low",
    "ref_high",
    "observed_at",
    "confidence",
    "evidence",
)
# Generated ``## Notes`` lines (note writers and the old vault templates).
_GENERATED_NOTE_LINES = (
    "Source file:",
    "Edit table values directly if corrections are needed before syncing.",
    "Add interpretation notes or context for this import.",
    "Include indication, side effects, and updates.",
)


class RecordNoteRetirementError(RuntimeError):
    """The migration cannot safely retire a note."""


@dataclass
class RecordNoteRetirementSummary:
    notes: int = 0
    unmatched_rows: int = 0
    moved_remarks: int = 0
    moved_vital_rows: int = 0
    moved_placeholders: int = 0
    moved_history_records: int = 0
    removed_files: list[Path] = field(default_factory=list)
    person_ids: set[str] = field(default_factory=set)
    history_person_ids: set[str] = field(default_factory=set)
    backup: Path | None = None


def _hand_written_lines(body: str) -> list[str]:
    if "\n## Notes" not in f"\n{body}":
        return []
    section = f"\n{body}".split("\n## Notes", 1)[1]
    lines = []
    for line in section.splitlines():
        text = line.strip().removeprefix("- ").strip()
        if text and not text.startswith(_GENERATED_NOTE_LINES):
            lines.append(" ".join(text.split()))
    return lines


def _number(value: str) -> float | None:
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None


def _lab_row_in_db(conn: sqlite3.Connection, person_id: str, row: dict[str, str]) -> bool:
    value = row.get("value", "").strip()
    if not value:
        return True  # a blank row records no reading
    observed = row.get("observed_at", "")[:10]
    return bool(
        conn.execute(
            "SELECT 1 FROM lab_results WHERE person_id = ? AND test_name = ? COLLATE NOCASE "
            "AND abs(julianday(substr(observed_at, 1, 10)) - julianday(?)) <= 1 "
            "AND COALESCE(unit, '') = ? "
            "AND ((NULLIF(value_text, '') IS NULL AND value = ?) OR value_text = ?) "
            "AND (? = '' OR reference_range_low = ?) "
            "AND (? = '' OR reference_range_high = ?) LIMIT 1",
            (
                person_id,
                row.get("test_name", ""),
                observed,
                row.get("unit", ""),
                _number(value),
                value,
                row.get("reference_range_low", ""),
                _number(row.get("reference_range_low", "")),
                row.get("reference_range_high", ""),
                _number(row.get("reference_range_high", "")),
            ),
        ).fetchone()
    )


def _medication_row_in_db(conn: sqlite3.Connection, person_id: str, row: dict[str, str]) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM medications WHERE person_id = ? AND medication_name = ? COLLATE NOCASE "
            "AND medication_type = ? AND status = ? "
            "AND COALESCE(dose, '') = ? AND COALESCE(frequency, '') = ? "
            "AND COALESCE(start_date, '') = ? AND COALESCE(end_date, '') = ? LIMIT 1",
            (
                person_id,
                row.get("medication_name", ""),
                row.get("medication_type", "prescription"),
                row.get("status", ""),
                row.get("dose", ""),
                row.get("frequency", ""),
                row.get("start_date", ""),
                row.get("end_date", ""),
            ),
        ).fetchone()
    )


def _immunization_row_in_db(
    conn: sqlite3.Connection, person_id: str, source_path: str, row_index: int, row: dict[str, str]
) -> bool:
    event_id = immunization_row_id(
        immunization_event_key(
            person_id=person_id,
            vaccine_name=normalize_vaccine_name(row.get("vaccine_name")) or "",
            cvx_code=row.get("cvx_code"),
            administered_date=row.get("administered_date"),
            lot_number=row.get("lot_number"),
            source_path=source_path,
            row_index=row_index,
        )
    )
    status = (row.get("status") or "completed").strip().casefold()
    return bool(
        conn.execute(
            "SELECT 1 FROM immunizations WHERE id = ? AND person_id = ? AND status = ?",
            (event_id, person_id, status),
        ).fetchone()
    )


def _describe(row: dict[str, str]) -> str:
    return ", ".join(f"{name}={value}" for name, value in row.items() if value)


def _check_vitals_note(
    conn: sqlite3.Connection,
    relative: str,
    person_id: str,
    front_matter: dict[str, Any],
    note_rows: list[dict[str, str]],
) -> tuple[int, list[str]]:
    """Write a vitals note's rows into famed.db where they differ from the stored rows.

    The note was the authority, so it wins: a source with no stored rows gets the
    note's rows, and a source whose stored rows differ (an edited value or status,
    or a row deleted to reject it) has them replaced. Returns (rows written,
    descriptions of the stored rows replaced). Rows are compared by position; a
    row without a vital name keeps its position but holds no reading.
    """
    source_path = str(front_matter.get("source_path") or "")
    if not source_path:
        raise RecordNoteRetirementError(f"{relative}: vitals note without source_path")
    folder_person = Path(relative).parts[1]
    if person_id != folder_person:
        raise RecordNoteRetirementError(
            f"{relative}: vitals note person_id {person_id!r} does not match its folder"
        )
    meta = tuple(
        None if front_matter.get(key) is None else str(front_matter[key])
        for key in ("source_file_name", "event_date", "verification_status")
    )
    expected = {
        ordinal: (source_path, ordinal, person_id, *meta)
        + tuple(row.get(header) or None for header in _VITAL_NOTE_HEADERS)
        for ordinal, row in enumerate(note_rows)
        if row.get("vital_name")
    }
    columns = ", ".join(VITAL_COLUMNS)
    stored = {
        row[1]: row
        for row in conn.execute(
            f"SELECT {columns} FROM vitals WHERE source_path = ?", (source_path,)
        )
    }
    if stored == expected:
        return 0, []
    replaced = [
        _describe(
            dict(zip(VITAL_COLUMNS[1:2] + VITAL_COLUMNS[5:], (row[1], *row[5:]), strict=True))
        )
        for ordinal, row in sorted(stored.items())
        if expected.get(ordinal) != row
    ]
    replace_source_vitals(conn, source_path, expected.values())
    return len(expected), replaced


def _history_note_extra_lines(body: str) -> list[str]:
    """Lines under ``##`` sections the History note writers did not generate."""
    lines: list[str] = []
    keep = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            keep = stripped[3:].strip() not in _GENERATED_HISTORY_SECTIONS
            continue
        if keep and stripped and not set(stripped) <= {"|", "-", ":", " "}:
            lines.append(" ".join(stripped.split()))
    return lines


def _check_history_note(
    conn: sqlite3.Connection,
    relative: str,
    front_matter: dict[str, Any],
    seen: dict[tuple[str, str], str],
) -> tuple[int, list[str], list[str]]:
    """Write a History note's record into famed.db where it differs from the stored one.

    Returns (facts written, stored rows replaced, unusable fact entries).
    """
    person_id = str(front_matter.get("person_id") or "")
    if person_id != Path(relative).parts[1]:
        raise RecordNoteRetirementError(
            f"{relative}: History note person_id {person_id!r} does not match its folder"
        )
    source_path = str(front_matter.get("source_path") or front_matter.get("source_document") or "")
    if not source_path:
        raise RecordNoteRetirementError(f"{relative}: History note without source_path")
    event_date = front_matter.get("event_date")
    key = (source_path, "" if event_date is None else str(event_date))
    if key in seen:
        raise RecordNoteRetirementError(
            f"{relative}: same source and date as {seen[key]}: {source_path} {key[1]!r}"
        )
    seen[key] = relative
    record = {
        "source_path": source_path,
        "event_date": event_date,
        "person_id": person_id,
        "title": front_matter.get("title"),
        "provider": front_matter.get("provider"),
        "summary": front_matter.get("summary"),
        "source_file_name": front_matter.get("source_file_name")
        or front_matter.get("source_document"),
        "verification_status": front_matter.get("verification_status"),
        "extraction_mode": front_matter.get("extraction_mode"),
        "excluded_low_confidence_count": front_matter.get("excluded_low_confidence_count"),
    }
    facts: dict[str, list[dict[str, Any]]] = {}
    unusable: list[str] = []
    for status in ("accepted", "refuted"):
        entries = front_matter.get(f"{status}_facts") or []
        facts[status] = [entry for entry in entries if isinstance(entry, dict)]
        unusable.extend(
            f"{status} fact {entry!r}" for entry in entries if not isinstance(entry, dict)
        )
    expected = history_record_rows(record, facts["accepted"], facts["refuted"])
    stored = stored_history_record_rows(conn, source_path, event_date)
    if stored == expected:
        return 0, [], unusable
    replaced = [] if stored[0] is None else [repr(stored[0])]
    replaced.extend(repr(row) for row in stored[1] if row not in expected[1])
    replace_history_record(conn, record, accepted=facts["accepted"], refuted=facts["refuted"])
    return len(expected[1]), replaced, unusable


def _check_note(
    conn: sqlite3.Connection,
    summary: RecordNoteRetirementSummary,
    relative: str,
    front_matter: dict[str, Any],
    body: str,
    history_keys: dict[tuple[str, str], str],
) -> None:
    """Account for one note's rows in famed.db and record one audit event for it."""
    person_id = str(front_matter.get("person_id") or "")
    record_type = front_matter.get("record_type")
    source_path = str(front_matter.get("source_path") or "")
    lines = _hand_written_lines(body)
    moved = moved_vitals = 0
    descriptions: list[str] = []
    replaced: list[str] = []
    message_extra = ""
    if record_type == "lab_panel":
        moved = sum(add_lab_source_remark(conn, person_id, source_path, line) for line in lines)
        rows = _table_rows(body, "Results")
        descriptions = [_describe(r) for r in rows if not _lab_row_in_db(conn, person_id, r)]
    elif record_type == "medication":
        if lines:
            raise RecordNoteRetirementError(
                f"{relative}: hand-written Notes lines on a medication note: " + "; ".join(lines)
            )
        rows = _table_rows(body, "Medications")
        if front_matter.get("projection_role") != "superseded_evidence":
            descriptions = [
                _describe(r) for r in rows if not _medication_row_in_db(conn, person_id, r)
            ]
    elif record_type == "immunization":
        rows = _table_rows(body, "Immunization Records")
        descriptions = [
            _describe(r)
            for index, r in enumerate(rows, start=1)
            if not _immunization_row_in_db(conn, person_id, source_path, index, r)
        ]
    elif record_type == "vitals":
        rows = _table_rows(body, "Candidate Vital Signs")
        moved_vitals, replaced = _check_vitals_note(conn, relative, person_id, front_matter, rows)
    elif record_type == "history":
        moved_history, replaced, unusable = _check_history_note(
            conn, relative, front_matter, history_keys
        )
        rows = front_matter.get("accepted_facts") or []
        descriptions = [*unusable, *_history_note_extra_lines(body)]
        if moved_history:
            summary.moved_history_records += 1
            message_extra = f"; {moved_history} fact row(s) written to famed.db from this note"
        summary.history_person_ids.add(person_id)
    else:
        raise RecordNoteRetirementError(f"{relative}: unexpected record_type {record_type!r}")

    message = f"retired {relative} ({len(rows)} row(s))"
    if moved:
        message += f"; {moved} Notes line(s) moved to lab source remarks"
    if moved_vitals:
        message += f"; {moved_vitals} row(s) written to famed.db from this note"
    message += message_extra
    if replaced:
        message += f"; {len(replaced)} stored row(s) replaced: " + " | ".join(replaced)
    if descriptions:
        message += f"; {len(descriptions)} row(s) only in this note: " + " | ".join(descriptions)
    log_audit_event(
        conn,
        event_type=AUDIT_RECORD_NOTE_RETIRED,
        subject_type=str(record_type),
        subject_id=person_id,
        source_path=source_path or relative,
        status=STATE_PROCESSED,
        message=message,
    )
    summary.notes += 1
    summary.unmatched_rows += len(descriptions)
    summary.moved_remarks += moved
    summary.moved_vital_rows += moved_vitals
    if record_type not in {"vitals", "history"}:
        summary.person_ids.add(person_id)


def _medication_placeholder_destination(path: Path, vault_root: Path) -> Path:
    destination = category_placeholder_note_path(
        path.parent.parent, "Medications", path.stem.removesuffix("-placeholder")
    )
    if destination.is_symlink() or (
        destination.exists()
        and (not destination.is_file() or destination.read_bytes() != path.read_bytes())
    ):
        raise RecordNoteRetirementError(
            f"{path.relative_to(vault_root)}: a different History placeholder exists at "
            f"{destination.relative_to(vault_root)}"
        )
    return destination


def retire_record_notes(
    conn: sqlite3.Connection, vault_root: Path, backup_dir: Path
) -> RecordNoteRetirementSummary:
    """Delete the record notes once every note is accounted for in famed.db.

    Removes the Labs, Medications, Vitals and Immunizations folders and the
    History record notes. All notes are checked before the transaction commits.
    Files are removed only once their backup and any History placeholders exist.
    """
    summary = RecordNoteRetirementSummary()
    records_root = vault_root / "Records"
    folders = sorted(
        folder
        for name in RETIRED_FOLDERS
        for folder in records_root.glob(f"*/{name}")
        if folder.is_dir()
    )
    history_notes = sorted(
        path
        for path in records_root.glob("*/History/*.md")
        if not path.name.startswith("_") and not path.parts[-3].startswith("_")
    )
    template = vault_root / HISTORY_TEMPLATE
    if not folders and not history_notes and not template.is_file():
        return summary

    placeholders: dict[Path, Path] = {}
    retired_history: list[Path] = []
    history_keys: dict[tuple[str, str], str] = {}
    ensure_record_tables(conn)
    conn.execute("SAVEPOINT record_note_retirement")
    try:
        for path in [*(p for f in folders for p in sorted(f.glob("*.md"))), *history_notes]:
            if path.name.startswith("_"):
                continue
            relative = path.relative_to(vault_root).as_posix()
            parsed = _split(path.read_text(encoding="utf-8"))
            if parsed is None:
                raise RecordNoteRetirementError(f"{relative}: no front matter")
            front_matter, body = parsed
            if front_matter.get("record_type") == "category_placeholder":
                if path.parent.name == "Medications":
                    placeholders[path] = _medication_placeholder_destination(path, vault_root)
                continue  # a History placeholder stays where it is
            _check_note(conn, summary, relative, front_matter, body, history_keys)
            if path.parent.name == "History":
                retired_history.append(path)
    except BaseException:
        conn.execute("ROLLBACK TO record_note_retirement")
        conn.execute("RELEASE record_note_retirement")
        raise
    conn.execute("RELEASE record_note_retirement")
    conn.commit()

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    summary.backup = backup_dir / f"retired-record-notes-{stamp}"
    for folder in folders:
        shutil.copytree(folder, summary.backup / folder.relative_to(vault_root))
    retired_files = [*retired_history, *([template] if template.is_file() else [])]
    for path in retired_files:
        destination = summary.backup / path.relative_to(vault_root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
    for source, destination in placeholders.items():
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            destination.hardlink_to(source)
        except FileExistsError:
            _medication_placeholder_destination(source, vault_root)
    summary.moved_placeholders = len(placeholders)
    for folder in folders:
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
                summary.removed_files.append(path)
        folder.rmdir()
    for path in retired_files:
        path.unlink()
        summary.removed_files.append(path)
    history_dirs = {destination.parent for destination in placeholders.values()}
    history_dirs.update(path.parent for path in retired_history)
    for history_dir in sorted(history_dirs):
        person_id = history_dir.parent.name
        write_category_index_note(
            history_dir,
            person_id,
            "History",
            display_name=load_person_display_name(vault_root, person_id),
        )
    _refresh_navigation_and_reports(
        conn, vault_root, summary.person_ids, summary.history_person_ids
    )
    return summary


def _refresh_navigation_and_reports(
    conn: sqlite3.Connection,
    vault_root: Path,
    person_ids: set[str],
    history_person_ids: set[str],
) -> None:
    for person_note in sorted((vault_root / "Persons").glob("*.md")):
        if person_note.name.startswith("_"):
            continue
        try:
            person: dict[str, Any] = load_person_from_note(person_note)
        except PersonSyncError:
            continue  # vault validation reports an invalid person note
        write_person_note_idempotent(person_note, person)
    for person_id in sorted(person_ids | history_person_ids):
        refresh_lab_dependent_reports(conn, vault_root, person_id)
        write_current_medications_report(vault_root, person_id, conn)
    for person_id in sorted(history_person_ids):
        write_medical_history_summary_report(conn, vault_root, person_id)
        refresh_history_dependent_reports(conn, vault_root, person_id)
    conn.commit()
