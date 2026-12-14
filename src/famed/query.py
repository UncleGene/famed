"""Question context for one person: generated reports plus famed.db records (ADR-045)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

from famed.record_tables import load_history_facts
from famed.report_rendering import markdown_table_cell
from famed.vault_layout import PLACEHOLDER_SUFFIX, person_dir

_FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---", re.DOTALL)

_EXPECTED_REPORTS: frozenset[str] = frozenset(
    {
        "lab-results.md",
        "current-medications.md",
        "medical-history-summary.md",
    }
)


class QueryEngine(Protocol):
    def answer(self, context: str, question: str) -> str: ...


_CATEGORY_LABELS: dict[str, str] = {
    "Reports": "Reports (authoritative summaries)",
    "Labs": "Lab Results (famed.db)",
    "Medications": "Medications (famed.db)",
    "History": "History Facts (famed.db)",
}


@dataclass
class ContextBlock:
    relative_name: str
    content: str
    verified: bool


def _parse_front_matter(content: str) -> dict[str, Any]:
    match = _FRONT_MATTER_RE.match(content)
    if not match:
        return {}
    try:
        return dict(yaml.safe_load(match.group(1)) or {})
    except Exception:
        return {}


def _report_blocks(reports_dir: Path) -> list[ContextBlock]:
    if not reports_dir.is_dir():
        return []
    blocks: list[ContextBlock] = []
    for path in sorted(reports_dir.glob("*.md")):
        # The person page is navigation and identity, and placeholders are not reports.
        if path.stem == reports_dir.name or path.name.endswith(PLACEHOLDER_SUFFIX):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        verified = _parse_front_matter(content).get("verification_status") != "needs_review"
        blocks.append(ContextBlock(f"Reports/{path.name}", content, verified))
    return blocks


def _table(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    lines += ["| " + " | ".join(markdown_table_cell(v) for v in row) + " |" for row in rows]
    return "\n".join(lines)


def _record_blocks(conn: sqlite3.Connection, person_id: str) -> list[ContextBlock]:
    """Labs, medications and History facts, each row citing its retained source."""
    blocks: list[ContextBlock] = []
    labs = conn.execute(
        "SELECT test_name, COALESCE(value_text, value), unit, reference_range_low, "
        "reference_range_high, observed_at, source_type, source_path FROM lab_results "
        "WHERE person_id = ? ORDER BY observed_at, test_name COLLATE NOCASE",
        (person_id,),
    ).fetchall()
    if labs:
        headers = ("Test", "Value", "Unit", "Low", "High", "Observed", "Kind", "Source")
        blocks.append(ContextBlock("Labs/lab_results", _table(headers, labs), True))
    medications = conn.execute(
        "SELECT medication_name, medication_type, dose, frequency, status, start_date, "
        "end_date, source_type, source_path FROM medications WHERE person_id = ? "
        "ORDER BY medication_name COLLATE NOCASE, start_date",
        (person_id,),
    ).fetchall()
    if medications:
        headers = ("Medication", "Type", "Dose", "Frequency", "Status", "Start", "End", "Kind")
        blocks.append(
            ContextBlock(
                "Medications/medications",
                _table((*headers, "Source"), medications),
                True,
            )
        )
    by_status: dict[bool, list[tuple[Any, ...]]] = {True: [], False: []}
    for record, fact in load_history_facts(conn, person_id):
        by_status[record["verification_status"] != "needs_review"].append(
            (
                fact.get("description"),
                fact.get("category"),
                fact.get("recorded_date") or record["event_date"],
                fact.get("confidence"),
                record["source_path"],
            )
        )
    headers = ("Fact", "Category", "Date", "Confidence", "Source")
    for verified, rows in ((True, by_status[True]), (False, by_status[False])):
        if rows:
            name = "History/history_facts" + ("" if verified else " (needs review)")
            blocks.append(ContextBlock(name, _table(headers, rows), verified))
    return blocks


def collect_person_context(
    conn: sqlite3.Connection, vault_root: Path, person_id: str
) -> list[ContextBlock]:
    """Return the person's reports, then their labs, medications and History facts."""
    reports = _report_blocks(person_dir(vault_root, person_id))
    return [*reports, *_record_blocks(conn, person_id)]


def list_person_ids(conn: sqlite3.Connection) -> list[str]:
    """Return sorted person IDs stored in famed.db."""
    return [str(row[0]) for row in conn.execute("SELECT id FROM persons ORDER BY id")]


def _missing_reports(notes: list[ContextBlock]) -> list[str]:
    present = {Path(n.relative_name).name for n in notes if n.relative_name.startswith("Reports/")}
    return sorted(_EXPECTED_REPORTS - present)


def format_query_context(notes: list[ContextBlock], person_id: str) -> str:
    """Render the context blocks as one structured prompt context."""
    missing = _missing_reports(notes)
    parts: list[str] = [f"=== HEALTH RECORD CONTEXT FOR {person_id} ==="]
    if missing:
        parts.append(f"\nMissing expected reports (not yet generated): {', '.join(missing)}")

    current_category = ""
    for note in notes:
        category = note.relative_name.split("/")[0]
        if category != current_category:
            current_category = category
            label = _CATEGORY_LABELS.get(category, category)
            parts.append(f"\n--- {label} ---")
        header = f"\n## [{note.relative_name}]"
        if not note.verified:
            header += "\n[UNVERIFIED — not yet reviewed by caregiver]"
        parts.append(header)
        parts.append(note.content)

    return "\n".join(parts)


def answer_vault_question(
    conn: sqlite3.Connection,
    vault_root: Path,
    person_id: str,
    question: str,
    engine: QueryEngine,
) -> str:
    """Assemble the context for *person_id* and return the engine's answer."""
    notes = collect_person_context(conn, vault_root, person_id)
    context = format_query_context(notes, person_id)
    return engine.answer(context, question)
