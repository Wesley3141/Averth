"""Tests for the Grader Gate version comparison (2026-12-05):
per-test probe-verdict diffs and the CLEAR / SEND BACK /
NEEDS JUDGMENT release buckets (compare.py). The diff logic is
pure over report dicts, so these tests use synthetic reports in
the real report shape; the CLI wiring is covered by one parse
test through ggate.main with a stubbed audit_task."""

import os
import tempfile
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


class TestFindingSignal(unittest.TestCase):
    def test_base_and_variant_kinds(self):
        sig = compare._finding_signal(
            _finding("shortcut_resistance", T1, family="stub"))
        self.assertEqual(sig["kind"], "base")
        self.assertEqual(sig["scope"], "test")
        sig = compare._finding_signal(_finding(
            "variant_resistance", T1, family="variant-bom"))
        self.assertEqual(sig["kind"], "variant")
        self.assertEqual(sig["family"], "variant-bom")

    def test_suite_scope(self):
        sig = compare._finding_signal(_finding(
            "shortcut_resistance", T1,
            pattern="pass_equivalent_suite"))
        self.assertEqual(sig["scope"], "suite")

    def test_static_and_rejected_are_not_signals(self):
        self.assertIsNone(compare._finding_signal(
            {"check": "spec_alignment", "test": T1,
             "observation": {}}))
        self.assertIsNone(compare._finding_signal(_finding(
            "shortcut_resistance", T1, disposition="rejected")))
        self.assertIsNone(compare._finding_signal(_finding(
            "shortcut_resistance", T1, status="rejected")))
        self.assertIsNone(compare._finding_signal("junk"))
        self.assertIsNone(compare._finding_signal(
            {"check": "shortcut_resistance", "test": T1}))


class TestDefectsByTest(unittest.TestCase):
    def test_families_normalized_and_sorted(self):
        rep = _report(findings=[
            _finding("variant_resistance", T1,
                     family="variant-crlf"),
            _finding("variant_resistance", T1,
                     family="variant-bom"),
            _finding("variant_resistance", T1,
                     family="variant-bom"),
            _finding("shortcut_resistance", T2, family="stub"),
        ])
        d = compare.defects_by_test(rep)
        self.assertEqual(d[T1]["variant_families"], ["bom", "crlf"])
        self.assertFalse(d[T1]["base"])
        self.assertTrue(d[T2]["base"])


class TestBuckets(unittest.TestCase):
    def test_fixed_task_clears(self):
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "clear")
        self.assertEqual(d["fixed_tests"], [T1])
        self.assertEqual(d["before"]["false_pass_level1"], 1)
        self.assertEqual(d["after"]["false_pass_level1"], 0)

    def test_clean_both_sides_clears(self):
        d = compare.diff_task("t", _report(), _report())
        self.assertEqual(d["bucket"], "clear")

    def test_remaining_defect_sends_back(self):
        rep = _report(findings=[
            _finding("variant_resistance", T1,
                     family="variant-whitespace")])
        d = compare.diff_task("t", rep, rep)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["still_failing_tests"], [T1])

    def test_new_defect_sends_back(self):
        after = _report(findings=[
            _finding("shortcut_resistance", T2, family="stub")])
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["new_tests"], [T2])

    def test_whole_suite_acceptance_sends_back(self):
        after = _report(findings=[_finding(
            "shortcut_resistance", T1,
            pattern="pass_equivalent_suite")])
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["after"]["whole_suite_acceptances"], 1)

    def test_inconclusive_check_needs_judgment(self):
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
        outcomes["variant_resistance"] = {"outcome": "INCONCLUSIVE"}
        d = compare.diff_task("t", _report(),
                              _report(outcomes=outcomes))
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertTrue(any("variant_resistance" in g
                            for g in d["evidence_gaps"]))

    def test_missing_and_crashed_need_judgment(self):
        self.assertEqual(
            compare.diff_task("t", None, _report())["bucket"],
            "needs_judgment")
        self.assertEqual(
            compare.diff_task("t", _report(),
                              _report(crashed=True))["bucket"],
            "needs_judgment")

    def test_send_back_beats_needs_judgment(self):
        # A remaining defect is actionable even when some other
        # evidence is incomplete; the gaps are still recorded.
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
        outcomes["negative_controls"] = {"outcome": "INCONCLUSIVE"}
        after = _report(
            findings=[_finding("shortcut_resistance", T1,
                               family="stub")],
            outcomes=outcomes)
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "send_back")
        self.assertTrue(d["evidence_gaps"])


class TestDiffReports(unittest.TestCase):
    def test_rollup_and_totals(self):
        before = {
            "a": _report(findings=[
                _finding("shortcut_resistance", T1,
                         family="stub")]),
            "b": _report(),
        }
        after = {"a": _report(), "b": _report(findings=[
            _finding("variant_resistance", T2,
                     family="variant-bom")])}
        diff = compare.diff_reports(before, after)
        self.assertEqual(diff["buckets"]["clear"], ["a"])
        self.assertEqual(diff["buckets"]["send_back"], ["b"])
        self.assertEqual(diff["before"]["false_pass_level1"], 1)
        self.assertEqual(diff["after"]["false_pass_variant"], 1)

    def test_task_only_on_one_side_needs_judgment(self):
        diff = compare.diff_reports({"x": _report()}, {})
        self.assertEqual(diff["buckets"]["needs_judgment"], ["x"])


class TestResolveTasks(unittest.TestCase):
    def _mk_task(self, root, name):
        d = os.path.join(root, name)
        os.makedirs(os.path.join(d, "tests"))
        with open(os.path.join(d, "tests", "test_x.py"), "w") as fh:
            fh.write("def test_x():\n    pass\n")
        return d

    def test_single_task_dir(self):
        with tempfile.TemporaryDirectory() as td:
            task = self._mk_task(td, "solo")
            self.assertEqual(compare.resolve_tasks(task),
                             [("solo", task)])

    def test_root_of_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            self._mk_task(td, "b-task")
            self._mk_task(td, "a-task")
            os.makedirs(os.path.join(td, "not-a-task"))
            names = [n for n, _ in compare.resolve_tasks(td)]
            self.assertEqual(names, ["a-task", "b-task"])

    def test_empty_dir_resolves_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(compare.resolve_tasks(td), [])


class TestRenderMarkdown(unittest.TestCase):
    def test_buckets_and_counts_present_no_em_dash(self):
        diff = compare.diff_reports(
            {"a": _report(findings=[
                _finding("shortcut_resistance", T1,
                         family="stub")])},
            {"a": _report()},
            before_label="v1", after_label="v2")
        md = compare.render_markdown(diff)
        self.assertIn("CLEAR (1): a", md)
        self.assertIn("SEND BACK (0): none", md)
        self.assertIn("expected verdict of fail", md)
        self.assertNotIn("—", md)
        self.assertNotIn("–", md)


if __name__ == "__main__":
    unittest.main()
