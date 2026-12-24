#!/usr/bin/env python3
"""Printable doctor-visit packet composed from existing vault reports (ADR-031).

The packet is the one doctor-facing artifact: a curated summary of about two
printed pages. Each section reads the vault report that owns the data and links
back to it; whole sub-report bodies are never inlined (REQ-016, ADR-031).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from famed.person_sync import PersonSyncError, load_person, parse_front_matter, refresh_person_page
from famed.report_rendering import (
    markdown_table_cell,
    render_yaml_front_matter,
    split_front_matter,
    strip_leading_report_chrome,
    write_report,
)
from famed.report_sections import FlaggedLab, read_flagged_labs, section_text, table_rows
from famed.vault_layout import DOCTOR_VISIT_PACKETS_DIRNAME, doctor_visit_packets_dir, person_dir


class DoctorVisitPacketError(ValueError):
    """Raised when a doctor-visit packet cannot be generated safely."""


# (key, filename, title); the first three are core inputs.
_SOURCE_REPORTS: tuple[tuple[str, str, str], ...] = (
    ("medical_history_summary", "medical-history-summary.md", "Medical history summary"),
    ("current_medications", "current-medications.md", "Current medications"),
    ("health_advisory", "health-advisory.md", "Health advisory"),
    ("lab_results", "lab-results.md", "Lab results"),
    ("flagged_for_discussion", "flagged-for-discussion.md", "Flagged for discussion"),
    ("medication_safety_alerts", "medication-safety-alerts.md", "Medication safety alerts"),
    ("genetics", "genetics.md", "Genetics"),
    ("immunizations", "immunizations.md", "Immunizations"),
    ("pending_review", "pending-review.md", "Pending review"),
    ("lab_conflicts", "lab-conflicts.md", "Lab conflicts"),
    ("medication_conflicts", "medication-conflicts.md", "Medication conflicts"),
)
_CORE_KEYS = ("medical_history_summary", "current_medications", "health_advisory")
_PACKET_SUFFIX = "-doctor-visit-packet"
_MAX_LABS = 12
_MAX_IMMUNIZATIONS = 5


@dataclass(frozen=True)
class ReportInput:
    key: str
    filename: str
    title: str
    path: Path
    vault_link: str
    exists: bool
    front_matter: dict[str, Any]
    body: str

    @property
    def link(self) -> str:
        return f"[[{self.vault_link}|{self.title}]]"


def _packet_dir(vault_root: Path, person_id: str) -> Path:
    return doctor_visit_packets_dir(vault_root, person_id)


def _validate_allowed_packet_dir(vault_root: Path, person_id: str, target_dir: Path) -> None:
    allowed = _packet_dir(vault_root, person_id).resolve()
    resolved = target_dir.resolve()
    if resolved != allowed:
        raise DoctorVisitPacketError(
            "doctor-visit packet output must stay under "
            f"{person_id}/{DOCTOR_VISIT_PACKETS_DIRNAME}/"
        )


def _load_report(
    vault_root: Path,
    person_id: str,
    key: str,
    filename: str,
    title: str,
) -> ReportInput:
    path = person_dir(vault_root, person_id) / filename
    link_path = f"{person_id}/{path.stem}"
    if not path.exists():
        return ReportInput(key, filename, title, path, link_path, False, {}, "")
    front_matter, body = split_front_matter(path.read_text(encoding="utf-8"))
    return ReportInput(
        key, filename, title, path, link_path, True, front_matter, strip_leading_report_chrome(body)
    )


def _load_person(conn: sqlite3.Connection, person_id: str) -> dict[str, Any]:
    person = load_person(conn, person_id)
    if person is None:
        raise DoctorVisitPacketError(f"person not found in famed.db: {person_id}")
    return person


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _identity_lines(
    person_id: str, display_name: str, person: dict[str, Any], generated: datetime
) -> list[str]:
    details = [f"[[{person_id}|{display_name}]]"]
    birth_year = person.get("birth_year")
    if isinstance(birth_year, int):
        details.append(f"born {birth_year} (about {generated.year - birth_year})")
    sex = person.get("sex")
    if isinstance(sex, str) and sex.strip():
        details.append(sex.strip())
    return [
        f"- Patient: {', '.join(details)}",
        f"- Prepared: {generated.date().isoformat()} from the famed vault (caregiver-prepared, "
        "not a clinical record)",
    ]


def _problem_lines(history: ReportInput) -> list[str]:
    if not history.exists:
        return ["_Medical history summary not available yet._"]
    digest = [line for line in section_text(history.body, "## Digest").splitlines() if line.strip()]
    if not digest:
        return ["_No problem list in the medical history summary._"]
    cleaned = [re.sub(r" \[\[#[^\]]*\]\]", "", line) for line in digest]
    return [*cleaned, "", f"Detail: {history.link}"]


def _allergy_lines(medications: ReportInput) -> list[str]:
    """Allergy status as current-medications.md renders it from History facts."""
    if not medications.exists:
        return ["_Allergy status not available yet (current medications report missing)._", ""]
    section = section_text(medications.body, "## Allergies")
    if not section:
        return [f"_No allergy status in the current medications report._ ({medications.link})", ""]
    return [*section.splitlines(), ""]


def _medication_lines(medications: ReportInput) -> list[str]:
    if not medications.exists:
        return ["_Current medications report not available yet._"]
    rows = table_rows(medications.body)
    if not rows:
        return ["_No current medications recorded._", "", f"Detail: {medications.link}"]
    lines = ["| Medication | Dose | How often | Refills through |", "| --- | --- | --- | --- |"]
    for row in rows:
        name = row.get("medication", "")
        refill = row.get("refills through", "")
        lines.append(
            "| "
            + " | ".join(
                markdown_table_cell(value)
                for value in (name, row.get("dose", ""), row.get("frequency", ""), refill)
            )
            + " |"
        )
    return [*lines, "", f"Detail: {medications.link}"]


def _ranked_labs(flagged: ReportInput) -> list[FlaggedLab] | None:
    """Out-of-range first, furthest from range first; then changing in-range values."""
    labs = read_flagged_labs(flagged.body)
    if labs is None:
        return None
    return sorted(
        labs,
        key=lambda lab: (not lab.out_of_range, -lab.severity, lab.name.casefold()),
    )


def _lab_lines(labs: list[FlaggedLab] | None, results: ReportInput) -> list[str]:
    # With labs on file, an absent flagged report means nothing is flagged (ADR-031).
    if labs is None or not (labs or results.exists):
        return ["_Flagged lab results not available yet; see the lab reports._"]
    if not labs:
        return ["_No out-of-range or changing lab results flagged._"]
    lines = [
        "| Test | Latest | Range | Prior | Trend | Date |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for lab in labs[:_MAX_LABS]:
        flag = " **(out of range)**" if lab.out_of_range else ""
        note = " (not re-checked since)" if lab.group == "not re-checked" else ""
        cells = (
            lab.name,
            f"{lab.latest}{flag}",
            lab.reference_range,
            lab.previous,
            lab.trend,
            f"{lab.date}{note}",
        )
        lines.append("| " + " | ".join(cells) + " |")
    if len(labs) > _MAX_LABS:
        lines.append(f"\n_{len(labs) - _MAX_LABS} more flagged result(s) in the detail reports._")
    return [*lines, "", f"Detail: {results.link}"] if results.exists else lines


def _vital_lines(history: ReportInput) -> list[str]:
    snapshot = section_text(history.body, "## Vital Signs Snapshot") if history.exists else ""
    rows = table_rows(snapshot)
    if not rows:
        return ["_No vital signs recorded._"]
    lines = ["| Measurement | Latest | Date |", "| --- | --- | --- |"]
    for row in rows:
        lines.append(
            f"| {row.get('measurement', '')} | {row.get('latest', '')} | {row.get('date', '')} |"
        )
    return lines


def _pgx_lines(genetics: ReportInput) -> list[str]:
    if not genetics.exists:
        return ["_No DNA-based medication results._"]
    rows = [
        row
        for row in table_rows(section_text(genetics.body, "## Medication Genes (wallet card)"))
        if row.get("gene")
    ]
    if not rows:
        return ["_No gene phenotypes interpreted from the available DNA data._"]
    # Print what matters: non-normal results and genes for current medications.
    shown, normal = [], []
    for row in rows:
        medications = row.get("affects current medications", "—")
        if not row["result"].startswith("normal") or medications not in ("", "—"):
            suffix = f" (affects {medications})" if medications not in ("", "—") else ""
            shown.append(f"- {row['gene']}: {row['result']}{suffix}")
        else:
            normal.append(row["gene"])
    lines = shown + ([f"- Other genes normal: {', '.join(normal)}"] if normal else [])
    return [
        *lines,
        "- Consumer genotyping, not clinical-grade testing; confirm before acting.",
        "",
        f"Detail: {genetics.link}",
    ]


def _immunization_lines(immunizations: ReportInput) -> list[str]:
    rows = table_rows(immunizations.body) if immunizations.exists else []
    if not rows:
        return ["_No immunizations recorded._"]
    latest = sorted(rows, key=lambda row: row["date"], reverse=True)
    lines = [
        f"- {row['date'] or 'undated'}: {row['vaccine']}" for row in latest[:_MAX_IMMUNIZATIONS]
    ]
    return [*lines, "", f"Detail: {immunizations.link}"]


def _family_lines(advisory: ReportInput) -> list[str]:
    section = section_text(advisory.body, "## Family History Context") if advisory.exists else ""
    lines = [
        line.rstrip()
        for line in section.splitlines()
        if line.strip() and not line.lstrip().startswith(">")
    ]
    return lines or ["_No blood-relative family history recorded._"]


def _pending_review_count(pending: ReportInput) -> int:
    value = pending.front_matter.get("pending_review_count") if pending.exists else None
    return value if isinstance(value, int) else 0


def _has_conflicts(report: ReportInput) -> bool:
    return report.exists and "no conflicting" not in report.body.casefold()


def _calcium_lines(flagged: ReportInput) -> list[str]:
    section = section_text(flagged.body, "## Coronary Calcium") if flagged.exists else ""
    lines = [line for line in section.splitlines() if line.strip()]
    return [*lines, "", f"Detail: {flagged.link}"] if lines else []


def _record_status_lines(pending: ReportInput, reports: dict[str, ReportInput]) -> list[str]:
    """Factual record-completeness notes; no generated questions (ADR-031)."""
    lines: list[str] = []
    pending_count = _pending_review_count(pending)
    if pending_count:
        lines.append(f"- {pending_count} record item(s) not yet reviewed: {pending.link}")
    for key in ("medication_conflicts", "lab_conflicts"):
        if _has_conflicts(reports[key]):
            lines.append(f"- Sources disagree: {reports[key].link}")
    return lines


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


def _packet_filename(base_timestamp: str, existing_dir: Path) -> str:
    stem = f"{base_timestamp}{_PACKET_SUFFIX}"
    candidate = f"{stem}.md"
    if not (existing_dir / candidate).exists():
        return candidate

    suffix = 2
    while True:
        candidate = f"{stem}-{suffix}.md"
        if not (existing_dir / candidate).exists():
            return candidate
        suffix += 1


_GENERATED_PACKET_NAME = re.compile(rf"\d{{8}}-\d{{6}}{_PACKET_SUFFIX}(-\d+)?\.md")


def _marked_keep(packet: Path) -> bool:
    """True unless the packet's front matter reads cleanly and does not say keep."""
    try:
        front_matter = parse_front_matter(packet.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, PersonSyncError):
        return True
    keep = front_matter.get("keep")
    return keep is True or (isinstance(keep, str) and keep.strip().lower() == "true")


def _remove_superseded_packets(packet_dir: Path, *, keep: Path) -> None:
    """Drop earlier generated packets; one marked ``keep: true`` stays (ADR-031).

    Only files named like a generated packet are candidates, and a packet whose
    front matter cannot be read is kept rather than deleted.
    """
    for packet in packet_dir.iterdir():
        if (
            packet != keep
            and packet.is_file()
            and _GENERATED_PACKET_NAME.fullmatch(packet.name)
            and not _marked_keep(packet)
        ):
            packet.unlink()


def write_doctor_visit_packet(
    conn: sqlite3.Connection,
    vault_root: Path,
    person_id: str,
    *,
    generated_at: datetime | None = None,
) -> Path:
    reports_dir = person_dir(vault_root, person_id)
    if not reports_dir.is_dir():
        raise DoctorVisitPacketError(f"person folder not found for {person_id}")

    person = _load_person(conn, person_id)
    display_name = person["display_name"]
    reports = {
        key: _load_report(vault_root, person_id, key, filename, title)
        for key, filename, title in _SOURCE_REPORTS
    }
    missing_reports = [key for key in _CORE_KEYS if not reports[key].exists]
    source_reports = [
        report.path.relative_to(vault_root).as_posix()
        for report in reports.values()
        if report.exists
    ]

    generated = generated_at or datetime.now(UTC)
    generated_iso = generated.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    generated_stamp = generated.astimezone(UTC).strftime("%Y%m%d-%H%M%S")

    labs = _ranked_labs(reports["flagged_for_discussion"])
    medication_lines = _medication_lines(reports["current_medications"])
    allergy_lines = _allergy_lines(reports["current_medications"])

    packet_dir = _packet_dir(vault_root, person_id)
    packet_dir.mkdir(parents=True, exist_ok=True)
    _validate_allowed_packet_dir(vault_root, person_id, packet_dir)
    packet_path = packet_dir / _packet_filename(generated_stamp, packet_dir)

    front_matter: dict[str, Any] = {
        "person_id": person_id,
        "record_type": "report",
        "report_type": "doctor_visit_packet",
        "generated_at": generated_iso,
        "source_reports": source_reports,
        "missing_reports": missing_reports,
    }
    sections: list[tuple[str, list[str]]] = [
        ("Patient", _identity_lines(person_id, display_name, person, generated)),
        ("Allergies", [line for line in allergy_lines if line.strip()]),
        ("Problem List", _problem_lines(reports["medical_history_summary"])),
        ("Current Medications", medication_lines),
        ("Labs To Discuss", _lab_lines(labs, reports["lab_results"])),
        ("Coronary Calcium", _calcium_lines(reports["flagged_for_discussion"])),
        ("Latest Vital Signs", _vital_lines(reports["medical_history_summary"])),
        ("DNA-Based Medication Results", _pgx_lines(reports["genetics"])),
        ("Recent Immunizations", _immunization_lines(reports["immunizations"])),
        ("Record Status", _record_status_lines(reports["pending_review"], reports)),
        ("Family History (Blood Relatives)", _family_lines(reports["health_advisory"])),
        (
            "Detail Reports",
            [" · ".join(report.link for report in reports.values() if report.exists)]
            if source_reports
            else ["_No detail reports available._"],
        ),
    ]
    body = "\n\n".join(f"## {title}\n\n" + "\n".join(lines) for title, lines in sections if lines)
    content = (
        f"---\n{render_yaml_front_matter(front_matter)}\n---\n\n"
        f"# Doctor Visit Packet — {display_name}\n\n"
        f"[[{person_id}|← {display_name}]]\n\n"
        "> [!warning] Caregiver-prepared summary\n"
        "> Compiled from the family's records; not medical advice. Verify against the "
        "linked reports.\n\n"
        f"{body}\n"
    )
    write_report(packet_path, content)
    _remove_superseded_packets(packet_dir, keep=packet_path)

    refresh_person_page(conn, vault_root, person_id)
    return packet_path
