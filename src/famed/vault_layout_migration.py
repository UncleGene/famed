"""One-time move from the legacy ``Records/`` + ``Persons/`` vault to person folders (ADR-010).

The legacy vault kept each person's generated files in
``Records/<person_id>/{History,Genes,Insights,Reports}/`` with a category index
in each, and the person page in ``Persons/<person_id>.md``. The current layout
is one top-level ``<person_id>/`` folder per person:

- Reports (and ``doctor-visit-packets/``) move up out of ``Reports/``. Their
  links and vault paths to the old layout are rewritten, so the reports and
  visit packets that cannot be regenerated keep working.
- Review placeholders move into the person folder under their own name.
- Category indexes, DNA profile notes (``genetics.md`` shows the DNA source),
  the copied ``Records/_person_id`` template scaffold and the old person pages
  are removed; person pages are regenerated from famed.db.

Every file is classified before anything changes. An unexpected file, an
unknown person, or a destination that already holds different content stops
the move with nothing changed. The legacy trees are copied under the backup
directory before the move.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from famed.person_sync import (
    PersonSyncError,
    load_persons,
    parse_front_matter,
    write_person_page,
)
from famed.storage_contract import AUDIT_VAULT_LAYOUT_MIGRATED, STATE_PROCESSED, log_audit_event
from famed.vault_layout import (
    LEGACY_PERSONS_DIRNAME,
    LEGACY_RECORDS_DIRNAME,
    PLACEHOLDER_SUFFIX,
    person_dir,
    person_page_path,
)

_TEMPLATE_PERSON_ID = "_person_id"
_LEGACY_REPORT_PATH = re.compile(r"Records/([^/\s|\]#]+)/Reports/")
_LEGACY_BACKLINKS = ("[[_index|← Reports]]", "[[../_index|← Reports]]")
_LEGACY_ASCII_BACKLINK = "[[_index|<- Reports]]"
_TEXT_SUFFIXES = {".md", ".json"}


class VaultLayoutMigrationError(RuntimeError):
    """The legacy vault holds something the layout move cannot place safely."""


@dataclass
class VaultLayoutSummary:
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)
    backup: Path | None = None


def _rewrite_legacy_paths(text: str, person_id: str, display_name: str) -> str:
    text = _LEGACY_REPORT_PATH.sub(r"\1/", text)
    text = text.replace(f"Persons/{person_id}.md", f"{person_id}/{person_id}.md")
    for backlink in _LEGACY_BACKLINKS:
        text = text.replace(backlink, f"[[{person_id}|← {display_name}]]")
    return text.replace(_LEGACY_ASCII_BACKLINK, f"[[{person_id}|<- {display_name}]]")


def _is_dna_profile_note(path: Path) -> bool:
    try:
        front_matter = parse_front_matter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, PersonSyncError, yaml.YAMLError):
        return False  # unreadable: refused as an unexpected file, never deleted
    return front_matter.get("record_type") == "dna_profile"


def _plan_person_records(
    vault_root: Path, folder: Path, summary: VaultLayoutSummary
) -> list[tuple[Path, Path]]:
    person_id = folder.name
    moves: list[tuple[Path, Path]] = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        relative = path.relative_to(folder)
        if path.name in {"_index.md", ".DS_Store"}:
            summary.removed.append(path)
        elif relative.parts[0] == "Reports":
            moves.append((path, person_dir(vault_root, person_id) / Path(*relative.parts[1:])))
        elif path.name.endswith(PLACEHOLDER_SUFFIX):
            moves.append((path, person_dir(vault_root, person_id) / path.name))
        elif relative.parts[0] == "Genes" and _is_dna_profile_note(path):
            summary.removed.append(path)
        else:
            raise VaultLayoutMigrationError(
                f"{path.relative_to(vault_root)}: not a report, placeholder, index or DNA "
                "profile note; move or delete it, then rerun setup"
            )
    return moves


def _moved_bytes(source: Path, person_id: str, persons: dict[str, dict[str, Any]]) -> bytes:
    if source.suffix not in _TEXT_SUFFIXES:
        return source.read_bytes()
    text = source.read_text(encoding="utf-8")
    return _rewrite_legacy_paths(text, person_id, persons[person_id]["display_name"]).encode()


def _plan(vault_root: Path, people: dict[str, dict[str, Any]], summary: VaultLayoutSummary) -> None:
    person_ids = set(people)
    records = vault_root / LEGACY_RECORDS_DIRNAME
    persons = vault_root / LEGACY_PERSONS_DIRNAME
    for folder in sorted(records.iterdir()) if records.is_dir() else []:
        if folder.name == ".DS_Store":
            summary.removed.append(folder)
            continue
        if folder.name == _TEMPLATE_PERSON_ID:
            for path in sorted(p for p in folder.rglob("*") if p.is_file()):
                if path.name not in {"_template.md", ".DS_Store"}:
                    raise VaultLayoutMigrationError(
                        f"{path.relative_to(vault_root)}: not part of the copied template"
                    )
                summary.removed.append(path)
            continue
        if not folder.is_dir() or folder.name not in person_ids:
            raise VaultLayoutMigrationError(
                f"{folder.relative_to(vault_root)}: not a person in famed.db"
            )
        summary.moved.extend(_plan_person_records(vault_root, folder, summary))
    for path in sorted(p for p in persons.rglob("*") if p.is_file()) if persons.is_dir() else []:
        if path.name in {"_index.md", ".DS_Store"} or (
            path.parent == persons and path.suffix == ".md" and path.stem in person_ids
        ):
            summary.removed.append(path)
        else:
            raise VaultLayoutMigrationError(
                f"{path.relative_to(vault_root)}: not a generated person page"
            )
    seen: set[Path] = set()
    for source, destination in summary.moved:
        target = destination.relative_to(vault_root)
        if destination == person_page_path(vault_root, target.parts[0]) or destination in seen:
            raise VaultLayoutMigrationError(
                f"{source.relative_to(vault_root)}: another file is also moving to {target}"
            )
        seen.add(destination)
        # A file a stopped earlier run already moved holds exactly what this move writes.
        if (destination.exists() or destination.is_symlink()) and (
            destination.is_symlink()
            or not destination.is_file()
            or destination.read_bytes() != _moved_bytes(source, target.parts[0], people)
        ):
            raise VaultLayoutMigrationError(
                f"{source.relative_to(vault_root)}: {target} already exists with different content"
            )


def migrate_vault_layout(
    conn: sqlite3.Connection, vault_root: Path, backup_dir: Path
) -> VaultLayoutSummary:
    """Move a legacy vault to one folder per person; a no-op once it is moved."""
    summary = VaultLayoutSummary()
    legacy = [
        vault_root / name
        for name in (LEGACY_RECORDS_DIRNAME, LEGACY_PERSONS_DIRNAME)
        if (vault_root / name).exists()
    ]
    if not legacy:
        return summary
    persons = load_persons(conn)
    _plan(vault_root, persons, summary)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    summary.backup = backup_dir / f"vault-layout-{stamp}"
    for tree in legacy:
        shutil.copytree(tree, summary.backup / tree.name)

    # Each file is written before its source goes, so a stopped run resumes on rerun.
    for source, destination in summary.moved:
        person_id = destination.relative_to(vault_root).parts[0]
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(_moved_bytes(source, person_id, persons))
        source.unlink()
    for path in summary.removed:
        path.unlink(missing_ok=True)
    for person in persons.values():
        write_person_page(vault_root, person)
    log_audit_event(
        conn,
        event_type=AUDIT_VAULT_LAYOUT_MIGRATED,
        subject_type="vault",
        subject_id="household",
        source_path=summary.backup.as_posix(),
        status=STATE_PROCESSED,
        message=json.dumps(
            {
                "moved": [
                    [s.relative_to(vault_root).as_posix(), d.relative_to(vault_root).as_posix()]
                    for s, d in summary.moved
                ],
                "removed": [p.relative_to(vault_root).as_posix() for p in summary.removed],
            },
            sort_keys=True,
        ),
    )
    conn.commit()
    for tree in legacy:
        leftover = [p for p in tree.rglob("*") if p.is_file()]
        if leftover:  # every planned file was moved or removed; anything else is kept
            raise VaultLayoutMigrationError(f"{leftover[0]}: appeared during the move")
        shutil.rmtree(tree)
    return summary
