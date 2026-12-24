"""Deterministic current-review projections for person and household workflows."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml

from famed.history_tags import LIST_CHANGING_ACTIONS, history_tag_key, load_history_fact_tags
from famed.lab_rejections import current_lab_rejection_gaps, retained_lab_archive_source
from famed.medication_sync import (
    build_medication_conflicts_from_db,
    medication_conflict_groups,
    query_current_medications,
)
from famed.person_sync import (
    person_display_name,
    person_is_stored,
    refresh_person_page,
    remove_person_report,
)
from famed.query import list_person_ids
from famed.record_tables import load_history_records
from famed.user_facts import user_update_key_date
from famed.vault_layout import person_dir

PENDING_REVIEW_ITEM_SCHEMA = "famed.pending-review-item.v1"
ReviewKind = Literal[
    "history_medication",
    "history_source",
    "lab_observation",
    "medication_conflict",
    "inbox_source",
    "quarantined_source",
]
_REVIEW_KINDS = frozenset(
    {
        "history_medication",
        "history_source",
        "lab_observation",
        "medication_conflict",
        "inbox_source",
        "quarantined_source",
    }
)


@dataclass(frozen=True)
class PendingReviewItem:
    """One current, actionable review item derived from category-owned evidence."""

    item_id: str
    kind: ReviewKind
    person_id: str | None
    subject: str
    reason: str
    source_paths: tuple[str, ...]
    resolution_skill: str
    resolution_action: str
    detail_report: str | None = None
    schema_version: str = PENDING_REVIEW_ITEM_SCHEMA

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "item_id": self.item_id,
            "kind": self.kind,
            "person_id": self.person_id,
            "subject": self.subject,
            "reason": self.reason,
            "source_paths": list(self.source_paths),
            "resolution_skill": self.resolution_skill,
            "resolution_action": self.resolution_action,
            "detail_report": self.detail_report,
        }


@dataclass(frozen=True)
class PendingReviewSnapshot:
    """Current household review state and explicitly unsupported audit coverage."""

    items: tuple[PendingReviewItem, ...]
    unsupported_event_counts: tuple[tuple[str, int], ...]

    def items_for_person(self, person_id: str) -> tuple[PendingReviewItem, ...]:
        return tuple(item for item in self.items if item.person_id == person_id)

    @property
    def unresolved_items(self) -> tuple[PendingReviewItem, ...]:
        return tuple(item for item in self.items if item.person_id is None)


def _stable_item_id(kind: ReviewKind, identity: object) -> str:
    payload = json.dumps(
        {"kind": kind, "identity": identity},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:20]


def _is_missing_table(exc: sqlite3.OperationalError, table_name: str) -> bool:
    return f"no such table: {table_name}" in str(exc)


def _clean_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"pending review {field_name} must be nonblank text")
    return value.strip()


def validate_pending_review_item(item: PendingReviewItem) -> PendingReviewItem:
    """Validate the current-review item contract before rendering."""
    if item.schema_version != PENDING_REVIEW_ITEM_SCHEMA:
        raise ValueError(f"unsupported pending review schema: {item.schema_version}")
    if item.kind not in _REVIEW_KINDS:
        raise ValueError(f"unsupported pending review kind: {item.kind}")
    if len(item.item_id) != 20 or any(ch not in "0123456789abcdef" for ch in item.item_id):
        raise ValueError("pending review item_id must be a 20-character lowercase hex digest")
    if item.person_id is not None:
        _clean_text(item.person_id, field_name="person_id")
    _clean_text(item.subject, field_name="subject")
    _clean_text(item.reason, field_name="reason")
    _clean_text(item.resolution_skill, field_name="resolution_skill")
    _clean_text(item.resolution_action, field_name="resolution_action")
    if not item.source_paths:
        raise ValueError("pending review source_paths must not be empty")
    for source_path in item.source_paths:
        _clean_text(source_path, field_name="source_path")
        path = Path(source_path)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("pending review source paths must be repository-relative")
    if item.detail_report is not None:
        _clean_text(item.detail_report, field_name="detail_report")
        detail_path = Path(item.detail_report)
        if detail_path.is_absolute() or ".." in detail_path.parts:
            raise ValueError("pending review detail_report must be vault-relative")
    return item


def _medication_conflict_items(
    conn: sqlite3.Connection,
    person_id: str,
) -> list[PendingReviewItem]:
    try:
        rows = build_medication_conflicts_from_db(conn, person_id)
    except sqlite3.OperationalError as exc:
        if not _is_missing_table(exc, "medications"):
            raise
        rows = []
    groups = medication_conflict_groups(rows)

    items: list[PendingReviewItem] = []
    detail_report = f"{person_id}/medication-conflicts.md"
    for key, group_rows in sorted(groups.items()):
        sources = tuple(sorted({str(row.get("source_path") or "") for row in group_rows}))
        candidates = tuple(
            sorted(
                (
                    str(row.get("source_path") or ""),
                    str(row.get(key[2]) or ""),
                )
                for row in group_rows
            )
        )
        medication_name = _clean_text(key[0], field_name="medication_name")
        axis = key[2]
        item = PendingReviewItem(
            item_id=_stable_item_id(
                "medication_conflict",
                {"person_id": person_id, "key": key, "candidates": candidates},
            ),
            kind="medication_conflict",
            person_id=person_id,
            subject=f"{medication_name} — conflicting {axis}",
            reason=f"Current retained sources disagree about the medication {axis}.",
            source_paths=sources,
            resolution_skill="fm-correct-fact",
            resolution_action=(
                f"Review the linked medication conflict report and record the user-selected {axis}."
            ),
            detail_report=detail_report,
        )
        items.append(validate_pending_review_item(item))
    return items


def _medication_change_reflected(
    action: str,
    drug: str,
    event_date: str,
    rows: list[tuple[str, str, str]],
    current_names: list[str],
) -> bool:
    """Whether the medication list shows a change a History source states (ADR-043).

    ``rows`` holds every medication row's ``(name, start_date, source_path)``; a
    row names the drug when its name contains the drug as whole words. A
    dated user update naming the drug on or after the change settles it either
    way; otherwise a start or change needs a row that starts on or after it, and
    a stop needs the drug gone from the current list. An undated change is
    compared with no date bound.
    """
    names_drug = re.compile(rf"\b{re.escape(drug)}\b").search
    naming = [(start, source) for name, start, source in rows if names_drug(name)]
    for _start, source in naming:
        update_date = user_update_key_date(source)
        if update_date and update_date >= event_date:
            return True
    if action == "stop":
        return not any(names_drug(name) for name in current_names)
    return any(start >= event_date for start, _source in naming)


def _history_medication_items(conn: sqlite3.Connection, person_id: str) -> list[PendingReviewItem]:
    """List History medication changes the medication list does not show yet.

    A History fact tagged as a start, change or stop of a drug is an item until a
    medication row reflects it. A medication fact with no action tag is an item
    too, so an unchecked fact never reads as checked.
    """
    facts = conn.execute(
        "SELECT f.source_path, f.event_date, f.description FROM history_facts f "
        "JOIN history_records r USING (source_path, event_date) "
        "WHERE r.person_id = ? AND f.fact_status = 'accepted' AND f.category = 'medication' "
        "AND COALESCE(f.description, '') <> '' ORDER BY f.event_date, f.source_path",
        (person_id,),
    ).fetchall()
    if not facts:
        return []
    tags = load_history_fact_tags(conn)
    rows = [
        (str(name).casefold(), str(start or ""), str(source or ""))
        for name, start, source in conn.execute(
            "SELECT medication_name, start_date, source_path FROM medications WHERE person_id = ?",
            (person_id,),
        )
    ]
    current_names = [
        str(row.get("medication_name") or "").casefold()
        for row in query_current_medications(conn, person_id)
    ]
    items: list[PendingReviewItem] = []
    for source_path, event_date, description in facts:
        tag = tags.get(history_tag_key(str(description)))
        when = f" on {event_date}" if event_date else ""
        if tag is None or tag.medication_action is None:
            subject = f"Medication fact{when} not yet tagged"
            reason = "The fact has no medication tag, so the medication list was not checked."
            skill = "fm-history-extract"
            action = "Tag the fact with its medication and medication_action."
        elif tag.medication_action not in LIST_CHANGING_ACTIONS or not tag.medication:
            continue
        elif _medication_change_reflected(
            tag.medication_action, tag.medication, str(event_date), rows, current_names
        ):
            continue
        else:
            subject = f"{tag.medication} — {tag.medication_action}{when}"
            reason = (
                f"A History source records this {tag.medication_action}; "
                "the medication list does not show it."
            )
            skill = "fm-record-user-update"
            action = (
                "Confirm the medication's current status as a dated update, "
                "or record that the change did not happen."
            )
        items.append(
            validate_pending_review_item(
                PendingReviewItem(
                    item_id=_stable_item_id(
                        "history_medication",
                        {
                            "person_id": person_id,
                            "source_path": source_path,
                            "event_date": event_date,
                            "description": history_tag_key(str(description)),
                        },
                    ),
                    kind="history_medication",
                    person_id=person_id,
                    subject=subject,
                    reason=reason,
                    source_paths=(str(source_path),),
                    resolution_skill=skill,
                    resolution_action=action,
                    detail_report=f"{person_id}/current-medications.md",
                )
            )
        )
    return items


def _history_source_items(conn: sqlite3.Connection, person_id: str) -> list[PendingReviewItem]:
    """Project History records awaiting extraction into the current review queue."""
    items: list[PendingReviewItem] = []
    detail_report = f"{person_id}/medical-history-summary.md"
    for record in load_history_records(conn, person_id):
        if record["verification_status"] != "needs_review":
            continue
        source_path = str(record["source_path"])
        subject = str(record["source_file_name"] or Path(source_path).name).strip()
        if record["accepted_count"]:
            reason = "Structured history facts remain marked for review."
        else:
            reason = "Retained history source has not produced accepted structured facts."
        item = PendingReviewItem(
            item_id=_stable_item_id(
                "history_source",
                {
                    "person_id": person_id,
                    "source_path": source_path,
                    "event_date": record["event_date"],
                },
            ),
            kind="history_source",
            person_id=person_id,
            subject=f"History: {subject}",
            reason=reason,
            source_paths=(source_path,),
            resolution_skill="fm-history-extract",
            resolution_action=(
                "Run source-first history extraction; restore the retained source "
                "first if it is unavailable."
            ),
            detail_report=detail_report,
        )
        items.append(validate_pending_review_item(item))
    return items


def _is_review_file(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    return path.is_file() and all(not part.startswith(".") for part in relative.parts)


def _latest_audit_reason(conn: sqlite3.Connection, source_path: str) -> str | None:
    try:
        row = conn.execute(
            """
            SELECT message
            FROM audit_events
            WHERE source_path = ?
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (source_path,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if not _is_missing_table(exc, "audit_events"):
            raise
        return None
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        return None
    return row[0].strip()


def _file_review_items(
    conn: sqlite3.Connection,
    *,
    root: Path,
    known_person_ids: frozenset[str],
) -> list[PendingReviewItem]:
    items: list[PendingReviewItem] = []
    for lane, kind in (
        ("inbox", "inbox_source"),
        ("quarantine", "quarantined_source"),
    ):
        lane_root = root / "data" / lane
        if not lane_root.is_dir():
            continue
        for path in sorted(candidate for candidate in lane_root.rglob("*") if candidate.is_file()):
            if not _is_review_file(path, lane_root):
                continue
            repository_path = path.relative_to(root).as_posix()
            lane_relative = path.relative_to(lane_root)
            first_part = lane_relative.parts[0] if lane_relative.parts else ""
            person_id = first_part if first_part in known_person_ids else None
            if len(lane_relative.parts) < 2 or (
                person_id is not None and len(lane_relative.parts) == 2
            ):
                category = lane
            else:
                category = lane_relative.parts[-2]
            if kind == "inbox_source":
                reason = "Inbox source has not completed ingestion."
                resolution_skill = "fm-ingest-inbox"
                resolution_action = "Process the inbox source and resolve any person ambiguity."
            else:
                reason = (
                    _latest_audit_reason(conn, repository_path)
                    or "Quarantined source remains present on disk."
                )
                resolution_skill = "fm-ingest-inbox"
                resolution_action = (
                    "Re-process this quarantine source through the attended inbox workflow."
                    if person_id
                    else "Resolve the person and category before processing the source."
                )
            item = PendingReviewItem(
                item_id=_stable_item_id(kind, repository_path),
                kind=kind,
                person_id=person_id,
                subject=f"{category}: {path.name}",
                reason=reason,
                source_paths=(repository_path,),
                resolution_skill=resolution_skill,
                resolution_action=resolution_action,
            )
            items.append(validate_pending_review_item(item))
    return items


def _unsupported_event_counts(
    conn: sqlite3.Connection, person_ids: list[str]
) -> tuple[tuple[str, int], ...]:
    """Expose audit classes whose current state cannot yet be derived safely."""
    try:
        rows = conn.execute(
            """
            SELECT event_type, subject_id, source_path
            FROM audit_events
            WHERE status IN ('awaiting_user_decision', 'quarantined')
              AND event_type NOT IN (
                'medication_conflict_detected',
                'medication_conflict_resolution_recorded',
                'lab_import_quarantined',
                'inbox_route_quarantined'
              )
            """
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_missing_table(exc, "audit_events"):
            raise
        return ()
    counts: dict[str, int] = {}
    for event_type, person_id, source_path in rows:
        if (
            event_type in {"lab_observation_rejected", "lab_observation_resolution_recorded"}
            and person_id in person_ids
            and retained_lab_archive_source(source_path, person_id) is not None
        ):
            continue
        counts[event_type] = counts.get(event_type, 0) + 1
    return tuple(sorted(counts.items()))


def derive_pending_review_snapshot(
    conn: sqlite3.Connection,
    *,
    root: Path,
    vault_root: Path,
) -> PendingReviewSnapshot:
    """Derive current review state without mutating canonical or audit storage."""
    person_ids = list_person_ids(conn)
    items: list[PendingReviewItem] = []
    for person_id in person_ids:
        items.extend(_history_source_items(conn, person_id))
        for gap in current_lab_rejection_gaps(conn, root=root, person_id=person_id):
            items.append(
                validate_pending_review_item(
                    PendingReviewItem(
                        item_id=_stable_item_id(
                            "lab_observation", {"person_id": person_id, "observation": gap.identity}
                        ),
                        kind="lab_observation",
                        person_id=person_id,
                        subject=gap.subject,
                        reason=gap.reason,
                        source_paths=gap.source_paths,
                        resolution_skill="fm-reprocess-source",
                        resolution_action=(
                            "Review the exact retained observation; replay with its validated "
                            "decisions, or reconcile inaccessible evidence first."
                        ),
                    )
                )
            )
        items.extend(_medication_conflict_items(conn, person_id))
        items.extend(_history_medication_items(conn, person_id))
    items.extend(
        _file_review_items(
            conn,
            root=root,
            known_person_ids=frozenset(person_ids),
        )
    )
    return PendingReviewSnapshot(
        items=tuple(
            sorted(
                items,
                key=lambda item: (
                    item.person_id is None,
                    item.person_id or "",
                    item.kind,
                    item.subject.casefold(),
                    item.item_id,
                ),
            )
        ),
        unsupported_event_counts=_unsupported_event_counts(conn, person_ids),
    )


def _table_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def render_pending_review_report(
    person_id: str,
    items: tuple[PendingReviewItem, ...],
    *,
    generated_on: str | None = None,
    display_name: str | None = None,
) -> str:
    """Render a compact Obsidian report that links detail-owning reports."""
    if not items:
        raise ValueError("a pending review report needs at least one item")
    for item in items:
        validate_pending_review_item(item)
        if item.person_id != person_id:
            raise ValueError("pending review report item belongs to a different person")
    generated_on = generated_on or datetime.now(UTC).date().isoformat()
    front_matter = {
        "person_id": person_id,
        "record_type": "report",
        "report_type": "pending_review",
        "generated_at": generated_on,
        "verification_status": "needs_review",
        "pending_review_count": len(items),
    }
    yaml_block = yaml.safe_dump(front_matter, sort_keys=False, allow_unicode=False).strip()
    lines = [
        "---",
        yaml_block,
        "---",
        "",
        f"# Pending Review{f' — {display_name}' if display_name else ''}",
        "",
    ]
    lines.extend(
        [
            "> [!warning] Human Resolver review required",
            f"> {len(items)} current item(s) require an explicit review action.",
            "",
            "| subject | reason | source | resolving action |",
            "| --- | --- | --- | --- |",
        ]
    )
    for item in items:
        subject = _table_cell(item.subject)
        if item.detail_report:
            subject = f"[[{item.detail_report}|{subject}]]"
        sources = "<br>".join(_table_cell(source) for source in item.source_paths)
        action = f"`{item.resolution_skill}` — {_table_cell(item.resolution_action)}"
        lines.append(
            "| "
            + " | ".join(
                (
                    subject,
                    _table_cell(item.reason),
                    sources,
                    action,
                )
            )
            + " |"
        )
    lines.append("")
    return "\n".join(lines)


def write_pending_review_report(
    conn: sqlite3.Connection,
    *,
    root: Path,
    vault_root: Path,
    person_id: str,
    snapshot: PendingReviewSnapshot | None = None,
) -> tuple[Path | None, int]:
    """Regenerate one person's current-review report; remove it when nothing is pending."""
    if person_id not in list_person_ids(conn):
        raise ValueError(f"pending review person is not configured in the vault: {person_id}")
    snapshot = snapshot or derive_pending_review_snapshot(
        conn,
        root=root,
        vault_root=vault_root,
    )
    items = snapshot.items_for_person(person_id)
    if not items:
        remove_person_report(conn, vault_root, person_id, "pending-review.md")
        return None, 0
    reports_dir = person_dir(vault_root, person_id)
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / "pending-review.md"
    display_name = person_display_name(conn, person_id)
    report_path.write_text(
        render_pending_review_report(person_id, items, display_name=display_name),
        encoding="utf-8",
    )
    refresh_person_page(conn, vault_root, person_id)
    return report_path, len(items)


def refresh_pending_review_report_if_configured(
    conn: sqlite3.Connection,
    *,
    root: Path,
    vault_root: Path,
    person_id: str | None,
) -> Path | None:
    """Refresh one report when the source has a configured person."""
    if person_id is None or not person_is_stored(conn, person_id):
        return None
    path, _count = write_pending_review_report(
        conn,
        root=root,
        vault_root=vault_root,
        person_id=person_id,
    )
    return path


def refresh_pending_review_reports(
    conn: sqlite3.Connection,
    *,
    root: Path,
    vault_root: Path,
) -> PendingReviewSnapshot:
    """Regenerate every person report from one shared, deterministic snapshot."""
    snapshot = derive_pending_review_snapshot(conn, root=root, vault_root=vault_root)
    for person_id in list_person_ids(conn):
        write_pending_review_report(
            conn,
            root=root,
            vault_root=vault_root,
            person_id=person_id,
            snapshot=snapshot,
        )
    return snapshot
