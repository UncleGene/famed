from __future__ import annotations

import pytest

from famed.report_sections import (
    FlaggedLab,
    lab_range_distance,
    read_flagged_labs,
    section_text,
    table_rows,
)

_HEAD = (
    "| Test | Latest | Range | Previous | Trend | Date | Chart |\n"
    "| --- | --- | --- | --- | --- | --- | --- |\n"
)


def test_table_rows_keep_an_escaped_pipe_inside_its_cell() -> None:
    assert table_rows("| Test | Value |\n| --- | --- |\n| A \\| B | 4 |") == [
        {"test": "A \\| B", "value": "4"}
    ]


def test_section_text_includes_subsections_and_stops_at_the_same_level() -> None:
    assert section_text("## A\none\n### B\ntwo\n## C\nthree", "## A") == "one\n### B\ntwo"


def test_flagged_labs_without_a_newly_out_of_range_split() -> None:
    body = (
        f"## Out of Range\n\n{_HEAD}| X | 9 u | 1–5 | 8 | ↑ | 2023-01-01 | |\n\n"
        f"### Not Re-checked\n\n{_HEAD}| Y | 7 u | 1–5 | — | — | 2022-01-01 | |\n\n"
        f"## Recently Normalized\n\n{_HEAD}| Z | 4 u | 1–5 | 6 | ↓ | 2023-01-01 | |\n"
    )

    labs = read_flagged_labs(body)

    assert labs is not None
    assert [(lab.name, lab.group, lab.out_of_range) for lab in labs] == [
        ("X", "out", True),
        ("Y", "not re-checked", True),
        ("Z", "back in range", False),
    ]


def test_flagged_labs_distinguish_nothing_flagged_from_unreadable() -> None:
    assert read_flagged_labs("## Coronary Calcium\n\n- text") == []
    assert read_flagged_labs("## Out of Range\n\n<svg></svg>") is None


def test_lab_range_distance_is_fraction_beyond_range() -> None:
    assert lab_range_distance(5.0, 4.0, 6.0) == 0.0
    assert lab_range_distance(7.0, 4.0, 6.0) == pytest.approx(0.5)
    assert lab_range_distance(3.0, 4.0, 6.0) == pytest.approx(0.5)
    assert lab_range_distance(134.0, None, 5.6) == pytest.approx((134.0 - 5.6) / 5.6)
    assert lab_range_distance(50.0, 60.0, None) == pytest.approx(10.0 / 60.0)
    assert lab_range_distance(None, 4.0, 6.0) == 0.0


@pytest.mark.parametrize(
    ("group", "latest", "reference_range", "expected"),
    [
        ("out", "7 u", "4–6", 0.5),
        ("new", "1,200 u", "≤1000", 0.2),
        ("not re-checked", "50 u", "≥100", 0.5),
        ("out", "-3 u", "0–6", 0.5),
        ("out", "high", "4–6", 0.0),
        ("out", "7 u", "—", 0.0),
        ("near a limit", "7 u", "4–6", 0.0),
    ],
)
def test_flagged_lab_severity(
    group: str, latest: str, reference_range: str, expected: float
) -> None:
    lab = FlaggedLab(group, "X", latest, reference_range, "", "", "2023-01-01")

    assert lab.severity == pytest.approx(expected)
