from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from famed import sync_vault
from famed.person_sync import store_person, validate_vault_notes
from famed.setup import SCHEMA_SQL
from famed.sync_vault import repair_navigation


def _make_person(person_id: str = "dummy_alice") -> dict[str, object]:
    return {
        "person_id": person_id,
        "display_name": "Dummy Alice",
        "birth_year": 1990,
        "sex": "female",
        "relationships": [],
    }


def test_vault_templates_use_space_indented_yaml() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    template_paths = sorted((repo_root / "vault-template").rglob("_template.md"))
    assert template_paths

    for template_path in template_paths:
        content = template_path.read_text(encoding="utf-8")
        front_matter = content.split("---\n", 2)[1]
        assert "\t" not in front_matter


def test_person_index_has_expected_columns() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    content = (repo_root / "vault-template" / "Persons" / "_index.md").read_text(encoding="utf-8")

    assert 'file.link AS "Person"' in content
    assert 'record_type = "lab_result"' not in content  # lab notes are retired
    assert "lab-results.md" in content


def _db_with_person(
    path: Path | str = ":memory:", person_id: str = "dummy_alice"
) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    store_person(conn, _make_person())
    conn.commit()
    return conn


def test_sync_vault_main_creates_reports_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    vault_root = tmp_path / "famed-vault"
    persons_dir = vault_root / "Persons"
    records_dir = vault_root / "Records"
    persons_dir.mkdir(parents=True)
    records_dir.mkdir(parents=True)

    _db_with_person(data_dir / "famed.db").close()

    monkeypatch.setattr(sync_vault, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["sync_vault"])

    assert sync_vault.main() == 0

    reports_index = vault_root / "Records" / "dummy_alice" / "Reports" / "_index.md"
    assert reports_index.exists()
    assert "record_type: reports_index" in reports_index.read_text(encoding="utf-8")
    assert "Generated from famed.db" in (persons_dir / "dummy_alice.md").read_text(encoding="utf-8")


def test_sync_vault_validate_only_reports_vault_note_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault_root = tmp_path / "famed-vault"
    labs_dir = vault_root / "Records" / "dummy_alice" / "Labs"
    labs_dir.mkdir(parents=True)
    (labs_dir / "bad.md").write_text(
        "---\n"
        "person_id: dummy_alice\n"
        "record_type: lab_panel\n"
        "source_path: /tmp/source.pdf\n"
        "---\n\n"
        "# Bad\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sync_vault, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["sync_vault", "--validate-only"])

    assert sync_vault.main() == 1

    captured = capsys.readouterr()
    assert "Vault note validation failed:" in captured.out
    assert "Records/dummy_alice/Labs/bad.md" in captured.out
    assert "source_path" in captured.out


def test_repair_navigation_backfills_person_links_and_category_indexes(
    tmp_path: Path,
) -> None:
    vault_root = tmp_path / "famed-vault"
    persons_dir = vault_root / "Persons"
    history_dir = vault_root / "Records" / "dummy_alice" / "History"
    persons_dir.mkdir(parents=True)
    history_dir.mkdir(parents=True)

    (persons_dir / "dummy_alice.md").write_text("# Stale page\n", encoding="utf-8")
    (history_dir / "2023-04-20-visit.md").write_text(
        "---\n"
        "person_id: dummy_alice\n"
        "record_type: history\n"
        "event_date: 2023-04-20\n"
        "---\n\n"
        "# Visit\n",
        encoding="utf-8",
    )

    repaired_persons, regenerated_indexes = repair_navigation(_db_with_person(), vault_root)

    assert repaired_persons == 1
    assert regenerated_indexes == 4
    person_content = (persons_dir / "dummy_alice.md").read_text(encoding="utf-8")
    assert "record_type: person" in person_content
    assert "[[Records/dummy_alice/History/_index|History]]" in person_content
    assert "Labs/_index" not in person_content
    assert "Vitals/_index" not in person_content
    assert "Immunizations/_index" not in person_content
    assert "Stale page" not in person_content

    history_index = history_dir / "_index.md"
    assert history_index.exists()
    assert "[[2023-04-20-visit]]" in history_index.read_text(encoding="utf-8")
    assert validate_vault_notes(vault_root) == []


def test_repair_navigation_regenerates_category_indexes_idempotently(
    tmp_path: Path,
) -> None:
    vault_root = tmp_path / "famed-vault"
    persons_dir = vault_root / "Persons"
    history_dir = vault_root / "Records" / "dummy_alice" / "History"
    persons_dir.mkdir(parents=True)
    history_dir.mkdir(parents=True)

    conn = _db_with_person()
    (history_dir / "2023-04-20-visit.md").write_text(
        "---\nperson_id: dummy_alice\nrecord_type: history\nevent_date: 2023-04-20\n---\n\n"
        "# Visit\n",
        encoding="utf-8",
    )
    history_index = history_dir / "_index.md"
    history_index.write_text(
        "---\nperson_id: dummy_alice\nrecord_type: history_index\n---\n\n"
        "# History\n\n"
        "- [[stale-visit]]\n"
        "- [[2023-04-20-visit]]\n"
        "- [[2023-04-20-visit]]\n",
        encoding="utf-8",
    )

    first_result = repair_navigation(conn, vault_root)
    first_index_content = history_index.read_text(encoding="utf-8")

    second_result = repair_navigation(conn, vault_root)
    second_index_content = history_index.read_text(encoding="utf-8")

    assert first_result == second_result == (1, 4)
    assert second_index_content == first_index_content
    assert "stale-visit" not in second_index_content
    assert second_index_content.count("[[2023-04-20-visit]]") == 1
    assert validate_vault_notes(vault_root) == []


def test_sync_vault_default_regenerates_navigation_from_famed_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "data").mkdir()
    _db_with_person(tmp_path / "data" / "famed.db").close()

    monkeypatch.setattr(sync_vault, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["sync_vault"])

    assert sync_vault.main() == 0

    captured = capsys.readouterr()
    assert "Navigation repair completed:" in captured.out
    assert "1 person page(s)" in captured.out
