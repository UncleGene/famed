"""Navigation tags for history facts (ADR-018).

The Clinical Interpreter (``fm-history-extract``) proposes one tag per distinct
fact description: the body system and body site the fact belongs to, and whether
it is clinical or administrative. This module validates a proposal against the
fixed vocabulary and stores it in ``history_fact_tags``. A tag is keyed by the
fact's normalized description, so it outlives re-imports and replays that
rebuild the fact rows. Tags only choose where a fact renders
(``medical-history-summary.md`` and the Allergies section of
``current-medications.md``) and, for a medication fact, name the drug and what
the source did to it so pending review can check the medication list; they
never change the fact itself.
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
# What a medication fact says happened to its drug. A start, change or stop must
# reach the medication list; a temporary hold or a fact naming no change need not.
MEDICATION_ACTIONS = ("start", "change", "stop", "hold", "none")
LIST_CHANGING_ACTIONS = frozenset({"start", "change", "stop"})
_MAX_MEDICATION_LENGTH = 60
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
    # For a medication fact: the drug's generic name and what the source did to it.
    medication: str | None = None
    medication_action: str | None = None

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
    medication = " ".join(str(row.get("medication") or "").casefold().split()) or None
    if medication is not None and len(medication) > _MAX_MEDICATION_LENGTH:
        raise HistoryTagError(
            f"{description!r}: medication is longer than {_MAX_MEDICATION_LENGTH} characters"
        )
    medication_action = str(row.get("medication_action") or "").strip() or None
    if medication_action is not None and medication_action not in MEDICATION_ACTIONS:
        raise HistoryTagError(
            f"{description!r}: medication_action must be one of {MEDICATION_ACTIONS}"
        )
    if medication is not None and medication_action is None:
        raise HistoryTagError(f"{description!r}: a medication needs a medication_action")
    if medication_action in LIST_CHANGING_ACTIONS and medication is None:
        raise HistoryTagError(f"{description!r}: a {medication_action} needs the medication")
    return history_tag_key(description), HistoryFactTag(
        body_system, body_site, relevance, finding, medication, medication_action
    )


_TAG_COLUMNS = (
    "description_key",
    "body_system",
    "body_site",
    "relevance",
    "finding",
    "medication",
    "medication_action",
)
_INSERT_TAG_SQL = (
    f"INSERT OR REPLACE INTO history_fact_tags ({', '.join(_TAG_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _TAG_COLUMNS)})"
)


def record_history_fact_tags(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    """Validate every proposed tag, then store them all; a tag replaces an older one.

    Rows hold ``description``, ``body_system``, ``body_site`` (optional),
    ``relevance``, ``finding`` (optional) and, for a medication fact,
    ``medication`` and ``medication_action``. Nothing is stored when any row is
    invalid.
    """
    validated = dict(_validated_tag(row) for row in rows)
    if not validated:
        return 0
    ensure_record_tables(conn)
    conn.executemany(
        _INSERT_TAG_SQL,
        [
            (
                key,
                tag.body_system,
                tag.body_site,
                tag.relevance,
                tag.finding,
                tag.medication,
                tag.medication_action,
            )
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
        str(key): HistoryFactTag(str(system), site, str(relevance), finding, drug, action)
        for key, system, site, relevance, finding, drug, action in conn.execute(
            f"SELECT {', '.join(_TAG_COLUMNS)} FROM history_fact_tags"
        )
        if system in BODY_SYSTEMS
    }


def untagged_history_descriptions(
    conn: sqlite3.Connection, person_id: str | None = None
) -> list[str]:
    """Return accepted, non-vital fact descriptions that have no complete tag yet.

    A medication fact's tag is complete only with a ``medication_action``.
    """
    ensure_record_tables(conn)
    query = (
        "SELECT DISTINCT f.description, f.category FROM history_facts f "
        "JOIN history_records r USING (source_path, event_date) "
        "WHERE f.fact_status = 'accepted' AND COALESCE(f.category, '') <> 'vital_sign' "
        "AND COALESCE(f.description, '') <> ''"
    )
    params: list[str] = []
    if person_id is not None:
        query += " AND r.person_id = ?"
        params.append(person_id)
    tags = load_history_fact_tags(conn)
    untagged: dict[str, str] = {}
    for description, category in conn.execute(query, params):
        key = history_tag_key(str(description))
        tag = tags.get(key)
        if tag is None or (category == "medication" and tag.medication_action is None):
            untagged.setdefault(key, str(description))
    return sorted(untagged.values(), key=str.casefold)


def copy_history_fact_tags(source_db: Path, target: sqlite3.Connection) -> None:
    """Carry every tag from a read-only source database into ``target``."""
    ensure_record_tables(target)
    with sqlite3.connect(f"file:{source_db}?mode=ro", uri=True) as source:
        columns = {row[1] for row in source.execute("PRAGMA table_info(history_fact_tags)")}
        selected = ", ".join(column if column in columns else "NULL" for column in _TAG_COLUMNS)
        rows = (
            source.execute(f"SELECT {selected} FROM history_fact_tags").fetchall()
            if columns
            else []
        )
    target.executemany(_INSERT_TAG_SQL, rows)
