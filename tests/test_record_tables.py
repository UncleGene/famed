from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from famed.record_tables import (
    RecordTablesError,
    delete_history_record,
    ensure_record_tables,
    load_history_facts,
    load_history_record,
    load_history_records,
    replace_history_record,
)

_SOURCE = "data/processed/dummy_alice/History/2020-01-02-summary.xml"
_RECORD: dict[str, Any] = {
    "source_path": _SOURCE,
    "event_date": "2020-01-02",
    "person_id": "dummy_alice",
    "title": "Visit Summary",
    "summary": "Visit Summary",
    "source_file_name": "summary.xml",
    "verification_status": "accepted",
}
_ACCEPTED: list[dict[str, Any]] = [
    {
        "description": "Synthetic condition",
        "category": "diagnosis",
        "icd_10_code": "Z00.0",
        "recorded_date": "2020-01-02",
        "value": None,
        "unit": None,
        "confidence": "medium",
    },
    {
        "description": "Weight",
        "category": "vital_sign",
        "recorded_date": "2020-01-02",
        "value": 70,
        "unit": "kg",
        "confidence": "high",
        "lot_number": "L-1",
    },
]
_REFUTED: list[dict[str, Any]] = [
    {"description": "Refuted condition", "category": "diagnosis", "recorded_date": "2020-01-02"}
]


def _snapshot(conn: sqlite3.Connection) -> tuple[list[tuple[object, ...]], ...]:
    return tuple(
        conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
        for table in ("history_records", "history_facts", "vitals")
    )


def test_history_record_round_trips_typed_values_and_extra_fields() -> None:
    conn = sqlite3.connect(":memory:")

    replace_history_record(conn, _RECORD, accepted=_ACCEPTED, refuted=_REFUTED)

    facts = conn.execute(
        "SELECT fact_status, description, icd_10_code, value, typeof(value), extra_json "
        "FROM history_facts ORDER BY fact_status, ordinal"
    ).fetchall()
    assert facts == [
        ("accepted", "Synthetic condition", "Z00.0", None, "null", None),
        ("accepted", "Weight", None, 70, "integer", json.dumps({"lot_number": "L-1"})),
        ("refuted", "Refuted condition", None, None, "null", None),
    ]
    record = load_history_record(conn, _SOURCE, "2020-01-02")
    assert record is not None
    assert record["title"] == "Visit Summary"
    assert record["accepted_facts"][1] == {
        "description": "Weight",
        "category": "vital_sign",
        "recorded_date": "2020-01-02",
        "value": 70,
        "unit": "kg",
        "confidence": "high",
        "lot_number": "L-1",
    }
    assert [fact["description"] for fact in record["refuted_facts"]] == ["Refuted condition"]
    (summary,) = load_history_records(conn, "dummy_alice")
    assert summary["accepted_count"] == 2
    assert summary["excluded_low_confidence_count"] == 0


def test_replacing_a_record_is_idempotent_and_drops_stale_facts() -> None:
    conn = sqlite3.connect(":memory:")
    replace_history_record(conn, _RECORD, accepted=_ACCEPTED, refuted=_REFUTED)
    first = _snapshot(conn)

    replace_history_record(conn, _RECORD, accepted=_ACCEPTED, refuted=_REFUTED)
    assert _snapshot(conn) == first

    replace_history_record(conn, _RECORD, accepted=_ACCEPTED[:1])
    assert conn.execute("SELECT COUNT(*) FROM history_records").fetchone() == (1,)
    assert conn.execute("SELECT description FROM history_facts").fetchall() == [
        ("Synthetic condition",)
    ]

    delete_history_record(conn, _SOURCE, "2020-01-02")
    assert _snapshot(conn) == ([], [], [])


def test_undated_records_are_keyed_apart_and_listed_last() -> None:
    conn = sqlite3.connect(":memory:")
    undated = {**_RECORD, "source_path": "data/processed/dummy_alice/History/a.pdf"}
    replace_history_record(conn, {**undated, "event_date": None}, accepted=_ACCEPTED[:1])
    replace_history_record(conn, {**undated, "event_date": "2019-01-01"}, accepted=_ACCEPTED[:1])
    replace_history_record(conn, _RECORD, accepted=_ACCEPTED[:1])

    records = load_history_records(conn, "dummy_alice")

    assert [(r["source_path"][-5:], r["event_date"]) for r in records] == [
        ("a.pdf", "2019-01-01"),
        ("y.xml", "2020-01-02"),
        ("a.pdf", None),
    ]
    assert load_history_record(conn, undated["source_path"], None) is not None


def test_a_record_needs_a_source_and_a_person() -> None:
    conn = sqlite3.connect(":memory:")
    for missing in ("source_path", "person_id"):
        with pytest.raises(RecordTablesError, match="source_path and a person_id"):
            replace_history_record(conn, {**_RECORD, missing: None})


def test_history_loads_from_a_read_only_database(tmp_path: Path) -> None:
    db_path = tmp_path / "records.db"
    conn = sqlite3.connect(db_path)
    replace_history_record(conn, _RECORD, accepted=_ACCEPTED)
    conn.commit()
    conn.close()

    read_only = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        facts = load_history_facts(read_only, "dummy_alice")
        assert [fact["description"] for _, fact in facts] == ["Synthetic condition", "Weight"]
    finally:
        read_only.close()


_NOTE_MIRROR_HISTORY = (
    """CREATE TABLE history_records (
    note_path TEXT PRIMARY KEY, person_id TEXT NOT NULL, record_type TEXT NOT NULL,
    event_date TEXT, title TEXT, provider TEXT, summary TEXT, source_path TEXT,
    source_file_name TEXT, verification_status TEXT, extraction_mode TEXT,
    excluded_low_confidence_count INTEGER)""",
    "CREATE INDEX idx_history_records_person ON history_records(person_id)",
    """CREATE TABLE history_facts (
    note_path TEXT NOT NULL, fact_status TEXT NOT NULL, ordinal INTEGER NOT NULL,
    description TEXT, category TEXT, icd_10_code TEXT, recorded_date TEXT, value,
    unit TEXT, confidence TEXT, extra_json TEXT,
    PRIMARY KEY (note_path, fact_status, ordinal)) WITHOUT ROWID""",
)


def _note_mirror(rows: list[tuple[str, str | None, str | None]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    for statement in _NOTE_MIRROR_HISTORY:
        conn.execute(statement)
    for note_path, source_path, event_date in rows:
        conn.execute(
            "INSERT INTO history_records VALUES (?, 'dummy_alice', 'history', ?, 'Visit', "
            "NULL, NULL, ?, 'v.xml', 'accepted', NULL, NULL)",
            (note_path, event_date, source_path),
        )
        conn.execute(
            "INSERT INTO history_facts VALUES (?, 'accepted', 0, 'Synthetic', 'diagnosis', "
            "NULL, NULL, 70, NULL, 'high', NULL)",
            (note_path,),
        )
    return conn


def test_note_mirrored_history_is_rekeyed_by_source_and_date() -> None:
    conn = _note_mirror(
        [
            ("Records/dummy_alice/History/a.md", _SOURCE, "2020-01-02"),
            ("Records/dummy_alice/History/b.md", _SOURCE, None),
            ("Records/_person_id/History/_template.md", None, "YYYY-MM-DD"),
        ]
    )

    ensure_record_tables(conn)
    ensure_record_tables(conn)

    assert conn.execute(
        "SELECT source_path, event_date, title, excluded_low_confidence_count "
        "FROM history_records ORDER BY event_date"
    ).fetchall() == [(_SOURCE, "", "Visit", 0), (_SOURCE, "2020-01-02", "Visit", 0)]
    assert conn.execute(
        "SELECT event_date, description, value FROM history_facts ORDER BY event_date"
    ).fetchall() == [("", "Synthetic", 70), ("2020-01-02", "Synthetic", 70)]
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE tbl_name = 'history_records' AND type = 'index' "
        "AND sql IS NOT NULL"
    ).fetchall() == [("idx_history_records_person",)]


@pytest.mark.parametrize(
    ("second", "message"),
    [((_SOURCE, "2020-01-02"), "share source and date"), ((None, "2020-01-03"), "source_path")],
)
def test_history_rekey_fails_closed_without_a_unique_source_key(
    second: tuple[str | None, str], message: str
) -> None:
    conn = _note_mirror(
        [("Records/dummy_alice/History/a.md", _SOURCE, "2020-01-02"), ("Records/b.md", *second)]
    )

    with pytest.raises(RecordTablesError, match=message):
        ensure_record_tables(conn)

    assert conn.execute("SELECT COUNT(*) FROM history_records").fetchone() == (2,)
    assert "note_path" in {row[1] for row in conn.execute("PRAGMA table_info(history_facts)")}


def _store_vitals(conn: sqlite3.Connection, tmp_path: Path, rows: list[dict[str, Any]]) -> None:
    from famed.vital_sync import persist_vital_rows

    persist_vital_rows(
        conn=conn,
        person_id="dummy_alice",
        source_file=tmp_path / "vitals.xml",
        processed_source_path=_VITALS_SOURCE,
        checksum="0" * 64,
        source_type="vitals",
        rows=[{"person_id": "dummy_alice", **row} for row in rows],
        document_date="2020-01-02",
    )


_VITALS_SOURCE = "data/processed/dummy_alice/Vitals/2020-01-02-vitals.xml"


def _schema_conn() -> sqlite3.Connection:
    from famed.setup import SCHEMA_SQL

    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    return conn


def test_vital_import_writes_db_rows_only_and_replaces_them_on_reimport(tmp_path: Path) -> None:
    conn = _schema_conn()
    pulse = {
        "vital_name": "pulse",
        "value": 70,
        "unit": "/min",
        "observed_at": "2020-01-02T10:00:00",
        "confidence": 1.0,
        "evidence_snippet": "Heart rate:\n70",
    }
    _store_vitals(conn, tmp_path, [pulse, {"vital_name": "weight", "value": 70.5, "unit": "kg"}])

    assert conn.execute("SELECT * FROM vitals ORDER BY ordinal").fetchall() == [
        (
            _VITALS_SOURCE,
            0,
            "dummy_alice",
            "vitals.xml",
            "2020-01-02",
            "needs_review",
            "pulse",
            "70",
            "/min",
            None,
            None,
            "2020-01-02T10:00:00",
            "1.0",
            "Heart rate: 70",
        ),
        (
            _VITALS_SOURCE,
            1,
            "dummy_alice",
            "vitals.xml",
            "2020-01-02",
            "needs_review",
            "weight",
            "70.5",
            "kg",
            None,
            None,
            None,
            None,
            None,
        ),
    ]
    assert list(tmp_path.iterdir()) == []

    _store_vitals(conn, tmp_path, [pulse])
    assert conn.execute("SELECT ordinal, vital_name FROM vitals").fetchall() == [(0, "pulse")]


def test_history_writes_never_touch_db_authoritative_vitals(tmp_path: Path) -> None:
    conn = _schema_conn()
    _store_vitals(conn, tmp_path, [{"vital_name": "pulse", "value": 70}])

    replace_history_record(conn, _RECORD, accepted=_ACCEPTED)
    delete_history_record(conn, _SOURCE, "2020-01-02")

    assert conn.execute("SELECT vital_name FROM vitals").fetchall() == [("pulse",)]


_NOTE_MIRROR_VITALS = """CREATE TABLE vitals (
    note_path TEXT NOT NULL, ordinal INTEGER NOT NULL, person_id TEXT NOT NULL,
    source_path TEXT, source_file_name TEXT, event_date TEXT, verification_status TEXT,
    vital_name TEXT NOT NULL, value TEXT, unit TEXT, reference_range_low TEXT,
    reference_range_high TEXT, observed_at TEXT, confidence TEXT, evidence_snippet TEXT,
    PRIMARY KEY (note_path, ordinal)
) WITHOUT ROWID"""


def _note_mirror_row(note_path: str, source_path: str | None) -> tuple[object, ...]:
    return (note_path, 0, "dummy_alice", source_path, "v.xml", "2020-01-02", "needs_review")


def test_note_mirrored_vitals_are_rekeyed_by_source_without_losing_rows() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(_NOTE_MIRROR_VITALS)
    conn.execute("CREATE INDEX idx_vitals_person ON vitals(person_id)")
    conn.execute(
        "INSERT INTO vitals VALUES (?, ?, ?, ?, ?, ?, ?, 'pulse', '70', '/min', "
        "NULL, NULL, NULL, NULL, NULL)",
        _note_mirror_row("Records/dummy_alice/Vitals/a.md", _VITALS_SOURCE),
    )

    ensure_record_tables(conn)
    ensure_record_tables(conn)

    assert [row[1] for row in conn.execute("PRAGMA table_info(vitals)")][:2] == [
        "source_path",
        "ordinal",
    ]
    assert conn.execute(
        "SELECT source_path, ordinal, vital_name, value FROM vitals"
    ).fetchall() == [(_VITALS_SOURCE, 0, "pulse", "70")]
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE tbl_name = 'vitals' AND type = 'index' "
        "AND sql IS NOT NULL"
    ).fetchall() == [("idx_vitals_person",)]


@pytest.mark.parametrize("second_source", [_VITALS_SOURCE, None])
def test_vitals_rekey_fails_closed_without_a_unique_source_key(second_source: str | None) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(_NOTE_MIRROR_VITALS)
    for note, source in (("a.md", _VITALS_SOURCE), ("b.md", second_source)):
        conn.execute(
            "INSERT INTO vitals VALUES (?, ?, ?, ?, ?, ?, ?, 'pulse', '70', NULL, "
            "NULL, NULL, NULL, NULL, NULL)",
            _note_mirror_row(note, source),
        )

    with pytest.raises(RecordTablesError, match="source and row position"):
        ensure_record_tables(conn)

    assert conn.execute("SELECT COUNT(*) FROM vitals").fetchone() == (2,)
    assert "note_path" in {row[1] for row in conn.execute("PRAGMA table_info(vitals)")}
