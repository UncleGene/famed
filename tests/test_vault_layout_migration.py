from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed.person_sync import store_person, validate_vault_notes
from famed.setup import SCHEMA_SQL
from famed.vault_layout_migration import VaultLayoutMigrationError, migrate_vault_layout

PERSON = "dummy_alice"
PACKET = "20990102-030405-doctor-visit-packet.md"
ADVISORY = (
    "---\nperson_id: dummy_alice\nrecord_type: report\nreport_type: health_advisory\n"
    "generated_at: '2099-01-02'\n---\n\n[[_index|← Reports]]\n\n# Health Advisory\n\n"
    "## Synthesized Insights\n\n- Keep this [[Records/dummy_alice/Reports/lab-results|labs]].\n"
)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    store_person(
        conn,
        {
            "person_id": PERSON,
            "display_name": "Dummy Alice",
            "birth_year": 1990,
            "sex": "female",
            "relationships": [],
        },
    )
    return conn


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _legacy_vault(vault: Path) -> None:
    records = vault / "Records" / PERSON
    _write(records / "Reports" / "health-advisory.md", ADVISORY)
    _write(records / "Reports" / "_index.md", "# Reports\n")
    _write(records / "Reports" / "fhir-export.json", '{"path": "Persons/dummy_alice.md"}')
    _write(records / "Reports" / "doctor-visit-packets" / PACKET, "[[../_index|← Reports]]\n")
    _write(records / "Reports" / "doctor-visit-packets" / "_index.md", "# Packets\n")
    _write(records / "History" / "_index.md", "# History\n")
    _write(records / "History" / "undated-scan-placeholder.md", "---\nrecord_type: x\n---\n")
    _write(records / "Genes" / "genome-dna.md", "---\nrecord_type: dna_profile\n---\n")
    _write(records / "Insights" / "_index.md", "# Insights\n")
    _write(vault / "Records" / "_person_id" / "Reports" / "_template.md", "# Template\n")
    _write(vault / "Persons" / f"{PERSON}.md", "# Old page\n")
    _write(vault / "Persons" / "_index.md", "# Family\n")


def test_moves_reports_into_the_person_folder_and_removes_the_legacy_tree(
    tmp_path: Path,
) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)

    summary = migrate_vault_layout(conn, vault, tmp_path / "backups")

    folder = vault / PERSON
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) == [
        f"doctor-visit-packets/{PACKET}",
        f"{PERSON}.md",
        "fhir-export.json",
        "health-advisory.md",
        "undated-scan-placeholder.md",
    ]
    assert not (vault / "Records").exists()
    assert not (vault / "Persons").exists()
    advisory = (folder / "health-advisory.md").read_text(encoding="utf-8")
    assert "- Keep this [[dummy_alice/lab-results|labs]]." in advisory
    assert "[[dummy_alice|← Dummy Alice]]" in advisory
    packet = (folder / "doctor-visit-packets" / PACKET).read_text(encoding="utf-8")
    assert packet == "[[dummy_alice|← Dummy Alice]]\n"
    assert "dummy_alice/dummy_alice.md" in (folder / "fhir-export.json").read_text()
    page = (folder / f"{PERSON}.md").read_text(encoding="utf-8")
    assert "[[undated-scan-placeholder]]" in page
    assert not [i for i in validate_vault_notes(vault) if "does not link" in i.message]
    assert summary.backup is not None
    assert (summary.backup / "Records" / PERSON / "Genes" / "genome-dna.md").is_file()
    assert (summary.backup / "Persons" / f"{PERSON}.md").is_file()
    (event,) = conn.execute(
        "SELECT event_type FROM audit_events WHERE event_type = 'vault_layout_migrated'"
    ).fetchall()
    assert event == ("vault_layout_migrated",)

    again = migrate_vault_layout(conn, vault, tmp_path / "backups")
    assert (again.moved, again.removed, again.backup) == ([], [], None)


def test_an_unexpected_file_stops_the_move_with_nothing_changed(tmp_path: Path) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    _write(vault / "Records" / PERSON / "History" / "hand-written.md", "# Mine\n")
    before = sorted(p for p in vault.rglob("*") if p.is_file())

    with pytest.raises(VaultLayoutMigrationError, match="hand-written.md"):
        migrate_vault_layout(conn, vault, tmp_path / "backups")

    assert sorted(p for p in vault.rglob("*") if p.is_file()) == before
    assert not (tmp_path / "backups").exists()


def test_a_folder_for_an_unknown_person_stops_the_move(tmp_path: Path) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    _write(vault / "Records" / "dummy_nobody" / "Reports" / "lab-results.md", "# Labs\n")

    with pytest.raises(VaultLayoutMigrationError, match="not a person in famed.db"):
        migrate_vault_layout(conn, vault, tmp_path / "backups")

    assert (vault / "Records" / PERSON / "Reports" / "health-advisory.md").is_file()


def test_a_different_file_at_the_destination_stops_the_move(tmp_path: Path) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    _write(vault / PERSON / "health-advisory.md", "# Newer advisory\n")

    with pytest.raises(VaultLayoutMigrationError, match="already exists with different content"):
        migrate_vault_layout(conn, vault, tmp_path / "backups")

    assert (vault / PERSON / "health-advisory.md").read_text(encoding="utf-8") == (
        "# Newer advisory\n"
    )
    assert (vault / "Records" / PERSON / "Reports" / "health-advisory.md").is_file()


def test_a_stopped_move_resumes_when_rerun(tmp_path: Path) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    first = migrate_vault_layout(conn, _copy_vault(vault, tmp_path / "done"), tmp_path / "b1")
    moved_advisory = (tmp_path / "done" / PERSON / "health-advisory.md").read_bytes()
    assert first.backup is not None
    # As if a run stopped after writing the advisory but before removing its source.
    _write(vault / PERSON / "health-advisory.md", moved_advisory.decode())

    migrate_vault_layout(conn, vault, tmp_path / "b2")

    assert (vault / PERSON / "health-advisory.md").read_bytes() == moved_advisory
    assert not (vault / "Records").exists()


@pytest.mark.parametrize(
    ("relative", "match"),
    [
        (f"Records/{PERSON}/Reports/{PERSON}.md", "another file is also moving"),
        (f"Records/{PERSON}/History/x-placeholder.md", None),
        ("Records/_person_id/Reports/notes.md", "not part of the copied template"),
        (f"Records/{PERSON}/Genes/broken-dna.md", "not a report, placeholder"),
    ],
)
def test_unsafe_files_stop_the_move_with_nothing_changed(
    tmp_path: Path, relative: str, match: str | None
) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    if match is None:  # two placeholders that would land on one name
        _write(vault / f"Records/{PERSON}/Reports/x-placeholder.md", "---\nrecord_type: x\n---\n")
        match = "another file is also moving"
    _write(vault / relative, "---\nrecord_type: [unclosed\n---\n")
    before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}

    with pytest.raises(VaultLayoutMigrationError, match=match):
        migrate_vault_layout(conn, vault, tmp_path / "backups")

    assert {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()} == before


def _copy_vault(vault: Path, target: Path) -> Path:
    import shutil

    shutil.copytree(vault, target)
    return target


def test_a_folder_at_a_destination_stops_the_move(tmp_path: Path) -> None:
    conn, vault = _conn(), tmp_path / "vault"
    _legacy_vault(vault)
    (vault / PERSON / "health-advisory.md").mkdir(parents=True)

    with pytest.raises(VaultLayoutMigrationError, match="already exists with different content"):
        migrate_vault_layout(conn, vault, tmp_path / "backups")

    assert (vault / "Records" / PERSON / "Reports" / "health-advisory.md").is_file()
