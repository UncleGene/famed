"""Readers for the sections and tables of a generated vault report."""

from __future__ import annotations

import re
from dataclasses import dataclass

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


# Section heading of flagged-for-discussion.md (ADR-030) -> what its rows are.
# "Out of Range" holds rows itself only when nothing is newly out of range.
_FLAGGED_GROUPS = {
    "### Newly Out of Range": "new",
    "### Other Out of Range": "out",
    "### Not Re-checked": "not re-checked",
    "## Trending": "near a limit",
    "## Recently Normalized": "back in range",
}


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
