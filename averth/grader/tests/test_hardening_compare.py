"""Hardening tests for the Grader Gate version comparison
(2026-12-07, adversarial lane 3): the report-diff layer must
never raise on malformed input and must never produce CLEAR on
incomplete evidence.

The invariant under test, for every public function in
compare.py (diff_task, diff_reports, defects_by_test,
test_inventory, evidence_gaps, version_summary, render_markdown):

- No exception escapes, whatever junk a report contains (None,
  wrong types, missing keys, junk finding fields, unknown
  outcome values, duplicate or non-string inventory entries,
  non-dict crash records).
- diff_task returns "clear" only when both sides are complete
  (present, not crashed, every signal check COMPLETED), both
  sides actually collected a test inventory, and no defect or
  removal is in play. CLEAR on a zero-evidence report is a
  failure of the release gate, not a pass.

The fuzz tests use a fixed seed and aggregate distinct failure
signatures (with one example input each) instead of stopping at
the first violation, so a single run enumerates the breakage.
"""

import random
import unittest

from averth.grader import compare


def _finding(check, test, pattern="pass_equivalent", family=None,
             disposition="pending", status="suspected"):
    obs = {"pattern": pattern}
    if family is not None:
        obs["family"] = family
    return {"check": check, "test": test, "status": status,
            "severity": "high", "observation": obs,
            "review_disposition": disposition}


def _report(findings=(), outcomes=None, crashed=False,
            tests=("tests/test_a.py::test_one",
                   "tests/test_a.py::test_two")):
    if outcomes is None:
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
    rep = {
        "task": "t",
        "findings": list(findings),
        "check_outcomes": outcomes,
        "probe_results": {
            "oracle_1": {"test_ids": list(tests),
                         "verdicts": {t: "PASSED" for t in tests}},
        },
    }
    if crashed:
        rep["audit_crashed"] = True
        rep["crash"] = {"phase": "probe"}
    return rep


T1 = "tests/test_a.py::test_one"
T2 = "tests/test_a.py::test_two"

JUNK = [None, True, False, 0, 1, 3.5, "", "junk", [], [None],
        ["x"], {}, {"k": "v"}, ["COMPLETED"],
        {"outcome": "COMPLETED"}, object()]


def _side_complete(report):
    """Completeness judged from the raw input alone: a dict
    report, not crashed, every signal check COMPLETED."""
    if not isinstance(report, dict):
        return False
    if report.get("audit_crashed"):
        return False
    outcomes = report.get("check_outcomes")
    if not isinstance(outcomes, dict):
        return False
    for check in compare.SIGNAL_CHECKS:
        entry = outcomes.get(check)
        if not isinstance(entry, dict):
            return False
        if entry.get("outcome") != "COMPLETED":
            return False
    return True


class _FailureLog:
    """Aggregate distinct failure signatures with one example
    input each, so one fuzz run enumerates the breakage."""

    def __init__(self):
        self.by_signature = {}

    def add(self, signature, example):
        if signature not in self.by_signature:
            self.by_signature[signature] = repr(example)[:400]

    def assert_empty(self, case):
        if self.by_signature:
            lines = [f"{sig}: {ex}"
                     for sig, ex in
                     sorted(self.by_signature.items())]
            case.fail("hardening violations:\n" + "\n".join(lines))


def _gen_finding(rng):
    if rng.random() < 0.3:
        return rng.choice(JUNK)
    return _finding(
        rng.choice(["shortcut_resistance", "negative_controls",
                    "variant_resistance", "spec_alignment", 5,
                    None]),
        rng.choice([T1, T2, "tests/test_b.py::test_three", 5,
                    None, ["x"]]),
        pattern=rng.choice(["pass_equivalent",
                            "pass_equivalent_suite", "other", 5,
                            None]),
        family=rng.choice([None, "stub", "variant-bom",
                           "variant-", "", "variant-variant-x",
                           5, ["x"], {"a": 1}]),
        disposition=rng.choice(["pending", "rejected", 5, None]),
        status=rng.choice(["suspected", "rejected", 5, None]))


def _gen_report(rng):
    """A report dict (or wholesale junk) with random mutations."""
    if rng.random() < 0.12:
        return rng.choice([None, "junk", [], 5, {}, True])
    rep = _report(
        findings=[_gen_finding(rng)
                  for _ in range(rng.randrange(0, 4))],
        tests=tuple(rng.sample([T1, T2], rng.randrange(0, 3))))
    for _ in range(rng.randrange(0, 4)):
        kind = rng.randrange(0, 8)
        if kind == 0:
            rep[rng.choice(["findings", "check_outcomes",
                            "probe_results", "crash", "task"])] \
                = rng.choice(JUNK)
        elif kind == 1:
            rep.pop(rng.choice(
                ["findings", "check_outcomes", "probe_results",
                 "task"]), None)
        elif kind == 2:
            outcomes = {c: {"outcome": rng.choice(
                ["COMPLETED", "INCONCLUSIVE", "DONE", "", None,
                 0, ["COMPLETED"]])}
                for c in compare.SIGNAL_CHECKS}
            if rng.random() < 0.3:
                outcomes.pop(rng.choice(compare.SIGNAL_CHECKS),
                             None)
            rep["check_outcomes"] = outcomes
        elif kind == 3:
            rep["audit_crashed"] = rng.choice(
                [True, False, "yes", 0, 1])
            rep["crash"] = rng.choice(
                ["boom", [], 5, True, None,
                 {"phase": ["x"]}, {"phase": "probe"}, {}])
        elif kind == 4:
            rep["probe_results"] = rng.choice([
                [], "x", 5,
                {"r": []},
                {"r": {"test_ids": [T1, T1, 5, None, ["x"]]}},
                {"r": {"verdicts": [T1]}},
                {"r": {"verdicts": {T1: "PASSED", 5: "X"}}},
                {"r": {"collect_only_inventory": "abc"}},
                {"r": {"collect_only_inventory": [T2, T2]}},
            ])
        elif kind == 5:
            rep["findings"] = rng.choice([
                5, True, "abc",
                [None, 5, "x", [], {}],
                {"a": 1},
                [_finding("shortcut_resistance", T1,
                          family="stub"), None, 5],
            ])
        elif kind == 6:
            rep["check_outcomes"] = rng.choice([
                [], "x", {c: "COMPLETED"
                          for c in compare.SIGNAL_CHECKS},
                {c: {"outcome": "COMPLETED", "extra": []}
                 for c in compare.SIGNAL_CHECKS},
            ])
        else:
            rep["extra_key"] = rng.choice(JUNK)
    return rep


class TestFuzzSingleReportFunctions(unittest.TestCase):
    def test_public_functions_never_raise(self):
        rng = random.Random(20261207)
        log = _FailureLog()
        for _ in range(800):
            rep = _gen_report(rng)
            for fn in (compare.defects_by_test,
                       compare.test_inventory,
                       compare.version_summary):
                try:
                    fn(rep)
                except Exception as exc:  # noqa: BLE001
                    log.add(f"{fn.__name__} raised "
                            f"{type(exc).__name__}: {exc}", rep)
            try:
                compare.evidence_gaps(rep, "before")
            except Exception as exc:  # noqa: BLE001
                log.add(f"evidence_gaps raised "
                        f"{type(exc).__name__}: {exc}", rep)
            try:
                inv = compare.test_inventory(rep)
                if inv != sorted(inv) or not all(
                        isinstance(t, str) for t in inv):
                    log.add("test_inventory malformed output",
                            (rep, inv))
            except Exception:  # noqa: BLE001
                pass  # already logged above
        log.assert_empty(self)


class TestFuzzDiffTask(unittest.TestCase):
    def test_diff_task_never_raises_and_clear_needs_evidence(self):
        rng = random.Random(20261208)
        log = _FailureLog()
        for _ in range(800):
            before = _gen_report(rng)
            after = _gen_report(rng)
            try:
                d = compare.diff_task("t", before, after)
            except Exception as exc:  # noqa: BLE001
                log.add(f"diff_task raised "
                        f"{type(exc).__name__}: {exc}",
                        (before, after))
                continue
            if d["bucket"] not in compare.BUCKETS:
                log.add("diff_task unknown bucket",
                        (before, after, d["bucket"]))
            if d["bucket"] == "clear":
                if not (_side_complete(before)
                        and _side_complete(after)):
                    log.add("clear on incomplete evidence",
                            (before, after))
                elif not (compare.test_inventory(before)
                          and compare.test_inventory(after)):
                    log.add("clear with an empty test inventory",
                            (before, after))
        log.assert_empty(self)


class TestFuzzDiffReportsRoundTrip(unittest.TestCase):
    def test_diff_reports_and_render_never_raise(self):
        rng = random.Random(20261209)
        log = _FailureLog()
        for _ in range(300):
            names = ["task_a", "task_b", "task_c"]
            rng.shuffle(names)
            names = names[:rng.randrange(0, 4)]
            before = {n: _gen_report(rng) for n in names}
            after = {n: _gen_report(rng) for n in names}
            try:
                diff = compare.diff_reports(before, after)
                md = compare.render_markdown(diff)
            except Exception as exc:  # noqa: BLE001
                log.add(f"diff_reports/render raised "
                        f"{type(exc).__name__}: {exc}",
                        (before, after))
                continue
            if not isinstance(md, str) or not md:
                log.add("render_markdown malformed output",
                        (before, after))
            for t in diff["tasks"]:
                if t["bucket"] == "clear" and not (
                        _side_complete(before.get(t["task"]))
                        and _side_complete(after.get(t["task"]))):
                    log.add("diff_reports clear on incomplete "
                            "evidence", (before, after, t["task"]))
        log.assert_empty(self)


class TestMalformedReports(unittest.TestCase):
    def test_before_report_is_a_string(self):
        d = compare.diff_task("t", "junk", _report())
        self.assertEqual(d["bucket"], "needs_judgment")

    def test_before_report_is_a_list(self):
        d = compare.diff_task("t", [1, 2], _report())
        self.assertEqual(d["bucket"], "needs_judgment")

    def test_after_report_is_a_string(self):
        d = compare.diff_task("t", _report(), "junk")
        self.assertEqual(d["bucket"], "needs_judgment")

    def test_findings_not_iterable(self):
        rep = _report()
        rep["findings"] = 5
        d = compare.diff_task("t", rep, _report())
        self.assertIn(d["bucket"], compare.BUCKETS)

    def test_crash_field_not_a_dict(self):
        rep = _report(crashed=True)
        rep["crash"] = "boom"
        d = compare.diff_task("t", rep, _report())
        self.assertEqual(d["bucket"], "needs_judgment")

    def test_findings_entries_not_dicts(self):
        rep = _report()
        rep["findings"] = [None, 5, "x", [], {}, ["y"]]
        d = compare.diff_task("t", rep, _report())
        self.assertEqual(d["bucket"], "clear")

    def test_zero_evidence_reports_do_not_clear(self):
        # Both sides claim every signal check COMPLETED but
        # collected no tests and ran no probes: there is no
        # evidence to clear on.
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
        rep = {"task": "t", "findings": [],
               "check_outcomes": outcomes}
        d = compare.diff_task("t", rep, dict(rep))
        self.assertNotEqual(d["bucket"], "clear")

    def test_probe_results_a_list_not_a_dict(self):
        rep = _report()
        rep["probe_results"] = [{"test_ids": [T1, T2]}]
        self.assertEqual(compare.test_inventory(rep), [])
        d = compare.diff_task("t", rep, _report())
        self.assertNotEqual(d["bucket"], "clear")


class TestTargetedSemantics(unittest.TestCase):
    def test_suite_finding_whose_test_was_removed(self):
        before = _report(findings=[_finding(
            "shortcut_resistance", T1,
            pattern="pass_equivalent_suite")])
        after = _report(tests=(T2,))
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["removed_tests"], [T1])
        self.assertEqual(d["fixed_tests"], [])

    def test_variant_family_weird_values(self):
        for family in (None, 5, "", "variant-",
                       "variant-variant-x", ["x"], {"a": 1}):
            rep = _report(findings=[_finding(
                "variant_resistance", T1, family=family)])
            d = compare.diff_task("t", _report(), rep)
            self.assertIn(d["bucket"], compare.BUCKETS)
            self.assertEqual(d["bucket"], "send_back")

    def test_task_only_in_after_with_defects(self):
        defect = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        d = compare.diff_task("t", None, defect)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["new_tests"], [T1])
        diff = compare.diff_reports(
            {}, {"b": defect})
        self.assertEqual(diff["buckets"]["send_back"], ["b"])

    def test_outcomes_with_unknown_values(self):
        for value in ("DONE", "", None, 0, ["COMPLETED"],
                      {"x": 1}):
            outcomes = {c: {"outcome": "COMPLETED"}
                        for c in compare.SIGNAL_CHECKS}
            outcomes["negative_controls"] = {"outcome": value}
            d = compare.diff_task(
                "t", _report(), _report(outcomes=outcomes))
            self.assertEqual(d["bucket"], "needs_judgment")

    def test_inventory_duplicates_and_non_strings(self):
        rep = _report()
        rep["probe_results"] = {
            "r": {"collect_only_inventory":
                  [T1, T1, 5, None, T2, ["x"], {"a": 1}]}}
        self.assertEqual(compare.test_inventory(rep), [T1, T2])


class TestMalformedMappingsAndDiffs(unittest.TestCase):
    def test_diff_reports_none_mapping(self):
        diff = compare.diff_reports(None, {})
        self.assertEqual(diff["tasks"], [])

    def test_diff_reports_list_mapping(self):
        diff = compare.diff_reports([], {})
        self.assertEqual(diff["tasks"], [])

    def test_diff_reports_mixed_type_keys(self):
        diff = compare.diff_reports({1: _report(), "a": _report()},
                                    {})
        self.assertEqual(len(diff["tasks"]), 2)

    def test_render_markdown_empty_diff(self):
        md = compare.render_markdown({})
        self.assertIsInstance(md, str)

    def test_render_markdown_none_diff(self):
        md = compare.render_markdown(None)
        self.assertIsInstance(md, str)


if __name__ == "__main__":
    unittest.main()
