from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from famed.health_advisory import FamilyHistoryContext, _build_family_history_notes
from famed.person_sync import store_person
from famed.phone_export import (
    APP_DIR,
    BUNDLE_FILENAME,
    PhoneExportError,
    decrypt_envelope,
    read_keychain_passphrase,
    render_page,
    write_phone_export,
)
from famed.setup import SCHEMA_SQL
from famed.user_facts import add_user_history_updates, ensure_user_fact_tables

PASSPHRASE = "dummy-household-passphrase"
SECRET_VALUE = "Dummy Analyte 4.25 mmol/L"


@pytest.fixture
def household(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    vault = tmp_path / "famed-vault"
    with closing(sqlite3.connect(tmp_path / "famed.db")) as conn:
        conn.executescript(SCHEMA_SQL)
        for person_id, name in (("dummy_alice", "Dummy Alice"), ("dummy_bob", "Dummy Bob")):
            store_person(
                conn,
                {
                    "person_id": person_id,
                    "display_name": name,
                    "birth_year": 1980,
                    "sex": "female",
                    "relationships": [],
                },
            )
            folder = vault / person_id
            (folder / "doctor-visit-packets").mkdir(parents=True)
            (folder / f"{person_id}.md").write_text(
                f"---\nperson_id: {person_id}\n---\n# {name}\n\n"
                f"- [[{person_id}/lab-results|Lab results]]\n",
                encoding="utf-8",
            )
            (folder / "lab-results.md").write_text(
                f"# Lab results\n\n| Test | Value |\n|---|---|\n| {SECRET_VALUE} | high |\n",
                encoding="utf-8",
            )
            (folder / "fhir-export.json").write_text("{}", encoding="utf-8")
        (
            vault
            / "dummy_alice"
            / "doctor-visit-packets"
            / "20240101-000000-doctor-visit-packet.md"
        ).write_text(
            "# Packet\n\nSee [[lab-results]] and [[Records/dummy_alice/History/gone|old note]].\n",
            encoding="utf-8",
        )
        ensure_user_fact_tables(conn)
        add_user_history_updates(
            conn, "dummy_alice", "2024-01-01", [{"description": "Dummy finding"}]
        )
        add_user_history_updates(conn, "dummy_bob", "2024-01-01", [{"description": "Dummy note"}])
        conn.commit()
        yield conn, vault


def _export(conn: sqlite3.Connection, vault: Path, out_dir: Path) -> dict:
    write_phone_export(conn, vault, out_dir, PASSPHRASE, built_at="2024-01-02T03:04:05+00:00")
    return json.loads((out_dir / BUNDLE_FILENAME).read_text(encoding="utf-8"))


def test_bundle_holds_every_report_and_no_readable_health_text(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    out_dir = tmp_path / "phone"
    envelope = _export(conn, vault, out_dir)

    for path in out_dir.iterdir():
        assert SECRET_VALUE.encode() not in path.read_bytes()
        assert b"Dummy Alice" not in path.read_bytes()
    assert sorted(path.name for path in out_dir.iterdir()) == sorted(
        [BUNDLE_FILENAME, *(asset.name for asset in APP_DIR.iterdir() if asset.is_file())]
    )

    payload = decrypt_envelope(envelope, PASSPHRASE)
    assert sorted(payload["pages"]) == [
        "dummy_alice/doctor-visit-packets/20240101-000000-doctor-visit-packet",
        "dummy_alice/dummy_alice",
        "dummy_alice/lab-results",
        "dummy_bob/dummy_bob",
        "dummy_bob/lab-results",
    ]
    assert payload["persons"] == [
        {"path": "dummy_alice/dummy_alice", "name": "Dummy Alice"},
        {"path": "dummy_bob/dummy_bob", "name": "Dummy Bob"},
    ]
    assert SECRET_VALUE in payload["pages"]["dummy_alice/lab-results"]["html"]


def test_wrong_passphrase_is_rejected(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    envelope = _export(conn, vault, tmp_path / "phone")
    with pytest.raises(InvalidTag):
        decrypt_envelope(envelope, PASSPHRASE + "x")


def test_rebuild_keeps_salt_and_content(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    first = _export(conn, vault, tmp_path / "phone")
    second = _export(conn, vault, tmp_path / "phone")
    assert first["kdf"] == second["kdf"]
    assert first["cipher"]["iv"] != second["cipher"]["iv"]
    assert decrypt_envelope(first, PASSPHRASE) == decrypt_envelope(second, PASSPHRASE)


def test_short_passphrase_and_empty_vault_stop(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    with pytest.raises(PhoneExportError, match="at least"):
        write_phone_export(conn, vault, tmp_path / "phone", "short")
    with pytest.raises(PhoneExportError, match="no generated reports"):
        write_phone_export(conn, tmp_path / "empty-vault", tmp_path / "phone", PASSPHRASE)


def test_links_resolve_like_obsidian() -> None:
    keys = {"p1/p1", "p1/lab-results", "p2/lab-results", "p1/doctor-visit-packets/pk"}
    _, body = render_page(
        "[[p1/lab-results|Labs]] [[lab-results]] [[doctor-visit-packets/pk]] "
        "[[lab-results#High Values|jump]] [[Records/p1/History/gone|old]] [[#Top|top]]",
        "p1/p1",
        keys,
    )
    assert '<a href="#/p1/lab-results">Labs</a>' in body
    assert '<a href="#/p1/lab-results">lab-results</a>' in body
    assert '<a href="#/p1/doctor-visit-packets/pk">pk</a>' in body
    assert '<a href="#/p1/lab-results~high-values">jump</a>' in body
    assert '<span class="missing-link">old</span>' in body
    assert '<a href="#/p1/p1~top">top</a>' in body


def test_table_aliases_and_callouts_render() -> None:
    source = (
        "---\nperson_id: p1\n---\n# Title\n\n"
        "| Report | Note |\n|---|---|\n| [[p1/lab-results\\|Labs]] | x |\n\n"
        "> chart\n\n> [!info]- All values\n> **Bold**\n\n> [!warning] Careful\n> text\n"
    )
    title, body = render_page(source, "p1/p1", {"p1/p1", "p1/lab-results"})
    assert title == "Title"
    assert "person_id" not in body
    assert 'data-label="Report"><a href="#/p1/lab-results">Labs</a></td>' in body
    assert '<details class="callout callout-info">\n<summary>All values</summary>' in body
    assert '<div class="callout callout-warning">\n<p class="callout-title">Careful</p>' in body
    assert "[!" not in body


def test_lists_and_asterisks_render_like_obsidian() -> None:
    _, body = render_page(
        "# Title\n\n## Part one\nEvents\n- 2024-01-01\n  - Dummy finding A\n  - Dummy finding B\n\n"
        "_Not measured: DUMMY1 (*4, *13), DUMMY2 (*80+*28)._\n\n"
        "> [!info]- More\n> - Dummy item\n>\n> | A | B |\n> | --- | --- |\n> | 1 | 2 |\n\n"
        "## Part one\n",
        "p1/p1",
        {"p1/p1"},
    )
    assert "<p>Events</p>\n<ul>\n<li>2024-01-01\n<ul>\n<li>Dummy finding A</li>" in body
    assert "<em>Not measured: DUMMY1 (*4, *13), DUMMY2 (*80+*28).</em>" in body
    details = body.split("<details", 1)[1].split("</details>", 1)[0]
    assert "<li>Dummy item</li>" in details and ">2</td>" in details
    assert '<h2 id="part-one">' in body and '<h2 id="part-one-1">' in body


def test_link_to_a_heading_with_code_finds_it() -> None:
    _, body = render_page("[[#Part `x` two|jump]]\n\n## Part `x` two\n", "p1/p1", {"p1/p1"})
    assert '<a href="#/p1/p1~part-x-two">jump</a>' in body
    assert '<h2 id="part-x-two">' in body


def test_tables_carry_column_names_and_wide_ones_are_marked() -> None:
    _, body = render_page(
        "| A | B |\n| --- | --- |\n| 1 | 2024-01-01 |\n\n"
        "| Test | Latest | Range | Flag |\n| --- | --- | --- | --- |\n"
        "| Dummy analyte | 9 mg/dL | — |  |\n",
        "p1/p1",
        {"p1/p1"},
    )
    narrow, wide = body.split("<table")[1:]
    assert "wide" not in narrow
    assert '<td data-label="B" class="short">2024-01-01</td>' in narrow
    assert wide.startswith(' class="wide"')
    assert '<td data-label="Range" class="none">—</td>' in wide
    assert '<td data-label="Flag" class="none"></td>' in wide


def test_each_relative_in_the_family_history_keeps_their_own_conditions() -> None:
    notes = _build_family_history_notes(
        [
            FamilyHistoryContext("p2", "parent", "Dummy Bob", ["Asthma"]),
            FamilyHistoryContext("p3", "parent", "Dummy Carol", ["Gout"]),
        ]
    )

    _, body = render_page(
        "# Health Advisory\n\n" + "\n".join(notes), "p1/health-advisory", {"p1/p1"}, "Dummy Alice"
    )

    assert "<li>Asthma</li>\n</ul>\n</li>\n<li><strong>Dummy Carol</strong>" in body


def test_long_report_sections_fold_and_count_flagged_results() -> None:
    source = (
        "# Lab Results — Dummy Alice\n\n[[p1|← Dummy Alice]]\n\nIntro\n\n## Dummy panel\n\n"
        "| Test | Latest | Range | Flag |\n| --- | --- | --- | --- |\n"
        "| Dummy one | 9 | 1–5 | **H** |\n| Dummy two | 3 | 1–5 |  |\n\n"
        "> [!info]- All readings\n> | Date | Value | Range | Flag |\n"
        "> | --- | --- | --- | --- |\n> | 2024-01-01 | 9 | 1–5 | H |\n\n"
        "## Quiet panel\n\nDummy text\n"
    )
    title, body = render_page(source, "p1/lab-results", {"p1/p1"}, "Dummy Alice")
    assert title == "Lab Results"
    assert "← Dummy Alice" not in body
    first, second = body.split('<details class="section"')[1:]
    assert first.startswith(" open><summary>")  # an out-of-range result is never behind a fold
    assert second.startswith("><summary>")
    assert '<h2 id="dummy-panel">' in first
    assert '<span class="count">1 out of range</span></summary>' in first
    assert "count" not in second and "Dummy text" in second
    assert body.count("<details") == body.count("</details>") == 3
    _, unfolded = render_page(source, "p1/other", {"p1/p1"}, "Dummy Alice")
    assert 'class="section"' not in unfolded


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_browser_code_decrypts_python_bundle(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    out_dir = tmp_path / "phone"
    _export(conn, vault, out_dir)
    script = tmp_path / "check.mjs"
    script.write_text(
        'import { readFileSync } from "node:fs";\n'
        "const [, , modulePath, bundlePath, passphrase] = process.argv;\n"
        "const { deriveKey, decryptBundle } = await import(modulePath);\n"
        'const envelope = JSON.parse(readFileSync(bundlePath, "utf8"));\n'
        "const payload = await decryptBundle(await deriveKey(passphrase, envelope), envelope);\n"
        'let wrong = "decrypted";\n'
        "try { await decryptBundle(await deriveKey(passphrase + 'x', envelope), envelope); }"
        ' catch { wrong = "rejected"; }\n'
        "console.log(JSON.stringify({ pages: Object.keys(payload.pages).length, wrong }));\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            "node",
            str(script),
            (out_dir / "bundle-crypto.js").as_uri(),
            str(out_dir / BUNDLE_FILENAME),
            PASSPHRASE,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {"pages": 5, "wrong": "rejected"}


def test_script_capable_markup_is_removed() -> None:
    _, body = render_page(
        '<img src="x" onerror="alert(1)"> <script>alert(2)</script> '
        '<a href="javascript:alert(3)">x</a>\n\n'
        '<svg><circle r="2"/></svg> <span class="flag">9</span>',
        "p1/p1",
        {"p1/p1"},
    )
    assert "onerror" not in body
    assert "<script" not in body and "alert(2)" not in body
    assert "javascript:" not in body
    assert '<circle r="2"/>' in body and '<span class="flag">9</span>' in body


def test_stray_files_in_output_folder_stop_the_export(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    out_dir = tmp_path / "phone"
    out_dir.mkdir()
    (out_dir / "notes.md").write_text(SECRET_VALUE, encoding="utf-8")
    with pytest.raises(PhoneExportError, match="not part of the export"):
        write_phone_export(conn, vault, out_dir, PASSPHRASE)
    assert not (out_dir / BUNDLE_FILENAME).exists()


def test_missing_keychain_passphrase_names_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_entry(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=44, stdout="", stderr="not found")

    monkeypatch.setattr(subprocess, "run", no_entry)
    with pytest.raises(PhoneExportError, match="security add-generic-password"):
        read_keychain_passphrase()


def test_export_ships_host_headers_that_keep_the_bundle_fresh_and_unindexed(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    out_dir = tmp_path / "phone"
    _export(conn, vault, out_dir)

    blocks: dict[str, list[str]] = {}
    current = ""
    for line in (out_dir / "_headers").read_text(encoding="utf-8").splitlines():
        if line.startswith("/"):
            current = line.strip()
        elif line.strip() and not line.startswith("#"):
            blocks.setdefault(current, []).append(line.strip())
    assert "X-Robots-Tag: noindex" in blocks["/*"]
    assert "Referrer-Policy: no-referrer" in blocks["/*"]
    assert blocks[f"/{BUNDLE_FILENAME}"] == ["Cache-Control: no-cache"]
    assert blocks["/sw.js"] == ["Cache-Control: no-cache"]


def test_person_without_records_gets_no_pages(
    household: tuple[sqlite3.Connection, Path], tmp_path: Path
) -> None:
    conn, vault = household
    store_person(
        conn,
        {
            "person_id": "dummy_carol",
            "display_name": "Dummy Carol",
            "birth_year": 2000,
            "sex": "female",
            "relationships": [],
        },
    )
    (vault / "dummy_carol").mkdir()
    (vault / "dummy_carol" / "dummy_carol.md").write_text("# Dummy Carol\n", encoding="utf-8")
    (vault / "dummy_alice" / "dummy_alice.md").write_text(
        "# Dummy Alice\n\nSister: [[dummy_carol/dummy_carol|Carol]]\n", encoding="utf-8"
    )
    envelope = _export(conn, vault, tmp_path / "phone")

    payload = decrypt_envelope(envelope, PASSPHRASE)
    assert not [key for key in payload["pages"] if key.startswith("dummy_carol/")]
    alice = payload["pages"]["dummy_alice/dummy_alice"]["html"]
    assert 'class="missing-link"' in alice
    assert "#/dummy_carol" not in alice
    assert [person["path"] for person in payload["persons"]] == [
        "dummy_alice/dummy_alice",
        "dummy_bob/dummy_bob",
    ]
