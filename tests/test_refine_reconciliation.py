"""AISDLC-944: refine reconciles contradictions instead of preserving them byte-for-byte.

The refine skill is a prompt, so these pin the rules that make it reconcile. They fail if
a later edit brings back an unconditional byte-for-byte rule (the cause James Tanner traced
in RHAISTRAT-3033) or lets refine edit the Business Need to settle a conflict.
"""
import re
from pathlib import Path

SKILL = (Path(__file__).resolve().parents[1] / ".claude/skills/strategy-refine/SKILL.md").read_text()


def section(name):
    match = re.search(rf"^## {re.escape(name)}\n(.*?)(?=^## )", SKILL, re.M | re.S)
    assert match, f"strategy-refine/SKILL.md has no '## {name}' section"
    return match.group(1)


def test_every_byte_for_byte_rule_yields_to_reconciliation():
    own = section("Reconcile Contradictions")
    rules = [line for line in SKILL.splitlines() if "byte-for-byte" in line and line not in own]
    assert len(rules) >= 2, "the revision-run rule and the Section Ownership rule"
    for line in rules:
        assert "Reconcile Contradictions" in line, line


def test_reconciliation_runs_on_every_pass_before_writing():
    text = section("Reconcile Contradictions")
    assert "every refinement, initial and revision" in text
    assert "before writing" in text
    assert SKILL.index("## Reconcile Contradictions") < SKILL.index("### Write Strategy")


def test_reconciliation_checks_inherited_text_and_architecture_context():
    text = section("Reconcile Contradictions")
    for source in ("carried over from the RFE", "## Business Need (from RFE)",
                   "## Staff Engineer / SME Input", "architecture context"):
        assert source in text, source


def test_business_need_conflict_is_recorded_not_edited():
    rule = next(line for line in section("Reconcile Contradictions").splitlines()
                if line.startswith("- **One statement is in the Business Need:**"))
    assert "do NOT edit the Business Need" in rule
    assert "**Assumptions**" in rule and "**Open Questions**" in rule
    # A source may settle how a requirement is met, never that it is dropped.
    assert "requirement is still met" in rule
    assert "drop or reduce anything the Business Need asks for, always use an Open Question" in rule
    # The ownership rule the reconciliation relies on stays absolute.
    assert "| `## Business Need (from RFE)` | RFE (verbatim) | NEVER modify" in SKILL


def test_reconciliation_edits_only_the_conflicting_sentences():
    # The RHAISTRAT-2281 trial: an unbounded reconcile rewrote 14 of 15 subsections and
    # introduced 7 new contradictions. Edits stay on the conflicting sentences.
    rule = next(line for line in section("Reconcile Contradictions").splitlines()
                if line.startswith("**Edit only what conflicts.**"))
    assert "Every other sentence stays byte-for-byte identical" in rule
    assert "do not redesign it in this pass" in rule and "Open Question" in rule
    assert "re-check each sentence you changed" in rule
    exception = next(line for line in SKILL.splitlines() if line.startswith("**CRITICAL: Never skip"))
    assert "Change only the conflicting sentences" in exception
    # Leaving a too-wide conflict in place is allowed only when it is recorded.
    assert "either fix it, or add an Open Question that quotes both statements" in exception
    assert "unless an Open Question quotes both" in section("Reconcile Contradictions")


def test_reconciliation_rechecks_the_size_budget():
    text = section("Reconcile Contradictions")
    assert "re-measure the Strategy section against the size budget" in text
    assert "do not drop an entry" in text


def test_unsettled_conflict_becomes_an_open_question():
    rule = next(line for line in section("Reconcile Contradictions").splitlines()
                if line.startswith("- **No source settles it:**"))
    assert "do not pick a side silently" in rule and "Open Question" in rule
