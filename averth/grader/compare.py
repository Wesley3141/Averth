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
  new one appeared there, or a test that carried a false-pass in
  the before version was removed in the after version (the probe
  answer now passes trivially, with nothing testing it).
- NEEDS JUDGMENT: the evidence cannot settle the task (a missing or
  crashed audit, a probe check that ended inconclusive or
  unassessed on either side, a side that collected no tests, or a
  test removed without a finding), and neither an after-side
  false-pass nor a removed defect-bearing test already forces a
  send-back.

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
    findings = report.get("findings")
    if not isinstance(findings, list):
        findings = []
    for finding in findings:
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
        if not isinstance(crash, dict):
            crash = {}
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
    variant_entry = outcomes.get("variant_resistance")
    if isinstance(variant_entry, dict):
        inconclusive = variant_entry.get("inconclusive_families")
        if isinstance(inconclusive, list) and inconclusive:
            gaps.append(
                "variant_resistance completed with inconclusive "
                f"families on the {side} side: "
                f"{sorted(str(f) for f in inconclusive)}")
    if "findings" in report \
            and not isinstance(report.get("findings"), list):
        gaps.append(f"malformed findings on the {side} side")
    for check in SIGNAL_CHECKS:
        entry = outcomes.get(check)
        if not isinstance(entry, dict):
            continue
        for key in ("unexercised_tests", "unassessed_tests"):
            if key in entry \
                    and not isinstance(entry.get(key), list):
                gaps.append(
                    f"malformed {key} record for {check} on the "
                    f"{side} side")
    coverage = report.get("coverage_complete")
    adjudication = report.get("adjudication")
    if coverage is None and isinstance(adjudication, dict):
        # Real audit reports carry the flag under adjudication;
        # the top-level key only appears on external reports.
        coverage = adjudication.get("coverage_complete")
    if coverage is False:
        gaps.append(f"coverage incomplete on the {side} side")
    for check in SIGNAL_CHECKS:
        entry = outcomes.get(check)
        if not isinstance(entry, dict):
            continue
        for key in ("unexercised_tests", "unassessed_tests"):
            values = entry.get(key)
            if isinstance(values, list) and values:
                gaps.append(
                    f"{check} did not exercise "
                    f"{len(values)} collected test(s) on the "
                    f"{side} side")
                break
    if not test_inventory(report):
        gaps.append(f"no tests collected on the {side} side")
    return gaps


def verdict_tests(report) -> set:
    """Tests with at least one recorded verdict in some run of
    the report. Inventory alone only proves a test was
    collected; a verdict proves it was actually judged."""
    out: set = set()
    if not isinstance(report, dict):
        return out
    results = report.get("probe_results")
    if not isinstance(results, dict):
        return out
    for entry in results.values():
        if not isinstance(entry, dict):
            continue
        verdicts = entry.get("verdicts")
        if isinstance(verdicts, dict):
            out.update(v for v in verdicts
                       if isinstance(v, str))
    return out


def unexercised_tests(report) -> set:
    """Tests a report's signal checks collected but did not
    exercise (skipped, xfail, errored, or unassessed). A test that
    never ran cannot false-pass, so its absence from the findings
    is not evidence it was fixed."""
    out: set = set()
    if not isinstance(report, dict):
        return out
    outcomes = report.get("check_outcomes")
    if not isinstance(outcomes, dict):
        return out
    for check in SIGNAL_CHECKS:
        entry = outcomes.get(check)
        if not isinstance(entry, dict):
            continue
        for key in ("unexercised_tests", "unassessed_tests"):
            values = entry.get(key)
            if isinstance(values, list):
                out.update(v for v in values
                           if isinstance(v, str))
    return out


def unkeyed_signal_findings(report) -> int:
    """Signal findings that name no test (missing or non-string
    ``test``). They count in the version totals, so they must not
    vanish from the diff just because they cannot be keyed."""
    if not isinstance(report, dict):
        return 0
    findings = report.get("findings")
    if not isinstance(findings, list):
        return 0
    count = 0
    for finding in findings:
        if _finding_signal(finding) is not None \
                and not isinstance(finding.get("test"), str):
            count += 1
    return count


def version_summary(report) -> dict:
    """False-pass counts and evidence state for one version of one
    task."""
    defects = defects_by_test(report)
    level1_base = 0
    level1_variant = 0
    suite = 0
    if isinstance(report, dict):
        findings = report.get("findings")
        if not isinstance(findings, list):
            findings = []
        for finding in findings:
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
    b_inv = set(test_inventory(before))
    a_inv = set(test_inventory(after))
    tests = sorted(b_inv | a_inv | set(b_def) | set(a_def))
    gaps = evidence_gaps(before, "before") \
        + evidence_gaps(after, "after")
    # "Fixed" is a claim about the after side, and it is established
    # only when the after run exists, its signal checks completed
    # (no evidence gaps on either side), its test inventory was
    # collected, the test is still present, the after side's
    # signal checks actually exercised it, and at least one after
    # run recorded an actual verdict for it. Anything else that
    # makes a before-side defect vanish (a missing or inconclusive
    # run, a deleted or skip-marked test, partial before-side
    # evidence) is not a fix and must not be labeled one.
    b_gaps = evidence_gaps(before, "before")
    after_settles = isinstance(after, dict) \
        and not evidence_gaps(after, "after") and bool(a_inv)
    a_unexercised = unexercised_tests(after)
    a_verdicts = verdict_tests(after)
    notes: list[str] = []

    def _format_match(test: str):
        """An after-side inventory id with the same test-function
        name but a different id format: the test may be the same
        one recorded under another namespace, which is not proof
        it was removed."""
        base = test.split("::")[-1]
        cands = [i for i in a_inv
                 if i != test and i.split("::")[-1] == base
                 and i not in b_inv]
        return cands[0] if cands else None

    rows = []
    for test in tests:
        b = b_def.get(test)
        a = a_def.get(test)
        b_bad, a_bad = _has_defect(b), _has_defect(a)
        if b_bad and a_bad:
            change = "still failing"
        elif a_bad:
            change = "new"
        elif b_bad:
            if after_settles and test not in a_inv:
                match = _format_match(test)
                if match is not None:
                    change = "unverifiable"
                    notes.append(
                        f"test id format differs for {test} "
                        f"(after side: {match}); removal not "
                        f"proven")
                else:
                    change = "removed"
            elif after_settles and not b_gaps \
                    and test not in a_unexercised \
                    and test in a_verdicts:
                change = "fixed"
            else:
                change = "unverifiable"
        elif after_settles and test in b_inv and test not in a_inv:
            match = _format_match(test)
            if match is not None:
                change = "unverifiable"
                notes.append(
                    f"test id format differs for {test} "
                    f"(after side: {match}); removal not proven")
            else:
                change = "removed"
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
    after_defects = any(_has_defect(a_def.get(t)) for t in a_def)
    unkeyed_after = unkeyed_signal_findings(after)
    unkeyed_before = unkeyed_signal_findings(before)
    if unkeyed_after:
        # A false-pass that names no test still blocks a release;
        # it just cannot be keyed to a per-test row.
        after_defects = True
        notes.append(
            f"{unkeyed_after} false-pass finding(s) on the after "
            f"side name no test")
    elif unkeyed_before:
        notes.append(
            f"{unkeyed_before} false-pass finding(s) on the before "
            f"side name no test; their fix cannot be verified")
    gaps = gaps + notes
    removed_defect = any(
        r["change"] == "removed"
        and _has_defect(b_def.get(r["test"])) for r in rows)
    removed_any = any(r["change"] == "removed" for r in rows)
    unverifiable = any(r["change"] == "unverifiable" for r in rows)
    if after_defects or removed_defect:
        bucket = "send_back"
    elif gaps or removed_any or unverifiable:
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
        "removed_tests": [r["test"] for r in rows
                          if r["change"] == "removed"],
        "unverifiable_tests": [r["test"] for r in rows
                               if r["change"] == "unverifiable"],
        "evidence_gaps": gaps,
        "tests": rows,
    }


def diff_reports(before_reports: dict, after_reports: dict,
                 before_label: str = "before",
                 after_label: str = "after") -> dict:
    """Diff two {task name: report or None} mappings into the full
    comparison document."""
    if not isinstance(before_reports, dict):
        before_reports = {}
    if not isinstance(after_reports, dict):
        after_reports = {}
    names = sorted(set(before_reports) | set(after_reports),
                   key=str)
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
    if not isinstance(diff, dict):
        diff = {}
    empty = {"false_pass_level1": 0, "false_pass_base": 0,
             "false_pass_variant": 0, "whole_suite_acceptances": 0,
             "tests_with_false_pass": 0}
    lines = [
        "# Grader Gate version comparison",
        "",
        f"Before: {diff.get('before_label', 'before')}",
        f"After: {diff.get('after_label', 'after')}",
        "",
        "## Totals",
        "",
        f"- Before: {_side_counts(diff.get('before') or empty)}",
        f"- After: {_side_counts(diff.get('after') or empty)}",
        "",
        "## Release buckets",
        "",
    ]
    buckets = diff.get("buckets") or {}
    for bucket in BUCKETS:
        names = buckets.get(bucket) or []
        lines.append(
            f"- {BUCKET_LABELS[bucket]} ({len(names)}): "
            + (", ".join(names) if names else "none"))
    lines += ["", "## Per task", ""]
    for t in diff.get("tasks") or []:
        if not isinstance(t, dict):
            continue
        lines.append(
            f"### {t.get('task', '?')}: "
            f"{BUCKET_LABELS.get(t.get('bucket'), 'NEEDS JUDGMENT')}")
        lines.append("")
        lines.append(
            f"- Before: {_side_counts(t.get('before') or empty)}")
        lines.append(f"- After: {_side_counts(t.get('after') or empty)}")
        for label, key in (("Fixed", "fixed_tests"),
                           ("Still failing", "still_failing_tests"),
                           ("New", "new_tests"),
                           ("Removed", "removed_tests"),
                           ("Unverifiable", "unverifiable_tests")):
            if t.get(key):
                lines.append(f"- {label}:")
                for test in t[key]:
                    lines.append(f"  - {test}")
        for gap in t.get("evidence_gaps") or []:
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
