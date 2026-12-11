"""User-authored facts live only in famed.db: backup, export, refutations, migration."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed.setup import initialize_database
from famed.user_fact_migration import UserFactMigrationError, migrate_legacy_user_fact_notes
from famed.user_facts import (
    add_history_refutation,
    add_user_history_updates,
    backup_database,
    load_history_refutations,
    remove_history_refutation,
    user_update_source_key,
    user_write,
    write_user_facts_export,
)

PERSON = "dummy_alice"
NOTE = f"Records/{PERSON}/Medications/2099-01-01-{PERSON}-medications.md"
SNAPSHOT = f"{PERSON}/Medications/2099-01-01-{PERSON}-medications"
MED_TABLE = (
    "## Medications\n\n"
    "| medication_name | medication_type | rxnorm_cui | dose | frequency | status | "
    "start_date | end_date | evidence |\n"
    "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
    "| Synthetic Medicine | prescription |  | {dose} | daily | active | 2099-01-01 |  |  |\n"
)


def _database(path: Path) -> Path:
    initialize_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO persons (id, display_name) VALUES (?, ?)", (PERSON, "Dummy"))
    return path


def test_backup_is_a_readable_copy_and_only_the_newest_are_kept(tmp_path: Path) -> None:
    db = _database(tmp_path / "famed.db")
    backups = [backup_database(db, tmp_path / "backups", keep=2) for _ in range(4)]

    assert sorted((tmp_path / "backups").iterdir()) == backups[-2:]
    with sqlite3.connect(backups[-1]) as copy:
        assert copy.execute("SELECT id FROM persons").fetchall() == [(PERSON,)]


def test_user_write_backs_up_first_commits_then_exports(tmp_path: Path) -> None:
    db = _database(tmp_path / "famed.db")
    export = tmp_path / "exports" / f"{PERSON}-user-facts.md"

    with user_write(db, PERSON) as conn:
        add_user_history_updates(conn, PERSON, "2099-01-01", [{"description": "Synthetic fact"}])

    [backup] = (tmp_path / "backups").iterdir()
    with sqlite3.connect(backup) as before:
        assert before.execute("SELECT COUNT(*) FROM user_history_updates").fetchone() == (0,)
    assert "Synthetic fact" in export.read_text(encoding="utf-8")

    with pytest.raises(RuntimeError), user_write(db, PERSON) as conn:
        add_user_history_updates(conn, PERSON, "2099-01-02", [{"description": "Lost fact"}])
        raise RuntimeError("abort")

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT description FROM user_history_updates").fetchall() == [
            ("Synthetic fact",)
        ]
    assert "Lost fact" not in export.read_text(encoding="utf-8")


def test_refutations_match_by_normalized_label_and_date(tmp_path: Path) -> None:
    conn = sqlite3.connect(_database(tmp_path / "famed.db"))
    refutation = {"description": "Synthetic Condition", "recorded_date": "2099-02-01"}

    assert add_history_refutation(conn, PERSON, refutation)
    assert not add_history_refutation(
        conn, PERSON, {"description": "  synthetic   condition ", "recorded_date": "2099-02-01"}
    )
    assert add_history_refutation(conn, PERSON, {**refutation, "recorded_date": "2099-03-01"})
    assert len(load_history_refutations(conn, PERSON)) == 2

    export = write_user_facts_export(conn, PERSON, tmp_path)
    assert "Synthetic Condition" in export.read_text(encoding="utf-8")

    assert remove_history_refutation(conn, PERSON, "synthetic condition", "2099-02-01")
    assert not remove_history_refutation(conn, PERSON, "synthetic condition", "2099-02-01")
    assert remove_history_refutation(conn, PERSON, "Synthetic Condition", "2099-03-01")
    write_user_facts_export(conn, PERSON, tmp_path)
    assert not export.exists()


def _legacy_store(tmp_path: Path, *, note_dose: str) -> tuple[sqlite3.Connection, Path, Path]:
    """A pre-migration store: a note-keyed update row, its note and copy, and refutations."""
    vault = tmp_path / "vault"
    processed = tmp_path / "processed"
    person_note = vault / "Persons" / f"{PERSON}.md"
    person_note.parent.mkdir(parents=True)
    person_note.write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: person\ndisplay_name: Dummy\n---\n",
        encoding="utf-8",
    )
    front = f"---\nperson_id: {PERSON}\nrecord_type: medication\ndate: '2099-01-01'\n---\n\n"
    (vault / NOTE).parent.mkdir(parents=True)
    (vault / NOTE).write_text(front + MED_TABLE.format(dose=note_dose), encoding="utf-8")
    (processed / SNAPSHOT).parent.mkdir(parents=True)
    (processed / SNAPSHOT).write_text(front + MED_TABLE.format(dose="10 mg"), encoding="utf-8")
    history = vault / "Records" / PERSON / "History"
    history.mkdir(parents=True)
    (history / "history-corrections.md").write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: history_correction\nrefutations:\n"
        "- description: Synthetic condition\n  recorded_date: '2099-02-01'\n  reason: x\n---\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(_database(tmp_path / "famed.db"))
    conn.execute(
        "INSERT INTO medications (id, person_id, medication_name, medication_type, dose, "
        "frequency, start_date, status, source_type, source_path) "
        "VALUES ('m1', ?, 'Synthetic Medicine', 'prescription', '10 mg', 'daily', "
        "'2099-01-01', 'active', 'user_update', ?)",
        (PERSON, NOTE),
    )
    conn.commit()
    return conn, vault, processed


def test_migration_moves_legacy_notes_into_the_db_once(tmp_path: Path) -> None:
    conn, vault, processed = _legacy_store(tmp_path, note_dose="10 mg")

    summary = migrate_legacy_user_fact_notes(conn, vault, processed)

    assert (summary.rekeyed_rows, summary.refutations) == (1, 1)
    assert conn.execute("SELECT source_path FROM medications").fetchall() == [
        (user_update_source_key(PERSON, "2099-01-01", "medications"),)
    ]
    assert [r["description"] for r in load_history_refutations(conn, PERSON)] == [
        "Synthetic condition"
    ]
    assert not (vault / NOTE).exists()
    assert not (processed / SNAPSHOT).exists()
    assert not (vault / "Records" / PERSON / "History" / "history-corrections.md").exists()

    again = migrate_legacy_user_fact_notes(conn, vault, processed)
    assert (again.rekeyed_rows, again.refutations, again.removed_files) == (0, 0, [])


def test_migration_mismatch_changes_nothing(tmp_path: Path) -> None:
    conn, vault, processed = _legacy_store(tmp_path, note_dose="20 mg")

    with pytest.raises(UserFactMigrationError, match="do not match"):
        migrate_legacy_user_fact_notes(conn, vault, processed)

    assert conn.execute("SELECT source_path FROM medications").fetchall() == [(NOTE,)]
    assert conn.execute("SELECT COUNT(*) FROM history_refutations").fetchone() == (0,)
    assert (vault / NOTE).exists()
    assert (processed / SNAPSHOT).exists()
    assert (vault / "Records" / PERSON / "History" / "history-corrections.md").exists()


def test_user_write_drops_the_backup_of_a_write_that_changed_nothing(tmp_path: Path) -> None:
    db = _database(tmp_path / "famed.db")
    with user_write(db, PERSON) as conn:
        add_user_history_updates(conn, PERSON, "2099-01-01", [{"description": "Synthetic fact"}])
    with user_write(db, PERSON) as conn:
        add_user_history_updates(conn, PERSON, "2099-01-01", [{"description": "Synthetic fact"}])

    assert len(list((tmp_path / "backups").iterdir())) == 1


def test_migration_keeps_the_update_key_on_a_correction_of_that_update(tmp_path: Path) -> None:
    conn, vault, processed = _legacy_store(tmp_path, note_dose="10 mg")
    (vault / NOTE).unlink()
    (processed / SNAPSHOT).unlink()
    conn.execute("UPDATE medications SET source_type = 'user_correction', dose = '20 mg'")
    conn.commit()

    migrate_legacy_user_fact_notes(conn, vault, processed)

    assert conn.execute("SELECT source_type, source_path FROM medications").fetchall() == [
        ("user_correction", user_update_source_key(PERSON, "2099-01-01", "medications"))
    ]


def test_migration_keeps_a_history_note_whose_rows_the_db_would_merge(tmp_path: Path) -> None:
    conn, vault, processed = _legacy_store(tmp_path, note_dose="10 mg")
    note = vault / "Records" / PERSON / "History" / f"2099-01-01-{PERSON}-history.md"
    note.write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: user_update\ncategory: history\n"
        "date: '2099-01-01'\n---\n\n## History\n\n"
        "| Description | Category | Date | Details |\n| --- | --- | --- | --- |\n"
        "| Synthetic fact | finding | 2099-01-01 | first |\n"
        "| Synthetic fact | finding | 2099-01-01 | second |\n",
        encoding="utf-8",
    )

    with pytest.raises(UserFactMigrationError, match="did not all reach the DB"):
        migrate_legacy_user_fact_notes(conn, vault, processed)

    assert note.exists()
    assert (vault / NOTE).exists()
    assert conn.execute("SELECT COUNT(*) FROM user_history_updates").fetchone() == (0,)


def test_setup_migrates_then_exports_and_backs_up_only_when_it_changed_something(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from famed import setup

    conn, _vault, _processed = _legacy_store(tmp_path, note_dose="10 mg")
    conn.close()
    (tmp_path / "data").mkdir()
    (tmp_path / "famed.db").rename(tmp_path / "data" / "famed.db")
    (tmp_path / "processed").rename(tmp_path / "data" / "processed")
    (tmp_path / "vault-template").symlink_to(setup.repo_root() / "vault-template")
    monkeypatch.setattr(setup, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(setup, "run_dependency_check", lambda *_a, **_k: 0)
    monkeypatch.setattr("sys.argv", ["setup", "--vault-path", "vault", "--skip-keychain"])

    assert setup.main() == 0
    assert setup.main() == 0

    assert len(list((tmp_path / "data" / "backups").iterdir())) == 1
    export = tmp_path / "data" / "exports" / f"{PERSON}-user-facts.md"
    assert "Synthetic Medicine" in export.read_text(encoding="utf-8")
    assert not (tmp_path / "vault" / NOTE).exists()
