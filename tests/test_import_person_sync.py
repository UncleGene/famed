from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from famed import import_person
from famed.person_sync import store_person
from famed.setup import SCHEMA_SQL


def test_import_person_merges_relationships_already_in_famed_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    vault_root = tmp_path / "famed-vault"
    persons_dir = vault_root / "Persons"
    persons_dir.mkdir(parents=True)
    db_path = data_dir / "famed.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)

        store_person(
            conn,
            {
                "person_id": "dummy_alice",
                "display_name": "Dummy Alice",
                "birth_year": 1990,
                "sex": "female",
                "relationships": [{"relationship_type": "spouse", "target_person_id": "dummy_bob"}],
            },
        )

    inbox_dir = data_dir / "inbox" / "persons"
    inbox_dir.mkdir(parents=True)
    (inbox_dir / "dummy_alice.yaml").write_text(
        yaml.safe_dump(
            {
                "person_id": "dummy_alice",
                "display_name": "Dummy Alice",
                "birth_year": 1990,
                "sex": "female",
                "relationships": ["parent:dummy_carol"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(import_person, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["import_person"])

    assert import_person.main() == 0

    note_content = (persons_dir / "dummy_alice.md").read_text(encoding="utf-8")
    assert "target_person_id: dummy_bob" in note_content
    assert "target_person_id: dummy_carol" in note_content

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT source_person_id, relationship_type, target_person_id "
            "FROM family_links ORDER BY relationship_type, target_person_id"
        ).fetchall()

    assert rows == [
        ("dummy_alice", "parent", "dummy_carol"),
        ("dummy_alice", "spouse", "dummy_bob"),
    ]
