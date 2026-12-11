"""DB tables for history and vitals records, kept in step with their vault notes.

ADR-045 moves record facts into famed.db. Until the notes are retired, the notes
stay authoritative and these tables mirror them: each sync replaces a person's
rows with what that person's History and Vitals notes hold, so a sync is
idempotent and a deleted or edited note never leaves a stale row behind.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import yaml

_LOG = logging.getLogger(__name__)

RECORD_TABLE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS history_records (
    note_path TEXT PRIMARY KEY,
    person_id TEXT NOT NULL,
    record_type TEXT NOT NULL,
    event_date TEXT,
    title TEXT,
    provider TEXT,
    summary TEXT,
    source_path TEXT,
    source_file_name TEXT,
    verification_status TEXT,
    extraction_mode TEXT
)""",
    "CREATE INDEX IF NOT EXISTS idx_history_records_person ON history_records(person_id)",
    # `value` has no declared type so a fact keeps its number or text form.
    """CREATE TABLE IF NOT EXISTS history_facts (
    note_path TEXT NOT NULL REFERENCES history_records(note_path),
    fact_status TEXT NOT NULL CHECK (fact_status IN ('accepted', 'refuted')),
    ordinal INTEGER NOT NULL,
    description TEXT,
    category TEXT,
    icd_10_code TEXT,
    recorded_date TEXT,
    value,
    unit TEXT,
    confidence TEXT,
    extra_json TEXT,
    PRIMARY KEY (note_path, fact_status, ordinal)
) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS vitals (
    note_path TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    person_id TEXT NOT NULL,
    source_path TEXT,
    source_file_name TEXT,
    event_date TEXT,
    verification_status TEXT,
    vital_name TEXT NOT NULL,
    value TEXT,
    unit TEXT,
    reference_range_low TEXT,
    reference_range_high TEXT,
    observed_at TEXT,
    confidence TEXT,
    evidence_snippet TEXT,
    PRIMARY KEY (note_path, ordinal)
) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS idx_vitals_person ON vitals(person_id)",
)

_FACT_COLUMNS = ("description", "category", "icd_10_code", "recorded_date", "value", "unit")
_VITAL_COLUMNS = (
    "vital_name",
    "value",
    "unit",
    "reference_range_low",
    "reference_range_high",
    "observed_at",
    "confidence",
    "evidence_snippet",
)


def ensure_record_tables(conn: sqlite3.Connection) -> None:
    for statement in RECORD_TABLE_STATEMENTS:
        conn.execute(statement)


def _front_matter(text: str) -> dict[str, Any] | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    loaded = yaml.safe_load(text[3:end])  # a YAMLError is reported by the caller
    return loaded if isinstance(loaded, dict) else None


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _history_rows(
    note_path: str, person_id: str, text: str, fm: dict[str, Any]
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]]] | None:
    from famed.history_sync import _read_user_update_history_facts

    record_type = fm.get("record_type")
    if record_type == "history":
        groups = {
            "accepted": fm.get("accepted_facts") or [],
            "refuted": fm.get("refuted_facts") or [],
        }
    elif record_type == "user_update" and fm.get("category") == "history":
        groups = {"accepted": _read_user_update_history_facts(text), "refuted": []}
    else:
        return None
    record = (
        note_path,
        person_id,
        record_type,
        _text(fm.get("event_date") or fm.get("date")),
        _text(fm.get("title")),
        _text(fm.get("provider")),
        _text(fm.get("summary")),
        _text(fm.get("source_path") or fm.get("source_document")),
        _text(fm.get("source_file_name") or fm.get("source_document")),
        _text(fm.get("verification_status")),
        _text(fm.get("extraction_mode")),
    )
    facts: list[tuple[Any, ...]] = []
    for status, group in groups.items():
        for ordinal, fact in enumerate(group if isinstance(group, list) else []):
            if not isinstance(fact, dict):
                _LOG.warning("%s: skipped non-mapping %s fact %d", note_path, status, ordinal)
                continue
            extra = {
                key: value
                for key, value in fact.items()
                if key not in _FACT_COLUMNS and key != "confidence"
            }
            facts.append(
                (
                    note_path,
                    status,
                    ordinal,
                    _text(fact.get("description")),
                    _text(fact.get("category")),
                    _text(fact.get("icd_10_code")),
                    _text(fact.get("recorded_date")),
                    _fact_value(fact.get("value")),
                    _text(fact.get("unit")),
                    _text(fact.get("confidence")),
                    json.dumps(extra, sort_keys=True, default=str) if extra else None,
                )
            )
    return record, facts


def _fact_value(value: Any) -> Any:
    """Keep scalar values as typed; store anything else as JSON text."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, date):
        return value.isoformat()
    return json.dumps(value, sort_keys=True, default=str)


def _vital_table_rows(text: str) -> list[list[str | None]]:
    rows: list[list[str | None]] = []
    header: list[str] | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if header is not None:
                break
            continue
        placeholder = "\x00"
        cells = [
            cell.strip().replace(placeholder, "|")
            for cell in stripped.replace("\\|", placeholder).strip("|").split("|")
        ]
        if header is None:
            if cells and cells[0] == "vital_name":
                header = cells
            continue
        if set("".join(cells)) <= {"-", " "}:
            continue
        rows.append([cell or None for cell in cells])
    return rows


def _vital_rows(
    note_path: str, person_id: str, text: str, fm: dict[str, Any]
) -> list[tuple[Any, ...]]:
    if fm.get("record_type") != "vitals":
        return []
    meta = (
        person_id,
        _text(fm.get("source_path")),
        _text(fm.get("source_file_name")),
        _text(fm.get("event_date")),
        _text(fm.get("verification_status")),
    )
    rows: list[tuple[Any, ...]] = []
    width = len(_VITAL_COLUMNS)
    for ordinal, cells in enumerate(_vital_table_rows(text)):
        if not cells[0]:
            _LOG.warning("%s: skipped vitals row %d without a vital name", note_path, ordinal)
            continue
        rows.append((note_path, ordinal, *meta, *(cells + [None] * width)[:width]))
    return rows


def _read_note(path: Path, vault_root: Path) -> tuple[str, str, dict[str, Any]] | None:
    text = path.read_text(encoding="utf-8")
    try:
        fm = _front_matter(text)
    except yaml.YAMLError as exc:
        _LOG.warning("%s: skipped note with unreadable front matter: %s", path, exc)
        return None
    return (str(path.relative_to(vault_root)), text, fm) if fm is not None else None


def sync_person_record_tables(conn: sqlite3.Connection, vault_root: Path, person_id: str) -> None:
    """Replace a person's history and vitals rows with what their notes hold."""
    ensure_record_tables(conn)
    conn.execute("SAVEPOINT record_tables_sync")
    try:
        _replace_person_rows(conn, vault_root, person_id)
    except BaseException:
        conn.execute("ROLLBACK TO record_tables_sync")
        conn.execute("RELEASE record_tables_sync")
        raise
    conn.execute("RELEASE record_tables_sync")


def _replace_person_rows(conn: sqlite3.Connection, vault_root: Path, person_id: str) -> None:
    conn.execute(
        "DELETE FROM history_facts WHERE note_path IN "
        "(SELECT note_path FROM history_records WHERE person_id = ?)",
        (person_id,),
    )
    conn.execute("DELETE FROM history_records WHERE person_id = ?", (person_id,))
    conn.execute("DELETE FROM vitals WHERE person_id = ?", (person_id,))
    person_dir = vault_root / "Records" / person_id
    for path in sorted((person_dir / "History").glob("*.md")):
        note = _read_note(path, vault_root)
        parsed = _history_rows(note[0], person_id, note[1], note[2]) if note else None
        if parsed is None:
            continue
        record, facts = parsed
        conn.execute("INSERT INTO history_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", record)
        conn.executemany(
            "INSERT INTO history_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", facts
        )
    for path in sorted((person_dir / "Vitals").glob("*.md")):
        note = _read_note(path, vault_root)
        if note is None:
            continue
        conn.executemany(
            "INSERT INTO vitals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _vital_rows(note[0], person_id, note[1], note[2]),
        )


def sync_household_record_tables(conn: sqlite3.Connection, vault_root: Path) -> None:
    """Sync every person folder in the vault, dropping rows of removed people."""
    ensure_record_tables(conn)
    person_ids = sorted(path.name for path in (vault_root / "Records").glob("*") if path.is_dir())
    placeholders = ", ".join("?" for _ in person_ids) or "''"
    conn.execute(
        "DELETE FROM history_facts WHERE note_path IN (SELECT note_path FROM history_records "
        f"WHERE person_id NOT IN ({placeholders}))",
        person_ids,
    )
    conn.execute(f"DELETE FROM history_records WHERE person_id NOT IN ({placeholders})", person_ids)
    conn.execute(f"DELETE FROM vitals WHERE person_id NOT IN ({placeholders})", person_ids)
    for person_id in person_ids:
        sync_person_record_tables(conn, vault_root, person_id)
