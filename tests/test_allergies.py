from __future__ import annotations

import sqlite3
from typing import Any

from famed.allergies import render_allergy_section
from famed.history_tags import record_history_fact_tags
from famed.record_tables import replace_history_record


def _write_history(
    conn: sqlite3.Connection, name: str, event_date: str, facts: list[dict[str, Any]]
) -> None:
    replace_history_record(
        conn,
        {
            "source_path": f"data/processed/dummy_alice/History/{name}",
            "event_date": event_date,
            "person_id": "dummy_alice",
            "source_file_name": name,
            "verification_status": "accepted",
        },
        accepted=facts,
    )


def _section(conn: sqlite3.Connection) -> str:
    return "\n".join(render_allergy_section(conn, "dummy_alice"))


def test_documented_allergy_is_listed_with_date_and_source() -> None:
    conn = sqlite3.connect(":memory:")
    _write_history(
        conn,
        "2020-05-01-visit.pdf",
        "2020-05-01",
        [{"description": "Example-drug allergy documented", "category": "allergy"}],
    )

    section = _section(conn)

    assert section.startswith("## Allergies")
    assert "Example-drug allergy documented" in section
    assert "2020-05-01" in section
    assert "source: 2020-05-01-visit.pdf" in section


def test_later_no_known_allergies_never_hides_a_documented_allergy() -> None:
    conn = sqlite3.connect(":memory:")
    _write_history(
        conn,
        "2020-05-01-a.pdf",
        "2020-05-01",
        [{"description": "Example-drug allergy documented", "category": "allergy"}],
    )
    _write_history(
        conn,
        "2022-01-01-b.pdf",
        "2022-01-01",
        [{"description": "No known allergies documented", "category": "allergy"}],
    )

    section = _section(conn)

    assert "Example-drug allergy documented" in section
    assert "2022-01-01" in section
    assert "confirm" in section.casefold()


def test_no_known_allergies_and_unknown_states_are_distinct() -> None:
    conn = sqlite3.connect(":memory:")
    unknown = _section(conn)
    _write_history(
        conn,
        "2021-02-02-visit.pdf",
        "2021-02-02",
        [{"description": "No known allergies documented", "category": "allergy"}],
    )
    nka = _section(conn)

    assert "No allergy information recorded" in unknown
    assert "No known allergies documented" in nka
    assert "2021-02-02" in nka


def test_reaction_tagged_as_intolerance_is_listed_whatever_its_category() -> None:
    conn = sqlite3.connect(":memory:")
    _write_history(
        conn,
        "2021-02-02-visit.pdf",
        "2021-02-02",
        [{"description": "No known allergies documented", "category": "allergy"}],
    )
    _write_history(
        conn,
        "2021-06-06-visit.pdf",
        "2021-06-06",
        [
            {"description": "Example-drug previously caused dizziness", "category": "other"},
            {"description": "Example joint pain", "category": "other"},
        ],
    )
    record_history_fact_tags(
        conn,
        [
            {
                "description": "Example-drug previously caused dizziness",
                "body_system": "allergy_intolerance",
                "relevance": "clinical",
            },
            {
                "description": "Example joint pain",
                "body_system": "musculoskeletal",
                "relevance": "clinical",
            },
        ],
    )

    section = _section(conn)

    assert "**Example-drug previously caused dizziness** — recorded 2021-06-06" in section
    assert "No known allergies" not in section
    assert "joint pain" not in section
