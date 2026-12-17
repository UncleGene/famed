"""Navigation tags for history facts (ADR-018).

The Clinical Interpreter (``fm-history-extract``) proposes one tag per distinct
fact description: the body system and body site the fact belongs to, and whether
it is clinical or administrative. This module validates a proposal against the
fixed vocabulary and stores it in ``history_fact_tags``. A tag is keyed by the
fact's normalized description, so it outlives re-imports and replays that
rebuild the fact rows. Tags only choose where a fact renders
(``medical-history-summary.md`` and the Allergies section of
``current-medications.md``); they never change the fact itself.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from famed.record_tables import ensure_record_tables
from famed.storage_contract import AUDIT_HISTORY_FACT_TAGS_RECORDED, log_audit_event

# Body system value -> report heading, in report order.
BODY_SYSTEMS: dict[str, str] = {
    "allergy_intolerance": "Allergies and Intolerances",
    "cardiovascular": "Cardiovascular",
    "respiratory": "Respiratory",
    "gastrointestinal": "Gastroenterology",
    "musculoskeletal": "Musculoskeletal",
    "neurological": "Neurology",
    "mental_health": "Mental Health",
    "endocrine_metabolic": "Endocrine and Metabolic",
    "genitourinary": "Kidney and Urinary",
    "reproductive_breast": "Reproductive and Breast",
    "hematology": "Hematology",
    "infectious": "Infectious Disease",
    "skin": "Dermatology",
    "ent": "Ear, Nose and Throat",
    "eye": "Ophthalmology",
    "dental": "Dental",
    "general": "General",
    "medications": "Medications",
    "prevention": "Prevention",
    "family_history": "Family History",
    "social_history": "Social History",
}
RELEVANCE_VALUES = ("clinical", "administrative")
_MAX_BODY_SITE_LENGTH = 40
_MAX_FINDING_LENGTH = 80


class HistoryTagError(ValueError):
    """A proposed history-fact tag does not fit the tag vocabulary."""


@dataclass(frozen=True)
class HistoryFactTag:
    body_system: str
    body_site: str | None
    relevance: str
    # The one finding the description states, shared by same-day restatements.
    finding: str | None = None

    @property
    def area(self) -> str:
        return BODY_SYSTEMS[self.body_system]

    @property
    def issue(self) -> str:
        return self.body_site or self.area


def history_tag_key(description: str) -> str:
    """Return the key a description's tag is stored under: casefolded, single-spaced."""
    return " ".join(description.casefold().split())


def _validated_tag(row: Mapping[str, Any]) -> tuple[str, HistoryFactTag]:
    description = str(row.get("description") or "").strip()
    if not description:
        raise HistoryTagError("each tag needs the fact description it applies to")
    body_system = str(row.get("body_system") or "").strip()
    if body_system not in BODY_SYSTEMS:
        raise HistoryTagError(f"{description!r}: unknown body_system {body_system!r}")
    relevance = str(row.get("relevance") or "").strip()
    if relevance not in RELEVANCE_VALUES:
        raise HistoryTagError(f"{description!r}: relevance must be one of {RELEVANCE_VALUES}")
    body_site = " ".join(str(row.get("body_site") or "").split()) or None
    if body_site is not None:
        if len(body_site) > _MAX_BODY_SITE_LENGTH:
            raise HistoryTagError(
                f"{description!r}: body_site is longer than {_MAX_BODY_SITE_LENGTH} characters"
            )
        body_site = body_site[0].upper() + body_site[1:]
    finding = " ".join(str(row.get("finding") or "").split()) or None
    if finding is not None and len(finding) > _MAX_FINDING_LENGTH:
        raise HistoryTagError(
            f"{description!r}: finding is longer than {_MAX_FINDING_LENGTH} characters"
        )
    return history_tag_key(description), HistoryFactTag(body_system, body_site, relevance, finding)


def record_history_fact_tags(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    """Validate every proposed tag, then store them all; a tag replaces an older one.

    Rows hold ``description``, ``body_system``, ``body_site`` (optional),
    ``relevance`` and ``finding`` (optional). Nothing is stored when any row is
    invalid.
    """
    validated = dict(_validated_tag(row) for row in rows)
    if not validated:
        return 0
    ensure_record_tables(conn)
    conn.executemany(
        "INSERT OR REPLACE INTO history_fact_tags "
        "(description_key, body_system, body_site, relevance, finding) VALUES (?, ?, ?, ?, ?)",
        [
            (key, tag.body_system, tag.body_site, tag.relevance, tag.finding)
            for key, tag in sorted(validated.items())
        ],
    )
    log_audit_event(
        conn,
        event_type=AUDIT_HISTORY_FACT_TAGS_RECORDED,
        subject_type="history_fact_tags",
        message=f"recorded {len(validated)} history fact tag(s)",
    )
    return len(validated)


def load_history_fact_tags(conn: sqlite3.Connection) -> dict[str, HistoryFactTag]:
    ensure_record_tables(conn)
    return {
        str(key): HistoryFactTag(str(system), site, str(relevance), finding)
        for key, system, site, relevance, finding in conn.execute(
            "SELECT description_key, body_system, body_site, relevance, finding "
            "FROM history_fact_tags"
        )
        if system in BODY_SYSTEMS
    }


def untagged_history_descriptions(
    conn: sqlite3.Connection, person_id: str | None = None
) -> list[str]:
    """Return accepted, non-vital fact descriptions that have no tag yet."""
    ensure_record_tables(conn)
    query = (
        "SELECT DISTINCT f.description FROM history_facts f "
        "JOIN history_records r USING (source_path, event_date) "
        "WHERE f.fact_status = 'accepted' AND COALESCE(f.category, '') <> 'vital_sign' "
        "AND COALESCE(f.description, '') <> ''"
    )
    params: list[str] = []
    if person_id is not None:
        query += " AND r.person_id = ?"
        params.append(person_id)
    tagged = set(load_history_fact_tags(conn))
    untagged: dict[str, str] = {}
    for (description,) in conn.execute(query, params):
        key = history_tag_key(str(description))
        if key not in tagged:
            untagged.setdefault(key, str(description))
    return sorted(untagged.values(), key=str.casefold)


def copy_history_fact_tags(source_db: Path, target: sqlite3.Connection) -> None:
    """Carry every tag from a read-only source database into ``target``."""
    ensure_record_tables(target)
    with sqlite3.connect(f"file:{source_db}?mode=ro", uri=True) as source:
        columns = {row[1] for row in source.execute("PRAGMA table_info(history_fact_tags)")}
        finding = "finding" if "finding" in columns else "NULL"
        rows = (
            source.execute(
                "SELECT description_key, body_system, body_site, relevance, "
                f"{finding} FROM history_fact_tags"
            ).fetchall()
            if columns
            else []
        )
    target.executemany(
        "INSERT OR REPLACE INTO history_fact_tags "
        "(description_key, body_system, body_site, relevance, finding) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
