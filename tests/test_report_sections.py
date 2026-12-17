from __future__ import annotations

from famed.report_sections import read_flagged_labs, section_text, table_rows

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
