#!/usr/bin/env python3
"""Small shared helpers for deterministic Markdown report rendering."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from famed.person_sync import parse_front_matter


def render_yaml_front_matter(front_matter: Mapping[str, Any]) -> str:
    """Render compact YAML front matter using the repo's existing settings."""
    return yaml.safe_dump(dict(front_matter), sort_keys=False, allow_unicode=False).strip()


def markdown_table_cell(value: Any) -> str:
    """Normalize a value for Markdown table output."""
    if value is None:
        return ""
    return " ".join(str(value).split()).replace("|", r"\|").replace("\n", " ")


def split_front_matter(markdown_content: str) -> tuple[dict[str, Any], str]:
    """Return parsed front matter and the remaining Markdown body."""
    if not markdown_content.startswith("---\n"):
        return {}, markdown_content

    end_marker_index = markdown_content.find("\n---\n", 4)
    if end_marker_index == -1:
        return {}, markdown_content

    front_matter = parse_front_matter(markdown_content)
    body = markdown_content[end_marker_index + len("\n---\n") :]
    return front_matter, body


def strip_leading_report_chrome(body: str) -> str:
    """Drop the leading report heading/backlink chrome from a derived report body."""
    lines = body.lstrip().splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]

    while lines and not lines[0].strip():
        lines = lines[1:]

    if lines and lines[0].startswith("[[") and ("<-" in lines[0] or "←" in lines[0]):
        lines = lines[1:]

    while lines and not lines[0].strip():
        lines = lines[1:]

    return "\n".join(lines).rstrip()


_SECTION_HEADING = re.compile(r"^(#{2,6}) \S")
# The renderers' own empty-state note: one italic line starting "No " or "None".
# A note that a source is not available yet is kept: it says "not checked".
_EMPTY_NOTE = re.compile(r"^_(?:No |None\b).*_$")
_EXTRA_BLANK_LINES = re.compile(r"\n{3,}")


def drop_empty_sections(markdown_content: str) -> str:
    """Remove every section (``##`` and deeper) that holds only an empty-state note.

    A section is empty when neither its own lines nor any subsection hold content
    other than blank lines and empty-state notes. Front matter and text before the
    first section are kept as they are. Fenced code blocks are not recognised;
    no report renders one.
    """
    lines = markdown_content.split("\n")
    body_start = 0
    if lines and lines[0] == "---":
        closing = next((i for i in range(1, len(lines)) if lines[i] == "---"), None)
        if closing is not None:
            body_start = closing + 1
    starts = [i for i in range(body_start, len(lines)) if _SECTION_HEADING.match(lines[i])]
    if not starts:
        return markdown_content
    levels = [len(lines[start]) - len(lines[start].lstrip("#")) for start in starts]
    ends = [*starts[1:], len(lines)]
    keep = [False] * len(starts)
    for index in range(len(starts) - 1, -1, -1):
        start, end = starts[index], ends[index]
        keep[index] = any(
            line.strip() and not _EMPTY_NOTE.match(line.strip()) for line in lines[start + 1 : end]
        )
        descendant = index + 1
        while descendant < len(starts) and levels[descendant] > levels[index]:
            keep[index] = keep[index] or keep[descendant]
            descendant += 1
    kept = lines[: starts[0]]
    for index, (start, end) in enumerate(zip(starts, ends, strict=True)):
        if keep[index]:
            kept.extend(lines[start:end])
    return _EXTRA_BLANK_LINES.sub("\n\n", "\n".join(kept).rstrip("\n")) + "\n"


def has_sections(markdown_content: str) -> bool:
    """Whether the Markdown has at least one ``##`` (or deeper) section."""
    return any(_SECTION_HEADING.match(line) for line in markdown_content.split("\n"))


def write_report(path: Path, markdown_content: str) -> Path:
    """Write a generated vault report without its empty sections."""
    path.write_text(drop_empty_sections(markdown_content), encoding="utf-8")
    return path
