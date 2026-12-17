"""Allergy status from accepted History facts, for medication-facing reports."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from famed.history_tags import history_tag_key, load_history_fact_tags
from famed.record_tables import load_history_facts

_NO_KNOWN_PREFIXES = ("no known", "nkda", "nka", "no allergies")


def _accepted_allergy_statements(
    conn: sqlite3.Connection, person_id: str
) -> list[tuple[str, str, str]]:
    """Return (date, description, source file name) for accepted allergy facts.

    A drug reaction told in a visit note often has another category, so a fact the
    Clinical Interpreter tagged as an allergy or intolerance counts as well.
    """
    tags = load_history_fact_tags(conn)
    statements: list[tuple[str, str, str]] = []
    for record, fact in load_history_facts(conn, person_id):
        description = " ".join(str(fact.get("description") or "").split())
        if not description:
            continue
        tag = tags.get(history_tag_key(description))
        tagged = tag is not None and tag.body_system == "allergy_intolerance"
        if not tagged and str(fact.get("category") or "").casefold() != "allergy":
            continue
        date = str(fact.get("recorded_date") or record["event_date"] or "")
        source = str(record["source_file_name"] or Path(record["source_path"]).name)
        statements.append((date, description, source))
    return statements


def render_allergy_section(conn: sqlite3.Connection, person_id: str) -> list[str]:
    """Render the allergy status block.

    A documented allergy is never hidden by a later "no known allergies"
    statement; that disagreement is shown for the clinician to confirm.
    """
    statements = _accepted_allergy_statements(conn, person_id)
    documented = [s for s in statements if not s[1].casefold().startswith(_NO_KNOWN_PREFIXES)]
    no_known = sorted(s for s in statements if s[1].casefold().startswith(_NO_KNOWN_PREFIXES))
    lines = ["## Allergies", ""]
    if not statements:
        lines.extend(["- No allergy information recorded in the vault.", ""])
        return lines
    if not documented:
        latest = no_known[-1]
        lines.append(
            f"- No known allergies documented (most recent record {latest[0] or 'undated'}, "
            f"source: {latest[2]})."
        )
        lines.append("")
        return lines
    latest_by_description: dict[str, tuple[str, str, str]] = {}
    for statement in sorted(documented):
        latest_by_description[statement[1].casefold()] = statement
    for date, description, source in sorted(latest_by_description.values()):
        lines.append(f"- **{description}** — recorded {date or 'undated'} (source: {source})")
    latest_documented = max(s[0] for s in documented)
    later_no_known = [s for s in no_known if s[0] > latest_documented]
    if later_no_known:
        latest = later_no_known[-1]
        lines.extend(
            [
                "",
                f"> [!warning] A later record ({latest[0]}) states no known allergies;"
                " confirm allergy status with the clinician.",
            ]
        )
    lines.append("")
    return lines
