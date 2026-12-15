from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed.authority_replay import replay_authority_overlays
from famed.medication_sync import upsert_medication
from famed.record_tables import load_history_record, replace_history_record
from famed.reprocess_sources import ReprocessError
from famed.setup import initialize_database
from famed.user_facts import add_history_refutation, user_update_source_key
from famed.user_update_sync import (
    record_user_update_history_facts,
    record_user_update_lab_facts,
    record_user_update_medications,
)

PERSON = "dummy_person"
MED_KEY = user_update_source_key(PERSON, "2099-01-01", "medications")


def _write_person(vault_root: Path, person_id: str = PERSON) -> None:
    person_path = vault_root / "Persons" / f"{person_id}.md"
    person_path.parent.mkdir(parents=True, exist_ok=True)
    person_path.write_text(
        "---\n"
        f"person_id: {person_id}\n"
        "record_type: person\n"
        "display_name: Dummy Person\n"
        "relationships: []\n"
        "---\n",
        encoding="utf-8",
    )


def _database(path: Path) -> Path:
    initialize_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO persons (id, display_name) VALUES (?, ?)", (PERSON, "Dummy"))
    return path


def _disable_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "refresh_lab_dependent_reports",
        "write_current_medications_report",
        "write_medication_conflicts_report",
        "refresh_medication_dependent_reports",
        "refresh_fhir_dependent_export",
        "write_medical_history_summary_report",
    ):
        monkeypatch.setattr(f"famed.authority_replay.{name}", lambda *_args: None)


def _medication(**values: object) -> dict[str, object]:
    return {
        "person_id": PERSON,
        "medication_type": "prescription",
        "rxnorm_cui": None,
        "dose": None,
        "frequency": None,
        "start_date": None,
        "end_date": None,
        "status": "active",
        "row_index": 0,
        **values,
    }


def _source_with_user_facts(tmp_path: Path) -> Path:
    """A working DB holding one fact of every user-authored kind plus one import."""
    vault = tmp_path / "source-vault"
    _write_person(vault)
    source_db = _database(tmp_path / "source.db")
    with sqlite3.connect(source_db) as conn:
        record_user_update_medications(
            PERSON,
            "2099-01-01",
            [{"medication_name": "Synthetic Medicine", "dose": "10 mg", "frequency": "daily"}],
            vault,
            conn,
            refresh_reports=False,
        )
        record_user_update_lab_facts(
            PERSON,
            "2099-01-01",
            [{"test_name": "Synthetic Analyte", "observed_at": "2099-01-01", "value": 5}],
            vault,
            conn,
            refresh_reports=False,
        )
        record_user_update_history_facts(
            PERSON,
            "2099-01-01",
            [{"description": "Synthetic history fact", "category": "finding"}],
            vault,
            conn,
            refresh_reports=False,
        )
        add_history_refutation(
            conn,
            PERSON,
            {"description": "Synthetic condition", "recorded_date": "2099-02-01", "reason": "x"},
        )
        upsert_medication(
            conn,
            _medication(
                medication_name="Synthetic Corrected",
                dose="5 mg",
                source_type="user_correction",
                source_path="__user_correction__",
            ),
        )
        upsert_medication(
            conn,
            _medication(
                medication_name="Synthetic Imported",
                source_type="source_import",
                source_path="data/processed/dummy_person/Medications/source.xml",
            ),
        )
    return source_db


def _user_rows(db: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(db) as conn:
        return [
            *conn.execute(
                "SELECT id, medication_name, dose, source_type, source_path FROM medications "
                "WHERE source_type IN ('user_update', 'user_correction') ORDER BY id"
            ),
            *conn.execute(
                "SELECT id, test_name, value, source_type, source_path FROM lab_results "
                "WHERE source_type IN ('user_update', 'user_correction') ORDER BY id"
            ),
            *conn.execute("SELECT * FROM user_history_updates"),
            *conn.execute("SELECT * FROM history_refutations"),
        ]


def test_overlay_copies_every_user_fact_and_only_those_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_reports(monkeypatch)
    source_db = _source_with_user_facts(tmp_path)
    target_db = _database(tmp_path / "target.db")
    target_vault = tmp_path / "target-vault"
    _write_person(target_vault)

    with sqlite3.connect(target_db) as conn:
        first = replay_authority_overlays(source_db=source_db, target_vault=target_vault, conn=conn)
        second = replay_authority_overlays(
            source_db=source_db, target_vault=target_vault, conn=conn
        )
        imported = conn.execute(
            "SELECT COUNT(*) FROM medications WHERE source_type = 'source_import'"
        ).fetchone()
        corrected_events = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'user_fact_corrected'"
        ).fetchone()

    assert _user_rows(target_db) == _user_rows(source_db)
    assert imported == (0,)
    assert corrected_events == (1,)
    assert first == second
    assert (first.update_rows, first.correction_rows) == (2, 1)
    assert (first.history_update_rows, first.refutations) == (1, 1)
    assert first.affected_person_ids == (PERSON,)


def test_overlay_supersedes_an_exact_lower_authority_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_reports(monkeypatch)
    source_db = _source_with_user_facts(tmp_path)
    target_db = _database(tmp_path / "target.db")
    target_vault = tmp_path / "target-vault"
    _write_person(target_vault)
    with sqlite3.connect(target_db) as conn:
        upsert_medication(
            conn,
            _medication(
                medication_name="Synthetic Medicine",
                dose="10 mg",
                frequency="daily",
                source_type="source_import",
                source_path="data/processed/dummy_person/Medications/list.xml",
            ),
        )
        replay_authority_overlays(source_db=source_db, target_vault=target_vault, conn=conn)
        rows = conn.execute(
            "SELECT source_type, source_path FROM medications "
            "WHERE medication_name = 'Synthetic Medicine'"
        ).fetchall()
        superseded = conn.execute(
            "SELECT COUNT(*) FROM audit_events "
            "WHERE event_type = 'medication_redundant_row_superseded'"
        ).fetchone()

    assert rows == [("user_update", MED_KEY)]
    assert superseded == (1,)


def test_overlay_rolls_back_db_and_vault_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_db = _source_with_user_facts(tmp_path)
    target_db = _database(tmp_path / "target.db")
    target_vault = tmp_path / "target-vault"
    _write_person(target_vault)
    original_note = target_vault / PERSON / "existing.md"
    original_note.parent.mkdir(parents=True, exist_ok=True)
    original_note.write_text("before overlay", encoding="utf-8")

    def fail_refresh(_conn: sqlite3.Connection, vault: Path, person_id: str) -> None:
        partial = vault / person_id / "partial.md"
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_text("partial", encoding="utf-8")
        raise ValueError("overlay refresh failed")

    monkeypatch.setattr("famed.authority_replay.refresh_lab_dependent_reports", fail_refresh)
    with sqlite3.connect(target_db) as conn:
        with pytest.raises(ValueError, match="overlay refresh failed"):
            replay_authority_overlays(source_db=source_db, target_vault=target_vault, conn=conn)
        assert conn.execute("SELECT COUNT(*) FROM medications").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM lab_results").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM user_history_updates").fetchone() == (0,)

    assert original_note.read_text(encoding="utf-8") == "before overlay"
    assert not (target_vault / PERSON / "partial.md").exists()


def test_overlay_applies_history_refutations_to_rebuilt_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_reports(monkeypatch)
    source_db = _source_with_user_facts(tmp_path)
    target_db = _database(tmp_path / "target.db")
    target_vault = tmp_path / "target-vault"
    _write_person(target_vault)
    source_path = f"data/processed/{PERSON}/History/visit.pdf"

    with sqlite3.connect(target_db) as conn:
        replace_history_record(
            conn,
            {
                "source_path": source_path,
                "event_date": "2099-02-01",
                "person_id": PERSON,
                "verification_status": "accepted",
            },
            accepted=[
                {"description": "Synthetic condition", "category": "diagnosis"},
                {"description": "Synthetic finding", "category": "finding"},
            ],
        )
        replay_authority_overlays(source_db=source_db, target_vault=target_vault, conn=conn)
        record = load_history_record(conn, source_path, "2099-02-01")

    assert record is not None
    assert [fact["description"] for fact in record["accepted_facts"]] == ["Synthetic finding"]
    assert [fact["description"] for fact in record["refuted_facts"]] == ["Synthetic condition"]
    assert not (target_vault / f"Records/{PERSON}/History").exists()


def test_overlay_refuses_a_source_that_still_cites_legacy_notes(tmp_path: Path) -> None:
    source_db = _database(tmp_path / "source.db")
    with sqlite3.connect(source_db) as conn:
        upsert_medication(
            conn,
            _medication(
                medication_name="Synthetic Medicine",
                source_type="user_update",
                source_path=f"Records/{PERSON}/Medications/2099-01-01-{PERSON}-medications.md",
            ),
        )
    target_db = _database(tmp_path / "target.db")
    with sqlite3.connect(target_db) as conn, pytest.raises(ReprocessError, match="migrate"):
        replay_authority_overlays(source_db=source_db, target_vault=tmp_path / "t", conn=conn)


def test_overlay_replays_a_vital_correction_from_a_source_without_correction_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_reports(monkeypatch)
    source_db = _database(tmp_path / "old-source.db")
    with sqlite3.connect(source_db) as conn:
        conn.execute("DROP TABLE history_refutations")
        conn.execute(
            "CREATE TABLE history_refutations (person_id TEXT NOT NULL, description TEXT NOT "
            "NULL, recorded_date TEXT NOT NULL, reason TEXT, refuted_at TEXT, "
            "PRIMARY KEY (person_id, description, recorded_date)) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT INTO history_refutations VALUES (?, 'Synthetic condition', '2099-02-01', "
            "'unsupported', '2099-03-01')",
            (PERSON,),
        )
    target_db = _database(tmp_path / "target.db")
    target_vault = tmp_path / "target-vault"
    _write_person(target_vault)
    source_path = f"data/processed/{PERSON}/History/visit.xml"

    with sqlite3.connect(target_db) as conn:
        replace_history_record(
            conn,
            {
                "source_path": source_path,
                "event_date": "2099-02-01",
                "person_id": PERSON,
                "verification_status": "accepted",
            },
            accepted=[
                {"description": "Synthetic condition", "category": "diagnosis"},
                {"description": "Weight", "category": "vital_sign", "value": "70", "unit": "kg"},
            ],
        )
        replay_authority_overlays(source_db=source_db, target_vault=target_vault, conn=conn)
        add_history_refutation(
            conn,
            PERSON,
            {
                "description": "Weight",
                "recorded_date": "2099-02-01",
                "corrected_value": "70",
                "corrected_unit": "lb",
            },
        )
        conn.commit()

    corrected_source = tmp_path / "corrected-source.db"
    with sqlite3.connect(target_db) as src, sqlite3.connect(corrected_source) as dst:
        src.backup(dst)
    rebuilt_db = _database(tmp_path / "rebuilt.db")
    with sqlite3.connect(rebuilt_db) as conn:
        replace_history_record(
            conn,
            {
                "source_path": source_path,
                "event_date": "2099-02-01",
                "person_id": PERSON,
                "verification_status": "accepted",
            },
            accepted=[
                {"description": "Weight", "category": "vital_sign", "value": "70", "unit": "kg"}
            ],
        )
        replay_authority_overlays(source_db=corrected_source, target_vault=target_vault, conn=conn)
        record = load_history_record(conn, source_path, "2099-02-01")

    assert record is not None
    assert [(f["value"], f["unit"]) for f in record["accepted_facts"]] == [("70", "lb")]
    assert [(f["value"], f["unit"]) for f in record["refuted_facts"]] == [("70", "kg")]


def test_read_only_connection_reads_refutations_of_an_unmigrated_database(tmp_path: Path) -> None:
    from famed.user_facts import load_history_refutations

    db = _database(tmp_path / "old.db")
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE history_refutations")
        conn.execute(
            "CREATE TABLE history_refutations (person_id TEXT NOT NULL, description TEXT NOT "
            "NULL, recorded_date TEXT NOT NULL, reason TEXT, refuted_at TEXT, "
            "PRIMARY KEY (person_id, description, recorded_date)) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT INTO history_refutations VALUES (?, 'Synthetic condition', '2099-02-01', "
            "NULL, NULL)",
            (PERSON,),
        )

    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        assert load_history_refutations(conn, PERSON) == [
            {"description": "Synthetic condition", "recorded_date": "2099-02-01"}
        ]
