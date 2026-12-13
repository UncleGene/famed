"""DB tables for history and vitals records (ADR-045).

Vitals live only in famed.db, keyed by retained source and row position; the
vital importer writes them directly. History records still mirror the History
notes, which stay authoritative until ADR-045 moves their writes: each sync
replaces a person's history rows with what that person's History notes hold, so
a sync is idempotent and a deleted or edited note never leaves a stale row
behind. User-authored history facts are not mirrored: they live only in the
``famed.user_facts`` tables, which no sync touches.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable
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
    extraction_mode TEXT,
    excluded_low_confidence_count INTEGER NOT NULL DEFAULT 0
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
    source_path TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    person_id TEXT NOT NULL,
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
    PRIMARY KEY (source_path, ordinal)
) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS idx_vitals_person ON vitals(person_id)",
)

_FACT_COLUMNS = ("description", "category", "icd_10_code", "recorded_date", "value", "unit")
VITAL_COLUMNS = (
    "source_path",
    "ordinal",
    "person_id",
    "source_file_name",
    "event_date",
    "verification_status",
    "vital_name",
    "value",
    "unit",
    "reference_range_low",
    "reference_range_high",
    "observed_at",
    "confidence",
    "evidence_snippet",
)


class RecordTablesError(RuntimeError):
    """The record tables cannot be brought to the current schema safely."""


def ensure_record_tables(conn: sqlite3.Connection) -> None:
    if "note_path" in {row[1] for row in conn.execute("PRAGMA table_info(vitals)")}:
        _rekey_note_mirrored_vitals(conn)
    for statement in RECORD_TABLE_STATEMENTS:
        conn.execute(statement)


def replace_source_vitals(
    conn: sqlite3.Connection, source_path: str, rows: Iterable[tuple[Any, ...]]
) -> None:
    """Replace every vitals row of one retained source with ``rows`` (``VITAL_COLUMNS`` order)."""
    conn.execute("DELETE FROM vitals WHERE source_path = ?", (source_path,))
    conn.executemany(
        f"INSERT INTO vitals ({', '.join(VITAL_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in VITAL_COLUMNS)})",
        rows,
    )


def _rekey_note_mirrored_vitals(conn: sqlite3.Connection) -> None:
    """Re-key vitals mirrored from notes by source and row position, keeping every row."""
    columns = ", ".join(VITAL_COLUMNS)
    conn.execute("SAVEPOINT vitals_rekey")
    try:
        conn.execute("DROP INDEX IF EXISTS idx_vitals_person")
        conn.execute("ALTER TABLE vitals RENAME TO vitals_note_mirror")
        for statement in RECORD_TABLE_STATEMENTS:
            conn.execute(statement)
        conn.execute(f"INSERT INTO vitals ({columns}) SELECT {columns} FROM vitals_note_mirror")
        conn.execute("DROP TABLE vitals_note_mirror")
    except BaseException as error:
        conn.execute("ROLLBACK TO vitals_rekey")
        conn.execute("RELEASE vitals_rekey")
        if isinstance(error, sqlite3.IntegrityError):
            raise RecordTablesError(
                f"vitals rows cannot be keyed by source and row position: {error}"
            ) from error
        raise
    conn.execute("RELEASE vitals_rekey")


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
    note_path: str, person_id: str, fm: dict[str, Any]
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]]] | None:
    record_type = fm.get("record_type")
    if record_type != "history":
        return None
    groups = {
        "accepted": fm.get("accepted_facts") or [],
        "refuted": fm.get("refuted_facts") or [],
    }
    record = (
        note_path,
        person_id,
        record_type,
        _text(fm.get("event_date")),
        _text(fm.get("title")),
        _text(fm.get("provider")),
        _text(fm.get("summary")),
        _text(fm.get("source_path") or fm.get("source_document")),
        _text(fm.get("source_file_name") or fm.get("source_document")),
        _text(fm.get("verification_status")),
        _text(fm.get("extraction_mode")),
        int(fm.get("excluded_low_confidence_count") or 0),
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


def _read_note(path: Path, vault_root: Path) -> tuple[str, dict[str, Any]] | None:
    try:
        fm = _front_matter(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        _LOG.warning("%s: skipped note with unreadable front matter: %s", path, exc)
        return None
    return (str(path.relative_to(vault_root)), fm) if fm is not None else None


def sync_person_record_tables(
    conn: sqlite3.Connection, vault_root: Path, person_id: str
) -> list[Path]:
    """Replace a person's history rows with what their History notes hold.

    Notes whose names start with ``_`` (index, template) are not records.
    Returns the History notes skipped because their front matter is missing or
    unreadable, so a caller that must not miss a record can check them.
    """
    ensure_record_tables(conn)
    conn.execute("SAVEPOINT record_tables_sync")
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(history_records)")}
        if "excluded_low_confidence_count" not in columns:
            # A NULL count identifies a row mirrored before the warning was stored.
            conn.execute(
                "ALTER TABLE history_records ADD COLUMN excluded_low_confidence_count INTEGER"
            )
        unreadable = _replace_person_rows(conn, vault_root, person_id)
    except BaseException:
        conn.execute("ROLLBACK TO record_tables_sync")
        conn.execute("RELEASE record_tables_sync")
        raise
    conn.execute("RELEASE record_tables_sync")
    return unreadable


def _replace_person_rows(conn: sqlite3.Connection, vault_root: Path, person_id: str) -> list[Path]:
    conn.execute(
        "DELETE FROM history_facts WHERE note_path IN "
        "(SELECT note_path FROM history_records WHERE person_id = ?)",
        (person_id,),
    )
    conn.execute("DELETE FROM history_records WHERE person_id = ?", (person_id,))
    unreadable: list[Path] = []
    for path in sorted((vault_root / "Records" / person_id / "History").glob("*.md")):
        if path.name.startswith("_"):
            continue
        note = _read_note(path, vault_root)
        if note is None:
            unreadable.append(path)
            continue
        parsed = _history_rows(note[0], person_id, note[1])
        if parsed is None:
            continue
        record, facts = parsed
        conn.execute(
            "INSERT INTO history_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", record
        )
        conn.executemany(
            "INSERT INTO history_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", facts
        )
    return unreadable


def sync_household_record_tables(conn: sqlite3.Connection, vault_root: Path) -> None:
    """Sync every person folder in the vault, dropping history rows of removed people."""
    ensure_record_tables(conn)
    person_ids = sorted(path.name for path in (vault_root / "Records").glob("*") if path.is_dir())
    placeholders = ", ".join("?" for _ in person_ids) or "''"
    conn.execute(
        "DELETE FROM history_facts WHERE note_path IN (SELECT note_path FROM history_records "
        f"WHERE person_id NOT IN ({placeholders}))",
        person_ids,
    )
    conn.execute(f"DELETE FROM history_records WHERE person_id NOT IN ({placeholders})", person_ids)
    for person_id in person_ids:
        sync_person_record_tables(conn, vault_root, person_id)


def load_history_facts(
    conn: sqlite3.Connection, person_id: str, *, status: str = "accepted"
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return ``(record, fact)`` pairs for one person's mirrored History facts.

    ``record`` is the ``history_records`` row plus the fact's ``ordinal`` in its
    note; ``fact`` is rebuilt as the note held it (unset fields omitted).
    Ordered by note path, then fact order, like a sorted walk of the History
    folder (ADR-045).
    """
    ensure_record_tables(conn)
    cursor = conn.execute(
        "SELECT r.*, f.ordinal, f.description, f.category, f.icd_10_code, f.recorded_date, "
        "f.value, f.unit, f.confidence, f.extra_json FROM history_records r "
        "JOIN history_facts f USING (note_path) "
        "WHERE r.person_id = ? AND f.fact_status = ? ORDER BY r.note_path, f.ordinal",
        (person_id, status),
    )
    columns = [d[0] for d in cursor.description]
    record_columns = columns[: columns.index("description")]
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in cursor.fetchall():
        values = dict(zip(columns, row, strict=True))
        record = {name: values[name] for name in record_columns}
        fact = {
            name: values[name]
            for name in (*_FACT_COLUMNS, "confidence")
            if values[name] is not None
        }
        if values["extra_json"]:
            fact.update(json.loads(values["extra_json"]))
        pairs.append((record, fact))
    return pairs


def load_history_records(conn: sqlite3.Connection, person_id: str) -> list[dict[str, Any]]:
    """Return one person's mirrored History notes, with ``accepted_count``, by note path."""
    ensure_record_tables(conn)
    cursor = conn.execute(
        "SELECT r.*, (SELECT COUNT(*) FROM history_facts f WHERE f.note_path = r.note_path "
        "AND f.fact_status = 'accepted') AS accepted_count FROM history_records r "
        "WHERE r.person_id = ? ORDER BY r.note_path",
        (person_id,),
    )
    columns = [d[0] for d in cursor.description]
    records = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    for record in records:
        record.setdefault("excluded_low_confidence_count", None)
    return records
