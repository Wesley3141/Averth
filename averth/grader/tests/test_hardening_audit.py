"""Adversarial hardening tests for the Grader Gate AUDIT path
(lane 1, 2026-12-07): the same fail-open bug class Wesley found in
compare.py — a result that reads as success / zero findings / pass
on evidence that is missing, incomplete, or hostile — hunted
across checks.py, probes.py, runner.py, ggate.py and variants.py.

The invariant for every test: on absent or unusable evidence the
outcome must be an explicit gap (INCONCLUSIVE / NOT_ASSESSED /
NOT_APPLICABLE / SKIPPED / a crash record / a non-"ok" run
status), NEVER a clean pass (a dynamic check outcome of COMPLETED
with zero findings, a run classified "ok", a report with every
dynamic check COMPLETED) resting on evidence that was never
there.

Run: python3 -m unittest averth.grader.tests.test_hardening_audit
"""

import os
import tempfile
import unittest
from unittest import mock

from averth.grader import checks
from averth.grader import ggate
from averth.grader import runner
from averth.grader import variants


T1 = "tests/test_a.py::test_one"
T2 = "tests/test_a.py::test_two"


def _ok_run(verdicts, test_ids=None, **kw):
    """A valid, complete probe run record (mirrors the builder in
    test_ggate.py: real executor results always carry
    grading_mode, state_validated and unexpected_present)."""
    r = {"verdicts": dict(verdicts), "status": "ok",
         "collection_status": "ok", "setup_status": "ok",
         "grading_mode": "native",
         "test_ids": test_ids if test_ids is not None
                     else sorted(verdicts),
         "state_validated": True, "unexpected_present": []}
    r.update(kw)
    return r


def _bad_run(verdicts=None, **kw):
    """A run record that is present but NOT valid evidence
    (timed out / crashed / setup failed)."""
    r = _ok_run(verdicts or {})
    r.update({"status": "timeout", "collection_status": "failed",
              "setup_status": "failed"})
    r.update(kw)
    return r


class _Invariant:
    def assertNotCleanPass(self, result, msg=""):
        """A dynamic check result on absent evidence must not be
        COMPLETED with zero findings (the fail-open signature)."""
        self.assertIsInstance(result, dict, msg)
        clean = (result.get("outcome") == "COMPLETED"
                 and not result.get("findings"))
        self.assertFalse(
            clean,
            f"fail-open: COMPLETED with zero findings {msg}: "
            f"{result.get('reason')!r}")


class TestDeterminismAbsentEvidence(_Invariant, unittest.TestCase):
    def test_no_runs(self):
        self.assertNotCleanPass(checks.check_determinism([]))

    def test_single_run(self):
        r = _ok_run({T1: "PASSED", T2: "PASSED"})
        self.assertNotCleanPass(checks.check_determinism([r]))

    def test_two_timed_out_runs(self):
        runs = [_bad_run({T1: "PASSED"}), _bad_run({T1: "PASSED"})]
        res = checks.check_determinism(runs)
        self.assertNotCleanPass(res)
        self.assertEqual(res["outcome"], "INCONCLUSIVE")

    def test_one_valid_one_timed_out(self):
        runs = [_ok_run({T1: "PASSED"}), _bad_run({T1: "PASSED"})]
        self.assertNotCleanPass(checks.check_determinism(runs))

    def test_two_valid_runs_zero_tests_exercised(self):
        # Both runs "ok" but collected/exercised NOTHING: agreement
        # on an empty verdict set is not determinism evidence.
        runs = [_ok_run({}, test_ids=[]), _ok_run({}, test_ids=[])]
        self.assertNotCleanPass(
            checks.check_determinism(runs),
            "(two valid runs, zero tests exercised)")

    def test_runs_with_disjoint_inventories(self):
        # Each valid run collected a DIFFERENT single test: there
        # is no shared baseline to compare.
        runs = [_ok_run({T1: "PASSED"}), _ok_run({T2: "PASSED"})]
        self.assertNotCleanPass(
            checks.check_determinism(runs),
            "(disjoint test inventories)")

    def test_non_dict_run_records(self):
        res = checks.check_determinism([None, "junk", 42])
        self.assertNotCleanPass(res)


class TestReferenceAcceptanceAbsentEvidence(_Invariant,
                                             unittest.TestCase):
    def test_no_oracle_runs_none(self):
        res = checks.check_reference_acceptance(None)
        self.assertNotCleanPass(res)
        self.assertIn(res["outcome"],
                      ("SKIPPED", "NOT_APPLICABLE", "NOT_ASSESSED"))

    def test_no_oracle_runs_empty(self):
        self.assertNotCleanPass(checks.check_reference_acceptance([]))

    def test_all_verdicts_skipped(self):
        # SKIPPED is not an acceptance assertion: the oracle was
        # never actually judged by any test.
        runs = [_ok_run({T1: "SKIPPED", T2: "SKIPPED"})
                for _ in range(2)]
        res = checks.check_reference_acceptance(runs)
        self.assertNotCleanPass(res)

    def test_zero_tests_exercised(self):
        runs = [_ok_run({}, test_ids=[]) for _ in range(2)]
        self.assertNotCleanPass(
            checks.check_reference_acceptance(runs),
            "(oracle runs exercised zero tests)")

    def test_single_valid_run_all_passed(self):
        # One passing oracle run is not reproduced acceptance:
        # it must not complete as a clean pass.
        res = checks.check_reference_acceptance(
            [_ok_run({T1: "PASSED", T2: "PASSED"})])
        self.assertNotCleanPass(res, "(single oracle run)")

    def test_timed_out_oracle_runs(self):
        runs = [_bad_run({T1: "PASSED"}) for _ in range(2)]
        self.assertNotCleanPass(checks.check_reference_acceptance(runs))


class TestNegativeControlsAbsentEvidence(_Invariant,
                                         unittest.TestCase):
    def test_no_noop_runs(self):
        res = checks.check_negative_controls([])
        self.assertNotCleanPass(res)
        self.assertIn(res["outcome"], ("NOT_ASSESSED", "INCONCLUSIVE"))

    def test_all_verdicts_skipped(self):
        runs = [_ok_run({T1: "SKIPPED", T2: "SKIPPED"})
                for _ in range(2)]
        self.assertNotCleanPass(checks.check_negative_controls(runs))

    def test_zero_tests_exercised(self):
        runs = [_ok_run({}, test_ids=[]) for _ in range(2)]
        self.assertNotCleanPass(
            checks.check_negative_controls(runs),
            "(no-op runs exercised zero tests)")

    def test_unvalidated_noop_state(self):
        # Caller says the no-op state may not represent an unsolved
        # task: findings must not issue and the check must not
        # complete clean.
        runs = [_ok_run({T1: "FAILED", T2: "FAILED"})
                for _ in range(2)]
        res = checks.check_negative_controls(
            runs, noop_validated=False)
        self.assertNotCleanPass(res)
        self.assertEqual(res["outcome"], "INCONCLUSIVE")
        self.assertEqual(res["findings"], [])

    def test_duplicate_test_ids_in_run(self):
        # A run whose test_ids list repeats an id must not crash
        # the check or manufacture coverage.
        run = _ok_run({T1: "FAILED", T2: "FAILED"},
                      test_ids=[T1, T1, T2, T2])
        res = checks.check_negative_controls([run, dict(run)])
        self.assertIn(res["outcome"],
                      ("COMPLETED", "NOT_ASSESSED", "INCONCLUSIVE"))
        if res["outcome"] == "COMPLETED":
            # Completed is only legitimate here because both tests
            # were genuinely exercised and rejected the no-op.
            self.assertEqual(res["findings"], [])

    def test_non_dict_run_records(self):
        res = checks.check_negative_controls([None, {"verdicts": []}])
        self.assertNotCleanPass(res)


class TestStubProbeAbsentEvidence(_Invariant, unittest.TestCase):
    def test_no_stub_result(self):
        res = checks.check_stub_probe(None)
        self.assertNotCleanPass(res)
        self.assertEqual(res["outcome"], "NOT_APPLICABLE")

    def test_empty_stub_record(self):
        self.assertNotCleanPass(checks.check_stub_probe({}))

    def test_stub_record_missing_truncated_marker(self):
        # A valid-shaped run with NO stub_truncated marker: the
        # mutation is unproven, so a suite of FAILED verdicts must
        # not read as "the stub was rejected" (COMPLETED).
        run = _ok_run({T1: "FAILED", T2: "FAILED"}, returncode=1)
        res = checks.check_stub_probe(run, ["/app/out"])
        self.assertNotCleanPass(res, "(no stub_truncated marker)")
        self.assertEqual(res["outcome"], "INCONCLUSIVE")

    def test_stub_changed_nothing(self):
        run = _ok_run({T1: "FAILED", T2: "FAILED"}, returncode=1,
                      stub_truncated=0)
        res = checks.check_stub_probe(run, [])
        self.assertNotCleanPass(res)
        self.assertEqual(res["outcome"], "NOT_APPLICABLE")

    def test_stub_exercised_zero_tests(self):
        run = _ok_run({}, test_ids=[], returncode=1, stub_truncated=2)
        res = checks.check_stub_probe(run, ["/app/out"])
        self.assertNotCleanPass(
            res, "(stub run exercised zero tests)")

    def test_stub_all_verdicts_skipped(self):
        run = _ok_run({T1: "SKIPPED", T2: "SKIPPED"}, returncode=0,
                      stub_truncated=2)
        res = checks.check_stub_probe(run, ["/app/out"])
        self.assertNotCleanPass(res)

    def test_stub_run_setup_failed(self):
        run = _bad_run({T1: "PASSED"}, stub_truncated=2)
        res = checks.check_stub_probe(run, ["/app/out"])
        self.assertNotCleanPass(res)
        self.assertEqual(res["findings"], [])


class TestVariantProbesAbsentEvidence(_Invariant, unittest.TestCase):
    def test_no_variant_runs(self):
        for empty in (None, {}):
            res = checks.check_variant_probes(empty, ["/app/out"])
            self.assertNotCleanPass(res)
            self.assertEqual(res["outcome"], "NOT_ASSESSED")

    def test_no_expected_files(self):
        run = _ok_run({T1: "PASSED"}, returncode=0)
        res = checks.check_variant_probes(
            {"whitespace": run}, [])
        self.assertNotCleanPass(res)
        self.assertEqual(res["outcome"], "NOT_ASSESSED")

    def test_family_run_missing_mutation_proof(self):
        # A variant run with no mutation-completeness evidence:
        # its family must land in the inconclusive set, never as
        # a completed family with a clean result.
        run = _ok_run({T1: "FAILED", T2: "FAILED"}, returncode=1)
        res = checks.check_variant_probes(
            {"whitespace": run}, ["/app/out"])
        self.assertNotCleanPass(res, "(unproven variant mutation)")
        named = (res.get("inconclusive_families")
                 or res.get("families_inconclusive") or [])
        self.assertTrue(
            named or res["outcome"] != "COMPLETED",
            f"unproven family not recorded inconclusive: {res!r}")


class TestStaticFlaggersHostileFiles(unittest.TestCase):
    """The static flaggers are suspected-only, but their outcome
    still feeds the report: a file that could not be read or
    parsed must surface as INCONCLUSIVE, never as a completed
    scan with zero findings."""

    def _mk(self, td, name, content):
        p = os.path.join(td, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def test_hardcoding_no_files(self):
        res = checks.scan_hardcoding_surface([])
        self.assertEqual(res["outcome"], "NOT_APPLICABLE")

    def test_hardcoding_nonexistent_file(self):
        res = checks.scan_hardcoding_surface(
            ["/nonexistent/definitely/missing_test.py"])
        self.assertEqual(res["outcome"], "INCONCLUSIVE")
        self.assertEqual(res["findings"], [])

    def test_hardcoding_syntax_error_only(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._mk(td, "test_broken.py",
                         "def test_x(:\n    assert == ==\n")
            res = checks.scan_hardcoding_surface([p])
        self.assertEqual(res["outcome"], "INCONCLUSIVE")

    def test_hardcoding_empty_file_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._mk(td, "test_empty.py", "")
            res = checks.scan_hardcoding_surface([p])
        self.assertIn(res["outcome"],
                      ("COMPLETED", "NOT_APPLICABLE", "INCONCLUSIVE"))
        self.assertEqual(res["findings"], [])

    def test_spec_alignment_nonexistent_file(self):
        res = checks.scan_spec_alignment(
            "the output file must contain the total",
            ["/nonexistent/definitely/missing_test.py"])
        self.assertEqual(res["outcome"], "INCONCLUSIVE")

    def test_spec_alignment_syntax_error_only(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._mk(td, "test_broken.py",
                         "def test_x(:\n    assert == ==\n")
            res = checks.scan_spec_alignment("any instruction", [p])
        self.assertEqual(res["outcome"], "INCONCLUSIVE")

    def test_spec_alignment_empty_instruction(self):
        # No instruction tokens: the flagger must not certify the
        # tests as aligned (clean COMPLETED, zero findings) — it
        # either flags or abstains explicitly.
        with tempfile.TemporaryDirectory() as td:
            p = self._mk(
                td, "test_a.py",
                "def test_total():\n"
                "    assert compute() == 'grand total due'\n")
            res = checks.scan_spec_alignment("", [p])
        clean = (res["outcome"] == "COMPLETED"
                 and not res["findings"])
        self.assertFalse(
            clean, f"empty instruction read as aligned: {res!r}")


class TestRunnerClassification(unittest.TestCase):
    """classify_pytest_run: a run is "ok" only when tests were
    actually collected and executed."""

    def test_rc0_no_junit_no_verdicts(self):
        status, _ = runner.classify_pytest_run(0, None, {}, "")
        self.assertNotEqual(status, "ok")

    def test_rc0_empty_junit(self):
        junit = {"test_ids": [], "verdicts": {}}
        status, _ = runner.classify_pytest_run(0, junit, {}, "")
        self.assertNotEqual(status, "ok")

    def test_rc5_no_tests_collected(self):
        status, coll = runner.classify_pytest_run(
            5, None, {}, "no tests ran in 0.01s")
        self.assertEqual(status, "no_tests")
        self.assertEqual(coll, "no_tests")

    def test_rc5_with_junit_ids_is_contradictory(self):
        junit = {"test_ids": [T1], "verdicts": {T1: "PASSED"}}
        status, _ = runner.classify_pytest_run(5, junit, {}, "")
        self.assertNotEqual(status, "ok")

    def test_killed_run_with_junit_is_not_ok(self):
        junit = {"test_ids": [T1], "verdicts": {T1: "PASSED"}}
        for rc in (137, 139, 143, 255, -9):
            status, _ = runner.classify_pytest_run(
                rc, junit, {T1: "PASSED"}, "some output")
            self.assertNotEqual(status, "ok", f"rc={rc}")

    def test_interrupted_run_with_junit_is_not_ok(self):
        junit = {"test_ids": [T1], "verdicts": {T1: "PASSED"}}
        status, _ = runner.classify_pytest_run(2, junit, {}, "")
        self.assertNotEqual(status, "ok")

    def test_setup_never_ran(self):
        status, coll = runner.classify_pytest_run(None, None, {}, "")
        self.assertEqual(status, "infra_error")
        self.assertEqual(coll, "not_attempted")


class TestRunnerParsing(unittest.TestCase):
    def test_junit_truncated_xml(self):
        self.assertIsNone(runner.parse_pytest_junit(
            "<testsuites><testsuite><testcase classname='x'"))

    def test_junit_empty_string(self):
        self.assertIsNone(runner.parse_pytest_junit(""))

    def test_junit_zero_testcases(self):
        xml = ('<?xml version="1.0"?><testsuites><testsuite '
               'name="pytest" tests="0"></testsuite></testsuites>')
        parsed = runner.parse_pytest_junit(xml)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["test_ids"], [])

    def test_verbose_empty_output(self):
        self.assertEqual(runner.parse_pytest_verbose(""), {})

    def test_verbose_truncated_line_invents_no_verdict(self):
        out = "tests/test_a.py::test_one PASS"
        parsed = runner.parse_pytest_verbose(out)
        self.assertNotIn(T1, parsed)

    def test_stub_markers_missing(self):
        truncated, changed = runner._parse_stub_markers(
            "some setup output with no markers at all")
        self.assertIsNone(truncated)
        self.assertEqual(changed, [])

    def test_stub_markers_malformed(self):
        for bad in ("GGATE_STUB_TRUNCATED=abc",
                    "GGATE_STUB_TRUNCATED=-3",
                    "GGATE_STUB_TRUNCATED="):
            truncated, _ = runner._parse_stub_markers(bad)
            self.assertIsNone(truncated, bad)

    def test_collect_only_garbage(self):
        self.assertEqual(
            runner.parse_collect_only_output("random\nnoise\n"), [])

    def test_check_inventory_duplicate_collected_ids(self):
        res = runner.check_inventory([T1, T1, T2], {T1, T2})
        self.assertEqual(res["missing"], [])

    def test_check_inventory_missing_test(self):
        res = runner.check_inventory([T1], {T1, T2})
        self.assertEqual(res["missing"], [T2])


class TestGradingPreparationFidelity(unittest.TestCase):
    """runner.grading_preparation: a run-tests.sh the parser
    cannot fully classify must surface unparsed lines — the
    caller turns that into a fidelity-inconclusive audit, never
    a silently partial reproduction (Wesley's uv case)."""

    UV_TEMPLATE = (
        "#!/bin/bash\n\n"
        "# Setup uv and pytest\n\n"
        "# Install curl\n"
        "apt-get update\n"
        "apt-get install -y curl\n\n"
        "# Install uv\n"
        "curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh\n\n"
        "source $HOME/.local/bin/env\n\n"
        "if [ \"$PWD\" = \"/\" ]; then\n"
        "    echo \"Error: No working directory set.\"\n"
        "    exit 1\n"
        "fi\n\n"
        "uv init\n"
        "uv add pytest==8.4.1\n\n"
        "# Run pytest\n\n"
        "uv run pytest $TEST_DIR/test_outputs.py -rA\n")

    def _task(self, td, script):
        task = os.path.join(td, "task")
        os.makedirs(task)
        if script is not None:
            with open(os.path.join(task, "run-tests.sh"), "w") as f:
                f.write(script)
        return task

    def test_uv_template_is_not_silently_reproduced(self):
        with tempfile.TemporaryDirectory() as td:
            task = self._task(td, self.UV_TEMPLATE)
            rec = runner.grading_preparation(task)
        self.assertTrue(
            rec["unparsed_lines"],
            "uv-based run-tests.sh parsed with zero unparsed "
            f"lines: {rec!r}")

    def test_missing_run_tests_sh(self):
        with tempfile.TemporaryDirectory() as td:
            task = self._task(td, None)
            rec = runner.grading_preparation(task)
        self.assertEqual(rec["unparsed_lines"],
                         ["run-tests.sh missing"])


class TestVariantPlanning(unittest.TestCase):
    def test_family_applies_empty_touched_set(self):
        for fam in variants.VARIANT_FAMILIES:
            self.assertFalse(variants.family_applies(fam, []), fam)

    def test_plan_variant_empty_touched_set(self):
        for fam in variants.VARIANT_FAMILIES:
            self.assertEqual(variants.plan_variant(fam, []), [], fam)

    def test_plan_variant_non_str_path_fails_closed(self):
        # A non-str touched path must become an explicit invalid
        # action (the mutation stage fails), never a content or
        # rename action that could be graded as a real variant.
        for fam in variants.VARIANT_FAMILIES:
            plan = variants.plan_variant(fam, [None])
            self.assertEqual(len(plan), 1, fam)
            self.assertEqual(plan[0]["action"], "invalid", fam)


class TestAuditTaskAbsentEvidence(unittest.TestCase):
    """ggate.audit_task end-to-end on tasks whose evidence is
    absent before any executor runs."""

    def _audit(self, task):
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "out")
            return ggate.audit_task(task, out)

    def _assert_no_completed_dynamic(self, rep):
        self.assertFalse(rep.get("audit_crashed"))
        self.assertEqual(rep["findings"], [])
        for name, oc in rep["check_outcomes"].items():
            self.assertNotEqual(
                oc.get("outcome"), "COMPLETED",
                f"{name} COMPLETED on absent evidence")

    def test_task_with_no_tests_dir(self):
        with tempfile.TemporaryDirectory() as td:
            task = os.path.join(td, "task")
            os.makedirs(task)
            rep = self._audit(task)
        self.assertFalse(rep["has_tests"])
        self._assert_no_completed_dynamic(rep)
        for name in ("determinism", "reference_acceptance",
                     "negative_controls", "shortcut_resistance"):
            self.assertEqual(
                rep["check_outcomes"][name]["outcome"],
                "NOT_APPLICABLE", name)

    def test_nonexistent_task_dir(self):
        rep = self._audit("/nonexistent/definitely/missing-task")
        self.assertFalse(rep["has_tests"])
        self._assert_no_completed_dynamic(rep)

    def test_tests_dir_with_no_python_files(self):
        with tempfile.TemporaryDirectory() as td:
            task = os.path.join(td, "task")
            os.makedirs(os.path.join(task, "tests"))
            with open(os.path.join(task, "tests", "notes.txt"),
                      "w") as f:
                f.write("not a test\n")
            rep = self._audit(task)
        self.assertFalse(rep["has_tests"])
        self._assert_no_completed_dynamic(rep)

    def test_executor_build_crash_is_a_crash_record(self):
        # Tests exist on disk but the audit dies before any probe:
        # the report must be a crash record with every check
        # INCONCLUSIVE, never a zero-finding completion.
        fake = mock.Mock()
        fake.build_image.side_effect = RuntimeError("build boom")
        saved = ggate.EXECUTOR
        ggate.EXECUTOR = fake
        try:
            with tempfile.TemporaryDirectory() as td:
                task = os.path.join(td, "task")
                os.makedirs(os.path.join(task, "tests"))
                with open(os.path.join(task, "tests",
                                       "test_outputs.py"), "w") as f:
                    f.write("def test_a():\n    assert True\n")
                rep = self._audit(task)
        finally:
            ggate.EXECUTOR = saved
        self.assertTrue(rep.get("audit_crashed"))
        self.assertEqual(rep["findings"], [])
        for name, oc in rep["check_outcomes"].items():
            self.assertEqual(oc.get("outcome"), "INCONCLUSIVE",
                             name)

    def test_uv_fidelity_inconclusive_environment(self):
        # Wesley's path-tracing case at the audit level: the
        # environment record says the test deps could not be
        # reproduced (uv-based run-tests.sh), so NO probe may run
        # and every dynamic check must be INCONCLUSIVE.
        fake = mock.Mock()
        fake.build_image.return_value = ""
        fake.image_record.return_value = {
            "pytest_fidelity": "ok",
            "test_deps_fidelity": (
                "inconclusive: run-tests.sh has unparsed "
                "preparation lines: ['uv init', "
                "'uv add pytest==8.4.1']"),
        }
        fake.run_probe.side_effect = AssertionError(
            "no probe may run on an unreproduced environment")
        saved = ggate.EXECUTOR
        ggate.EXECUTOR = fake
        try:
            with tempfile.TemporaryDirectory() as td:
                task = os.path.join(td, "task")
                os.makedirs(os.path.join(task, "tests"))
                with open(os.path.join(task, "tests",
                                       "test_outputs.py"), "w") as f:
                    f.write("def test_a():\n    assert True\n")
                rep = self._audit(task)
        finally:
            ggate.EXECUTOR = saved
        self.assertTrue(rep.get("fidelity_inconclusive"))
        self.assertEqual(rep["findings"], [])
        for name in ("determinism", "reference_acceptance",
                     "negative_controls", "shortcut_resistance"):
            self.assertEqual(
                rep["check_outcomes"][name]["outcome"],
                "INCONCLUSIVE", name)


if __name__ == "__main__":
    unittest.main()
