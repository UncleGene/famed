#!/usr/bin/env python3
"""Person identity: famed.db is its only store; person pages are generated views (ADR-045)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import yaml

from famed.person_overview import render_person_overview
from famed.vault_layout import (
    DOCTOR_VISIT_PACKETS_DIRNAME,
    LEGACY_PERSONS_DIRNAME,
    LEGACY_RECORDS_DIRNAME,
    PLACEHOLDER_SUFFIX,
    person_dir,
    person_page_path,
)

RELATIONSHIP_TYPE_ALIASES = {
    "mother": "parent",
    "father": "parent",
    "mom": "parent",
    "dad": "parent",
    "son": "child",
    "daughter": "child",
    "wife": "spouse",
    "husband": "spouse",
    "partner": "spouse",
}
ALLOWED_RELATIONSHIP_TYPES = {
    "parent",
    "child",
    "spouse",
    "sibling",
    "grandparent",
    "grandchild",
    "guardian",
}
RECIPROCAL_RELATIONSHIP_TYPE: dict[str, str | None] = {
    "parent": "child",
    "child": "parent",
    "spouse": "spouse",
    "sibling": "sibling",
    "grandparent": "grandchild",
    "grandchild": "grandparent",
    "guardian": None,
}
SOURCE_REFERENCE_FIELDS = ("source_path", "source_file_name")
RETAINED_SOURCE_PATH_PREFIX = ("data", "processed")
LEGACY_VAULT_DIRNAMES = {LEGACY_RECORDS_DIRNAME, LEGACY_PERSONS_DIRNAME}
COMMON_FRONT_MATTER_FIELDS = {
    "person_id",
    "record_type",
    "source_path",
    "source_file_name",
}
PERSON_FRONT_MATTER_FIELDS = {
    "display_name",
    "legal_name",
    "birth_year",
    "birth_date",
    "sex",
    "identifiers",
    "relationships",
}
LAB_FRONT_MATTER_FIELDS = {
    "observed_at",
    "loinc_code",
    "test_name",
    "value",
    "unit",
    "reference_range_low",
    "reference_range_high",
    "source_type",
    "projection_role",
    "tests",
}
REPORT_FRONT_MATTER_FIELDS = {
    "report_type",
    "generated_at",
    "source_reports",
    "missing_reports",
    "keep",
    "stale_reports",
    "unreviewed_reports",
    "active_findings_count",
    "family_history_sources",
    "synthesis_status",
    "synthesis_generated_at",
    "synthesis_inputs_digest",
    "verification_status",
    "pending_review_count",
}
INSIGHT_FRONT_MATTER_FIELDS = {"date", "domain", "evidence_tier", "sources"}
MEDICATION_FRONT_MATTER_FIELDS = {
    "category",
    "date",
    "source",
    "projection_role",
    "superseded_by",
}
IMMUNIZATION_FRONT_MATTER_FIELDS = {"event_date"}
HISTORY_FRONT_MATTER_FIELDS = {
    "event_date",
    "title",
    "provider",
    "icd10_codes",
    "summary",
    "verification_status",
    "extraction_mode",
    "accepted_facts",
    "refuted_facts",
    "excluded_low_confidence_count",
}
GENETIC_NOTE_FRONT_MATTER_FIELDS = {"source", "summary"}
PLACEHOLDER_FRONT_MATTER_FIELDS = {"category", "review_status", "source_type"}
KNOWN_RECORD_TYPE_FIELDS: dict[str, set[str]] = {
    "person": COMMON_FRONT_MATTER_FIELDS | PERSON_FRONT_MATTER_FIELDS,
    "lab_result": COMMON_FRONT_MATTER_FIELDS | LAB_FRONT_MATTER_FIELDS,
    "lab_panel": COMMON_FRONT_MATTER_FIELDS | LAB_FRONT_MATTER_FIELDS,
    "report": COMMON_FRONT_MATTER_FIELDS | REPORT_FRONT_MATTER_FIELDS,
    "insight": COMMON_FRONT_MATTER_FIELDS | INSIGHT_FRONT_MATTER_FIELDS,
    "medication": COMMON_FRONT_MATTER_FIELDS | MEDICATION_FRONT_MATTER_FIELDS,
    "immunization": COMMON_FRONT_MATTER_FIELDS | IMMUNIZATION_FRONT_MATTER_FIELDS,
    "history": COMMON_FRONT_MATTER_FIELDS | HISTORY_FRONT_MATTER_FIELDS,
    "history_correction": COMMON_FRONT_MATTER_FIELDS | {"title", "refutations"},
    "genetic_note": COMMON_FRONT_MATTER_FIELDS | GENETIC_NOTE_FRONT_MATTER_FIELDS,
    "category_placeholder": COMMON_FRONT_MATTER_FIELDS | PLACEHOLDER_FRONT_MATTER_FIELDS,
    "protocol": COMMON_FRONT_MATTER_FIELDS,
}
INDEX_RECORD_TYPE_SUFFIX = "_index"
REQUIRED_RECORD_TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "lab_panel": ("observed_at", "source_type"),
    "lab_result": ("observed_at", "test_name", "source_type"),
    "category_placeholder": ("category", "review_status", "source_type", "source_path"),
    "report": ("report_type", "generated_at"),
}


class PersonSyncError(ValueError):
    """Raised when person payloads are invalid."""


@dataclass(frozen=True)
class NoteValidationIssue:
    """One vault note validation issue, with path context for CLI output."""

    path: Path
    message: str


def normalize_relationship_type(raw_relationship_type: Any) -> str:
    relationship_type = str(raw_relationship_type or "").strip().lower().replace(" ", "-")
    relationship_type = RELATIONSHIP_TYPE_ALIASES.get(relationship_type, relationship_type)

    if not relationship_type:
        raise PersonSyncError("relationship_type is required for each relationship")

    if relationship_type not in ALLOWED_RELATIONSHIP_TYPES:
        allowed = ", ".join(sorted(ALLOWED_RELATIONSHIP_TYPES))
        raise PersonSyncError(
            "unsupported relationship_type "
            f"{relationship_type!r}. Allowed values: {allowed}. "
            "Direction is from this person to target_person_id."
        )

    return relationship_type


_PERSON_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")
_RESERVED_PERSON_IDS = {LEGACY_RECORDS_DIRNAME.lower(), LEGACY_PERSONS_DIRNAME.lower()}


def normalize_person_id(raw_person_id: Any) -> str:
    person_id = str(raw_person_id or "").strip().lower().replace(" ", "-")
    if not person_id:
        raise PersonSyncError("person_id is required")
    # The id names the person's top-level vault folder (ADR-010).
    if not _PERSON_ID_PATTERN.fullmatch(person_id) or person_id in _RESERVED_PERSON_IDS:
        raise PersonSyncError(
            f"person_id {person_id!r} must be lowercase letters, digits, '-' or '_', "
            "start with a letter or digit, and not name a vault folder"
        )
    return person_id


def normalize_birth_year(raw_birth_year: Any) -> int | None:
    if raw_birth_year in (None, "", "null"):
        return None
    if isinstance(raw_birth_year, int):
        return raw_birth_year
    try:
        return int(str(raw_birth_year).strip())
    except ValueError as exc:
        raise PersonSyncError(f"birth_year must be an integer, got: {raw_birth_year!r}") from exc


def normalize_relationships(raw_relationships: Any) -> list[dict[str, str]]:
    if raw_relationships in (None, ""):
        return []

    if not isinstance(raw_relationships, list):
        raise PersonSyncError("relationships must be a list")

    items = cast(list[Any], raw_relationships)  # type: ignore[redundant-cast]
    normalized: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            if ":" not in item:
                raise PersonSyncError(
                    "string relationships must use '<relationship_type>:<target_person_id>' format"
                )
            relationship_type, target_person_id = item.split(":", 1)
        elif isinstance(item, dict):
            item_d = cast(dict[str, Any], item)
            relationship_type = str(
                item_d.get("relationship_type")
                or item_d.get("type")
                or item_d.get("relation")
                or ""
            )
            target_person_id = str(item_d.get("target_person_id") or item_d.get("person_id") or "")
        else:
            raise PersonSyncError("relationship entries must be strings or dictionaries")

        relationship_type = normalize_relationship_type(relationship_type)
        target_person_id = normalize_person_id(target_person_id)

        normalized.append(
            {
                "relationship_type": relationship_type,
                "target_person_id": target_person_id,
            }
        )

    return normalized


def relationship_key(relationship: dict[str, str]) -> tuple[str, str]:
    return relationship["relationship_type"], relationship["target_person_id"]


def merge_relationships(
    existing: list[dict[str, str]], incoming: list[dict[str, str]]
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for relationship in [*existing, *incoming]:
        key = relationship_key(relationship)
        if key in seen:
            continue
        seen.add(key)
        merged.append(relationship)

    return merged


def reciprocal_relationship(
    relationship: dict[str, str], source_person_id: str
) -> dict[str, str] | None:
    reciprocal_type = RECIPROCAL_RELATIONSHIP_TYPE.get(relationship["relationship_type"])
    if not reciprocal_type:
        return None

    return {
        "relationship_type": reciprocal_type,
        "target_person_id": source_person_id,
    }


def infer_parent_relationships_from_siblings(
    person: dict[str, Any],
    load_person_by_id: Callable[[str], dict[str, Any] | None],
) -> list[dict[str, str]]:
    existing = {(r["relationship_type"], r["target_person_id"]) for r in person["relationships"]}
    inferred: list[dict[str, str]] = []

    for relationship in person["relationships"]:
        if relationship["relationship_type"] != "sibling":
            continue

        sibling_id = relationship["target_person_id"]
        sibling_person = load_person_by_id(sibling_id)
        if not sibling_person:
            continue

        for sibling_rel in sibling_person.get("relationships", []):
            if sibling_rel.get("relationship_type") != "parent":
                continue

            parent_id = sibling_rel.get("target_person_id")
            key = ("parent", parent_id)
            if not parent_id or parent_id == person["person_id"] or key in existing:
                continue

            inferred.append({"relationship_type": "parent", "target_person_id": parent_id})
            existing.add(key)

    return inferred


def apply_relationship_closure(persons_by_id: dict[str, dict[str, Any]]) -> set[str]:
    """Add inferred and reciprocal relationships among already-known people.

    Unknown relationship targets are left unresolved; creating new people requires
    explicit human input because it changes the family graph's domain truth.
    """
    changed_ids: set[str] = set()

    def add_reciprocal_links() -> None:
        for source_id, source_person in list(persons_by_id.items()):
            for relationship in source_person["relationships"]:
                reciprocal = reciprocal_relationship(relationship, source_id)
                if reciprocal is None:
                    continue

                target_id = relationship["target_person_id"]
                target_person = persons_by_id.get(target_id)
                if target_person is None:
                    continue

                merged = merge_relationships(target_person["relationships"], [reciprocal])
                if merged != target_person["relationships"]:
                    target_person["relationships"] = merged
                    changed_ids.add(target_id)

    add_reciprocal_links()

    for person_id, person in list(persons_by_id.items()):
        inferred = infer_parent_relationships_from_siblings(person, persons_by_id.get)
        if inferred:
            merged = merge_relationships(person["relationships"], inferred)
            if merged != person["relationships"]:
                person["relationships"] = merged
                changed_ids.add(person_id)

    add_reciprocal_links()

    return changed_ids


_PARENT_CHILD_MIN_AGE_GAP = 12
_GRANDPARENT_MIN_AGE_GAP = 24

# Only check relationships that assert "the target is older than me" to avoid
# duplicate warnings from reciprocal pairs.
_OLDER_PERSON_RELATIONSHIP_TYPES: dict[str, int] = {
    "parent": _PARENT_CHILD_MIN_AGE_GAP,
    "grandparent": _GRANDPARENT_MIN_AGE_GAP,
}


def check_relationship_age_plausibility(
    persons_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Return warning strings for parent/grandparent relationships where birth years
    contradict the declared relationship type.

    Only checks relationships where the target is expected to be *older* than the
    subject (parent, grandparent), so each problematic pair produces exactly one
    warning even when both reciprocal links are present.  Skips checks when either
    party lacks a birth_year.
    """
    warnings: list[str] = []
    for person_id, person in persons_by_id.items():
        person_year: int | None = person.get("birth_year")
        if person_year is None:
            continue
        for rel in person.get("relationships", []):
            rel_type = rel.get("relationship_type", "")
            min_gap = _OLDER_PERSON_RELATIONSHIP_TYPES.get(rel_type)
            if min_gap is None:
                continue
            target_id = rel.get("target_person_id", "")
            target = persons_by_id.get(target_id)
            if target is None:
                continue
            target_year: int | None = target.get("birth_year")
            if target_year is None:
                continue
            # Target should be at least min_gap years older than person.
            actual_gap = person_year - target_year
            if actual_gap < min_gap:
                target_name = target.get("display_name") or target_id
                person_name = person.get("display_name") or person_id
                warnings.append(
                    f"{person_name} ({person_year}) lists {target_name} ({target_year}) "
                    f"as {rel_type}, but the age gap is {actual_gap} year(s) "
                    f"(expected ≥{min_gap}). Check relationship direction."
                )
    return warnings


def person_payload_from_mapping(raw_data: dict[str, Any], source_label: str) -> dict[str, Any]:
    person_id = normalize_person_id(raw_data.get("person_id"))
    display_name = str(raw_data.get("display_name") or "").strip()
    if not display_name:
        raise PersonSyncError(f"display_name is required in {source_label}")

    birth_year = normalize_birth_year(raw_data.get("birth_year"))
    if birth_year is None:
        raise PersonSyncError(f"birth_year is required in {source_label}")

    sex = str(raw_data.get("sex_at_birth") or raw_data.get("sex") or "").strip().lower()
    if not sex:
        raise PersonSyncError(f"sex is required in {source_label}")

    payload: dict[str, Any] = {
        "person_id": person_id,
        "display_name": display_name,
        "birth_year": birth_year,
        "sex": sex,
        "relationships": normalize_relationships(raw_data.get("relationships") or []),
    }

    # Optional identity fields.
    legal_name = str(raw_data.get("legal_name") or "").strip()
    if legal_name:
        payload["legal_name"] = legal_name

    birth_date = str(raw_data.get("birth_date") or "").strip()
    if birth_date:
        payload["birth_date"] = birth_date

    identifiers = raw_data.get("identifiers")
    if identifiers and isinstance(identifiers, list) and len(identifiers) > 0:
        payload["identifiers"] = identifiers

    return payload


def load_person_from_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        raw_parsed: Any = yaml.safe_load(handle)

    raw_data: dict[str, Any] = (
        cast(dict[str, Any], raw_parsed) if isinstance(raw_parsed, dict) else {}
    )
    if not raw_parsed or not isinstance(raw_parsed, dict):
        raise PersonSyncError(f"YAML in {path} must be a mapping")

    return person_payload_from_mapping(raw_data, str(path))


def parse_front_matter(markdown_content: str) -> dict[str, Any]:
    if not markdown_content.startswith("---\n"):
        raise PersonSyncError("missing YAML front matter")

    end_marker_index = markdown_content.find("\n---\n", 4)
    if end_marker_index == -1:
        raise PersonSyncError("front matter is not terminated with '---'")

    raw_front_matter = markdown_content[4:end_marker_index]
    raw_parsed = yaml.safe_load(raw_front_matter)
    front_matter: dict[str, Any] = (
        cast(dict[str, Any], raw_parsed) if isinstance(raw_parsed, dict) else {}
    )

    return front_matter


_SEX_LABELS = {"m": "male", "f": "female"}


def render_person_note(vault_root: Path, person: dict[str, Any]) -> str:
    front_matter: dict[str, Any] = {
        "person_id": person["person_id"],
        "record_type": "person",
        "display_name": person["display_name"],
    }
    if person.get("legal_name"):
        front_matter["legal_name"] = person["legal_name"]
    front_matter["birth_year"] = person["birth_year"]
    if person.get("birth_date"):
        front_matter["birth_date"] = person["birth_date"]
    front_matter["sex"] = person["sex"]
    if person.get("identifiers"):
        front_matter["identifiers"] = person["identifiers"]
    front_matter["relationships"] = person["relationships"]
    yaml_block = yaml.safe_dump(front_matter, sort_keys=False, allow_unicode=False).strip()

    folder = person_dir(vault_root, person["person_id"])
    return (
        f"---\n{yaml_block}\n---\n\n"
        f"# {person['display_name']}\n\n"
        f"_Born {person['birth_year']} · {_SEX_LABELS.get(person['sex'], person['sex'])}_\n\n"
        f"{render_person_overview(folder)}"
        f"{render_person_report_links(folder)}\n"
        "Generated from famed.db. Change identity or relationships through the inbox "
        "person YAML or `add_family_member`.\n"
    )


# Report links grouped by audience (ADR-031): (group, [(stem, title)]). A report
# with nothing to show is not written, so only present reports are listed and a
# group with none is left out.
_REPORT_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "To discuss",
        (
            ("pending-review", "Pending review"),
            ("flagged-for-discussion", "Flagged for discussion"),
            ("medication-safety-alerts", "Medication safety alerts"),
            ("health-advisory", "Health advisory"),
        ),
    ),
    (
        "Records",
        (
            ("medical-history-summary", "Medical history summary"),
            ("current-medications", "Current medications"),
            ("lab-results", "Lab results"),
            ("immunizations", "Immunizations"),
        ),
    ),
    ("Genetics", (("genetics", "Genetics"),)),
    (
        "Data review",
        (
            ("lab-conflicts", "Lab conflicts"),
            ("medication-conflicts", "Medication conflicts"),
        ),
    ),
)


_PACKET_STEM = re.compile(r"(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})\d{2}-doctor-visit-packet")


def _packet_label(stem: str) -> str:
    match = _PACKET_STEM.match(stem)
    if match is None:
        return stem
    year, month, day, hour, minute = match.groups()
    return f"Visit packet {year}-{month}-{day} {hour}:{minute} UTC"


def render_person_report_links(folder: Path) -> str:
    """Render the person page's links to every generated file in the person folder."""
    person_id = folder.name
    present = {
        path.stem
        for path in folder.glob("*.md")
        if path.stem != person_id and not path.name.endswith(PLACEHOLDER_SUFFIX)
    }
    packets = sorted((folder / DOCTOR_VISIT_PACKETS_DIRNAME).glob("*.md"), reverse=True)
    sections: list[str] = []
    if packets:
        sections.append(
            "## For the doctor\n\n"
            + "\n".join(
                f"- [[{DOCTOR_VISIT_PACKETS_DIRNAME}/{p.stem}|{_packet_label(p.stem)}]]"
                for p in packets
            )
        )
    listed: set[str] = set()
    for group, entries in _REPORT_GROUPS:
        listed.update(stem for stem, _title in entries)
        lines = [f"- [[{stem}|{title}]]" for stem, title in entries if stem in present]
        if lines:
            sections.append(f"## {group}\n\n" + "\n".join(lines))
    placeholders = sorted(folder.glob(f"*{PLACEHOLDER_SUFFIX}"))
    if placeholders:
        sections.append(
            "## Awaiting review\n\n" + "\n".join(f"- [[{p.stem}]]" for p in placeholders)
        )
    others = sorted(present - listed)
    if others:
        sections.append("## Other reports\n\n" + "\n".join(f"- [[{stem}]]" for stem in others))
    exports = sorted(folder.glob("*.json"))
    if exports:
        sections.append("## Exports\n\n" + "\n".join(f"- `{p.name}`" for p in exports))
    return "\n\n".join(sections) + "\n"


def write_person_page(vault_root: Path, person: dict[str, Any]) -> Path:
    """Write the generated person page from a person payload stored in famed.db."""
    path = person_page_path(vault_root, person["person_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_person_note(vault_root, person), encoding="utf-8")
    return path


def remove_person_report(
    conn: sqlite3.Connection, vault_root: Path, person_id: str, filename: str
) -> None:
    """Delete a report that has nothing to show and refresh the person page."""
    (person_dir(vault_root, person_id) / filename).unlink(missing_ok=True)
    refresh_person_page(conn, vault_root, person_id)


def refresh_person_page(conn: sqlite3.Connection, vault_root: Path, person_id: str) -> None:
    """Regenerate the person page after a report write; no-op for an unknown person."""
    person = load_person(conn, person_id) if person_is_stored(conn, person_id) else None
    if person is not None:
        write_person_page(vault_root, person)


def _field_path(parent: str, child: str | int) -> str:
    if isinstance(child, int):
        return f"{parent}[{child}]"
    if not parent:
        return child
    return f"{parent}.{child}"


def _json_blob_violation(field_name: str, value: str) -> str | None:
    import json as _json

    stripped = value.strip()
    if not (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        return None

    try:
        _json.loads(stripped)
    except _json.JSONDecodeError:
        return None

    return (
        f"field '{field_name}' contains an embedded JSON blob; use Markdown body sections instead"
    )


def _validate_no_embedded_json(value: Any, field_name: str) -> list[str]:
    if isinstance(value, str):
        violation = _json_blob_violation(field_name, value)
        return [violation] if violation else []

    if isinstance(value, list):
        violations: list[str] = []
        for index, item in enumerate(value):
            violations.extend(_validate_no_embedded_json(item, _field_path(field_name, index)))
        return violations

    if isinstance(value, dict):
        violations = []
        for key, item in value.items():
            violations.extend(_validate_no_embedded_json(item, _field_path(field_name, str(key))))
        return violations

    return []


def _is_compact_front_matter_value(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool, date, datetime)):
        return True
    if isinstance(value, list):
        return all(
            item is None or isinstance(item, (str, int, float, bool, dict)) for item in value
        )
    return False


def _allowed_front_matter_fields(record_type: str | None) -> set[str] | None:
    if not record_type:
        return None
    if record_type.endswith(INDEX_RECORD_TYPE_SUFFIX):
        return COMMON_FRONT_MATTER_FIELDS
    return KNOWN_RECORD_TYPE_FIELDS.get(record_type)


def _validate_front_matter_contract(front_matter: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    raw_record_type = front_matter.get("record_type")
    record_type = raw_record_type.strip() if isinstance(raw_record_type, str) else None
    allowed_fields = _allowed_front_matter_fields(record_type)

    for key, value in front_matter.items():
        if not isinstance(key, str):
            violations.append("front matter keys must be strings")
            continue
        if allowed_fields is not None and key not in allowed_fields:
            violations.append(f"field '{key}' is not allowed for record_type '{record_type}'")
        if not _is_compact_front_matter_value(value):
            violations.append(
                f"field '{key}' is too structured for front matter; use Markdown body sections"
            )

    return violations


def _validate_category_front_matter(front_matter: dict[str, Any]) -> list[str]:
    raw_record_type = front_matter.get("record_type")
    record_type = raw_record_type.strip() if isinstance(raw_record_type, str) else None
    if not record_type:
        return []

    required_fields = REQUIRED_RECORD_TYPE_FIELDS.get(record_type, ())
    violations = _missing_required_field_messages(front_matter, record_type, required_fields)
    if record_type.endswith(INDEX_RECORD_TYPE_SUFFIX) and not front_matter.get("person_id"):
        violations.append(f"missing required field for record_type '{record_type}': person_id")

    return violations


def _missing_required_field_messages(
    front_matter: dict[str, Any],
    record_type: str,
    required_fields: tuple[str, ...],
) -> list[str]:
    return [
        f"missing required field for record_type '{record_type}': {field}"
        for field in required_fields
        if front_matter.get(field) in (None, "")
    ]


def _validate_source_reference(field_name: str, value: Any) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return [f"field '{field_name}' must be a non-empty string when present"]

    if field_name != "source_path":
        return []

    source_path = Path(value)
    if source_path.is_absolute() or ".." in source_path.parts:
        return [f"field '{field_name}' must be a relative vault or data path"]

    if source_path.parts[:2] == RETAINED_SOURCE_PATH_PREFIX:
        if len(source_path.parts) > 2:
            return []
        return [f"field '{field_name}' must point to a retained source file"]

    if source_path.parts and source_path.parts[0] == LEGACY_RECORDS_DIRNAME:
        if source_path.suffix == ".md":
            return []
        return [f"field '{field_name}' vault-note fallback must point to a Markdown note"]

    allowed = "data/processed/... or Records/.../*.md"
    return [f"field '{field_name}' must point to {allowed}"]


def validate_note_front_matter(note_path: Path) -> list[str]:
    """Return a list of schema violation messages for *note_path*'s front matter.

    Checks:
    - Front matter is parseable YAML.
    - No field value is a raw JSON string (embedded blob).
    - ``record_type`` is present and compact for generated record notes.
    - ``person_id`` is present.
    - Source reference fields are relative, non-empty strings when present.
    """
    try:
        content = note_path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"cannot read file: {exc}"]

    try:
        front_matter = parse_front_matter(content)
    except (PersonSyncError, yaml.YAMLError) as exc:
        return [f"invalid front matter: {exc}"]

    if not front_matter:
        return ["no front matter found"]

    violations: list[str] = []

    if not front_matter.get("person_id"):
        violations.append("missing required field: person_id")

    record_type = front_matter.get("record_type")
    if not isinstance(record_type, str) or not record_type.strip():
        violations.append("missing required field: record_type")

    for key, value in front_matter.items():
        if key in SOURCE_REFERENCE_FIELDS:
            violations.extend(_validate_source_reference(key, value))
        violations.extend(_validate_no_embedded_json(value, str(key)))
    violations.extend(_validate_front_matter_contract(front_matter))
    violations.extend(_validate_category_front_matter(front_matter))

    return violations


def _is_vault_note_candidate(vault_root: Path, note_path: Path) -> bool:
    if note_path.suffix != ".md":
        return False
    # A person folder holds its person page; root files and the user's own folders are not ours.
    parts = note_path.relative_to(vault_root).parts
    return (
        len(parts) > 1
        and parts[0] not in LEGACY_VAULT_DIRNAMES
        and not parts[0].startswith((".", "_"))
        and person_page_path(vault_root, parts[0]).is_file()
    )


def _has_wiki_link(content: str, target: str) -> bool:
    return re.search(rf"\[\[{re.escape(target)}(?:\|[^\]]*)?\]\]", content) is not None


def _read_note_for_validation(note_path: Path) -> tuple[str | None, str | None]:
    try:
        return note_path.read_text(encoding="utf-8"), None
    except OSError as exc:
        return None, f"cannot read file: {exc}"


def _validate_record_note_reachability(
    vault_root: Path,
    note_path: Path,
) -> list[NoteValidationIssue]:
    relative = note_path.relative_to(vault_root)
    person_id = relative.parts[0]
    page = person_page_path(vault_root, person_id)
    if note_path == page:
        return []
    page_content, read_error = _read_note_for_validation(page)
    if read_error:
        return [NoteValidationIssue(page.relative_to(vault_root), read_error)]
    target = Path(*relative.parts[1:]).with_suffix("").as_posix()
    if page_content is not None and not _has_wiki_link(page_content, target):
        return [NoteValidationIssue(relative, f"person page does not link to [[{target}]]")]
    return []


def validate_vault_notes(vault_root: Path) -> list[NoteValidationIssue]:
    """Validate generated notes in every person folder (one that holds its person page)."""
    if not vault_root.exists():
        return [NoteValidationIssue(vault_root, "vault path does not exist")]

    issues: list[NoteValidationIssue] = []
    seen: set[tuple[Path, str]] = set()
    for note_path in sorted(vault_root.rglob("*.md")):
        if not _is_vault_note_candidate(vault_root, note_path):
            continue
        for message in validate_note_front_matter(note_path):
            issue = NoteValidationIssue(note_path.relative_to(vault_root), message)
            key = (issue.path, issue.message)
            if key not in seen:
                seen.add(key)
                issues.append(issue)
        for issue in _validate_record_note_reachability(vault_root, note_path):
            key = (issue.path, issue.message)
            if key not in seen:
                seen.add(key)
                issues.append(issue)
    return issues


def ensure_person_inbox_scaffold(inbox_root: Path, person_id: str) -> None:
    (inbox_root / person_id).mkdir(parents=True, exist_ok=True)


def create_person_interactive(
    vault_root: Path,
    inbox_root: Path,
    conn: sqlite3.Connection,
    existing_person_ids: list[str],
    *,
    _stdin: object = None,
) -> dict[str, Any] | None:
    """Interactively create a new person via stdin prompts.

    Asks for display_name, birth_year, and sex; generates a person_id slug;
    stores the person in famed.db, writes the person page and directory
    scaffolds; then walks
    through existing persons to offer relationship assignment.

    Returns the created person dict, or ``None`` if the user cancels at
    any prompt.
    """
    stdin = _stdin or sys.stdin

    display_name = _prompt_required(stdin, "Display name (e.g. Jane Doe)")
    if display_name is None:
        return None

    person_id = normalize_person_id(display_name)
    if person_id in load_persons(conn):
        print(f"person_id '{person_id}' already exists; pick a different name.", file=sys.stderr)
        return None

    birth_year = _prompt_birth_year(stdin)
    if birth_year is None:
        return None

    sex = _prompt_sex(stdin)
    if sex is None:
        return None

    relationships = _prompt_relationships(stdin, person_id, conn, existing_person_ids)
    if relationships is None:
        return None

    person: dict[str, Any] = {
        "person_id": person_id,
        "display_name": display_name,
        "birth_year": birth_year,
        "sex": sex,
        "relationships": relationships,
    }

    try:
        ensure_person_inbox_scaffold(inbox_root, person_id)

        store_person(conn, person)
        conn.commit()
        write_person_page(vault_root, person)

        print(f"Created person: {display_name} ({person_id})")
        return person
    except (OSError, PersonSyncError, sqlite3.Error) as exc:
        print(f"Failed to create person: {exc}", file=sys.stderr)
        return None


def _prompt_required(stdin: object, label: str) -> str | None:
    """Prompt for a non-empty string; ``q`` cancels."""
    while True:
        try:
            value = input(f"{label} (q to cancel): ").strip()
        except EOFError:
            return None
        if value.lower() == "q":
            return None
        if value:
            return value
        print("Value is required.", file=sys.stderr)


def _prompt_birth_year(stdin: object) -> int | None:
    while True:
        try:
            value = input("Birth year (e.g. 1990, q to cancel): ").strip()
        except EOFError:
            return None
        if value.lower() == "q":
            return None
        try:
            year = int(value)
            if 1900 <= year <= date.today().year:
                return year
            print("Birth year must be between 1900 and current year.", file=sys.stderr)
        except ValueError:
            print("Enter a valid year.", file=sys.stderr)


def _prompt_sex(stdin: object) -> str | None:
    while True:
        try:
            value = input("Sex (male/female, q to cancel): ").strip().lower()
        except EOFError:
            return None
        if value == "q":
            return None
        if value in {"male", "female"}:
            return value
        print("Enter 'male' or 'female'.", file=sys.stderr)


def _prompt_relationships(
    stdin: object,
    person_id: str,
    conn: sqlite3.Connection,
    existing_person_ids: list[str],
) -> list[dict[str, str]] | None:
    if not existing_person_ids:
        return []

    print("\nFor each existing person, you can set a relationship with the new person.")
    print("Options: parent, child, spouse, sibling, none")
    relationships: list[dict[str, str]] = []
    for other_id in existing_person_ids:
        if other_id == person_id:
            continue
        other_name = person_display_name(conn, other_id)
        while True:
            try:
                value = (
                    input(
                        f"  Relationship to '{other_name}' ({other_id})"
                        f" [parent/child/spouse/sibling/none]: "
                    )
                    .strip()
                    .lower()
                )
            except EOFError:
                return None
            if value in {"none", "", "n"}:
                break
            if value in {"parent", "child", "spouse", "sibling"}:
                relationships.append({"relationship_type": value, "target_person_id": other_id})
                break
            print("  Enter one of: parent, child, spouse, sibling, none", file=sys.stderr)
    return relationships


def relation_row_id(source_person_id: str, target_person_id: str, relationship_type: str) -> str:
    raw = f"{source_person_id}|{target_person_id}|{relationship_type}".encode()
    return hashlib.sha1(raw).hexdigest()


def load_persons(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return every person in famed.db as a person payload, relationships included."""
    relationships: dict[str, list[dict[str, str]]] = {}
    for source, target, relationship_type in conn.execute(
        "SELECT source_person_id, target_person_id, relationship_type FROM family_links "
        "ORDER BY rowid"
    ):
        relationships.setdefault(source, []).append(
            {"relationship_type": relationship_type, "target_person_id": target}
        )
    persons: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT id, display_name, birth_year, sex, legal_name, birth_date, identifiers "
        "FROM persons ORDER BY id"
    ):
        person_id, display_name, birth_year, sex, legal_name, birth_date, identifiers = row
        person: dict[str, Any] = {
            "person_id": person_id,
            "display_name": display_name,
            "birth_year": birth_year,
            "sex": sex,
            "relationships": relationships.get(person_id, []),
        }
        if legal_name:
            person["legal_name"] = legal_name
        if birth_date:
            person["birth_date"] = birth_date
        if identifiers:
            person["identifiers"] = json.loads(identifiers)
        persons[person_id] = person
    return persons


def load_person(conn: sqlite3.Connection, person_id: str) -> dict[str, Any] | None:
    """Return one person stored in famed.db, or None when there is no such person."""
    return load_persons(conn).get(person_id)


def person_is_stored(conn: sqlite3.Connection, person_id: str) -> bool:
    """Return whether famed.db holds the person, so identity-bearing outputs
    (FHIR export, medication safety alerts, health advisory, pending review)
    can be built. Records can arrive before onboarding; those outputs are then
    skipped, not failed, until the next refresh after the person is stored.
    """
    try:
        row = conn.execute("SELECT 1 FROM persons WHERE id = ? LIMIT 1", (person_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: persons" not in str(exc):
            raise
        return False
    return row is not None


def person_display_name(conn: sqlite3.Connection, person_id: str) -> str:
    """Return the person's display name from famed.db, falling back to person_id."""
    row = conn.execute("SELECT display_name FROM persons WHERE id = ?", (person_id,)).fetchone()
    return str(row[0]) if row and row[0] else person_id


def store_person(conn: sqlite3.Connection, person: dict[str, Any]) -> None:
    """Write one person's identity and outgoing relationships to famed.db."""
    assert_unique_display_name(conn, person)
    identifiers = person.get("identifiers")
    conn.execute(
        """
        INSERT INTO persons (id, display_name, birth_year, sex, legal_name, birth_date, identifiers)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            display_name = excluded.display_name,
            birth_year = excluded.birth_year,
            sex = excluded.sex,
            legal_name = excluded.legal_name,
            birth_date = excluded.birth_date,
            identifiers = excluded.identifiers,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            person["person_id"],
            person["display_name"],
            person["birth_year"],
            person["sex"],
            person.get("legal_name"),
            person.get("birth_date"),
            json.dumps(identifiers, sort_keys=True) if identifiers else None,
        ),
    )
    replace_relationships(conn, person)


def assert_unique_display_name(conn: sqlite3.Connection, person: dict[str, Any]) -> None:
    row = conn.execute(
        "SELECT id FROM persons WHERE lower(display_name) = lower(?) AND id != ? LIMIT 1",
        (person["display_name"], person["person_id"]),
    ).fetchone()
    if row:
        raise PersonSyncError(
            "display_name must be unique across persons "
            f"(conflicts with existing person_id={row[0]!r})"
        )


def replace_relationships(conn: sqlite3.Connection, person: dict[str, Any]) -> None:
    source_person_id = person["person_id"]
    conn.execute("DELETE FROM family_links WHERE source_person_id = ?", (source_person_id,))

    for relationship in person["relationships"]:
        target_person_id = relationship["target_person_id"]
        relationship_type = relationship["relationship_type"]

        conn.execute(
            """
            INSERT OR REPLACE INTO family_links (
                id,
                source_person_id,
                target_person_id,
                relationship_type
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                relation_row_id(source_person_id, target_person_id, relationship_type),
                source_person_id,
                target_person_id,
                relationship_type,
            ),
        )
