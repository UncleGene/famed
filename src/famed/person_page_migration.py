"""One-time move of person identity from person pages into famed.db (ADR-045).

Person pages (``Persons/<person_id>.md``) were authoritative for identity and
famed.db held a partial copy (no legal name, birth date or patient
identifiers). The move runs once, when the ``persons`` table still lacks the
identity columns:

- Each page's identity and outgoing relationships are written to famed.db. The
  page was the authority, so it wins; every stored value it replaces is
  recorded in the page's ``record_note_retired`` audit event, as is any
  hand-written line under its ``## Notes`` heading.
- A page whose ``person_id`` differs from its file name stops the move with
  nothing changed.
- After the transaction commits, the pages are copied under the backup
  directory and regenerated from famed.db.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from famed.person_sync import (
    PersonSyncError,
    load_persons,
    parse_front_matter,
    person_payload_from_mapping,
    store_person,
    write_person_page,
)
from famed.storage_contract import AUDIT_RECORD_NOTE_RETIRED, STATE_PROCESSED, log_audit_event

IDENTITY_COLUMNS = ("legal_name", "birth_date", "identifiers")
_COMPARED_FIELDS = ("display_name", "birth_year", "sex", "legal_name", "birth_date", "identifiers")
# ``## Notes`` lines the old person page writers and template generated.
_GENERATED_NOTE_LINES = (
    "Add context about this family member here.",
    "Relationship direction is this person -> target_person_id.",
    "Recommended relationship_type values:",
    "`identifiers` holds stable system patient IDs",
)


class PersonPageMigrationError(RuntimeError):
    """A person page cannot be moved into famed.db safely."""


@dataclass
class PersonPageMigrationSummary:
    pages: int = 0
    changed_persons: int = 0
    backup: Path | None = None


def _hand_written_lines(content: str) -> list[str]:
    if "\n## Notes" not in content:
        return []
    section = content.rsplit("\n## Notes", 1)[1]
    lines = []
    for line in section.splitlines():
        text = line.strip().removeprefix("- ").strip()
        if text and not text.startswith(_GENERATED_NOTE_LINES):
            lines.append(" ".join(text.split()))
    return lines


def _replaced_values(stored: dict[str, Any] | None, page: dict[str, Any]) -> list[str]:
    if stored is None:
        return []
    replaced = [
        f"{field}={stored[field]!r}"
        for field in _COMPARED_FIELDS
        if stored.get(field) not in (None, "") and stored.get(field) != page.get(field)
    ]
    page_links = {(r["relationship_type"], r["target_person_id"]) for r in page["relationships"]}
    replaced.extend(
        f"relationship={r['relationship_type']}->{r['target_person_id']}"
        for r in stored["relationships"]
        if (r["relationship_type"], r["target_person_id"]) not in page_links
    )
    return replaced


def migrate_person_pages(
    conn: sqlite3.Connection, vault_root: Path, backup_dir: Path
) -> PersonPageMigrationSummary:
    """Move person identity from the pages into famed.db; a no-op once moved."""
    summary = PersonPageMigrationSummary()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(persons)")}
    if set(IDENTITY_COLUMNS) <= columns:
        return summary

    pages = sorted(
        path for path in (vault_root / "Persons").glob("*.md") if not path.name.startswith("_")
    )
    conn.execute("SAVEPOINT person_page_migration")
    try:
        for column in IDENTITY_COLUMNS:
            if column not in columns:
                conn.execute(f"ALTER TABLE persons ADD COLUMN {column} TEXT")
        stored = load_persons(conn)
        page_persons: list[dict[str, Any]] = []
        for path in pages:
            relative = path.relative_to(vault_root).as_posix()
            content = path.read_text(encoding="utf-8")
            try:
                front_matter = parse_front_matter(content)
                if str(front_matter.get("person_id") or path.stem) != path.stem:
                    raise PersonPageMigrationError(
                        f"{relative}: person_id {front_matter.get('person_id')!r} "
                        "does not match the file name"
                    )
                person = person_payload_from_mapping(
                    {"person_id": path.stem, **front_matter}, relative
                )
            except PersonSyncError as error:
                raise PersonPageMigrationError(f"{relative}: {error}") from error
            page_persons.append(person)
            before = stored.get(person["person_id"])
            replaced = _replaced_values(before, person)
            notes = _hand_written_lines(content)
            message = f"{relative} is now generated from famed.db"
            if replaced:
                message += f"; {len(replaced)} stored value(s) replaced: " + " | ".join(replaced)
            if notes:
                message += f"; {len(notes)} Notes line(s) only on this page: " + " | ".join(notes)
            log_audit_event(
                conn,
                event_type=AUDIT_RECORD_NOTE_RETIRED,
                subject_type="person",
                subject_id=person["person_id"],
                source_path=relative,
                status=STATE_PROCESSED,
                message=message,
            )
            summary.pages += 1
            summary.changed_persons += before != person
        for person in page_persons:  # every person exists before links reference them
            store_person(conn, person)
        if "vault_synced_at" in columns:
            conn.execute("ALTER TABLE persons DROP COLUMN vault_synced_at")
        if pages:  # copied before commit: a failed copy leaves nothing changed
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            summary.backup = backup_dir / f"person-pages-{stamp}"
            summary.backup.mkdir(parents=True)
            for path in pages:
                shutil.copy2(path, summary.backup / path.name)
    except BaseException:
        conn.execute("ROLLBACK TO person_page_migration")
        conn.execute("RELEASE person_page_migration")
        if summary.backup is not None:
            shutil.rmtree(summary.backup, ignore_errors=True)
        raise
    conn.execute("RELEASE person_page_migration")
    conn.commit()

    for person in load_persons(conn).values():
        write_person_page(vault_root, person)
    return summary
