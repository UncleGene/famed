from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from famed.history_tags import record_history_fact_tags
from famed.import_labs import quarantine_lab_import_error
from famed.medication_sync import quarantine_medication_import_error
from famed.pending_review import (
    PendingReviewItem,
    ReviewKind,
    derive_pending_review_snapshot,
    refresh_pending_review_reports,
    render_pending_review_report,
    validate_pending_review_item,
)
from famed.person_sync import validate_note_front_matter
from famed.record_tables import replace_history_record
from famed.setup import SCHEMA_SQL
from famed.storage_contract import (
    AUDIT_LAB_OBSERVATION_REJECTED,
    STATE_AWAITING_USER_DECISION,
    STATE_QUARANTINED,
    log_audit_event,
)


def _scaffold(tmp_path: Path) -> tuple[sqlite3.Connection, Path]:
    db_dir = tmp_path / "data"
    db_dir.mkdir()
    conn = sqlite3.connect(db_dir / "famed.db")
    conn.executescript(SCHEMA_SQL)
    conn.execute("INSERT INTO persons (id, display_name) VALUES ('person_one', 'Example Person')")
    vault_root = tmp_path / "famed-vault"
    vault_root.mkdir()
    return conn, vault_root


def _insert_medication(
    conn: sqlite3.Connection,
    *,
    row_id: str,
    dose: str,
    source_path: str,
    source_type: str = "manual",
    medication_name: str = "Synthetic Medication",
) -> None:
    conn.execute(
        """
        INSERT INTO medications (
            id, person_id, medication_name, medication_type, dose, frequency,
            status, source_type, source_path
        ) VALUES (?, 'person_one', ?, 'prescription', ?, 'daily',
                  'active', ?, ?)
        """,
        (row_id, medication_name, dose, source_type, source_path),
    )


def test_contract_rejects_parent_traversal_source() -> None:
    item = PendingReviewItem(
        item_id="a" * 20,
        kind="inbox_source",
        person_id=None,
        subject="Synthetic source",
        reason="Pending ingestion.",
        source_paths=("../outside.pdf",),
        resolution_skill="fm-ingest-inbox",
        resolution_action="Process it.",
    )

    with pytest.raises(ValueError, match="repository-relative"):
        validate_pending_review_item(item)


def test_contract_rejects_unknown_review_kind() -> None:
    item = PendingReviewItem(
        item_id="a" * 20,
        kind=cast(ReviewKind, "unknown"),
        person_id=None,
        subject="Synthetic source",
        reason="Pending ingestion.",
        source_paths=("data/inbox/sample.pdf",),
        resolution_skill="fm-ingest-inbox",
        resolution_action="Process it.",
    )

    with pytest.raises(ValueError, match="unsupported pending review kind"):
        validate_pending_review_item(item)


def test_helper_refuses_missing_database_without_creating_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "famed-vault").mkdir()
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts" / "review_pending.py"),
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode != 0
    assert "database does not exist" in result.stderr
    assert not (tmp_path / "data" / "famed.db").exists()


def test_helper_exposes_display_name_for_human_summary(tmp_path: Path) -> None:
    conn, _vault_root = _scaffold(tmp_path)
    conn.commit()
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts" / "review_pending.py"),
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        check=True,
        text=True,
    )

    payload = json.loads(result.stdout)
    assert payload["people"]["person_one"] == {
        "display_name": "Example Person",
        "items": [],
    }


def test_snapshot_uses_current_db_and_on_disk_state(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _insert_medication(
        conn,
        row_id="med-a",
        dose="10 mg",
        source_path="data/processed/person_one/Medications/source-a.txt",
    )
    _insert_medication(
        conn,
        row_id="med-b",
        dose="20 mg",
        source_path="data/processed/person_one/Medications/source-b.txt",
    )
    quarantine = tmp_path / "data" / "quarantine" / "person_one" / "Labs" / "sample.csv"
    quarantine.parent.mkdir(parents=True)
    quarantine.write_text("synthetic", encoding="utf-8")
    hidden = tmp_path / "data" / "quarantine" / "person_one" / ".DS_Store"
    hidden.write_text("metadata", encoding="utf-8")
    unresolved = tmp_path / "data" / "inbox" / "shared" / "sample.pdf"
    unresolved.parent.mkdir(parents=True)
    unresolved.write_text("synthetic", encoding="utf-8")
    log_audit_event(
        conn,
        event_type="lab_import_quarantined",
        subject_type="lab_source",
        subject_id="person_one",
        source_path="data/quarantine/person_one/Labs/sample.csv",
        status=STATE_QUARANTINED,
        message="Synthetic validation failure.",
    )
    log_audit_event(
        conn,
        event_type="lab_import_quarantined",
        subject_type="lab_source",
        subject_id="person_one",
        source_path="data/quarantine/person_one/Labs/removed.csv",
        status=STATE_QUARANTINED,
        message="Historical event for removed file.",
    )

    snapshot = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)

    person_items = snapshot.items_for_person("person_one")
    assert {item.kind for item in person_items} == {
        "medication_conflict",
        "quarantined_source",
    }
    assert len(person_items) == 2
    assert person_items[1].reason == "Synthetic validation failure."
    assert person_items[1].resolution_skill == "fm-ingest-inbox"
    assert [item.source_paths[0] for item in snapshot.unresolved_items] == [
        "data/inbox/shared/sample.pdf"
    ]
    assert all(".DS_Store" not in source for item in snapshot.items for source in item.source_paths)
    assert all(
        "removed.csv" not in source for item in snapshot.items for source in item.source_paths
    )


def test_snapshot_classifies_root_inbox_file_without_parent_category(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    source = tmp_path / "data" / "inbox" / "root-source.pdf"
    source.parent.mkdir(parents=True)
    source.write_text("synthetic", encoding="utf-8")

    snapshot = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)

    assert len(snapshot.unresolved_items) == 1
    assert snapshot.unresolved_items[0].subject == "inbox: root-source.pdf"
    assert snapshot.unresolved_items[0].source_paths == ("data/inbox/root-source.pdf",)


def test_snapshot_includes_history_records_awaiting_extraction(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    source_path = "data/processed/person_one/History/synthetic-report.pdf"
    replace_history_record(
        conn,
        {
            "source_path": source_path,
            "event_date": "2099-01-01",
            "person_id": "person_one",
            "source_file_name": "synthetic-report.pdf",
            "verification_status": "needs_review",
        },
    )
    replace_history_record(
        conn,
        {
            "source_path": "data/processed/person_one/History/unresolved-report.pdf",
            "event_date": "2099-01-02",
            "person_id": "person_one",
            "verification_status": "needs_review",
        },
        accepted=[{"description": "Synthetic accepted finding", "category": "diagnosis"}],
    )

    snapshot = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)

    items = snapshot.items_for_person("person_one")
    assert len(items) == 2
    assert items[0].kind == "history_source"
    assert items[0].subject == "History: synthetic-report.pdf"
    assert items[0].source_paths == (source_path,)
    assert items[0].resolution_skill == "fm-history-extract"
    assert items[0].detail_report == ("person_one/medical-history-summary.md")
    assert items[0].reason == (
        "Retained history source has not produced accepted structured facts."
    )
    assert items[1].subject == "History: unresolved-report.pdf"
    assert items[1].reason == "Structured history facts remain marked for review."


def test_user_authority_removes_medication_conflict_but_keeps_audit(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _insert_medication(conn, row_id="med-a", dose="10 mg", source_path="source-a")
    _insert_medication(conn, row_id="med-b", dose="20 mg", source_path="source-b")
    before = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)
    assert len(before.items_for_person("person_one")) == 1

    _insert_medication(
        conn,
        row_id="med-correction",
        dose="10 mg",
        source_path="Records/person_one/Medications/correction.md",
        source_type="user_correction",
    )
    log_audit_event(
        conn,
        event_type="medication_conflict_detected",
        subject_type="medication_conflict",
        subject_id="historical-conflict",
        status=STATE_AWAITING_USER_DECISION,
        message="Historical pending event remains append-only.",
    )

    after = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)
    assert after.items_for_person("person_one") == ()
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE subject_id = 'historical-conflict'"
    ).fetchone() == (1,)


def test_reports_are_idempotent_and_link_detail_without_inlining(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _insert_medication(
        conn,
        row_id="med-a",
        dose="10 mg",
        source_path="source-a",
        medication_name="Synthetic Medication 10 mg",
    )
    _insert_medication(
        conn,
        row_id="med-b",
        dose="20 mg",
        source_path="source-b",
        medication_name="Synthetic Medication 20 mg",
    )

    snapshot = refresh_pending_review_reports(conn, root=tmp_path, vault_root=vault_root)
    report_path = vault_root / "person_one" / "pending-review.md"
    first = report_path.read_bytes()
    refresh_pending_review_reports(conn, root=tmp_path, vault_root=vault_root)

    report = report_path.read_text(encoding="utf-8")
    assert report_path.read_bytes() == first
    assert "pending_review_count: 1" in report
    assert "[[person_one/medication-conflicts.md|" in report
    assert "10 mg" not in report
    assert "20 mg" not in report
    body = report.split("---", 2)[2]
    assert "# Pending Review — Example Person" in body
    assert "| person |" not in body
    assert "pending-review" in (report_path.parent / "person_one.md").read_text(encoding="utf-8")
    assert validate_note_front_matter(report_path) == []
    assert len(snapshot.items_for_person("person_one")) == 1


@pytest.mark.parametrize(
    "quarantine_import_error",
    [quarantine_lab_import_error, quarantine_medication_import_error],
    ids=["lab", "medication"],
)
def test_person_scoped_quarantine_immediately_refreshes_report(
    tmp_path: Path,
    quarantine_import_error,
) -> None:
    conn, vault_root = _scaffold(tmp_path)
    source = tmp_path / "data" / "inbox" / "person_one" / "sample.csv"
    source.parent.mkdir(parents=True)
    source.write_text("synthetic", encoding="utf-8")

    quarantine_path = quarantine_import_error(
        conn,
        tmp_path,
        tmp_path / "data" / "quarantine",
        "person_one",
        source,
        "csv",
        "Synthetic validation failure.",
    )

    report_path = vault_root / "person_one" / "pending-review.md"
    report = report_path.read_text(encoding="utf-8")
    assert "pending_review_count: 1" in report
    assert "Synthetic validation failure." in report

    retained_source = tmp_path / quarantine_path
    processed_source = tmp_path / "data" / "processed" / "person_one" / retained_source.name
    processed_source.parent.mkdir(parents=True)
    retained_source.replace(processed_source)
    refresh_pending_review_reports(conn, root=tmp_path, vault_root=vault_root)

    assert not report_path.exists()
    assert "pending-review" not in (report_path.parent / "person_one.md").read_text(
        encoding="utf-8"
    )


def test_pending_review_report_needs_an_item() -> None:
    """Nothing pending means no report, never an empty one."""
    with pytest.raises(ValueError, match="at least one item"):
        render_pending_review_report("person_one", (), generated_on="2099-01-01")


@pytest.mark.parametrize(
    "source_path",
    [
        "data/processed/person_one/History/source.xml",
        "data/processed/person_one/Labs/report.zip#DOC0001.XML",
        "data/processed/unknown_person/HealthSummary/report.zip#DOC0001.XML",
    ],
)
def test_unstructured_rejected_labs_are_reported_as_coverage_gap(
    tmp_path: Path, source_path: str
) -> None:
    conn, vault_root = _scaffold(tmp_path)
    log_audit_event(
        conn,
        event_type=AUDIT_LAB_OBSERVATION_REJECTED,
        subject_type="lab_result",
        subject_id="person_one",
        source_path=source_path,
        status=STATE_AWAITING_USER_DECISION,
        message="Two rejected observations were historically aggregated.",
    )

    snapshot = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)

    assert snapshot.items == ()
    assert snapshot.unsupported_event_counts == (("lab_observation_rejected", 1),)


def _medication_fact(conn: sqlite3.Connection, description: str, event_date: str) -> None:
    replace_history_record(
        conn,
        {
            "source_path": f"data/processed/person_one/History/visit-{event_date}.pdf",
            "event_date": event_date,
            "person_id": "person_one",
            "verification_status": "accepted",
        },
        accepted=[{"description": description, "category": "medication"}],
    )


def _dated_medication_row(
    conn: sqlite3.Connection, row_id: str, *, start: str, status: str, source_path: str
) -> None:
    conn.execute(
        "INSERT INTO medications (id, person_id, medication_name, start_date, status, "
        "source_type, source_path) VALUES (?, 'person_one', 'Dummydrug 5 mg tablet', ?, ?, "
        "'manual', ?)",
        (row_id, start, status, source_path),
    )


def _medication_items(conn: sqlite3.Connection, tmp_path: Path, vault_root: Path) -> list[str]:
    snapshot = derive_pending_review_snapshot(conn, root=tmp_path, vault_root=vault_root)
    return [
        item.subject
        for item in snapshot.items_for_person("person_one")
        if item.kind == "history_medication"
    ]


def test_history_medication_start_is_listed_until_the_list_shows_it(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _medication_fact(conn, "Dummydrug started", "2020-05-01")
    record_history_fact_tags(
        conn,
        [
            {
                "description": "Dummydrug started",
                "body_system": "medications",
                "relevance": "clinical",
                "medication": "Dummydrug",
                "medication_action": "start",
            }
        ],
    )
    _dated_medication_row(conn, "old", start="2019-01-01", status="aborted", source_path="a.xml")
    conn.execute(
        "INSERT INTO medications (id, person_id, medication_name, start_date, status, "
        "source_path) VALUES ('other', 'person_one', 'Predummydrugol', '2020-05-01', "
        "'active', 'c.xml')"
    )

    assert _medication_items(conn, tmp_path, vault_root) == ["dummydrug — start on 2020-05-01"]
    item = derive_pending_review_snapshot(
        conn, root=tmp_path, vault_root=vault_root
    ).items_for_person("person_one")[0]
    assert item.resolution_skill == "fm-record-user-update"
    assert item.detail_report == "person_one/current-medications.md"

    _dated_medication_row(conn, "new", start="2020-05-01", status="active", source_path="b.xml")
    assert _medication_items(conn, tmp_path, vault_root) == []


def test_history_medication_stop_resolves_when_off_the_current_list(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _medication_fact(conn, "Dummydrug stopped", "2020-05-01")
    record_history_fact_tags(
        conn,
        [
            {
                "description": "Dummydrug stopped",
                "body_system": "medications",
                "relevance": "clinical",
                "medication": "dummydrug",
                "medication_action": "stop",
            }
        ],
    )
    _dated_medication_row(conn, "on", start="2019-01-01", status="active", source_path="a.xml")
    assert _medication_items(conn, tmp_path, vault_root) == ["dummydrug — stop on 2020-05-01"]

    _dated_medication_row(
        conn,
        "confirm",
        start="2019-01-01",
        status="active",
        source_path="user_update:person_one/2020-06-01/medications",
    )
    assert _medication_items(conn, tmp_path, vault_root) == []

    conn.execute("DELETE FROM medications")
    _dated_medication_row(conn, "off", start="2019-01-01", status="aborted", source_path="a.xml")
    assert _medication_items(conn, tmp_path, vault_root) == []


def test_history_medication_hold_is_not_listed_and_untagged_fact_is(tmp_path: Path) -> None:
    conn, vault_root = _scaffold(tmp_path)
    _medication_fact(conn, "Hold dummydrug before a procedure", "2020-05-01")
    _medication_fact(conn, "Dummydrug dose changed", "2020-06-01")
    record_history_fact_tags(
        conn,
        [
            {
                "description": "Hold dummydrug before a procedure",
                "body_system": "medications",
                "relevance": "clinical",
                "medication": "dummydrug",
                "medication_action": "hold",
            }
        ],
    )

    assert _medication_items(conn, tmp_path, vault_root) == [
        "Medication fact on 2020-06-01 not yet tagged"
    ]
