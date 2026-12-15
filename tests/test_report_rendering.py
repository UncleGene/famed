from __future__ import annotations

from famed.report_rendering import drop_empty_sections, has_sections

_REPORT = """---
person_id: dummy_alice
---

# Dummy Report

Intro text stays.

## Empty

_No dummy findings found._

## Parent

### Empty child

_None._

### Full child

A real line.

## Empty parent

### Empty grandchild

_No other dummy rows._

## Not checked

_Dummy source not available yet._

## Callout only

> [!note] Dummy disposition
> - Dummy candidates: 0
"""


def test_drop_empty_sections_removes_only_sections_without_content() -> None:
    result = drop_empty_sections(_REPORT)

    assert result.startswith("---\nperson_id: dummy_alice\n---\n\n# Dummy Report\n\nIntro text")
    headings = [line for line in result.splitlines() if line.startswith("#")]
    assert headings == [
        "# Dummy Report",
        "## Parent",
        "### Full child",
        "## Not checked",
        "## Callout only",
    ]
    # "Not available yet" means the source was not checked, which is content.
    assert "_Dummy source not available yet._" in result
    assert "\n\n\n" not in result


def test_drop_empty_sections_keeps_text_without_sections() -> None:
    text = "# Title\n\n_No dummy findings found._\n"

    assert drop_empty_sections(text) == text
    assert not has_sections(text)
    assert not has_sections(drop_empty_sections("# T\n\n## Empty\n\n_None._\n"))
