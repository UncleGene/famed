"""History-fact navigation tags (ADR-018)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed.history_tags import (
    HistoryTagError,
    copy_history_fact_tags,
    history_tag_key,
    load_history_fact_tags,
    record_history_fact_tags,
    untagged_history_descriptions,
)
from famed.record_tables import replace_history_record
from famed.setup import SCHEMA_SQL


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA_SQL)
    return conn


def _tag(description: str, **overrides: str | None) -> dict[str, str | None]:
    return {
        "description": description,
        "body_system": "musculoskeletal",
        "body_site": "right elbow",
        "relevance": "clinical",
        **overrides,
    }


def test_record_and_load_normalizes_key_and_site() -> None:
    conn = _conn()
    assert record_history_fact_tags(conn, [_tag("  Dummy  Elbow pain ")]) == 1

    tags = load_history_fact_tags(conn)

    tag = tags[history_tag_key("dummy elbow pain")]
    assert (tag.area, tag.issue, tag.relevance) == ("Musculoskeletal", "Right elbow", "clinical")
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type = 'history_fact_tags_recorded'"
    ).fetchone() == (1,)


@pytest.mark.parametrize(
    "overrides",
    [
        {"body_system": "elbows"},
        {"relevance": "maybe"},
        {"body_site": "x" * 41},
        {"description": ""},
    ],
)
def test_invalid_tag_rejects_the_whole_batch(overrides: dict[str, str]) -> None:
    conn = _conn()
    with pytest.raises(HistoryTagError):
        bad = {**_tag("Dummy bad"), **overrides}
        record_history_fact_tags(conn, [_tag("Dummy valid fact"), bad])
    assert load_history_fact_tags(conn) == {}


def test_untagged_descriptions_skip_vitals_refuted_and_tagged_facts() -> None:
    conn = _conn()
    replace_history_record(
        conn,
        {
            "source_path": "data/processed/dummy_alice/History/a.pdf",
            "event_date": "2021-01-01",
            "person_id": "dummy_alice",
            "verification_status": "accepted",
        },
        accepted=[
            {"description": "Dummy tagged", "category": "diagnosis"},
            {"description": "Dummy untagged", "category": "diagnosis"},
            {"description": "Pulse", "category": "vital_sign", "value": "60"},
            {"description": "Dummy drug started", "category": "medication"},
        ],
        refuted=[{"description": "Dummy refuted", "category": "diagnosis"}],
    )
    record_history_fact_tags(conn, [_tag("dummy TAGGED"), _tag("Dummy drug started")])

    assert untagged_history_descriptions(conn) == ["Dummy drug started", "Dummy untagged"]
    assert untagged_history_descriptions(conn, "dummy_bob") == []


def test_copy_history_fact_tags_carries_tags_into_target(tmp_path: Path) -> None:
    source_db = tmp_path / "source.db"
    with sqlite3.connect(source_db) as source:
        source.executescript(SCHEMA_SQL)
        record_history_fact_tags(source, [_tag("Dummy elbow pain")])
    target = _conn()

    copy_history_fact_tags(source_db, target)

    assert set(load_history_fact_tags(target)) == {"dummy elbow pain"}


def test_finding_round_trips_and_old_tables_gain_the_column(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as old:
        old.executescript(SCHEMA_SQL)
        old.execute("DROP TABLE history_fact_tags")
        old.execute(
            "CREATE TABLE history_fact_tags (description_key TEXT PRIMARY KEY, "
            "body_system TEXT NOT NULL, body_site TEXT, relevance TEXT NOT NULL) WITHOUT ROWID"
        )
        old.execute(
            "INSERT INTO history_fact_tags VALUES ('dummy old', 'general', NULL, 'clinical')"
        )
    target = _conn()
    copy_history_fact_tags(db, target)
    with sqlite3.connect(db) as upgraded:
        record_history_fact_tags(upgraded, [_tag("Dummy elbow pain", finding="  Elbow  pain ")])
        tags = load_history_fact_tags(upgraded)

    assert tags["dummy elbow pain"].finding == "Elbow pain"
    assert tags["dummy old"].finding is None
    assert load_history_fact_tags(target)["dummy old"].finding is None


def test_overlong_finding_is_rejected() -> None:
    with pytest.raises(HistoryTagError):
        record_history_fact_tags(_conn(), [_tag("Dummy fact", finding="x" * 81)])


def test_medication_tag_round_trips_and_carries_into_a_rebuild(tmp_path: Path) -> None:
    source_db = tmp_path / "source.db"
    with sqlite3.connect(source_db) as source:
        source.executescript(SCHEMA_SQL)
        record_history_fact_tags(
            source,
            [_tag("Dummydrug started", medication="  Dummy  Drug ", medication_action="start")],
        )
        tag = load_history_fact_tags(source)["dummydrug started"]
    target = _conn()
    copy_history_fact_tags(source_db, target)

    assert (tag.medication, tag.medication_action) == ("dummy drug", "start")
    assert load_history_fact_tags(target)["dummydrug started"] == tag


@pytest.mark.parametrize(
    "overrides",
    [
        {"medication": "dummydrug"},
        {"medication_action": "start"},
        {"medication": "dummydrug", "medication_action": "taper"},
        {"medication": "x" * 61, "medication_action": "stop"},
    ],
)
def test_invalid_medication_tag_is_rejected(overrides: dict[str, str]) -> None:
    with pytest.raises(HistoryTagError):
        record_history_fact_tags(_conn(), [_tag("Dummy fact", **overrides)])


def test_hold_or_no_change_needs_no_medication() -> None:
    conn = _conn()
    record_history_fact_tags(conn, [_tag("No medications documented", medication_action="none")])

    assert load_history_fact_tags(conn)["no medications documented"].medication_action == "none"
