from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from famed.setup import run_dependency_check


def _patch_non_dataview_checks():
    return mock.patch.multiple(
        "famed.setup",
        _tesseract_status=mock.Mock(return_value=("OK", "mocked")),
        _plink_status=mock.Mock(return_value=("OK", "mocked")),
        _reference_cache_status=mock.Mock(return_value=("OK", "mocked")),
        _annotation_cache_status=mock.Mock(return_value=("OK", "mocked")),
    )


def test_run_dependency_check_blocks_when_dataview_missing(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True)

    with _patch_non_dataview_checks():
        result = run_dependency_check(vault_root, skip_keychain=True)

    assert result == 1


def test_run_dependency_check_passes_when_dataview_present(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    (vault_root / ".obsidian" / "plugins" / "dataview").mkdir(parents=True)

    with _patch_non_dataview_checks():
        result = run_dependency_check(vault_root, skip_keychain=True)

    assert result == 0


def test_run_dependency_check_warns_on_stale_reference_cache(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    (vault_root / ".obsidian" / "plugins" / "dataview").mkdir(parents=True)

    with mock.patch("famed.setup._reference_cache_status", return_value=("STALE", "stale: rxnorm")):
        result = run_dependency_check(vault_root, skip_keychain=True)
        assert result == 0


def test_setup_stops_cleanly_when_the_vault_cannot_be_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import shutil
    import sys

    from famed import setup

    shutil.copytree(
        Path(__file__).resolve().parents[1] / "vault-template", tmp_path / "vault-template"
    )
    stray = tmp_path / "famed-vault" / "Records" / "dummy_nobody" / "Reports" / "lab-results.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("# Labs\n", encoding="utf-8")
    monkeypatch.setattr(setup, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["setup", "--skip-keychain"])

    assert setup.main() == 1

    assert "not moved to person folders" in capsys.readouterr().out
    assert stray.read_text(encoding="utf-8") == "# Labs\n"
    assert not list((tmp_path / "data" / "backups").glob("vault-layout-*"))
