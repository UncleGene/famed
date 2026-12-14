"""Where generated vault files live (ADR-010).

Each person has one top-level folder named by person id. It holds the person
page (the person's only index), every generated report, review placeholders,
and ``doctor-visit-packets/``. The household index is ``_index.md`` at the
vault root. ``Records/`` and ``Persons/`` are the legacy layout that setup
migrates away from.
"""

from __future__ import annotations

from pathlib import Path

DOCTOR_VISIT_PACKETS_DIRNAME = "doctor-visit-packets"
PLACEHOLDER_SUFFIX = "-placeholder.md"
LEGACY_RECORDS_DIRNAME = "Records"
LEGACY_PERSONS_DIRNAME = "Persons"


def person_dir(vault_root: Path, person_id: str) -> Path:
    """Return the person's top-level vault folder."""
    return vault_root / person_id


def person_page_path(vault_root: Path, person_id: str) -> Path:
    """Return the generated person page, the person's only index."""
    return person_dir(vault_root, person_id) / f"{person_id}.md"


def doctor_visit_packets_dir(vault_root: Path, person_id: str) -> Path:
    return person_dir(vault_root, person_id) / DOCTOR_VISIT_PACKETS_DIRNAME


def placeholder_note_path(vault_root: Path, person_id: str, category: str, stem: str) -> Path:
    """Return a review placeholder note for one retained source."""
    return person_dir(vault_root, person_id) / f"{stem}-{category.lower()}{PLACEHOLDER_SUFFIX}"
