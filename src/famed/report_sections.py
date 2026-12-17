"""Readers for the sections and tables of a generated vault report."""

from __future__ import annotations

import re
from dataclasses import dataclass

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_CELL_BOUNDARY = re.compile(r"(?<!\\)\|")


def section_text(body: str, heading: str) -> str:
    """Return the text under ``heading`` up to the next heading of the same or higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = body.splitlines()
    for start, line in enumerate(lines):
        if line.strip() == heading:
            collected: list[str] = []
            for following in lines[start + 1 :]:
                stripped = following.lstrip()
                if stripped.startswith("#"):
                    following_level = len(stripped) - len(stripped.lstrip("#"))
                    if following_level <= level:
                        break
                collected.append(following)
            return "\n".join(collected).strip()
    return ""


def table_rows(text: str) -> list[dict[str, str]]:
    """Parse every pipe table in ``text`` into header-keyed rows."""
    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            header = None
            continue
        cells = [cell.strip() for cell in _CELL_BOUNDARY.split(stripped.strip("|"))]
        if header is None:
            header = [cell.casefold() for cell in cells]
            continue
        if all(set(cell) <= {"-", ":"} for cell in cells):
            continue
        rows.append(dict(zip(header, cells, strict=False)))
    return rows


def lab_range_distance(value: float | None, low: float | None, high: float | None) -> float:
    """Distance beyond the reference range as a fraction of its width; 0 inside.

    One-sided ranges measure relative to the stated bound. This is the single
    severity measure every caregiver and doctor surface ranks by.
    """
    if value is None:
        return 0.0
    if low is not None and high is not None:
        width = (high - low) or abs(high) or 1.0
        if value > high:
            return (value - high) / width
        if value < low:
            return (low - value) / width
        return 0.0
    if high is not None and value > high:
        return (value - high) / (abs(high) or 1.0)
    if low is not None and value < low:
        return (low - value) / (abs(low) or 1.0)
    return 0.0


# Section heading of flagged-for-discussion.md (ADR-030) -> what its rows are.
# "Out of Range" holds rows itself only when nothing is newly out of range.
_FLAGGED_GROUPS = {
    "### Newly Out of Range": "new",
    "### Other Out of Range": "out",
    "### Not Re-checked": "not re-checked",
    "## Trending": "near a limit",
    "## Recently Normalized": "back in range",
    "## In Range by a Different Range": "range changed",
}


def _numbers(text: str) -> list[float]:
    return [float(number) for number in _NUMBER_RE.findall(text.replace(",", ""))]


@dataclass(frozen=True)
class FlaggedLab:
    group: str
    name: str
    latest: str
    reference_range: str
    previous: str
    trend: str
    date: str

    @property
    def out_of_range(self) -> bool:
        return self.group in ("new", "out", "not re-checked")

    @property
    def severity(self) -> float:
        """``lab_range_distance`` of an out-of-range row; 0 for a row without numbers."""
        values, bounds = _numbers(self.latest), _numbers(self.reference_range)
        if not (self.out_of_range and values and bounds):
            return 0.0
        value = values[0]
        if len(bounds) >= 2:
            return lab_range_distance(value, bounds[0], bounds[1])
        if self.reference_range.startswith("≥"):
            return lab_range_distance(value, bounds[0], None)
        return lab_range_distance(value, None, bounds[0])


def read_flagged_labs(flagged_body: str) -> list[FlaggedLab] | None:
    """The rows of flagged-for-discussion.md in report order, each with its group.

    ``None`` means the report charts results but has no readable row, so a caller
    never takes an unreadable report for "nothing flagged".
    """
    ungrouped = section_text(flagged_body, "## Out of Range").split("\n### ", 1)[0]
    grouped = [("out", "" if ungrouped.startswith("### ") else ungrouped)]
    grouped += [
        (group, section_text(flagged_body, heading)) for heading, group in _FLAGGED_GROUPS.items()
    ]
    labs = [
        FlaggedLab(
            group=group,
            name=row["test"],
            latest=row["latest"],
            reference_range=row["range"],
            previous=row["previous"],
            trend=row["trend"],
            date=row["date"],
        )
        for group, text in grouped
        for row in table_rows(text)
    ]
    return None if not labs and "<svg" in flagged_body else labs
