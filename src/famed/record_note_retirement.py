"""One-time removal of the Labs and Medications record notes (ADR-045).

Lab and medication facts live in famed.db; their vault notes were side output.
This migration checks every note before anything is deleted:

- A hand-written line under a lab note's ``## Notes`` moves into
  ``lab_source_remarks`` as a panel remark for that note's person and source.
  A hand-written line on a medication note stops the migration with nothing
  deleted.
- Each table row is matched against famed.db. Unmatched rows are recorded in
  the audit log and preserved in the backup for source-backed recovery.
- Legacy medication review placeholders are moved into History unchanged.

One audit event per note. After the transaction commits, the folders are
copied under the backup directory and deleted, and the person pages and lab
and medication reports are regenerated. Re-running it finds nothing to do.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from famed.dependent_reports import refresh_lab_dependent_reports
from famed.lab_sync import write_category_index_note
from famed.medication_sync import write_current_medications_report
from famed.person_sync import (
    PersonSyncError,
    category_placeholder_note_path,
    load_person_display_name,
    load_person_from_note,
    write_person_note_idempotent,
)
from famed.storage_contract import AUDIT_RECORD_NOTE_RETIRED, STATE_PROCESSED, log_audit_event
from famed.user_fact_migration import _split, _table_rows
from famed.user_facts import add_lab_source_remark

RETIRED_FOLDERS = ("Labs", "Medications")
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
    moved_placeholders: int = 0
    removed_files: list[Path] = field(default_factory=list)
    person_ids: set[str] = field(default_factory=set)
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


def _describe(row: dict[str, str]) -> str:
    return ", ".join(f"{name}={value}" for name, value in row.items() if value)


def _check_note(
    conn: sqlite3.Connection, relative: str, front_matter: dict[str, Any], body: str
) -> tuple[str, int, int]:
    """Return (person_id, unmatched row count, moved remark count) for one note."""
    person_id = str(front_matter.get("person_id") or "")
    record_type = front_matter.get("record_type")
    source_path = str(front_matter.get("source_path") or "")
    lines = _hand_written_lines(body)
    moved = 0
    if record_type == "lab_panel":
        moved = sum(add_lab_source_remark(conn, person_id, source_path, line) for line in lines)
        rows = _table_rows(body, "Results")
        unmatched = [r for r in rows if not _lab_row_in_db(conn, person_id, r)]
    elif record_type == "medication":
        if lines:
            raise RecordNoteRetirementError(
                f"{relative}: hand-written Notes lines on a medication note: " + "; ".join(lines)
            )
        rows = _table_rows(body, "Medications")
        superseded = front_matter.get("projection_role") == "superseded_evidence"
        unmatched = (
            [] if superseded else [r for r in rows if not _medication_row_in_db(conn, person_id, r)]
        )
    else:
        raise RecordNoteRetirementError(f"{relative}: unexpected record_type {record_type!r}")

    message = f"retired {relative} ({len(rows)} row(s))"
    if moved:
        message += f"; {moved} Notes line(s) moved to lab source remarks"
    if unmatched:
        message += f"; {len(unmatched)} row(s) only in this note: " + " | ".join(
            _describe(row) for row in unmatched
        )
    log_audit_event(
        conn,
        event_type=AUDIT_RECORD_NOTE_RETIRED,
        subject_type="lab_panel" if record_type == "lab_panel" else "medication",
        subject_id=person_id,
        source_path=source_path or relative,
        status=STATE_PROCESSED,
        message=message,
    )
    return person_id, len(unmatched), moved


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
    """Delete the Labs and Medications folders once every note is accounted for.

    All notes are checked before the transaction commits. Original folders
    are removed only once their backup and any History placeholders exist.
    """
    summary = RecordNoteRetirementSummary()
    folders = sorted(
        folder
        for name in RETIRED_FOLDERS
        for folder in (vault_root / "Records").glob(f"*/{name}")
        if folder.is_dir()
    )
    if not folders:
        return summary

    placeholders: dict[Path, Path] = {}
    conn.execute("SAVEPOINT record_note_retirement")
    try:
        for folder in folders:
            for path in sorted(folder.glob("*.md")):
                if path.name.startswith("_"):
                    continue
                relative = path.relative_to(vault_root).as_posix()
                parsed = _split(path.read_text(encoding="utf-8"))
                if parsed is None:
                    raise RecordNoteRetirementError(f"{relative}: no front matter")
                front_matter, body = parsed
                if (
                    folder.name == "Medications"
                    and front_matter.get("record_type") == "category_placeholder"
                ):
                    placeholders[path] = _medication_placeholder_destination(path, vault_root)
                    continue
                person_id, unmatched, moved = _check_note(conn, relative, front_matter, body)
                summary.notes += 1
                summary.unmatched_rows += unmatched
                summary.moved_remarks += moved
                summary.person_ids.add(person_id)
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
    for source, destination in placeholders.items():
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            destination.hardlink_to(source)
        except FileExistsError:
            _medication_placeholder_destination(source, vault_root)
    for history_dir in sorted({destination.parent for destination in placeholders.values()}):
        person_id = history_dir.parent.name
        write_category_index_note(
            history_dir,
            person_id,
            "History",
            display_name=load_person_display_name(vault_root, person_id),
        )
    summary.moved_placeholders = len(placeholders)
    for folder in folders:
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
                summary.removed_files.append(path)
        folder.rmdir()
    _refresh_navigation_and_reports(conn, vault_root, summary.person_ids)
    return summary


def _refresh_navigation_and_reports(
    conn: sqlite3.Connection, vault_root: Path, person_ids: set[str]
) -> None:
    for person_note in sorted((vault_root / "Persons").glob("*.md")):
        if person_note.name.startswith("_"):
            continue
        try:
            person: dict[str, Any] = load_person_from_note(person_note)
        except PersonSyncError:
            continue  # vault validation reports an invalid person note
        write_person_note_idempotent(person_note, person)
    for person_id in sorted(person_ids):
        refresh_lab_dependent_reports(conn, vault_root, person_id)
        write_current_medications_report(vault_root, person_id, conn)
    conn.commit()
