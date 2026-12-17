from __future__ import annotations

from pathlib import Path

from famed.person_overview import render_person_overview

_MED_HEAD = "| Medication | Dose | Frequency | Refills through |\n| --- | --- | --- | --- |\n"
_LAB_HEAD = (
    "| Test | Latest | Range | Previous | Trend | Date | Chart |\n"
    "| --- | --- | --- | --- | --- | --- | --- |\n"
)


def _section(page: str, heading: str) -> str:
    return page.split(f"## {heading}\n\n", 1)[1].split("\n## ", 1)[0]


def _write(folder: Path, stem: str, body: str) -> None:
    (folder / f"{stem}.md").write_text(f"---\nperson_id: x\n---\n\n# T\n\n{body}", encoding="utf-8")


def _write_all(folder: Path) -> None:
    _write(
        folder,
        "current-medications",
        "## Allergies\n\n- **Exampletin rash**\n\n"
        f"## Prescriptions\n\n### Regular\n\n{_MED_HEAD}"
        "| examplepril | 10 mg | once daily | 2023-06-27 — renewal due |\n"
        "| examplezole |  | once daily |  |\n\n"
        f"## Supplements\n\n### Regular\n\n{_MED_HEAD}| Ex A | 1 g | daily |  |\n"
        "| Ex B | 2 g | daily |  |\n\n"
        f"## As needed\n\n{_MED_HEAD}| examplofen | 200 mg | as needed |  |\n",
    )
    _write(
        folder,
        "medical-history-summary",
        "## Digest\n\n- Example syndrome. First noted: 2015-04-20. Last mentioned: 2023-01-02.\n"
        "- Example disorder [[#Diagnosis Support Review|support review: conflicting]]."
        " First noted: 2019-01-01.\n\n"
        "## Vital Signs Snapshot\n\n| Measurement | Latest | Date |\n| --- | --- | --- |\n"
        "| Diastolic blood pressure | 81 mm Hg | 2023-06-01 |\n"
        "| Height | 170 cm | 2023-06-01 |\n| Pulse | 60 /min | 2023-06-01 |\n"
        "| Systolic blood pressure | 121 mm Hg | 2023-06-01 |\n",
    )
    _write(folder, "lab-results", "## Lipids\n")
    _write(
        folder,
        "flagged-for-discussion",
        f"## Out of Range\n\n### Newly Out of Range\n\n{_LAB_HEAD}"
        "| Mild | 6 u | 4–5 | 5 | ↑ | 2023-06-24 |  |\n"
        "| New | 20 u | 4–5 | 5 | ↑ | 2023-06-24 |  |\n\n"
        f"### Other Out of Range\n\n{_LAB_HEAD}"
        + "".join(f"| Out {i} | 9 u | 4–5 | 8 | ↑ | 2023-06-24 |  |\n" for i in range(6))
        + f"\n### Not Re-checked\n\n{_LAB_HEAD}| Old | 7 u | 4–5 | — | — | 2022-01-01 |  |\n\n"
        f"## Trending\n\n{_LAB_HEAD}| Near | 4.9 u | 4–5 | 4.5 | ↑ | 2023-06-24 |  |\n",
    )
    _write(
        folder,
        "medication-safety-alerts",
        "## Review Alerts\n\n| Alert | Review Priority | Reason | Clinician Action |\n"
        "| --- | --- | --- | --- |\n| Duplicate therapy | review | examplepril twice | Verify |\n"
        "| Age-related caution | review annually | Generic | Discuss |\n",
    )
    _write(folder, "lab-conflicts", "## Conflicts\n")


def test_overview_restates_what_matters_from_each_report(tmp_path: Path) -> None:
    _write_all(tmp_path)

    page = render_person_overview(tmp_path)

    assert [line for line in page.splitlines() if line.startswith("## ")] == [
        "## Allergies",
        "## Needs attention",
        "## Medications",
        "## Conditions",
        "## Latest vitals",
    ]
    assert "- **Exampletin rash**" in _section(page, "Allergies")
    attention = _section(page, "Needs attention").splitlines()
    # Worst first: a mild new result never pushes a severe one down.
    assert attention[0] == "- **New** 20 u, range 4–5, newly out of range (2023-06-24)"
    assert attention[1] == "- **Out 0** 9 u, range 4–5 (2023-06-24)"
    assert "Mild" not in "".join(attention)
    assert "Age-related caution" not in "".join(attention)
    assert "- [[flagged-for-discussion|2 more out of range]]" in attention
    assert "- Out of range and not re-checked since: Old 7 u (2022-01-01)" in attention
    assert "- In range, moving toward a limit: Near 4.9 u (2023-06-24)" in attention
    assert "- [[medication-safety-alerts|Duplicate therapy]]: examplepril twice" in attention
    assert "- [[lab-conflicts|Lab sources disagree]]" in attention
    assert _section(page, "Medications").splitlines()[:4] == [
        "- **examplepril** 10 mg, once daily (renewal due)",
        "- **examplezole** once daily",
        "- Supplements (2): Ex A, Ex B",
        "- As needed (1): examplofen",
    ]
    assert _section(page, "Conditions").splitlines()[:2] == [
        "- Example syndrome, first noted 2015",
        "- Example disorder (support review: conflicting), first noted 2019",
    ]
    vitals = _section(page, "Latest vitals")
    assert "| Blood pressure | 121/81 mm Hg | 2023-06-01 |" in vitals
    assert "Height" not in vitals


def test_overview_names_missing_reports_and_never_implies_all_clear(tmp_path: Path) -> None:
    _write(tmp_path, "medical-history-summary", "## Digest\n\n- Example syndrome.\n")

    page = render_person_overview(tmp_path)

    assert "_Not available: no current medication report on file._" in _section(page, "Allergies")
    assert "_No lab results on file._" in _section(page, "Needs attention")
    assert "_No current medication report on file._" in _section(page, "Medications")
    assert "Latest vitals" not in page


def test_overview_says_so_when_the_flagged_report_is_unreadable(tmp_path: Path) -> None:
    _write(tmp_path, "lab-results", "## Lipids\n")
    _write(tmp_path, "flagged-for-discussion", "## Out of Range\n\n<svg></svg>\n")

    attention = _section(render_person_overview(tmp_path), "Needs attention")

    assert "not available yet" in attention
    assert "No out-of-range" not in attention


def test_overview_states_labs_with_nothing_flagged(tmp_path: Path) -> None:
    _write(tmp_path, "lab-results", "## Lipids\n")

    assert "- No out-of-range or changing lab results." in render_person_overview(tmp_path)


def test_overview_is_empty_for_a_person_without_reports(tmp_path: Path) -> None:
    assert render_person_overview(tmp_path) == ""
