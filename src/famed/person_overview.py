"""The at-a-glance part of the person page, read from the reports in the person folder.

Each section restates what one generated report says (ADR-010). A missing report
is named as missing, so the page never implies that nothing was found.
"""

from __future__ import annotations

import re
from pathlib import Path

from famed.report_sections import read_flagged_labs, section_text, table_rows

_MAX_OUT_OF_RANGE = 6
_MAX_LISTED = 4
# Medication-safety review priority of a standing yearly reminder, not an alert.
_YEARLY_REMINDER = "review annually"
_DAILY_SECTIONS = ("## Prescriptions", "## Over-the-counter")
_COUNTED_SECTIONS = (
    ("## Supplements", "Supplements"),
    ("## Herbals", "Herbals"),
    ("## Vaccines", "Vaccines"),
    ("## As needed", "As needed"),
)
_VITALS = ("Pulse", "O2 saturation", "Weight", "BMI")
_REVIEW_REPORTS = (
    ("pending-review", "Records are waiting for your review"),
    ("lab-conflicts", "Lab sources disagree"),
    ("medication-conflicts", "Medication sources disagree"),
)
_DIGEST_LINK_RE = re.compile(r" \[\[#[^|\]]*\|([^\]]*)\]\]")
_DIGEST_DATES_RE = re.compile(r"\. First noted: (\d{4})\b.*$")


def render_person_overview(folder: Path) -> str:
    """Sections for the top of the person page; empty while no source report exists."""
    medications = _read(folder / "current-medications.md")
    history = _read(folder / "medical-history-summary.md")
    has_labs = any(
        (folder / name).is_file() for name in ("lab-results.md", "flagged-for-discussion.md")
    )
    if medications is None and history is None and not has_labs:
        return ""
    sections = [
        ("Allergies", _allergy_lines(medications)),
        ("Needs attention", _attention_lines(folder)),
        ("Medications", _medication_lines(medications)),
        ("Conditions", _condition_lines(history)),
        ("Latest vitals", _vital_lines(history)),
    ]
    return "".join(
        f"## {heading}\n\n" + "\n".join(lines) + "\n\n" for heading, lines in sections if lines
    )


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _allergy_lines(medications: str | None) -> list[str]:
    # current-medications.md holds the allergies and exists only with an active medication.
    section = section_text(medications or "", "## Allergies")
    return [section or "_Not available: no current medication report on file._"]


def _attention_lines(folder: Path) -> list[str]:
    lines = _lab_lines(folder)
    alerts = _read(folder / "medication-safety-alerts.md") or ""
    for heading in ("## Drug Interaction Alerts", "## Review Alerts"):
        lines += [
            f"- [[medication-safety-alerts|{row['alert']}]]: {row['reason']}"
            for row in table_rows(section_text(alerts, heading))
            if row["review priority"] != _YEARLY_REMINDER
        ]
    lines += [
        f"- [[{stem}|{text}]]"
        for stem, text in _REVIEW_REPORTS
        if (folder / f"{stem}.md").is_file()
    ]
    return lines


def _lab_lines(folder: Path) -> list[str]:
    flagged = _read(folder / "flagged-for-discussion.md")
    if flagged is None:
        # With labs on file, an absent flagged report means nothing is flagged (ADR-031).
        if (folder / "lab-results.md").is_file():
            return ["- No out-of-range or changing lab results."]
        return ["- _No lab results on file._"]
    labs = read_flagged_labs(flagged)
    if labs is None:
        return ["- _Flagged lab results not available yet; regenerate the lab reports._"]

    worst_first = sorted(labs, key=lambda lab: -lab.severity)
    current = [lab for lab in worst_first if lab.group in ("new", "out")]
    lines = [
        f"- **{lab.name}** {lab.latest}, range {lab.reference_range}"
        f"{', newly out of range' if lab.group == 'new' else ''} ({lab.date})"
        for lab in current[:_MAX_OUT_OF_RANGE]
    ] or ["- No out-of-range results in recent labs."]
    if (more := len(current) - _MAX_OUT_OF_RANGE) > 0:
        lines.append(f"- [[flagged-for-discussion|{more} more out of range]]")
    for group, label in (
        ("not re-checked", "Out of range and not re-checked since"),
        ("near a limit", "In range, moving toward a limit"),
    ):
        rows = [lab for lab in worst_first if lab.group == group]
        if rows:
            named = [f"{lab.name} {lab.latest} ({lab.date})" for lab in rows[:_MAX_LISTED]]
            if (more := len(rows) - _MAX_LISTED) > 0:
                named.append(f"[[flagged-for-discussion|{more} more]]")
            lines.append(f"- {label}: " + "; ".join(named))
    return lines


def _medication_lines(medications: str | None) -> list[str]:
    if medications is None:
        return ["_No current medication report on file._"]
    lines = []
    for heading in _DAILY_SECTIONS:
        for row in table_rows(section_text(medications, heading)):
            how = ", ".join(filter(None, (row.get("dose"), row.get("frequency"))))
            renewal = " (renewal due)" if "renewal due" in row.get("refills through", "") else ""
            lines.append(f"- **{row['medication']}** {how}".rstrip() + renewal)
    for heading, label in _COUNTED_SECTIONS:
        names = [row["medication"] for row in table_rows(section_text(medications, heading))]
        if names:
            lines.append(f"- {label} ({len(names)}): {', '.join(names)}")
    return lines


def _condition_lines(history: str | None) -> list[str]:
    if history is None:
        return ["_No medical history summary on file._"]
    return [
        _DIGEST_DATES_RE.sub(r", first noted \1", _DIGEST_LINK_RE.sub(r" (\1)", line))
        for line in section_text(history, "## Digest").splitlines()
        if line.strip()
    ]


def _vital_lines(history: str | None) -> list[str]:
    rows = {
        row["measurement"]: row
        for row in table_rows(section_text(history or "", "## Vital Signs Snapshot"))
    }
    shown: list[tuple[str, str, str]] = []
    systolic, diastolic = (
        rows.get(f"{part} blood pressure", {}) for part in ("Systolic", "Diastolic")
    )
    if systolic and systolic["date"] == diastolic.get("date"):
        value = f"{systolic['latest'].split()[0]}/{diastolic['latest']}"
        shown.append(("Blood pressure", value, systolic["date"]))
    shown += [(name, rows[name]["latest"], rows[name]["date"]) for name in _VITALS if name in rows]
    if not shown:
        return []
    return [
        "| Measurement | Latest | Date |",
        "| --- | --- | --- |",
        *(f"| {' | '.join(cells)} |" for cells in shown),
    ]
