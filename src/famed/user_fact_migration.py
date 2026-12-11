"""One-time move of user-authored facts out of vault notes and retained snapshots.

Before ADR-045, dated user updates were written as vault notes plus a retained
copy under ``data/processed``, and history refutations as
``History/history-corrections.md``. This migration moves each into famed.db,
checks that the DB now holds exactly what the note says, records an audit event,
and only then deletes the note or copy. Re-running it finds nothing to do.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from famed.history_sync import refresh_history_category_index, write_medical_history_summary_report
from famed.lab_sync import write_category_index_note
from famed.person_sync import load_person_display_name
from famed.storage_contract import (
    AUDIT_USER_FACT_NOTE_MIGRATED,
    STATE_PROCESSED,
    log_audit_event,
)
from famed.user_facts import (
    USER_CORRECTION_SOURCE,
    add_history_refutation,
    add_user_history_updates,
    ensure_user_fact_tables,
    history_refutation_key,
    load_history_refutations,
    load_user_history_updates,
    user_update_source_key,
)

_CATEGORY_FOLDERS = {"medications": "Medications", "labs": "Labs", "history": "History"}
_MEDICATION_FIELDS = ("medication_name", "dose", "frequency", "start_date", "end_date", "status")
_LAB_FIELDS = ("test_name", "observed_at")


class UserFactMigrationError(RuntimeError):
    """A legacy note disagrees with famed.db; nothing was deleted."""


@dataclass
class UserFactMigrationSummary:
    rekeyed_rows: int = 0
    history_facts: int = 0
    refutations: int = 0
    removed_files: list[Path] = field(default_factory=list)
    person_ids: set[str] = field(default_factory=set)


def _split(text: str) -> tuple[dict[str, Any], str] | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    loaded = yaml.safe_load(text[3:end])
    return (loaded, text[end + 4 :]) if isinstance(loaded, dict) else None


def _table_rows(body: str, section: str) -> list[dict[str, str]]:
    """Rows of the first Markdown table under ``## <section>``, keyed by header."""
    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    in_section = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            if in_section:
                break
            in_section = stripped[3:].strip() == section
            continue
        if not in_section or not stripped.startswith("|"):
            continue
        escaped = stripped.strip("|").replace("\\|", "\0")
        cells = [cell.strip().replace("\0", "|") for cell in escaped.split("|")]
        if header is None:
            header = [cell.casefold() for cell in cells]
        elif not all(set(cell) <= {"-", ":", " "} for cell in cells):
            rows.append(dict(zip(header, cells, strict=False)))
    return rows


def _signature(row: dict[str, Any], fields: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(" ".join(str(row.get(name) or "").split()).casefold() for name in fields)


def _db_rows(
    conn: sqlite3.Connection, table: str, source_type: str, person_id: str, source_path: str
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        f"SELECT * FROM {table} WHERE source_type = ? AND person_id = ? AND source_path = ?",
        (source_type, person_id, source_path),
    )
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _check_rows(
    label: str,
    note_rows: list[dict[str, str]],
    db_rows: list[dict[str, Any]],
    fields: tuple[str, ...],
) -> None:
    if Counter(_signature(r, fields) for r in note_rows) != Counter(
        _signature(r, fields) for r in db_rows
    ):
        raise UserFactMigrationError(
            f"{label}: {len(note_rows)} note row(s) do not match {len(db_rows)} DB row(s)"
        )


def _audit(conn: sqlite3.Connection, person_id: str, path: str, message: str) -> None:
    log_audit_event(
        conn,
        event_type=AUDIT_USER_FACT_NOTE_MIGRATED,
        subject_type="user_fact",
        subject_id=person_id,
        source_path=path,
        status=STATE_PROCESSED,
        message=message,
    )


def _migrate_row_notes(
    conn: sqlite3.Connection, vault_root: Path, summary: UserFactMigrationSummary
) -> list[Path]:
    """Re-key lab/medication user rows that cite a vault note; return those notes."""
    notes: list[Path] = []
    for table, category, fields in (
        ("medications", "medications", _MEDICATION_FIELDS),
        ("lab_results", "labs", _LAB_FIELDS),
    ):
        cited = conn.execute(
            f"SELECT DISTINCT person_id, source_type, source_path FROM {table} "
            "WHERE source_type IN ('user_update', 'user_correction') "
            "AND source_path LIKE 'Records/%' ORDER BY 1, 3"
        ).fetchall()
        for person_id, source_type, source_path in cited:
            note = vault_root / source_path
            rows = _db_rows(conn, table, source_type, person_id, source_path)
            parsed = _split(note.read_text(encoding="utf-8")) if note.is_file() else None
            if parsed is not None and source_type == "user_update":
                section = "Medications" if category == "medications" else "Results"
                _check_rows(source_path, _table_rows(parsed[1], section), rows, fields)
            update_date = str(parsed[0].get("date") or "") if parsed else ""
            update_date = update_date or Path(source_path).name[:10]
            # A correction made in place on a dated update keeps that update's key, so
            # revoking it still restores the row rather than deleting it.
            is_update_note = re.fullmatch(
                rf"\d{{4}}-\d{{2}}-\d{{2}}-{re.escape(person_id)}-{category}\.md",
                Path(source_path).name,
            )
            new_key = (
                user_update_source_key(person_id, update_date, category)
                if source_type == "user_update" or is_update_note
                else USER_CORRECTION_SOURCE
            )
            conn.execute(
                f"UPDATE {table} SET source_path = ? "
                "WHERE source_type = ? AND person_id = ? AND source_path = ?",
                (new_key, source_type, person_id, source_path),
            )
            summary.rekeyed_rows += len(rows)
            summary.person_ids.add(person_id)
            _audit(
                conn,
                person_id,
                source_path,
                f"moved {len(rows)} {source_type} {category} row(s) to key {new_key}",
            )
            if note.is_file():
                notes.append(note)
    return notes


def _history_signatures(rows: list[dict[str, Any]]) -> Counter[tuple[str, ...]]:
    return Counter(_signature(r, ("description", "category", "date", "details")) for r in rows)


def _check_history(
    conn: sqlite3.Connection,
    label: str,
    person_id: str,
    update_date: str,
    note_rows: list[dict[str, Any]],
) -> None:
    """Every note row must be stored with the same description, category, date and details."""
    stored = [
        {**r, "date": r["recorded_date"]}
        for r in load_user_history_updates(conn, person_id)
        if r["update_date"] == update_date
    ]
    wanted = _history_signatures([r for r in note_rows if r.get("description")])
    if wanted - _history_signatures(stored):
        raise UserFactMigrationError(f"{label}: history facts did not all reach the DB")


def _is_user_update_note(fm: dict[str, Any], category: str) -> bool:
    if category == "history":
        return fm.get("record_type") == "user_update" and fm.get("category") == "history"
    if category == "labs":
        return fm.get("record_type") == "lab_panel" and fm.get("source_type") == "user_update"
    return False


def _migrate_person(
    conn: sqlite3.Connection,
    vault_root: Path,
    person_id: str,
    summary: UserFactMigrationSummary,
) -> list[Path]:
    """Move one person's history updates and refutations into the DB; return their notes."""
    notes: list[Path] = []
    history_dir = vault_root / "Records" / person_id / "History"
    corrections = history_dir / "history-corrections.md"
    if corrections.is_file():
        parsed = _split(corrections.read_text(encoding="utf-8"))
        refutations = parsed[0].get("refutations") if parsed else None
        if not parsed or parsed[0].get("record_type") != "history_correction":
            raise UserFactMigrationError(f"not a history correction note: {corrections}")
        items = [
            {key: str(value) for key, value in item.items() if value is not None}
            for item in (refutations if isinstance(refutations, list) else [])
            if isinstance(item, dict) and item.get("description") and item.get("recorded_date")
        ]
        for item in items:
            summary.refutations += add_history_refutation(conn, person_id, item)
        stored = {
            history_refutation_key(r["description"], r["recorded_date"])
            for r in load_history_refutations(conn, person_id)
        }
        if any(
            history_refutation_key(i["description"], i["recorded_date"]) not in stored
            for i in items
        ):
            raise UserFactMigrationError(f"{corrections}: refutations did not all reach the DB")
        _audit(
            conn,
            person_id,
            str(corrections.relative_to(vault_root)),
            f"moved {len(items)} history refutation(s)",
        )
        notes.append(corrections)

    for category in ("history", "labs"):
        folder = vault_root / "Records" / person_id / _CATEGORY_FOLDERS[category]
        for note in sorted(folder.glob(f"*-{person_id}-{category}.md")):
            parsed = _split(note.read_text(encoding="utf-8"))
            if parsed is None or not _is_user_update_note(parsed[0], category):
                continue
            if category == "labs":
                if _table_rows(parsed[1], "Results"):
                    continue  # rows the DB does not cite; leave for review
            else:
                facts = [
                    {
                        "description": row.get("description"),
                        "category": row.get("category"),
                        "date": row.get("date"),
                        "details": row.get("details"),
                    }
                    for row in _table_rows(parsed[1], "History")
                ]
                update_date = str(parsed[0].get("date") or note.name[:10])
                summary.history_facts += add_user_history_updates(
                    conn, person_id, update_date, facts
                )
                _check_history(conn, str(note), person_id, update_date, facts)
            _audit(
                conn,
                person_id,
                str(note.relative_to(vault_root)),
                f"retired {category} update note",
            )
            notes.append(note)
    if notes:
        summary.person_ids.add(person_id)
    return notes


def _retained_snapshots(conn: sqlite3.Connection, processed_root: Path) -> list[tuple[str, Path]]:
    """User-update copies under ``data/processed`` whose facts the DB already holds."""
    found: list[tuple[str, Path]] = []
    for category, folder in _CATEGORY_FOLDERS.items():
        for path in sorted(processed_root.glob(f"*/{folder}/*-{category}")):
            person_id = path.relative_to(processed_root).parts[0]
            if path.suffix or not path.name.endswith(f"-{person_id}-{category}"):
                continue
            parsed = _split(path.read_text(encoding="utf-8"))
            if parsed is None or str(parsed[0].get("person_id") or "") != person_id:
                continue
            update_date = path.name[:10]
            label = str(path.relative_to(processed_root))
            if category == "history":
                _check_history(
                    conn, label, person_id, update_date, _table_rows(parsed[1], "History")
                )
            else:
                table = "medications" if category == "medications" else "lab_results"
                section = "Medications" if category == "medications" else "Results"
                fields = _MEDICATION_FIELDS if category == "medications" else _LAB_FIELDS
                key = user_update_source_key(person_id, update_date, category)
                _check_rows(
                    label,
                    _table_rows(parsed[1], section),
                    _db_rows(conn, table, "user_update", person_id, key),
                    fields,
                )
            _audit(conn, person_id, f"data/processed/{label}", f"retired {category} update copy")
            found.append((person_id, path))
    return found


def migrate_legacy_user_fact_notes(
    conn: sqlite3.Connection, vault_root: Path, processed_root: Path
) -> UserFactMigrationSummary:
    """Move legacy user-fact notes and copies into famed.db, then delete them.

    All DB changes and checks run first; files are deleted only after the
    transaction commits. A disagreement raises ``UserFactMigrationError`` and
    leaves both the DB and every file untouched.
    """
    ensure_user_fact_tables(conn)
    summary = UserFactMigrationSummary()
    conn.execute("SAVEPOINT user_fact_migration")
    try:
        files = _migrate_row_notes(conn, vault_root, summary)
        records = vault_root / "Records"
        for person_dir in sorted(p for p in records.glob("*") if p.is_dir()):
            files.extend(_migrate_person(conn, vault_root, person_dir.name, summary))
        snapshots = _retained_snapshots(conn, processed_root) if processed_root.is_dir() else []
        files.extend(path for _, path in snapshots)
        summary.person_ids.update(person_id for person_id, _ in snapshots)
    except BaseException:
        conn.execute("ROLLBACK TO user_fact_migration")
        conn.execute("RELEASE user_fact_migration")
        raise
    conn.execute("RELEASE user_fact_migration")
    conn.commit()

    for path in dict.fromkeys(files):
        path.unlink(missing_ok=True)
        summary.removed_files.append(path)
    for person_id in sorted(summary.person_ids):
        display_name = load_person_display_name(vault_root, person_id)
        for folder, label in (("Medications", None), ("Labs", "lab")):
            directory = vault_root / "Records" / person_id / folder
            if directory.is_dir():
                write_category_index_note(
                    directory, person_id, folder, note_label=label, display_name=display_name
                )
        if (vault_root / "Records" / person_id / "History").is_dir():
            refresh_history_category_index(vault_root, person_id)
        write_medical_history_summary_report(conn, vault_root, person_id)
    conn.commit()
    return summary
