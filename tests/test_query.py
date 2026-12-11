"""Tests for famed.query — vault context assembly and question answering."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import yaml

from famed.query import (
    ContextBlock,
    answer_vault_question,
    collect_person_context,
    format_query_context,
    list_person_ids,
)
from famed.record_tables import sync_person_record_tables
from famed.setup import initialize_database


def test_fm_query_skill_states_its_evidence_contract() -> None:
    """The skill must keep telling the executing agent how to answer safely."""
    skill_path = (
        Path(__file__).resolve().parents[1] / ".agents" / "skills" / "fm-query" / "SKILL.md"
    )
    skill = skill_path.read_text(encoding="utf-8")
    procedure = skill.split("# Procedure", maxsplit=1)[1].split("# Skeptic pass", maxsplit=1)[0]

    assert "does not invoke a separately configured model" in skill
    assert "Exclude stale artifacts from evidence" in procedure
    assert "include confidence metadata or verification status" in procedure


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_note(path: Path, front_matter: dict[str, Any], body: str = "") -> None:
    fm = yaml.dump(front_matter, default_flow_style=False)
    path.write_text(f"---\n{fm}---\n{body}", encoding="utf-8")


def _make_person_dirs(vault: Path, person_id: str, *categories: str) -> Path:
    person_dir = vault / "Records" / person_id
    for cat in categories:
        (person_dir / cat).mkdir(parents=True, exist_ok=True)
    return person_dir


# ---------------------------------------------------------------------------
# collect_person_context
# ---------------------------------------------------------------------------


def _db(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "famed.db"
    initialize_database(db)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO persons (id, display_name) VALUES ('dummy_alice', 'Dummy')")
    return conn


def _history_note(vault: Path, name: str, status: str, description: str) -> None:
    p = _make_person_dirs(vault, "dummy_alice", "History")
    _write_note(
        p / "History" / name,
        {
            "person_id": "dummy_alice",
            "record_type": "history",
            "event_date": "2024-02-01",
            "source_path": f"data/processed/dummy_alice/History/{name}.pdf",
            "verification_status": status,
            "accepted_facts": [{"description": description, "category": "diagnosis"}],
        },
    )


class TestCollectPersonContext:
    def test_reports_first_then_db_records_citing_their_sources(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        p = _make_person_dirs(vault, "dummy_alice", "Reports", "Labs")
        _write_note(p / "Reports" / "lab-results.md", {"person_id": "dummy_alice"})
        _write_note(p / "Reports" / "_index.md", {"person_id": "dummy_alice"})
        _write_note(p / "Labs" / "2024-cbc.md", {"person_id": "dummy_alice"}, body="note body")
        conn = _db(tmp_path)
        conn.execute(
            "INSERT INTO lab_results (id, person_id, test_name, value, unit, observed_at, "
            "source_type, source_path) VALUES ('l1', 'dummy_alice', 'Glucose', 95, 'mg/dL', "
            "'2024-01-15', 'source_import', 'data/processed/dummy_alice/Labs/cbc.pdf')"
        )
        conn.execute(
            "INSERT INTO medications (id, person_id, medication_name, medication_type, dose, "
            "status, source_type, source_path) VALUES ('m1', 'dummy_alice', 'Examplepril', "
            "'prescription', '10 mg', 'active', 'user_update', "
            "'user_update:dummy_alice/2024-01-15/medications')"
        )

        blocks = collect_person_context(conn, vault, "dummy_alice")

        assert [b.relative_name for b in blocks] == [
            "Reports/lab-results.md",
            "Labs/lab_results",
            "Medications/medications",
        ]
        assert "data/processed/dummy_alice/Labs/cbc.pdf" in blocks[1].content
        assert "user_update:dummy_alice/2024-01-15/medications" in blocks[2].content
        assert all("note body" not in b.content for b in blocks)

    def test_history_facts_split_by_review_status(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        _history_note(vault, "2024-02-01-a.md", "accepted", "Synthetic condition")
        _history_note(vault, "2024-02-02-b.md", "needs_review", "Unreviewed condition")
        conn = _db(tmp_path)
        sync_person_record_tables(conn, vault, "dummy_alice")

        blocks = collect_person_context(conn, vault, "dummy_alice")

        assert [(b.relative_name, b.verified) for b in blocks] == [
            ("History/history_facts", True),
            ("History/history_facts (needs review)", False),
        ]
        assert "Synthetic condition" in blocks[0].content
        assert "data/processed/dummy_alice/History/2024-02-01-a.md.pdf" in blocks[0].content

    def test_person_without_records_has_no_blocks(self, tmp_path: Path) -> None:
        assert collect_person_context(_db(tmp_path), tmp_path / "vault", "dummy_alice") == []


# ---------------------------------------------------------------------------
# format_query_context
# ---------------------------------------------------------------------------


class TestFormatQueryContext:
    def test_person_id_in_header(self) -> None:
        ctx = format_query_context([], "dummy_alice")
        assert "dummy_alice" in ctx

    def test_all_expected_reports_listed_when_missing(self) -> None:
        ctx = format_query_context([], "dummy_alice")
        assert "lab-results.md" in ctx
        assert "current-medications.md" in ctx
        assert "medical-history-summary.md" in ctx

    def test_no_missing_line_when_all_reports_present(self) -> None:
        notes = [
            ContextBlock("Reports/lab-results.md", "", True),
            ContextBlock("Reports/current-medications.md", "", True),
            ContextBlock("Reports/medical-history-summary.md", "", True),
        ]
        ctx = format_query_context(notes, "dummy_alice")
        assert "Missing expected reports" not in ctx

    def test_unverified_label_for_needs_review_note(self) -> None:
        notes = [ContextBlock("History/visit.md", "body text", False)]
        ctx = format_query_context(notes, "dummy_alice")
        assert "[UNVERIFIED" in ctx
        assert "History/visit.md" in ctx

    def test_no_unverified_label_for_verified_note(self) -> None:
        notes = [ContextBlock("Reports/lab-results.md", "labs", True)]
        ctx = format_query_context(notes, "dummy_alice")
        assert "[UNVERIFIED" not in ctx

    def test_note_content_included(self) -> None:
        notes = [ContextBlock("Reports/lab-results.md", "Glucose: 95", True)]
        ctx = format_query_context(notes, "dummy_alice")
        assert "Glucose: 95" in ctx

    def test_category_section_headers_present(self) -> None:
        notes = [
            ContextBlock("Reports/lab-results.md", "", True),
            ContextBlock("Labs/2024-cbc.md", "", True),
        ]
        ctx = format_query_context(notes, "dummy_alice")
        assert "Reports" in ctx
        assert "Labs" in ctx

    def test_partial_missing_reports_listed(self) -> None:
        notes = [ContextBlock("Reports/lab-results.md", "", True)]
        ctx = format_query_context(notes, "dummy_alice")
        missing_line = next(
            (line for line in ctx.splitlines() if "Missing expected reports" in line), ""
        )
        assert "current-medications.md" in missing_line
        assert "medical-history-summary.md" in missing_line
        assert "lab-results.md" not in missing_line


# ---------------------------------------------------------------------------
# list_person_ids
# ---------------------------------------------------------------------------


class TestListPersonIds:
    def test_returns_sorted_person_stems(self, tmp_path: Path) -> None:
        persons = tmp_path / "vault" / "Persons"
        persons.mkdir(parents=True)
        (persons / "dummy_charlie.md").write_text("", encoding="utf-8")
        (persons / "dummy_alice.md").write_text("", encoding="utf-8")
        (persons / "dummy_bob.md").write_text("", encoding="utf-8")
        result = list_person_ids(tmp_path / "vault")
        assert result == ["dummy_alice", "dummy_bob", "dummy_charlie"]

    def test_excludes_underscore_files(self, tmp_path: Path) -> None:
        persons = tmp_path / "vault" / "Persons"
        persons.mkdir(parents=True)
        (persons / "_index.md").write_text("", encoding="utf-8")
        (persons / "_template.md").write_text("", encoding="utf-8")
        (persons / "dummy_alice.md").write_text("", encoding="utf-8")
        result = list_person_ids(tmp_path / "vault")
        assert result == ["dummy_alice"]

    def test_empty_when_no_persons_dir(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        vault.mkdir()
        assert list_person_ids(vault) == []

    def test_empty_when_vault_missing(self, tmp_path: Path) -> None:
        assert list_person_ids(tmp_path / "vault") == []


# ---------------------------------------------------------------------------
# answer_vault_question
# ---------------------------------------------------------------------------


class _FakeEngine:
    def __init__(self) -> None:
        self.received_context: str = ""
        self.received_question: str = ""

    def answer(self, context: str, question: str) -> str:
        self.received_context = context
        self.received_question = question
        return f"answer to: {question}"


class TestAnswerVaultQuestion:
    def test_returns_engine_answer(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        vault.mkdir()
        engine = _FakeEngine()
        result = answer_vault_question(_db(tmp_path), vault, "nobody", "What?", engine)
        assert result == "answer to: What?"

    def test_question_forwarded(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        vault.mkdir()
        engine = _FakeEngine()
        answer_vault_question(_db(tmp_path), vault, "nobody", "Medications?", engine)
        assert engine.received_question == "Medications?"

    def test_context_contains_note_content(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        p = _make_person_dirs(vault, "dummy_alice", "Reports")
        _write_note(
            p / "Reports" / "lab-results.md",
            {"person_id": "dummy_alice"},
            body="Glucose: 95 mg/dL",
        )
        engine = _FakeEngine()
        answer_vault_question(_db(tmp_path), vault, "dummy_alice", "glucose?", engine)
        assert "Glucose: 95 mg/dL" in engine.received_context

    def test_context_contains_person_id(self, tmp_path: Path) -> None:
        vault = tmp_path / "vault"
        vault.mkdir()
        engine = _FakeEngine()
        answer_vault_question(_db(tmp_path), vault, "dummy_alice", "anything?", engine)
        assert "dummy_alice" in engine.received_context
