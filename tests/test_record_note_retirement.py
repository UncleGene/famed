from __future__ import annotations

import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from famed import setup as famed_setup
from famed.record_note_retirement import RecordNoteRetirementError, retire_record_notes
from famed.record_tables import load_history_record, replace_history_record
from famed.setup import initialize_database
from famed.user_facts import add_lab_source_remark, load_lab_source_remarks

PERSON = "dummy_alice"
LAB_SOURCE = f"data/processed/{PERSON}/Labs/2099-01-02-panel.pdf"
MED_SOURCE = f"data/processed/{PERSON}/Medications/2099-01-03-list.txt"


def _store(tmp_path: Path, lab_notes: str = "") -> tuple[sqlite3.Connection, Path]:
    db = tmp_path / "famed.db"
    initialize_database(db)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO persons (id, display_name) VALUES (?, 'Dummy Alice')", (PERSON,))
    conn.execute(
        "INSERT INTO lab_results (id, person_id, test_name, value, unit, observed_at, "
        "source_type, source_path) VALUES ('l1', ?, 'Synthetic Analyte', 5.0, 'unit', "
        "'2099-01-02T08:00:00', 'pdf', ?)",
        (PERSON, LAB_SOURCE),
    )
    conn.execute(
        "INSERT INTO medications (id, person_id, medication_name, status, source_type, "
        "source_path) VALUES ('m1', ?, 'Synthetic Medicine', 'active', 'txt', ?)",
        (PERSON, MED_SOURCE),
    )
    conn.commit()

    vault = tmp_path / "vault"
    (vault / "Persons").mkdir(parents=True)
    (vault / "Persons" / f"{PERSON}.md").write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: person\ndisplay_name: Dummy Alice\n---\n\n"
        f"# Dummy Alice\n\n- [[Records/{PERSON}/Labs/_index|Labs]]\n",
        encoding="utf-8",
    )
    labs = vault / "Records" / PERSON / "Labs"
    meds = vault / "Records" / PERSON / "Medications"
    labs.mkdir(parents=True)
    meds.mkdir(parents=True)
    (labs / "_index.md").write_text("# Labs\n", encoding="utf-8")
    (labs / "2099-01-02-panel-panel.md").write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: lab_panel\nobserved_at: '2099-01-02'\n"
        f"source_type: pdf\nsource_path: {LAB_SOURCE}\n---\n\n# Lab Panel\n\n## Results\n\n"
        "| test_name | loinc_code | value | unit | reference_range_low | reference_range_high "
        "| observed_at |\n| --- | --- | --- | --- | --- | --- | --- |\n"
        "| Synthetic Analyte |  | 5.0 | unit |  |  | 2099-01-02T08:00:00 |\n"
        "| Other Analyte |  | 7.5 | unit |  |  | 2099-01-02T08:00:00 |\n"
        "| Blank Analyte |  |  | unit |  |  | 2099-01-02T08:00:00 |\n\n"
        "## Notes\n\n- Source file: panel.pdf\n"
        "- Edit table values directly if corrections are needed before syncing.\n" + lab_notes,
        encoding="utf-8",
    )
    (meds / "2099-01-03-list-medications.md").write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: medication\nsource_path: {MED_SOURCE}\n"
        "projection_role: source_evidence\n---\n\n# Medication List\n\n## Medications\n\n"
        "| medication_name | medication_type | rxnorm_cui | dose | frequency | status | "
        "start_date | end_date | evidence |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| Synthetic Medicine | prescription | unresolved |  |  | active |  |  |  |\n\n"
        "## Notes\n",
        encoding="utf-8",
    )
    return conn, vault


def _audit_messages(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT message FROM audit_events WHERE event_type = 'record_note_retired' "
            "ORDER BY message"
        )
    ]


def test_retire_record_notes_backs_up_audits_unmatched_rows_and_deletes(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.notes == 2
    assert summary.unmatched_rows == 1
    assert not (vault / "Records" / PERSON / "Labs").exists()
    assert not (vault / "Records" / PERSON / "Medications").exists()
    assert summary.backup is not None
    assert (summary.backup / "Records" / PERSON / "Labs" / "2099-01-02-panel-panel.md").exists()
    assert (summary.backup / "Records" / PERSON / "Labs" / "_index.md").exists()
    lab_message, med_message = _audit_messages(conn)
    assert "1 row(s) only in this note: test_name=Other Analyte, value=7.5" in lab_message
    assert "only in this note" not in med_message
    person_note = (vault / PERSON / f"{PERSON}.md").read_text(encoding="utf-8")
    assert "Labs/_index" not in person_note
    assert (vault / PERSON / "lab-results.md").exists()
    assert not (vault / "Records").exists()
    assert not (vault / "Persons").exists()

    again = retire_record_notes(conn, vault, tmp_path / "backups")
    assert (again.notes, again.removed_files) == (0, [])


def test_retire_record_notes_audits_distinct_readings_and_medication_statements(
    tmp_path: Path,
) -> None:
    conn, vault = _store(tmp_path)
    records = vault / "Records" / PERSON
    lab = records / "Labs" / "2099-01-02-panel-panel.md"
    lab.write_text(
        lab.read_text(encoding="utf-8")
        .replace("| Other Analyte |  | 7.5", "| Other Analyte |  | 5.0")
        .replace("| Blank Analyte |  |  | unit", "| Synthetic Analyte |  | 5.0 | other unit"),
        encoding="utf-8",
    )
    medication = records / "Medications" / "2099-01-03-list-medications.md"
    medication.write_text(
        medication.read_text(encoding="utf-8").replace(
            "| unresolved |  |  | active", "| unresolved | 20 mg | daily | stopped"
        ),
        encoding="utf-8",
    )

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.unmatched_rows == 3
    lab_message, medication_message = _audit_messages(conn)
    assert "test_name=Other Analyte, value=5.0" in lab_message
    assert "test_name=Synthetic Analyte, value=5.0, unit=other unit" in lab_message
    assert "dose=20 mg, frequency=daily, status=stopped" in medication_message


def _legacy_medication_placeholder(vault: Path) -> tuple[Path, Path, str]:
    records = vault / "Records" / PERSON
    old = records / "Medications" / "undated-list-placeholder.md"
    new = records / "History" / "undated-list-medications-placeholder.md"
    content = (
        f"---\nperson_id: {PERSON}\nrecord_type: category_placeholder\ncategory: Medications\n"
        f"review_status: needs_review\nsource_type: txt\nsource_path: {MED_SOURCE}\n---\n\n"
        "# Medications Placeholder\n\n## Review Notes\n\n- Ask about the missing date.\n"
    )
    old.write_text(content, encoding="utf-8")
    return old, new, content


def test_retire_record_notes_preserves_legacy_medication_placeholder(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    old, new, content = _legacy_medication_placeholder(vault)

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    moved = vault / PERSON / new.name  # the layout move puts it in the person folder
    assert moved.read_text(encoding="utf-8") == content
    assert not old.exists()
    assert summary.backup is not None
    assert (summary.backup / old.relative_to(vault)).read_text(encoding="utf-8") == content
    person_page = (vault / PERSON / f"{PERSON}.md").read_text(encoding="utf-8")
    assert f"[[{new.stem}]]" in person_page
    assert retire_record_notes(conn, vault, tmp_path / "backups").removed_files == []
    assert moved.read_text(encoding="utf-8") == content


def test_retire_record_notes_refuses_conflicting_placeholder_destination(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    old, new, content = _legacy_medication_placeholder(vault)
    new.parent.mkdir()
    new.write_text("Existing review content.\n", encoding="utf-8")

    with pytest.raises(RecordNoteRetirementError, match="different History placeholder"):
        retire_record_notes(conn, vault, tmp_path / "backups")

    assert old.read_text(encoding="utf-8") == content
    assert new.read_text(encoding="utf-8") == "Existing review content.\n"
    assert _audit_messages(conn) == []


def test_retire_record_notes_moves_hand_written_lab_lines_to_remarks(tmp_path: Path) -> None:
    remark = "Specimen received hemolyzed."
    conn, vault = _store(tmp_path, lab_notes=f"- {remark}\n")

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert (summary.notes, summary.moved_remarks) == (2, 1)
    assert [
        (r["source_path"], r["test_name"], r["remark"])
        for r in load_lab_source_remarks(conn, PERSON)
    ] == [(LAB_SOURCE, "", remark)]
    lab_message = _audit_messages(conn)[0]
    assert "1 Notes line(s) moved to lab source remarks" in lab_message
    report = (vault / PERSON / "lab-results.md").read_text(encoding="utf-8")
    assert remark in report


def test_retire_record_notes_keeps_an_existing_remark_once(tmp_path: Path) -> None:
    remark = "Specimen received hemolyzed."
    conn, vault = _store(tmp_path, lab_notes=f"- {remark}\n")
    add_lab_source_remark(conn, PERSON, LAB_SOURCE, remark)

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.moved_remarks == 0
    assert len(load_lab_source_remarks(conn, PERSON)) == 1


def test_retire_record_notes_refuses_hand_written_medication_notes(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    note = vault / "Records" / PERSON / "Medications" / "2099-01-03-list-medications.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nTaken with food.\n", encoding="utf-8")

    with pytest.raises(RecordNoteRetirementError, match="hand-written Notes lines"):
        retire_record_notes(conn, vault, tmp_path / "backups")
    assert note.exists()
    assert _audit_messages(conn) == []


def test_setup_reports_a_refused_retirement_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conn, vault = _store(tmp_path)
    conn.close()
    note = vault / "Records" / PERSON / "Medications" / "2099-01-03-list-medications.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nTaken with food.\n", encoding="utf-8")
    (tmp_path / "vault-template").symlink_to(famed_setup.repo_root() / "vault-template")
    monkeypatch.setattr(famed_setup, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["setup.py", "--skip-keychain", "--vault-path", "vault", "--db-path", "famed.db"],
    )

    assert famed_setup.main() == 1

    output = capsys.readouterr().out
    assert "were not retired, nothing deleted" in output
    assert "Taken with food." in output
    assert note.exists()


VITALS_SOURCE = f"data/processed/{PERSON}/History/2099-01-04-summary.zip#summary.xml"


def _vitals_note(vault: Path, *, source_path: str = VITALS_SOURCE) -> Path:
    vitals = vault / "Records" / PERSON / "Vitals"
    vitals.mkdir(parents=True)
    (vitals / "_index.md").write_text("# Vitals\n", encoding="utf-8")
    note = vitals / "2099-01-04-summary-vitals-review.md"
    note.write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: vitals\nsource_file_name: summary.xml\n"
        f"source_path: {source_path}\nevent_date: 2099-01-04\nverification_status: needs_review\n"
        "---\n\n# Vital Signs Review\n\n## Candidate Vital Signs\n\n"
        "| vital_name | value | unit | ref_low | ref_high | observed_at | confidence | evidence |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| Synthetic pulse | 70 | /min |  |  | 2099-01-04T10:00:00 | 1.0 | Rate: 70 \\| rest |\n"
        "|  | 5 |  |  |  |  |  |  |\n"
        "| Synthetic weight | 70.5 | kg |  |  | 2099-01-04 | 0.9 |  |\n\n"
        "## Review\n\n- Verification status: needs_review\n",
        encoding="utf-8",
    )
    return note


def _vitals(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute("SELECT * FROM vitals ORDER BY ordinal").fetchall()


_MOVED_VITALS = [
    (
        VITALS_SOURCE,
        0,
        PERSON,
        "summary.xml",
        "2099-01-04",
        "needs_review",
        "Synthetic pulse",
        "70",
        "/min",
        None,
        None,
        "2099-01-04T10:00:00",
        "1.0",
        "Rate: 70 | rest",
    ),
    (
        VITALS_SOURCE,
        2,
        PERSON,
        "summary.xml",
        "2099-01-04",
        "needs_review",
        "Synthetic weight",
        "70.5",
        "kg",
        None,
        None,
        "2099-01-04",
        "0.9",
        None,
    ),
]


def test_retire_vitals_notes_moves_rows_famed_db_lacks_then_deletes(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    person_note = vault / "Persons" / f"{PERSON}.md"
    legacy_link = f"- [[Records/{PERSON}/Vitals/_index|Vitals]]\n"
    person_note.write_text(
        person_note.read_text(encoding="utf-8").replace("\n## Notes", legacy_link + "\n## Notes"),
        encoding="utf-8",
    )
    _vitals_note(vault)

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert (summary.notes, summary.moved_vital_rows, summary.unmatched_rows) == (3, 2, 1)
    assert _vitals(conn) == _MOVED_VITALS
    assert not (vault / "Records" / PERSON / "Vitals").exists()
    assert summary.backup is not None
    assert (summary.backup / "Records" / PERSON / "Vitals" / "_index.md").exists()
    assert any("2 row(s) written to famed.db" in message for message in _audit_messages(conn))
    assert "Vitals/_index" not in (vault / PERSON / f"{PERSON}.md").read_text(encoding="utf-8")

    again = retire_record_notes(conn, vault, tmp_path / "backups")
    assert (again.notes, again.removed_files) == (0, [])
    assert _vitals(conn) == _MOVED_VITALS


def _store_vitals(conn: sqlite3.Connection, rows: Sequence[tuple[object, ...]]) -> None:
    conn.executemany("INSERT INTO vitals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def _vitals_message(conn: sqlite3.Connection) -> str:
    (message,) = [m for m in _audit_messages(conn) if "Vitals" in m]
    return message


def test_retire_vitals_notes_leaves_rows_that_already_match(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    _store_vitals(conn, _MOVED_VITALS)
    _vitals_note(vault)

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.moved_vital_rows == 0
    assert _vitals(conn) == _MOVED_VITALS
    assert "written to famed.db" not in _vitals_message(conn)


def test_retire_vitals_notes_applies_a_hand_edited_note_over_stored_rows(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    stale_weight = (*_MOVED_VITALS[1][:7], "71.0", *_MOVED_VITALS[1][8:])
    rejected = (*_MOVED_VITALS[0][:1], 3, *_MOVED_VITALS[0][2:6], "Synthetic rejected", "9")
    _store_vitals(conn, [_MOVED_VITALS[0], stale_weight, (*rejected, *([None] * 6))])
    note = _vitals_note(vault)
    note.write_text(
        note.read_text(encoding="utf-8").replace(
            "verification_status: needs_review\n---", "verification_status: accepted\n---"
        ),
        encoding="utf-8",
    )

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    accepted = [(*row[:5], "accepted", *row[6:]) for row in _MOVED_VITALS]
    assert summary.moved_vital_rows == 2
    assert _vitals(conn) == accepted
    message = _vitals_message(conn)
    assert "3 stored row(s) replaced" in message
    assert "vital_name=Synthetic weight, value=71.0" in message
    assert "vital_name=Synthetic rejected, value=9" in message


def test_retire_vitals_notes_refuses_a_note_filed_under_another_person(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    note = _vitals_note(vault)
    note.write_text(
        note.read_text(encoding="utf-8").replace(f"person_id: {PERSON}", "person_id: dummy_bob"),
        encoding="utf-8",
    )

    with pytest.raises(RecordNoteRetirementError, match="does not match its folder"):
        retire_record_notes(conn, vault, tmp_path / "backups")
    assert note.exists()
    assert _vitals(conn) == []


def test_retire_vitals_notes_refuses_a_note_without_source(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    note = _vitals_note(vault, source_path="''")

    with pytest.raises(RecordNoteRetirementError, match="without source_path"):
        retire_record_notes(conn, vault, tmp_path / "backups")
    assert note.exists()
    assert _vitals(conn) == []
    assert _audit_messages(conn) == []


HISTORY_SOURCE = f"data/processed/{PERSON}/HealthSummary/summary.zip#DOC0001.XML"


def _history_note(
    vault: Path,
    name: str = "2099-01-05-doc0001-history-review.md",
    *,
    person_id: str = PERSON,
    source_path: str = HISTORY_SOURCE,
    event_date: str = "2099-01-05",
    body: str = "",
) -> Path:
    history = vault / "Records" / PERSON / "History"
    history.mkdir(parents=True, exist_ok=True)
    (history / "_index.md").write_text("# History\n", encoding="utf-8")
    note = history / name
    note.write_text(
        f"---\nperson_id: {person_id}\nrecord_type: history\nsource_file_name: summary.zip\n"
        f"source_path: {source_path}\nevent_date: '{event_date}'\ntitle: Synthetic Summary\n"
        "verification_status: accepted\naccepted_facts:\n"
        "- description: Synthetic condition\n  category: diagnosis\n"
        "- description: Synthetic finding\n  category: finding\n"
        "refuted_facts:\n- description: Synthetic refuted\n  category: diagnosis\n---\n\n"
        "# History Review\n\n## Source Patient\n\n- Name: Synthetic Name\n\n"
        "## Accepted Structured Facts\n\n- Synthetic condition\n" + body,
        encoding="utf-8",
    )
    return note


def _history_rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT source_path, event_date, fact_status, ordinal, description "
        "FROM history_facts ORDER BY fact_status, ordinal"
    ).fetchall()


def test_retire_history_notes_writes_the_note_over_the_stored_record(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    replace_history_record(
        conn,
        {
            "source_path": HISTORY_SOURCE,
            "event_date": "2099-01-05",
            "person_id": PERSON,
            "verification_status": "accepted",
        },
        accepted=[{"description": "Stale condition", "category": "diagnosis"}],
    )
    note = _history_note(
        vault,
        body="\n## History\n\n| date | event |\n| --- | --- |\n| 2099-01-05 | Synthetic visit |\n",
    )
    history = note.parent
    placeholder = history / "undated-summary-placeholder.md"
    placeholder.write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: category_placeholder\n---\n", encoding="utf-8"
    )
    template = vault / "Records" / "_person_id" / "History" / "_template.md"
    template.parent.mkdir(parents=True)
    template.write_text("---\nrecord_type: history\n---\n", encoding="utf-8")

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.moved_history_records == 1
    assert _history_rows(conn) == [
        (HISTORY_SOURCE, "2099-01-05", "accepted", 0, "Synthetic condition"),
        (HISTORY_SOURCE, "2099-01-05", "accepted", 1, "Synthetic finding"),
        (HISTORY_SOURCE, "2099-01-05", "refuted", 0, "Synthetic refuted"),
    ]
    record = load_history_record(conn, HISTORY_SOURCE, "2099-01-05")
    assert record is not None
    assert (record["title"], record["source_file_name"]) == ("Synthetic Summary", "summary.zip")
    assert not note.exists()
    assert not template.exists()
    assert (vault / PERSON / placeholder.name).exists()
    person_page = (vault / PERSON / f"{PERSON}.md").read_text(encoding="utf-8")
    assert "[[undated-summary-placeholder]]" in person_page
    assert summary.backup is not None
    assert (summary.backup / note.relative_to(vault)).read_text(encoding="utf-8")
    assert (summary.backup / template.relative_to(vault)).exists()
    (message,) = [m for m in _audit_messages(conn) if "History" in m]
    assert "3 fact row(s) written to famed.db" in message
    assert "Stale condition" in message
    assert "only in this note: | date | event | | | 2099-01-05 | Synthetic visit |" in message
    assert "Synthetic Name" not in message
    report = vault / PERSON / "medical-history-summary.md"
    assert "Synthetic condition" in report.read_text(encoding="utf-8")

    again = retire_record_notes(conn, vault, tmp_path / "backups")
    assert (again.notes, again.removed_files) == (0, [])
    assert (vault / PERSON / placeholder.name).exists()


def test_retire_history_notes_leaves_a_matching_record_alone(tmp_path: Path) -> None:
    conn, vault = _store(tmp_path)
    _history_note(vault)
    retire_record_notes(conn, vault, tmp_path / "first")
    stored = _history_rows(conn)
    _history_note(vault)

    summary = retire_record_notes(conn, vault, tmp_path / "second")

    assert summary.moved_history_records == 0
    assert _history_rows(conn) == stored


@pytest.mark.parametrize(
    ("note_kwargs", "match"),
    [
        ({"person_id": "dummy_bob"}, "does not match its folder"),
        ({"source_path": "''"}, "without source_path"),
        ({"name": "2099-01-05-other-history.md"}, "same source and date"),
    ],
    ids=["foreign-folder", "no-source", "duplicate-key"],
)
def test_retire_history_notes_fail_closed(
    tmp_path: Path, note_kwargs: dict[str, str], match: str
) -> None:
    conn, vault = _store(tmp_path)
    notes = [_history_note(vault, **note_kwargs)]
    if "name" in note_kwargs:
        notes.append(_history_note(vault))

    with pytest.raises(RecordNoteRetirementError, match=match):
        retire_record_notes(conn, vault, tmp_path / "backups")

    assert all(note.exists() for note in notes)
    assert (vault / "Records" / PERSON / "Labs").exists()
    assert _history_rows(conn) == []
    assert _audit_messages(conn) == []


IMMUNIZATION_SOURCE = f"data/processed/{PERSON}/History/2099-01-04-summary.xml"
IMMUNIZATION_NOTE_TABLE = (
    "| vaccine_name | cvx_code | administered_date | status | lot_number | evidence |\n"
    "| --- | --- | --- | --- | --- | --- |\n"
)


def _immunization_note(vault: Path, rows: str) -> Path:
    folder = vault / "Records" / PERSON / "Immunizations"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "_index.md").write_text("# Immunizations\n", encoding="utf-8")
    note = folder / "2099-01-04-summary-immunizations.md"
    note.write_text(
        f"---\nperson_id: {PERSON}\nrecord_type: immunization\n"
        f"source_file_name: summary.xml\nsource_path: {IMMUNIZATION_SOURCE}\n"
        "event_date: '2099-01-04'\n---\n\n# Immunizations\n\n[[_index|← Immunizations]]\n\n"
        f"## Immunization Records\n\n{IMMUNIZATION_NOTE_TABLE}{rows}",
        encoding="utf-8",
    )
    return note


def _store_immunization(conn: sqlite3.Connection, vaccine_name: str) -> None:
    from famed.immunization_sync import replace_immunizations_for_source_path

    replace_immunizations_for_source_path(
        conn,
        IMMUNIZATION_SOURCE,
        [
            {
                "person_id": PERSON,
                "vaccine_name": vaccine_name,
                "cvx_code": "999",
                "administered_date": "2099-01-01",
                "status": "completed",
                "lot_number": "LOT1",
            }
        ],
    )
    conn.commit()


def test_retire_immunization_notes_audits_rows_famed_db_lacks_then_deletes(
    tmp_path: Path,
) -> None:
    conn, vault = _store(tmp_path)
    _store_immunization(conn, "Synthetic vaccine")
    note = _immunization_note(
        vault,
        # A merged event keeps the shortest name across sources: still a match.
        "| Synthetic vaccine (Given 1/1/2099) | 999 | 2099-01-01 | completed | LOT1 | x |\n"
        "| Synthetic vaccine | 999 | 2099-01-01 | not-done | LOT1 | x |\n"
        "| Other vaccine | 998 | 2099-01-02 | completed |  | x |\n",
    )
    stored_before = conn.execute("SELECT * FROM immunizations").fetchall()

    summary = retire_record_notes(conn, vault, tmp_path / "backups")

    assert summary.unmatched_rows == 3  # one lab row, two immunization rows
    assert not (vault / "Records" / PERSON / "Immunizations").exists()
    assert summary.backup is not None
    assert (summary.backup / note.relative_to(vault)).is_file()
    assert conn.execute("SELECT * FROM immunizations").fetchall() == stored_before
    message = next(m for m in _audit_messages(conn) if "Immunizations" in m)
    assert message.startswith(
        f"retired Records/{PERSON}/Immunizations/2099-01-04-summary-immunizations.md (3 row(s))"
    )
    assert "2 row(s) only in this note" in message
    assert "vaccine_name=Synthetic vaccine, cvx_code=999" in message
    assert "status=not-done" in message
    assert "vaccine_name=Other vaccine" in message
