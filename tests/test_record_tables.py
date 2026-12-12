from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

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

_VITALS_NOTE = """---
person_id: dummy_alice
record_type: vitals
source_file_name: vitals.xml
source_path: data/processed/dummy_alice/Vitals/2020-01-02-vitals.xml
event_date: '2020-01-02'
verification_status: needs_review
---

# Vital Signs Review

## Candidate Vital Signs

| vital_name | value | unit | ref_low | ref_high | observed_at | confidence | evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| pulse | 70 | /min |  |  | 2020-01-02T10:00:00 | 1.0 | Heart rate: 70 \\| resting |

## Review
"""


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    history = vault / "Records" / "dummy_alice" / "History"
    vitals = vault / "Records" / "dummy_alice" / "Vitals"
    history.mkdir(parents=True)
    vitals.mkdir(parents=True)
    (history / "2020-01-02-summary-history-review.md").write_text(_HISTORY_NOTE)
    (history / "2021-03-04-history-update.md").write_text(_USER_UPDATE_NOTE)
    (history / "_index.md").write_text("---\nrecord_type: history_index\n---\n")
    (vitals / "2020-01-02-vitals-review.md").write_text(_VITALS_NOTE)
    return vault


def _snapshot(conn: sqlite3.Connection) -> tuple[list[tuple[object, ...]], ...]:
    return tuple(
        conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
        for table in ("history_records", "history_facts", "vitals")
    )


def test_sync_mirrors_history_and_vitals_notes_but_not_legacy_user_updates(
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
    assert conn.execute(
        "SELECT vital_name, value, unit, reference_range_low, observed_at, evidence_snippet, "
        "verification_status FROM vitals"
    ).fetchall() == [
        (
            "pulse",
            "70",
            "/min",
            None,
            "2020-01-02T10:00:00",
            "Heart rate: 70 | resting",
            "needs_review",
        )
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
    (vault / "Records" / "dummy_alice" / "Vitals" / "2020-01-02-vitals-review.md").unlink()
    sync_person_record_tables(conn, vault, "dummy_alice")

    assert conn.execute("SELECT COUNT(*) FROM history_records").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM history_facts").fetchone() == (3,)
    assert conn.execute("SELECT COUNT(*) FROM vitals").fetchone() == (0,)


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


def test_vital_import_writes_db_rows(tmp_path: Path) -> None:
    from famed.setup import SCHEMA_SQL
    from famed.vital_sync import persist_vital_rows

    vault = tmp_path / "vault"
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    persist_vital_rows(
        conn=conn,
        vault_root=vault,
        person_id="dummy_alice",
        source_file=tmp_path / "vitals.xml",
        processed_source_path="data/processed/dummy_alice/Vitals/2020-01-02-vitals.xml",
        checksum="0" * 64,
        source_type="vitals",
        rows=[
            {
                "person_id": "dummy_alice",
                "vital_name": "pulse",
                "value": 70,
                "unit": "/min",
                "observed_at": "2020-01-02T10:00:00",
                "confidence": 1.0,
            }
        ],
        document_date="2020-01-02",
    )

    assert conn.execute("SELECT person_id, vital_name, value FROM vitals").fetchall() == [
        ("dummy_alice", "pulse", "70")
    ]


def test_sync_keeps_odd_facts_and_logs_unreadable_notes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "vault"
    history = vault / "Records" / "dummy_alice" / "History"
    vitals = vault / "Records" / "dummy_alice" / "Vitals"
    history.mkdir(parents=True)
    vitals.mkdir(parents=True)
    (history / "a.md").write_text(
        "---\nrecord_type: history\naccepted_facts:\n"
        "- category: other\n  value: [1, 2]\n- plain text fact\n---\n"
    )
    (history / "b.md").write_text("---\nrecord_type: history\ntitle: [unclosed\n---\n")
    (vitals / "c.md").write_text(
        "---\nrecord_type: vitals\n---\n\n| vital_name | value |\n| --- | --- |\n"
        "| pulse | 70 |\n|  | 5 |\n"
    )
    conn = sqlite3.connect(":memory:")

    with caplog.at_level(logging.WARNING, logger="famed.record_tables"):
        sync_person_record_tables(conn, vault, "dummy_alice")

    assert conn.execute("SELECT description, value FROM history_facts").fetchall() == [
        (None, "[1, 2]")
    ]
    assert conn.execute("SELECT vital_name, value, unit FROM vitals").fetchall() == [
        ("pulse", "70", None)
    ]
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "non-mapping accepted fact 1" in messages
    assert "unreadable front matter" in messages
    assert "without a vital name" in messages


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

    monkeypatch.setattr(record_tables, "_vital_rows", fail)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        sync_person_record_tables(conn, vault, "dummy_alice")

    assert _snapshot(conn) == before
