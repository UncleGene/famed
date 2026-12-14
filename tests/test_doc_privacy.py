"""Tests for famed.doc_privacy — ADR-032 real-name enforcement."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from famed.doc_privacy import (
    find_real_name_references,
    find_violations_in_tracked_files,
    household_name_pattern,
)
from famed.setup import SCHEMA_SQL

# ---------------------------------------------------------------------------
# household_name_pattern / find_real_name_references
# ---------------------------------------------------------------------------


def _household_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "famed.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO persons (id, display_name) VALUES ('dummy_alice', 'Dummy Alice Example')"
        )
        conn.commit()
    return db_path


def test_household_name_pattern_none_without_famed_db(tmp_path: Path) -> None:
    assert household_name_pattern(tmp_path / "famed.db") is None
    with closing(sqlite3.connect(tmp_path / "famed.db")):
        pass  # an empty database file without the persons table
    assert household_name_pattern(tmp_path / "famed.db") is None


def test_household_name_pattern_matches_person_id_and_display_name(tmp_path: Path) -> None:
    pattern = household_name_pattern(_household_db(tmp_path))
    assert pattern is not None
    assert find_real_name_references("dummy_alice's TSH is high", pattern) == ["dummy_alice"]
    assert find_real_name_references("Dummy Alice Example's TSH is high", pattern) == [
        "Dummy Alice Example"
    ]
    assert find_real_name_references("a household member's TSH is high", pattern) == []


def test_household_name_pattern_matches_archive_style_name_suffix(tmp_path: Path) -> None:
    pattern = household_name_pattern(_household_db(tmp_path))
    assert pattern is not None
    text = "archive.zip#IHE_XDM/dummy_alice1/DOC0001.XML"
    assert find_real_name_references(text, pattern) == ["dummy_alice"]


# ---------------------------------------------------------------------------
# find_violations_in_tracked_files
# ---------------------------------------------------------------------------


def test_no_real_household_names_in_tracked_files() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    pattern = household_name_pattern(repo_root / "data" / "famed.db")
    if pattern is None:
        pytest.skip("data/famed.db not present locally; nothing to check")

    violations = find_violations_in_tracked_files(repo_root, pattern)
    assert not violations, violations
