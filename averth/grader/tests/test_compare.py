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

    def test_missing_after_run_marks_findings_unverifiable(self):
        # Regression (Wesley, 2026-12-07): with no revised run,
        # the old finding was still labeled "fixed" even though
        # the bucket said needs judgment.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        d = compare.diff_task("t", before, None)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_removed_defect_test_sends_back(self):
        # Regression (Wesley, 2026-12-07): deleting the test that
        # carried the finding read as "fixed" and the task
        # cleared. A removed defect-bearing test is a send back:
        # the probe answer now passes with nothing testing it.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report(tests=(T2,))
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "send_back")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["removed_tests"], [T1])

    def test_removed_clean_test_needs_judgment(self):
        # A test removed without a finding is a coverage change
        # the diff cannot settle (it may be a rename); it must
        # not silently clear.
        after = _report(tests=(T2,))
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["removed_tests"], [T1])

    def test_inconclusive_after_marks_findings_unverifiable(self):
        # The after run happened but a signal check did not
        # complete, so the vanished finding is not proven fixed.
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
        outcomes["variant_resistance"] = {"outcome": "INCONCLUSIVE"}
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        d = compare.diff_task("t", before,
                              _report(outcomes=outcomes))
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_variant_finding_not_fixed_when_family_inconclusive(self):
        # Hardening (2026-12-07, lane 2 finding 8): the after
        # side's variant pass COMPLETED overall, but the family
        # that produced the before finding was inconclusive on
        # the after side — partial variant coverage must reach
        # the release gate, so the finding is not certified
        # fixed and the task does not clear.
        before = _report(findings=[
            _finding("variant_resistance", T1,
                     family="variant-whitespace")])
        outcomes = {c: {"outcome": "COMPLETED"}
                    for c in compare.SIGNAL_CHECKS}
        outcomes["variant_resistance"] = {
            "outcome": "COMPLETED",
            "inconclusive_families": ["whitespace"]}
        after = _report(outcomes=outcomes)
        d = compare.diff_task("t", before, after)
        self.assertNotIn(T1, d["fixed_tests"])
        self.assertEqual(d["unverifiable_tests"], [T1])
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertTrue(any("inconclusive families" in g
                            for g in d["evidence_gaps"]))

    def test_crashed_after_marks_findings_unverifiable(self):
        # The crash branch of the after-side gate, with a finding
        # at stake: the vanished finding is not proven fixed.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        d = compare.diff_task("t", before, _report(crashed=True))
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_empty_after_inventory_marks_unverifiable(self):
        # The after run completed its checks but collected no
        # test inventory, so its "no defects" is not evidence.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report(tests=())
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_no_tests_collected_either_side_needs_judgment(self):
        # Two reports that claim completed checks but collected
        # zero tests must not clear (fuzz finding F3, 2026-12-07).
        d = compare.diff_task("t", _report(tests=()),
                              _report(tests=()))
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertTrue(any("no tests collected" in g
                            for g in d["evidence_gaps"]))

    def test_skipped_defect_test_is_not_fixed(self):
        # R4 hostile case (2026-12-07): the defect test keeps its
        # id and stays in the inventory, but the after side's
        # signal checks never exercised it (skip-marked), and the
        # audit itself records coverage incomplete.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        after["coverage_complete"] = False
        after["check_outcomes"]["shortcut_resistance"][
            "unexercised_tests"] = [T1]
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_no_verdict_anywhere_is_not_fixed(self):
        # Wesley's residual repro (2026-12-07): the test stays in
        # the after inventory (collected) but no run recorded a
        # verdict for it, so nothing re-judged it. A finding is
        # fixed only on an actual before-and-after verdict.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        for run in after["probe_results"].values():
            run["verdicts"].pop(T1, None)
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_malformed_unexercised_record_blocks_fixed(self):
        # Defense in depth (V2 verification, 2026-12-07): an
        # unexercised_tests value that is not a list is a
        # malformed evidence record, not an empty one.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        after["check_outcomes"]["shortcut_resistance"][
            "unexercised_tests"] = T1
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_unexercised_alone_blocks_fixed(self):
        # Same gate without the coverage flag: the per-test
        # unexercised record alone blocks the fixed label.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        after["check_outcomes"]["shortcut_resistance"][
            "unexercised_tests"] = [T1]
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_unkeyed_after_finding_sends_back(self):
        # Lane 2 finding 1: a Level 1 finding that names no test
        # counts in the totals, so it must block the release.
        after = _report(findings=[{
            "check": "shortcut_resistance",
            "status": "suspected",
            "observation": {"pattern": "pass_equivalent",
                            "family": "stub"}}])
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "send_back")

    def test_findings_dict_container_needs_judgment(self):
        # Lane 2 finding 2: a malformed findings container must
        # not read as zero findings.
        after = _report()
        after["findings"] = {"x": _finding(
            "shortcut_resistance", T1, family="stub")}
        d = compare.diff_task("t", _report(), after)
        self.assertEqual(d["bucket"], "needs_judgment")

    def test_id_format_mismatch_is_unverifiable_not_removed(self):
        # Lane 2 finding 7: the same test recorded under a
        # different id format is not proven removed.
        before = _report(
            findings=[_finding("shortcut_resistance", "test_one",
                               family="stub")],
            tests=("test_one",))
        after = _report(tests=("tests/test_a.py::test_one",))
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["removed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], ["test_one"])

    def test_partial_before_evidence_blocks_fixed(self):
        # Lane 2 finding 10: a vanished finding from a partial
        # before run is not certified fixed.
        before = _report(
            findings=[_finding("shortcut_resistance", T1,
                               family="stub")],
            outcomes={"shortcut_resistance": "INCONCLUSIVE"})
        d = compare.diff_task("t", before, _report())
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

    def test_unexercised_other_test_blocks_clear(self):
        # V2 hostile finding F1 (2026-12-07): any collected but
        # unexercised test on a signal check is an evidence gap,
        # not just the defect test itself. Skip-marking a second
        # test (or the moved half of a split) must not CLEAR.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        after["check_outcomes"]["negative_controls"][
            "unexercised_tests"] = [T2]
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertTrue(any("did not exercise" in g
                            for g in d["evidence_gaps"]))

    def test_adjudication_coverage_flag_blocks_fixed(self):
        # V2 hostile finding F2: real audit reports carry
        # coverage_complete under adjudication, not top-level.
        before = _report(findings=[
            _finding("shortcut_resistance", T1, family="stub")])
        after = _report()
        after["adjudication"] = {"coverage_complete": False}
        d = compare.diff_task("t", before, after)
        self.assertEqual(d["bucket"], "needs_judgment")
        self.assertEqual(d["fixed_tests"], [])
        self.assertEqual(d["unverifiable_tests"], [T1])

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


    def test_render_tolerates_prefix_task_dicts(self):
        # Regression (R3 review, 2026-12-07): a compare.json saved
        # by the pre-fix tool has no removed_tests /
        # unverifiable_tests keys; rendering it must not raise.
        diff = compare.diff_reports(
            {"a": _report(findings=[
                _finding("shortcut_resistance", T1,
                         family="stub")])},
            {"a": _report()})
        for task in diff["tasks"]:
            task.pop("removed_tests", None)
            task.pop("unverifiable_tests", None)
        md = compare.render_markdown(diff)
        self.assertIn("CLEAR (1): a", md)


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
