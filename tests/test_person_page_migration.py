from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed.person_page_migration import PersonPageMigrationError, migrate_person_pages
from famed.person_sync import load_persons
from famed.setup import SCHEMA_SQL

LEGACY_PERSONS = """
CREATE TABLE persons (
    id TEXT PRIMARY KEY,
    display_name TEXT,
    birth_year INTEGER,
    sex TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    vault_synced_at TEXT
);
"""
PAGE = """---
person_id: dummy_alice
record_type: person
display_name: Dummy Alice
legal_name: Dummy A. Alice
birth_year: 1990
birth_date: '1990-02-03'
sex: female
identifiers:
- system: Synthetic Clinic
  id: MRN-0001
relationships:
- relationship_type: spouse
  target_person_id: dummy_bob
---

# Dummy Alice

## Notes

- Add context about this family member here.
- Prefers morning appointments.
"""


def _legacy_store(tmp_path: Path, page: str = PAGE) -> tuple[sqlite3.Connection, Path]:
    conn = sqlite3.connect(tmp_path / "famed.db")
    conn.executescript(LEGACY_PERSONS + SCHEMA_SQL)
    conn.execute(
        "INSERT INTO persons (id, display_name, birth_year, sex, vault_synced_at) "
        "VALUES ('dummy_alice', 'Dummy Alice', 1989, 'female', '2099-01-01')"
    )
    conn.execute(
        "INSERT INTO persons (id, display_name, birth_year, sex) "
        "VALUES ('dummy_bob', 'Dummy Bob', 1988, 'male')"
    )
    conn.execute(
        "INSERT INTO family_links (id, source_person_id, target_person_id, relationship_type) "
        "VALUES ('l1', 'dummy_alice', 'dummy_carol', 'sibling')"
    )
    conn.commit()
    vault = tmp_path / "vault"
    (vault / "Persons").mkdir(parents=True)
    (vault / "Persons" / "dummy_alice.md").write_text(page, encoding="utf-8")
    (vault / "Persons" / "_index.md").write_text("# Persons\n", encoding="utf-8")
    return conn, vault


def test_migrate_person_pages_moves_identity_into_famed_db(tmp_path: Path) -> None:
    conn, vault = _legacy_store(tmp_path)

    summary = migrate_person_pages(conn, vault, tmp_path / "backups")

    assert (summary.pages, summary.changed_persons) == (1, 1)
    persons = load_persons(conn)
    assert persons["dummy_alice"] == {
        "person_id": "dummy_alice",
        "display_name": "Dummy Alice",
        "legal_name": "Dummy A. Alice",
        "birth_year": 1990,
        "birth_date": "1990-02-03",
        "sex": "female",
        "identifiers": [{"system": "Synthetic Clinic", "id": "MRN-0001"}],
        "relationships": [{"relationship_type": "spouse", "target_person_id": "dummy_bob"}],
    }
    assert persons["dummy_bob"]["display_name"] == "Dummy Bob"  # a person without a page stays
    columns = {row[1] for row in conn.execute("PRAGMA table_info(persons)")}
    assert "vault_synced_at" not in columns

    (message,) = [
        row[0]
        for row in conn.execute(
            "SELECT message FROM audit_events WHERE event_type = 'record_note_retired'"
        )
    ]
    assert message.startswith("Persons/dummy_alice.md is now generated from famed.db")
    assert "birth_year=1989" in message
    assert "relationship=sibling->dummy_carol" in message
    assert "1 Notes line(s) only on this page: Prefers morning appointments." in message

    assert summary.backup is not None
    assert (summary.backup / "dummy_alice.md").read_text(encoding="utf-8") == PAGE
    page = (vault / "dummy_alice" / "dummy_alice.md").read_text(encoding="utf-8")
    assert "Generated from famed.db" in page
    assert "Prefers morning appointments." not in page
    assert (vault / "dummy_bob" / "dummy_bob.md").is_file()

    again = migrate_person_pages(conn, vault, tmp_path / "backups")
    assert (again.pages, again.backup) == (0, None)


def test_migrate_person_pages_refuses_a_page_filed_under_another_id(tmp_path: Path) -> None:
    conn, vault = _legacy_store(tmp_path, PAGE.replace("person_id: dummy_alice", "person_id: x"))

    with pytest.raises(PersonPageMigrationError, match="does not match the file name"):
        migrate_person_pages(conn, vault, tmp_path / "backups")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(persons)")}
    assert "legal_name" not in columns
    assert "vault_synced_at" in columns
    assert not (tmp_path / "backups").exists()


def test_migrate_person_pages_changes_nothing_when_the_page_backup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, vault = _legacy_store(tmp_path)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("famed.person_page_migration.shutil.copy2", _fail)
    with pytest.raises(OSError, match="disk full"):
        migrate_person_pages(conn, vault, tmp_path / "backups")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(persons)")}
    assert "legal_name" not in columns
    assert list((tmp_path / "backups").iterdir()) == []
    assert (vault / "Persons" / "dummy_alice.md").read_text(encoding="utf-8") == PAGE
