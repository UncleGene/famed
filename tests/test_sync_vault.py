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


def test_vault_template_holds_only_the_household_index() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    files = sorted(
        p.relative_to(repo_root / "vault-template").as_posix()
        for p in (repo_root / "vault-template").rglob("*")
        if p.is_file()
    )
    assert files == ["_index.md"]


def test_person_index_has_expected_columns() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    content = (repo_root / "vault-template" / "_index.md").read_text(encoding="utf-8")

    assert 'file.link AS "Person"' in content
    assert 'WHERE record_type = "person"' in content
    assert '"Persons"' not in content
    assert "Records/" not in content


def _db_with_person(
    path: Path | str = ":memory:", person_id: str = "dummy_alice"
) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    store_person(conn, _make_person())
    conn.commit()
    return conn


def test_sync_vault_main_writes_person_pages_in_person_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    vault_root = tmp_path / "famed-vault"
    vault_root.mkdir()

    _db_with_person(data_dir / "famed.db").close()

    monkeypatch.setattr(sync_vault, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["sync_vault"])

    assert sync_vault.main() == 0

    page = vault_root / "dummy_alice" / "dummy_alice.md"
    assert "Generated from famed.db" in page.read_text(encoding="utf-8")
    assert sorted(p.name for p in vault_root.rglob("*.md")) == ["dummy_alice.md"]


def test_sync_vault_validate_only_reports_vault_note_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault_root = tmp_path / "famed-vault"
    labs_dir = vault_root / "dummy_alice"
    labs_dir.mkdir(parents=True)
    (labs_dir / "dummy_alice.md").write_text(
        "---\nperson_id: dummy_alice\nrecord_type: person\ndisplay_name: Dummy Alice\n"
        "---\n\n# Dummy Alice\n\n- [[bad]]\n",
        encoding="utf-8",
    )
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
    assert "dummy_alice/bad.md" in captured.out
    assert "source_path" in captured.out


def test_repair_navigation_regenerates_person_pages_idempotently(tmp_path: Path) -> None:
    vault_root = tmp_path / "famed-vault"
    folder = vault_root / "dummy_alice"
    folder.mkdir(parents=True)
    (folder / "dummy_alice.md").write_text("# Stale page\n", encoding="utf-8")
    (folder / "lab-results.md").write_text(
        "---\nperson_id: dummy_alice\nrecord_type: report\nreport_type: lab_results\n"
        "generated_at: '2099-01-02'\n---\n\n# Labs\n",
        encoding="utf-8",
    )
    conn = _db_with_person()

    assert repair_navigation(conn, vault_root) == 1
    first = (folder / "dummy_alice.md").read_text(encoding="utf-8")
    assert repair_navigation(conn, vault_root) == 1

    assert (folder / "dummy_alice.md").read_text(encoding="utf-8") == first
    assert "record_type: person" in first
    assert "[[lab-results|Lab results]]" in first
    assert "Stale page" not in first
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
