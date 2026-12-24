"""DB tables for history and vitals records (ADR-045).

Both live only in famed.db. Vitals are keyed by retained source and row
position; the vital importer writes them directly. A History record is keyed
by its retained source and event date (empty when undated): the History writers
replace a record with its facts in one call, so a re-import never leaves a
stale fact behind. User-authored history facts are not stored here: they live
only in the ``famed.user_facts`` tables.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

RECORD_TABLE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS history_records (
    source_path TEXT NOT NULL,
    event_date TEXT NOT NULL,
    person_id TEXT NOT NULL,
    title TEXT,
    provider TEXT,
    summary TEXT,
    source_file_name TEXT,
    verification_status TEXT,
    extraction_mode TEXT,
    excluded_low_confidence_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source_path, event_date)
) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS idx_history_records_person ON history_records(person_id)",
    # `value` has no declared type so a fact keeps its number or text form.
    """CREATE TABLE IF NOT EXISTS history_facts (
    source_path TEXT NOT NULL,
    event_date TEXT NOT NULL,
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
    PRIMARY KEY (source_path, event_date, fact_status, ordinal),
    FOREIGN KEY (source_path, event_date) REFERENCES history_records(source_path, event_date)
) WITHOUT ROWID""",
    # Render-time navigation tags, one per distinct fact description (ADR-018).
    """CREATE TABLE IF NOT EXISTS history_fact_tags (
    description_key TEXT PRIMARY KEY,
    body_system TEXT NOT NULL,
    body_site TEXT,
    relevance TEXT NOT NULL CHECK (relevance IN ('clinical', 'administrative')),
    finding TEXT,
    medication TEXT,
    medication_action TEXT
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

HISTORY_RECORD_COLUMNS = (
    "source_path",
    "event_date",
    "person_id",
    "title",
    "provider",
    "summary",
    "source_file_name",
    "verification_status",
    "extraction_mode",
    "excluded_low_confidence_count",
)
_FACT_COLUMNS = ("description", "category", "icd_10_code", "recorded_date", "value", "unit")
_HISTORY_FACT_COLUMNS = (
    "source_path",
    "event_date",
    "fact_status",
    "ordinal",
    *_FACT_COLUMNS,
    "confidence",
    "extra_json",
)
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
    if "note_path" in _columns(conn, "vitals"):
        _rekey_note_mirrored_vitals(conn)
    if "note_path" in _columns(conn, "history_records"):
        _rekey_note_mirrored_history(conn)
    for statement in RECORD_TABLE_STATEMENTS:
        conn.execute(statement)
    tag_columns = _columns(conn, "history_fact_tags")
    for column in ("finding", "medication", "medication_action"):
        if column not in tag_columns:
            conn.execute(f"ALTER TABLE history_fact_tags ADD COLUMN {column} TEXT")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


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


def _rekey_note_mirrored_history(conn: sqlite3.Connection) -> None:
    """Re-key History rows mirrored from notes by retained source and event date.

    Rows mirrored from ``_``-prefixed notes (index, template) are not records
    and are dropped. A record without a source, or two records sharing a key,
    stops the change with nothing altered.
    """
    has_count = "excluded_low_confidence_count" in _columns(conn, "history_records")
    count = "COALESCE(excluded_low_confidence_count, 0)" if has_count else "0"
    keys: dict[str, tuple[str, str]] = {}
    seen: set[tuple[str, str]] = set()
    records: list[tuple[Any, ...]] = []
    for note_path, source_path, event_date, *rest in conn.execute(
        "SELECT note_path, source_path, event_date, person_id, title, provider, summary, "
        f"source_file_name, verification_status, extraction_mode, {count} "
        "FROM history_records ORDER BY note_path"
    ):
        if Path(note_path).name.startswith("_"):
            continue
        if not source_path:
            raise RecordTablesError(f"{note_path}: History record without a source_path")
        key = (source_path, _date_key(event_date))
        if key in seen:
            raise RecordTablesError(
                f"{note_path}: History records share source and date {key[0]} {key[1]!r}"
            )
        seen.add(key)
        keys[note_path] = key
        records.append((*key, *rest))
    facts = [
        (*keys[note_path], *rest)
        for note_path, *rest in conn.execute(
            "SELECT note_path, fact_status, ordinal, description, category, icd_10_code, "
            "recorded_date, value, unit, confidence, extra_json FROM history_facts"
        )
        if note_path in keys
    ]
    conn.execute("SAVEPOINT history_rekey")
    try:
        conn.execute("DROP INDEX IF EXISTS idx_history_records_person")
        conn.execute("DROP TABLE history_facts")
        conn.execute("DROP TABLE history_records")
        for statement in RECORD_TABLE_STATEMENTS:
            conn.execute(statement)
        _insert_history_rows(conn, records, facts)
    except BaseException:
        conn.execute("ROLLBACK TO history_rekey")
        conn.execute("RELEASE history_rekey")
        raise
    conn.execute("RELEASE history_rekey")


def _date_key(event_date: Any) -> str:
    return "" if event_date is None else str(event_date)


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _fact_value(value: Any) -> Any:
    """Keep scalar values as typed; store anything else as JSON text."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, date):
        return value.isoformat()
    return json.dumps(value, sort_keys=True, default=str)


def _fact_rows(
    key: tuple[str, str], status: str, facts: Sequence[Mapping[str, Any]]
) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for ordinal, fact in enumerate(facts):
        extra = {
            name: value
            for name, value in fact.items()
            if name not in _FACT_COLUMNS and name != "confidence"
        }
        rows.append(
            (
                *key,
                status,
                ordinal,
                *(_text(fact.get(name)) for name in _FACT_COLUMNS[:4]),
                _fact_value(fact.get("value")),
                _text(fact.get("unit")),
                _text(fact.get("confidence")),
                json.dumps(extra, sort_keys=True, default=str) if extra else None,
            )
        )
    return rows


def _insert_history_rows(
    conn: sqlite3.Connection,
    records: Iterable[tuple[Any, ...]],
    facts: Iterable[tuple[Any, ...]],
) -> None:
    conn.executemany(
        f"INSERT INTO history_records ({', '.join(HISTORY_RECORD_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in HISTORY_RECORD_COLUMNS)})",
        records,
    )
    conn.executemany(
        f"INSERT INTO history_facts ({', '.join(_HISTORY_FACT_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _HISTORY_FACT_COLUMNS)})",
        facts,
    )


def history_record_rows(
    record: Mapping[str, Any],
    accepted: Sequence[Mapping[str, Any]] = (),
    refuted: Sequence[Mapping[str, Any]] = (),
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]]]:
    """The ``history_records`` row and ``history_facts`` rows a record is stored as."""
    source_path = str(record.get("source_path") or "")
    if not source_path or not record.get("person_id"):
        raise RecordTablesError("a History record needs a source_path and a person_id")
    key = (source_path, _date_key(record.get("event_date")))
    row = (
        *key,
        str(record["person_id"]),
        *(_text(record.get(name)) for name in HISTORY_RECORD_COLUMNS[3:-1]),
        int(record.get("excluded_low_confidence_count") or 0),
    )
    return row, [*_fact_rows(key, "accepted", accepted), *_fact_rows(key, "refuted", refuted)]


def stored_history_record_rows(
    conn: sqlite3.Connection, source_path: str, event_date: Any
) -> tuple[tuple[Any, ...] | None, list[tuple[Any, ...]]]:
    """The stored rows of one History record, in ``history_record_rows`` form."""
    ensure_record_tables(conn)
    key = (source_path, _date_key(event_date))
    row = conn.execute(
        f"SELECT {', '.join(HISTORY_RECORD_COLUMNS)} FROM history_records "
        "WHERE source_path = ? AND event_date = ?",
        key,
    ).fetchone()
    facts = conn.execute(
        f"SELECT {', '.join(_HISTORY_FACT_COLUMNS)} FROM history_facts "
        "WHERE source_path = ? AND event_date = ? ORDER BY fact_status, ordinal",
        key,
    ).fetchall()
    return (tuple(row) if row else None), [tuple(fact) for fact in facts]


def delete_history_record(conn: sqlite3.Connection, source_path: str, event_date: Any) -> None:
    """Delete one History record and its facts."""
    ensure_record_tables(conn)
    key = (source_path, _date_key(event_date))
    conn.execute("DELETE FROM history_facts WHERE source_path = ? AND event_date = ?", key)
    conn.execute("DELETE FROM history_records WHERE source_path = ? AND event_date = ?", key)


def replace_history_record(
    conn: sqlite3.Connection,
    record: Mapping[str, Any],
    *,
    accepted: Sequence[Mapping[str, Any]] = (),
    refuted: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Write one History record with exactly these facts, replacing any stored ones.

    ``record`` holds ``HISTORY_RECORD_COLUMNS`` values; ``source_path`` and
    ``person_id`` are required, and an undated record has ``event_date`` None.
    Fields outside the fact columns are kept as JSON and returned as the fact
    held them.
    """
    row, facts = history_record_rows(record, accepted, refuted)
    delete_history_record(conn, row[0], row[1])
    _insert_history_rows(conn, [row], facts)


def _record_from_row(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    record = dict(zip(columns, row, strict=True))
    record["event_date"] = record["event_date"] or None
    return record


def load_history_facts(
    conn: sqlite3.Connection,
    person_id: str,
    *,
    status: str = "accepted",
    source_path: str | None = None,
    event_date: Any = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return ``(record, fact)`` pairs for one person's History facts.

    ``record`` is the ``history_records`` row plus the fact's ``ordinal``;
    ``fact`` is rebuilt as written (unset fields omitted). Ordered by event
    date (undated last), source, then fact order. ``source_path`` limits the
    result to one record, together with its ``event_date``.
    """
    ensure_record_tables(conn)
    query = (
        f"SELECT {', '.join(f'r.{name}' for name in HISTORY_RECORD_COLUMNS)}, f.ordinal, "
        "f.description, f.category, f.icd_10_code, f.recorded_date, f.value, f.unit, "
        "f.confidence, f.extra_json FROM history_records r "
        "JOIN history_facts f USING (source_path, event_date) "
        "WHERE r.person_id = ? AND f.fact_status = ?"
    )
    params: list[Any] = [person_id, status]
    if source_path is not None:
        query += " AND r.source_path = ? AND r.event_date = ?"
        params.extend([source_path, _date_key(event_date)])
    cursor = conn.execute(
        query + " ORDER BY r.event_date = '', r.event_date, r.source_path, f.ordinal", params
    )
    columns = [d[0] for d in cursor.description]
    record_columns = columns[: columns.index("description")]
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in cursor.fetchall():
        values = dict(zip(columns, row, strict=True))
        record = _record_from_row(record_columns, [values[name] for name in record_columns])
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
    """Return one person's History records, with ``accepted_count``, in fact order."""
    ensure_record_tables(conn)
    cursor = conn.execute(
        f"SELECT {', '.join(f'r.{name}' for name in HISTORY_RECORD_COLUMNS)}, "
        "(SELECT COUNT(*) FROM history_facts f WHERE f.source_path = r.source_path "
        "AND f.event_date = r.event_date AND f.fact_status = 'accepted') AS accepted_count "
        "FROM history_records r WHERE r.person_id = ? "
        "ORDER BY r.event_date = '', r.event_date, r.source_path",
        (person_id,),
    )
    columns = [d[0] for d in cursor.description]
    return [_record_from_row(columns, row) for row in cursor.fetchall()]


def load_history_record(
    conn: sqlite3.Connection, source_path: str, event_date: Any
) -> dict[str, Any] | None:
    """Return one History record with its ``accepted_facts`` and ``refuted_facts``."""
    ensure_record_tables(conn)
    cursor = conn.execute(
        f"SELECT {', '.join(HISTORY_RECORD_COLUMNS)} FROM history_records "
        "WHERE source_path = ? AND event_date = ?",
        (source_path, _date_key(event_date)),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    record = _record_from_row([d[0] for d in cursor.description], row)
    for status in ("accepted", "refuted"):
        record[f"{status}_facts"] = [
            fact
            for _, fact in load_history_facts(
                conn,
                str(record["person_id"]),
                status=status,
                source_path=source_path,
                event_date=event_date,
            )
        ]
    return record
