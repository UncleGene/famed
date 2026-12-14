from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from famed.setup import run_dependency_check


def test_run_dependency_check_passes_without_any_obsidian_plugin() -> None:
    with mock.patch.multiple(
        "famed.setup",
        _tesseract_status=mock.Mock(return_value=("OK", "mocked")),
        _plink_status=mock.Mock(return_value=("OK", "mocked")),
        _reference_cache_status=mock.Mock(return_value=("OK", "mocked")),
        _annotation_cache_status=mock.Mock(return_value=("OK", "mocked")),
    ):
        assert run_dependency_check(skip_keychain=True) == 0


def test_run_dependency_check_warns_on_stale_reference_cache() -> None:
    with mock.patch("famed.setup._reference_cache_status", return_value=("STALE", "stale: rxnorm")):
        result = run_dependency_check(skip_keychain=True)
        assert result == 0


def test_setup_stops_cleanly_when_the_vault_cannot_be_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from famed import setup

    stray = tmp_path / "famed-vault" / "Records" / "dummy_nobody" / "Reports" / "lab-results.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("# Labs\n", encoding="utf-8")
    monkeypatch.setattr(setup, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["setup", "--skip-keychain"])

    assert setup.main() == 1

    assert "not moved to person folders" in capsys.readouterr().out
    assert stray.read_text(encoding="utf-8") == "# Labs\n"
    assert not list((tmp_path / "data" / "backups").glob("vault-layout-*"))
