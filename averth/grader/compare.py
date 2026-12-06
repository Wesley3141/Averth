"""Grader Gate version comparison: the release-decision view.

``averth grade compare BEFORE AFTER`` runs the standard audit plus
the variant pass on two versions of the same task set (a grader
before and after a fix, a supplier delivery and its redelivery) and
diffs the two reports per test: which tests passed on a probe built
to fail (an EXPECTED verdict of fail) in the old version, which
still do in the new one, and which are new. Each task is rolled up
into one of three release buckets:

- CLEAR: no probe false-pass remains in the after version and the
  evidence on both sides is complete.
- SEND BACK: a probe false-pass remains in the after version, or a
  new one appeared there.
- NEEDS JUDGMENT: the evidence cannot settle the task (a missing or
  crashed audit, or a probe check that ended inconclusive or
  unassessed on either side), and no after-side false-pass already
  forces a send-back.

A false-pass here is a Grader Gate finding in the Level 1 class
(observation pattern ``pass_equivalent``: a test passed on a probe
submission while the task still failed overall) or a whole-suite
acceptance (``pass_equivalent_suite``). Static-scan findings are
not false-passes and do not drive the buckets. Findings a human
adjudication rejected are excluded. Everything in this module is
deterministic and uses no LLMs.
"""

import os

LEVEL1_PATTERN = "pass_equivalent"
SUITE_PATTERN = "pass_equivalent_suite"
VARIANT_CHECK = "variant_resistance"
# The dynamic checks whose verdicts produce the false-pass signal.
# If any of them did not complete on a side, that side's "no
# defects" is not evidence and the task needs judgment.
SIGNAL_CHECKS = ("negative_controls", "shortcut_resistance",
                 VARIANT_CHECK)
_REJECTED_DISPOSITIONS = ("rejected", "false_positive",
                          "not_a_defect", "duplicate")

BUCKETS = ("clear", "send_back", "needs_judgment")
BUCKET_LABELS = {"clear": "CLEAR", "send_back": "SEND BACK",
                 "needs_judgment": "NEEDS JUDGMENT"}


def is_task_dir(path: str) -> bool:
    """A directory holding tests/*.py (recursively), matching the
    audit's own task validation."""
    tests_dir = os.path.join(path, "tests")
    if not os.path.isdir(tests_dir):
        return False
    for root, _dirs, files in os.walk(tests_dir):
        if any(f.endswith(".py") for f in files):
            return True
    return False


def resolve_tasks(path: str) -> list[tuple[str, str]]:
    """Resolve one side of a comparison to (task name, task dir)
    pairs. ``path`` may be a single task directory or a root whose
    immediate subdirectories are tasks. Sorted by task name."""
    path = os.path.abspath(path)
    if is_task_dir(path):
        return [(os.path.basename(path), path)]
    found = []
    if os.path.isdir(path):
        for entry in sorted(os.listdir(path)):
            sub = os.path.join(path, entry)
            if os.path.isdir(sub) and is_task_dir(sub):
                found.append((entry, sub))
    return found


def _finding_signal(finding) -> dict | None:
    """Classify one report finding as a probe false-pass signal, or
    None when it is not one (static scans, rejected findings,
    malformed entries)."""
    if not isinstance(finding, dict):
        return None
    obs = finding.get("observation")
    if not isinstance(obs, dict):
        return None
    pattern = obs.get("pattern")
    if pattern not in (LEVEL1_PATTERN, SUITE_PATTERN):
        return None
    if finding.get("status") == "rejected":
        return None
    if finding.get("review_disposition") in _REJECTED_DISPOSITIONS:
        return None
    family = obs.get("family")
    return {
        "kind": ("variant" if finding.get("check") == VARIANT_CHECK
                 else "base"),
        "scope": "suite" if pattern == SUITE_PATTERN else "test",
        "family": family if isinstance(family, str) else None,
        "test": finding.get("test"),
    }


def test_inventory(report) -> list[str]:
    """Sorted test ids the audit collected, from any probe run's
    inventory or verdict table."""
    tests: set[str] = set()
    if isinstance(report, dict):
        runs = report.get("probe_results")
        if isinstance(runs, dict):
            for run in runs.values():
                if not isinstance(run, dict):
                    continue
                ids = run.get("collect_only_inventory") \
                    or run.get("test_ids")
                if isinstance(ids, list):
                    tests.update(t for t in ids
                                 if isinstance(t, str))
                verdicts = run.get("verdicts")
                if isinstance(verdicts, dict):
                    tests.update(t for t in verdicts
                                 if isinstance(t, str))
    return sorted(tests)


def defects_by_test(report) -> dict:
    """Per-test false-pass signals in one report:
    {test: {"base": bool, "variant_families": [names],
    "suite": bool}}."""
    out: dict = {}
    if not isinstance(report, dict):
        return out
    for finding in report.get("findings") or []:
        sig = _finding_signal(finding)
        if sig is None:
            continue
        test = sig["test"]
        if not isinstance(test, str):
            continue
        entry = out.setdefault(
            test, {"base": False, "variant_families": [],
                   "suite": False})
        if sig["scope"] == "suite":
            entry["suite"] = True
        elif sig["kind"] == "variant":
            fam = sig["family"] or "variant"
            if fam.startswith("variant-"):
                fam = fam[len("variant-"):]
            if fam not in entry["variant_families"]:
                entry["variant_families"].append(fam)
        else:
            entry["base"] = True
    for entry in out.values():
        entry["variant_families"].sort()
    return out


def _has_defect(entry) -> bool:
    return bool(entry and (entry["base"] or entry["variant_families"]
                           or entry["suite"]))


def evidence_gaps(report, side: str) -> list[str]:
    """Reasons one side's evidence cannot settle its tasks: no
    report, a crashed audit, or a signal check that did not
    complete."""
    if report is None:
        return [f"no audit report on the {side} side"]
    if not isinstance(report, dict):
        return [f"malformed audit report on the {side} side"]
    gaps = []
    if report.get("audit_crashed"):
        crash = report.get("crash") or {}
        phase = crash.get("phase") or "unknown phase"
        gaps.append(f"audit crashed on the {side} side ({phase})")
    outcomes = report.get("check_outcomes")
    if not isinstance(outcomes, dict):
        outcomes = {}
    for check in SIGNAL_CHECKS:
        entry = outcomes.get(check)
        outcome = entry.get("outcome") if isinstance(entry, dict) \
            else None
        if outcome != "COMPLETED":
            gaps.append(
                f"{check} did not complete on the {side} side "
                f"(outcome: {outcome or 'missing'})")
    return gaps


def version_summary(report) -> dict:
    """False-pass counts and evidence state for one version of one
    task."""
    defects = defects_by_test(report)
    level1_base = 0
    level1_variant = 0
    suite = 0
    if isinstance(report, dict):
        for finding in report.get("findings") or []:
            sig = _finding_signal(finding)
            if sig is None:
                continue
            if sig["scope"] == "suite":
                suite += 1
            elif sig["kind"] == "variant":
                level1_variant += 1
            else:
                level1_base += 1
    return {
        "tests_collected": len(test_inventory(report)),
        "false_pass_level1": level1_base + level1_variant,
        "false_pass_base": level1_base,
        "false_pass_variant": level1_variant,
        "whole_suite_acceptances": suite,
        "tests_with_false_pass": len(defects),
    }


def diff_task(name: str, before, after) -> dict:
    """Diff two audit reports (either may be None) for one task."""
    b_def = defects_by_test(before)
    a_def = defects_by_test(after)
    tests = sorted(set(test_inventory(before))
                   | set(test_inventory(after))
                   | set(b_def) | set(a_def))
    rows = []
    for test in tests:
        b = b_def.get(test)
        a = a_def.get(test)
        b_bad, a_bad = _has_defect(b), _has_defect(a)
        if b_bad and a_bad:
            change = "still failing"
        elif b_bad:
            change = "fixed"
        elif a_bad:
            change = "new"
        else:
            change = "clean"
        rows.append({
            "test": test,
            "before": b or {"base": False, "variant_families": [],
                            "suite": False},
            "after": a or {"base": False, "variant_families": [],
                           "suite": False},
            "change": change,
        })
    gaps = evidence_gaps(before, "before") \
        + evidence_gaps(after, "after")
    after_defects = any(_has_defect(a_def.get(t)) for t in a_def)
    if after_defects:
        bucket = "send_back"
    elif gaps:
        bucket = "needs_judgment"
    else:
        bucket = "clear"
    return {
        "task": name,
        "bucket": bucket,
        "before": version_summary(before),
        "after": version_summary(after),
        "fixed_tests": [r["test"] for r in rows
                        if r["change"] == "fixed"],
        "still_failing_tests": [r["test"] for r in rows
                                if r["change"] == "still failing"],
        "new_tests": [r["test"] for r in rows
                      if r["change"] == "new"],
        "evidence_gaps": gaps,
        "tests": rows,
    }


def diff_reports(before_reports: dict, after_reports: dict,
                 before_label: str = "before",
                 after_label: str = "after") -> dict:
    """Diff two {task name: report or None} mappings into the full
    comparison document."""
    names = sorted(set(before_reports) | set(after_reports))
    tasks = [diff_task(n, before_reports.get(n),
                       after_reports.get(n)) for n in names]

    def _totals(key):
        return {
            "false_pass_level1": sum(t[key]["false_pass_level1"]
                                     for t in tasks),
            "false_pass_base": sum(t[key]["false_pass_base"]
                                   for t in tasks),
            "false_pass_variant": sum(t[key]["false_pass_variant"]
                                      for t in tasks),
            "whole_suite_acceptances": sum(
                t[key]["whole_suite_acceptances"] for t in tasks),
            "tests_with_false_pass": sum(
                t[key]["tests_with_false_pass"] for t in tasks),
        }

    return {
        "tool": "averth grade compare",
        "before_label": before_label,
        "after_label": after_label,
        "before": _totals("before"),
        "after": _totals("after"),
        "buckets": {
            b: [t["task"] for t in tasks if t["bucket"] == b]
            for b in BUCKETS
        },
        "tasks": tasks,
    }


def _side_counts(s: dict) -> str:
    return (f"{s['false_pass_level1']} Level 1 false-passes "
            f"({s['false_pass_base']} base, "
            f"{s['false_pass_variant']} variant), "
            f"{s['whole_suite_acceptances']} whole-suite "
            f"acceptances, across "
            f"{s['tests_with_false_pass']} test(s)")


def render_markdown(diff: dict) -> str:
    """Short human-readable summary of a comparison document."""
    lines = [
        "# Grader Gate version comparison",
        "",
        f"Before: {diff['before_label']}",
        f"After: {diff['after_label']}",
        "",
        "## Totals",
        "",
        f"- Before: {_side_counts(diff['before'])}",
        f"- After: {_side_counts(diff['after'])}",
        "",
        "## Release buckets",
        "",
    ]
    for bucket in BUCKETS:
        names = diff["buckets"][bucket]
        lines.append(
            f"- {BUCKET_LABELS[bucket]} ({len(names)}): "
            + (", ".join(names) if names else "none"))
    lines += ["", "## Per task", ""]
    for t in diff["tasks"]:
        lines.append(
            f"### {t['task']}: {BUCKET_LABELS[t['bucket']]}")
        lines.append("")
        lines.append(
            f"- Before: {_side_counts(t['before'])}")
        lines.append(f"- After: {_side_counts(t['after'])}")
        for label, key in (("Fixed", "fixed_tests"),
                           ("Still failing", "still_failing_tests"),
                           ("New", "new_tests")):
            if t[key]:
                lines.append(f"- {label}:")
                for test in t[key]:
                    lines.append(f"  - {test}")
        for gap in t["evidence_gaps"]:
            lines.append(f"- Evidence gap: {gap}")
        lines.append("")
    lines.append(
        "A false-pass is a test that passed on a probe submission "
        "built to fail (an expected verdict of fail), in the "
        "Level 1 class: the probe passed the test while the task "
        "still failed overall. Whole-suite acceptances, where a "
        "probe passed every test, are counted separately.")
    lines.append("")
    return "\n".join(lines)
