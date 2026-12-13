from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from famed.record_tables import (
    load_history_facts,
    load_history_records,
    sync_household_record_tables,
    sync_person_record_tables,
)
from famed.user_facts import add_user_history_updates

_HISTORY_NOTE = """---
person_id: dummy_alice
record_type: history
source_file_name: summary.xml
source_path: data/processed/dummy_alice/History/2020-01-02-summary.xml
event_date: '2020-01-02'
title: Visit Summary
provider: null
summary: Visit Summary
verification_status: accepted
accepted_facts:
- description: Synthetic condition
  category: diagnosis
  icd_10_code: Z00.0
  recorded_date: '2020-01-02'
  value: null
  unit: null
  confidence: medium
- description: Weight
  category: vital_sign
  icd_10_code: null
  recorded_date: '2020-01-02'
  value: 70
  unit: kg
  confidence: high
  lot_number: L-1
refuted_facts:
- description: Refuted condition
  category: diagnosis
  icd_10_code: null
  recorded_date: '2020-01-02'
  value: null
  unit: null
  confidence: low
---

# History Review
"""

_USER_UPDATE_NOTE = """---
person_id: dummy_alice
record_type: user_update
category: history
date: '2021-03-04'
---

## History

| Description | Category | Date | Details |
| --- | --- | --- | --- |
| Synthetic surgery | procedure | 2021-03-04 |  |
"""


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    history = vault / "Records" / "dummy_alice" / "History"
    history.mkdir(parents=True)
    (history / "2020-01-02-summary-history-review.md").write_text(_HISTORY_NOTE)
    (history / "2021-03-04-history-update.md").write_text(_USER_UPDATE_NOTE)
    (history / "_index.md").write_text("---\nrecord_type: history_index\n---\n")
    return vault


def _snapshot(conn: sqlite3.Connection) -> tuple[list[tuple[object, ...]], ...]:
    return tuple(
        conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
        for table in ("history_records", "history_facts", "vitals")
    )


def test_sync_mirrors_history_notes_but_not_legacy_user_updates(
    tmp_path: Path,
) -> None:
    vault = _vault(tmp_path)
    conn = sqlite3.connect(":memory:")

    sync_person_record_tables(conn, vault, "dummy_alice")

    records = conn.execute(
        "SELECT record_type, event_date, title, verification_status FROM history_records "
        "ORDER BY note_path"
    ).fetchall()
    assert records == [("history", "2020-01-02", "Visit Summary", "accepted")]
    facts = conn.execute(
        "SELECT fact_status, description, icd_10_code, value, typeof(value), extra_json "
        "FROM history_facts ORDER BY note_path, fact_status, ordinal"
    ).fetchall()
    assert facts == [
        ("accepted", "Synthetic condition", "Z00.0", None, "null", None),
        ("accepted", "Weight", None, 70, "integer", json.dumps({"lot_number": "L-1"})),
        ("refuted", "Refuted condition", None, None, "null", None),
    ]


def test_sync_is_idempotent_and_follows_note_edits(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    conn = sqlite3.connect(":memory:")
    sync_person_record_tables(conn, vault, "dummy_alice")
    first = _snapshot(conn)

    sync_person_record_tables(conn, vault, "dummy_alice")
    assert _snapshot(conn) == first

    history = vault / "Records" / "dummy_alice" / "History"
    (history / "2021-03-04-history-update.md").unlink()
    sync_person_record_tables(conn, vault, "dummy_alice")

    assert conn.execute("SELECT COUNT(*) FROM history_records").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM history_facts").fetchone() == (3,)


def test_read_only_history_loads_a_legacy_mirror(tmp_path: Path) -> None:
    db_path = tmp_path / "records.db"
    conn = sqlite3.connect(db_path)
    sync_person_record_tables(conn, _vault(tmp_path), "dummy_alice")
    conn.execute("ALTER TABLE history_records DROP COLUMN excluded_low_confidence_count")
    conn.close()

    legacy = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        facts = load_history_facts(legacy, "dummy_alice")
        assert [fact["description"] for _, fact in facts] == ["Synthetic condition", "Weight"]
        (record,) = load_history_records(legacy, "dummy_alice")
        assert record["accepted_count"] == 2
        assert record["excluded_low_confidence_count"] is None
    finally:
        legacy.close()


def test_household_sync_drops_rows_of_removed_people_but_never_user_facts(
    tmp_path: Path,
) -> None:
    vault = _vault(tmp_path)
    conn = sqlite3.connect(":memory:")
    add_user_history_updates(conn, "dummy_alice", "2021-03-04", [{"description": "Synthetic"}])
    sync_household_record_tables(conn, vault)
    assert conn.execute("SELECT COUNT(*) FROM history_facts").fetchone() == (3,)

    (vault / "Records" / "dummy_alice").rename(tmp_path / "moved")
    sync_household_record_tables(conn, vault)

    assert _snapshot(conn) == ([], [], [])
    assert conn.execute("SELECT COUNT(*) FROM user_history_updates").fetchone() == (1,)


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


def test_history_sync_never_touches_db_authoritative_vitals(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    conn = _schema_conn()
    _store_vitals(conn, tmp_path, [{"vital_name": "pulse", "value": 70}])

    sync_person_record_tables(conn, vault, "dummy_alice")
    (vault / "Records" / "dummy_alice").rename(tmp_path / "moved")
    sync_household_record_tables(conn, vault)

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
    from famed.record_tables import ensure_record_tables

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
    from famed.record_tables import RecordTablesError, ensure_record_tables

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


def test_sync_keeps_odd_facts_and_logs_unreadable_notes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "vault"
    history = vault / "Records" / "dummy_alice" / "History"
    history.mkdir(parents=True)
    (history / "a.md").write_text(
        "---\nrecord_type: history\naccepted_facts:\n"
        "- category: other\n  value: [1, 2]\n- plain text fact\n---\n"
    )
    (history / "b.md").write_text("---\nrecord_type: history\ntitle: [unclosed\n---\n")
    conn = sqlite3.connect(":memory:")

    with caplog.at_level(logging.WARNING, logger="famed.record_tables"):
        sync_person_record_tables(conn, vault, "dummy_alice")

    assert conn.execute("SELECT description, value FROM history_facts").fetchall() == [
        (None, "[1, 2]")
    ]
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "non-mapping accepted fact 1" in messages
    assert "unreadable front matter" in messages


def test_failed_sync_keeps_the_person_previous_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from famed import record_tables

    vault = _vault(tmp_path)
    conn = sqlite3.connect(":memory:")
    sync_person_record_tables(conn, vault, "dummy_alice")
    before = _snapshot(conn)

    def fail(*_args: object) -> list[tuple[object, ...]]:
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(record_tables, "_history_rows", fail)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        sync_person_record_tables(conn, vault, "dummy_alice")

    assert _snapshot(conn) == before


def test_sync_skips_underscore_notes_and_reports_unreadable_ones(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    history = vault / "Records" / "dummy_alice" / "History"
    (history / "_template.md").write_text(
        "---\nperson_id: person_id\nrecord_type: history\nverification_status: needs_review\n---\n"
    )
    (history / "broken.md").write_text("no front matter\n")
    conn = sqlite3.connect(":memory:")

    unreadable = sync_person_record_tables(conn, vault, "dummy_alice")

    assert unreadable == [history / "broken.md"]
    assert [record["note_path"] for record in load_history_records(conn, "dummy_alice")] == [
        "Records/dummy_alice/History/2020-01-02-summary-history-review.md"
    ]
