"""Regression: the coverage grid rendered complete markup but painted every cell
as "no audio", because the base cell rule outranked the coverage-step rules.

    table.cov td      { background:#161c23 }   specificity (0,1,2)  <- won
    td.c1 .. td.c5    { background:#2b3743 }   specificity (0,1,1)  <- lost

Counting `class="hit c5"` occurrences in rendered HTML cannot catch this — the
markup was always right. Assert the cascade instead: every rule that paints a
coverage step must outrank the base rule that paints the empty cell.
"""

import re
from pathlib import Path

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "availability.html")


def _style_block() -> str:
    m = re.search(r"<style>(.*?)</style>", TEMPLATE.read_text(), re.S)
    assert m, "availability.html should carry an inline <style> block"
    # Strip comments first — the rule regex grabs everything back to the previous
    # '}', so a /* ... */ would be parsed as part of the next selector.
    return re.sub(r"/\*.*?\*/", " ", m.group(1), flags=re.S)


def _specificity(selector: str) -> tuple[int, int, int]:
    """(ids, classes, elements) for the simple selectors used in this sheet."""
    ids = len(re.findall(r"#[\w-]+", selector))
    classes = len(re.findall(r"[.\[:][\w-]+", selector))
    elements = len(re.findall(r"(?:^|[\s>+~])([a-zA-Z][\w-]*)", selector))
    return ids, classes, elements


def _rules_setting_background(css: str) -> dict[str, tuple[int, int, int]]:
    out = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if "background" not in body:
            continue
        for one in sel.split(","):
            one = " ".join(one.split())
            if one and "td" in one:
                out[one] = _specificity(one)
    return out


def test_base_cell_rule_exists():
    rules = _rules_setting_background(_style_block())
    assert "table.cov td" in rules, "base coverage-cell background rule went missing"


def test_every_coverage_step_outranks_the_base_cell_rule():
    rules = _rules_setting_background(_style_block())
    base = rules["table.cov td"]
    steps = {s: spec for s, spec in rules.items() if re.search(r"\.c[1-5]\b", s)}
    assert len(steps) == 5, f"expected 5 coverage-step rules, found {sorted(steps)}"
    for sel, spec in steps.items():
        assert spec > base, (
            f"{sel!r} has specificity {spec}, which does NOT beat "
            f"'table.cov td' {base} — the cell will paint as empty"
        )


def test_steps_are_scoped_to_the_grid_table():
    """Bare `td.cN` would also leak onto every other table in the admin."""
    for sel in _rules_setting_background(_style_block()):
        if re.search(r"\.c[1-5]\b", sel):
            assert sel.startswith("table.cov "), f"{sel!r} must be scoped to table.cov"
