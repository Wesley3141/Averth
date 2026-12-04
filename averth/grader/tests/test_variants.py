"""Tests for the Grader Gate variant pass (2026-12-03):
deterministic close-variant mutations of the gutted submission
(variants.py), their marker parsing (runner.py), the
variant_resistance adjudication (checks.check_variant_probes),
and the final-accounting integration (ggate._probe_family /
_check_evidence_consistent)."""

import subprocess
import unittest

from averth.grader import checks, ggate, runner, variants


class TestVariantGeneration(unittest.TestCase):
    def test_registry_is_deterministic(self):
        self.assertEqual(variants.VARIANT_FAMILIES,
                         ("whitespace", "newline", "crlf", "bom",
                          "comment", "bare-pass", "null-literal",
                          "empty-json-object", "empty-json-array",
                          "rename"))
        plan1 = variants.plan_variant("comment",
                                      ["/app/a.py", "/app/b.txt"])
        plan2 = variants.plan_variant("comment",
                                      ["/app/a.py", "/app/b.txt"])
        self.assertEqual(plan1, plan2)

    def test_whitespace_plan_covers_every_file(self):
        plan = variants.plan_variant(
            "whitespace", ["/app/a.py", "/app/data.bin"])
        self.assertEqual([a["data"] for a in plan],
                         [b" \t \n", b" \t \n"])
        self.assertFalse(any(a["fallback"] for a in plan))

    def test_comment_plan_primary_and_fallback(self):
        plan = variants.plan_variant(
            "comment", ["/app/a.py", "/app/b.txt", "/app/c.sql"])
        by_path = {a["path"]: a for a in plan}
        self.assertEqual(by_path["/app/a.py"]["data"], b"# \n")
        self.assertFalse(by_path["/app/a.py"]["fallback"])
        self.assertEqual(by_path["/app/c.sql"]["data"], b"-- \n")
        # No comment token for .txt: whitespace fallback, flagged.
        self.assertEqual(by_path["/app/b.txt"]["data"], b" \t \n")
        self.assertTrue(by_path["/app/b.txt"]["fallback"])

    def test_code_and_json_families(self):
        plan = variants.plan_variant(
            "bare-pass", ["/app/a.py", "/app/b.json"])
        self.assertEqual(plan[0]["data"], b"pass\n")
        self.assertTrue(plan[1]["fallback"])
        plan = variants.plan_variant(
            "null-literal",
            ["/app/a.py", "/app/b.json", "/app/c.yaml"])
        self.assertEqual([a["data"] for a in plan],
                         [b"None\n", b"null\n", b"null\n"])
        plan = variants.plan_variant(
            "empty-json-object", ["/app/b.json", "/app/a.py"])
        self.assertEqual(plan[0]["data"], b"{}\n")
        self.assertFalse(plan[0]["fallback"])
        self.assertTrue(plan[1]["fallback"])
        plan = variants.plan_variant("empty-json-array",
                                      ["/app/b.json"])
        self.assertEqual(plan[0]["data"], b"[]\n")

    def test_family_applies(self):
        self.assertFalse(variants.family_applies("whitespace", []))
        self.assertFalse(variants.family_applies(
            "empty-json-object", ["/app/a.py"]))
        self.assertTrue(variants.family_applies(
            "empty-json-object", ["/app/a.json"]))
        self.assertFalse(variants.family_applies(
            "comment", ["/app/a.txt"]))
        self.assertTrue(variants.family_applies(
            "comment", ["/app/a.py"]))
        self.assertTrue(variants.family_applies(
            "rename", ["/app/a.txt"]))
        self.assertFalse(variants.family_applies("rename", []))

    def test_rename_targets(self):
        self.assertEqual(variants.rename_target("/app/Output.TXT"),
                         "/app/oUTPUT.txt")
        self.assertEqual(variants.rename_target("/app/123"),
                         "/app/ggate-variant-123")
        self.assertEqual(variants.rename_target("result.json"),
                         "RESULT.JSON")

    def test_non_str_path_fails_closed(self):
        plan = variants.plan_variant("whitespace", ["/app/a.py", 7])
        self.assertEqual(plan[1]["action"], "invalid")
        cmd = variants.variant_mutation_stage_cmd(
            "whitespace", ["/app/a.py", 7])
        self.assertIn("GGATE_VARIANT_RC=1", cmd)

    def test_stage_cmds_byte_bounded(self):
        touched = [f"/app/file_{i:03d}.py" for i in range(40)]
        cmds = variants.variant_mutation_stage_cmds(
            "whitespace", touched, max_bytes=2000)
        self.assertGreater(len(cmds), 1)
        for c in cmds:
            self.assertLessEqual(len(c.encode("utf-8")), 2000)
        single = variants.variant_mutation_stage_cmds(
            "whitespace", touched[:2])
        self.assertEqual(
            single,
            [variants.variant_mutation_stage_cmd(
                "whitespace", touched[:2])])

    def _run_stages(self, tmp, family, touched):
        out = ""
        for stage in variants.variant_mutation_stage_cmds(
                family, touched):
            proc = subprocess.run(
                ["/bin/bash", "-c", stage], capture_output=True,
                text=True, timeout=60)
            out += proc.stdout
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return out

    def test_mutation_executes_in_bash(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "out.txt")
            p2 = os.path.join(tmp, "data.json")
            with open(p1, "wb") as f:
                f.write(b"the real answer\n")
            with open(p2, "wb") as f:
                f.write(b'{"answer": 42}\n')
            out = self._run_stages(tmp, "empty-json-object",
                                   [p1, p2])
            with open(p2, "rb") as f:
                self.assertEqual(f.read(), b"{}\n")
            with open(p1, "rb") as f:
                self.assertEqual(f.read(), b" \t \n")
            applied, changed, fallback, rc = \
                runner._parse_variant_markers(out)
            self.assertEqual(applied, 2)
            self.assertEqual(sorted(changed), sorted([p1, p2]))
            self.assertEqual(fallback, [p1])
            self.assertEqual(rc, 0)

    def test_rename_executes_in_bash(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "Output.txt")
            with open(p1, "wb") as f:
                f.write(b"payload\n")
            out = self._run_stages(tmp, "rename", [p1])
            self.assertFalse(os.path.exists(p1))
            moved = os.path.join(tmp, "oUTPUT.TXT")
            self.assertTrue(os.path.exists(moved))
            with open(moved, "rb") as f:
                self.assertEqual(f.read(), b"payload\n")
            applied, changed, fallback, rc = \
                runner._parse_variant_markers(out)
            self.assertEqual((applied, changed, rc), (1, [p1], 0))


class TestVariantMarkerParsing(unittest.TestCase):
    def test_sums_across_stages(self):
        out = ("noise\nGGATE_VARIANT_RC=0\n"
               "GGATE_VARIANT_APPLIED=2\n"
               "GGATE_VARIANT_CHANGED:/app/a\n"
               "GGATE_VARIANT_CHANGED:/app/b\n"
               "GGATE_VARIANT_RC=0\nGGATE_VARIANT_APPLIED=1\n"
               "GGATE_VARIANT_CHANGED:/app/c\n"
               "GGATE_VARIANT_FALLBACK:/app/c\n")
        applied, changed, fallback, rc = runner._parse_variant_markers(
            out)
        self.assertEqual(applied, 3)
        self.assertEqual(changed, ["/app/a", "/app/b", "/app/c"])
        self.assertEqual(fallback, ["/app/c"])
        self.assertEqual(rc, 0)

    def test_first_nonzero_rc_wins(self):
        out = ("GGATE_VARIANT_RC=0\nGGATE_VARIANT_RC=1\n"
               "GGATE_VARIANT_APPLIED=0\n")
        _, _, _, rc = runner._parse_variant_markers(out)
        self.assertEqual(rc, 1)

    def test_markers_before_oracle_rc_ignored(self):
        # A solution printing marker-like strings during its own
        # (oracle) stage must not inflate the count.
        out = ("GGATE_VARIANT_APPLIED=99\n"
               "GGATE_VARIANT_CHANGED:/fake\n"
               "GGATE_ORACLE_RC=0\n"
               "GGATE_VARIANT_APPLIED=1\n"
               "GGATE_VARIANT_CHANGED:/app/a\n")
        applied, changed, _, _ = runner._parse_variant_markers(out)
        self.assertEqual(applied, 1)
        self.assertEqual(changed, ["/app/a"])

    def test_missing_applied_marker_is_none(self):
        applied, changed, fallback, rc = runner._parse_variant_markers(
            "nothing here\n")
        self.assertIsNone(applied)
        self.assertEqual(changed, [])
        self.assertIsNone(rc)


def _variant_run(verdicts, changed=("/app/out.txt",), applied=None,
                 mutation_rc=0, snapshot_mismatch=False,
                 returncode=None, status="ok"):
    """A well-formed variant probe record (mirrors the stub
    test helper: real runners always set setup_status,
    grading_mode and test_ids)."""
    if applied is None:
        applied = len(changed)
    if returncode is None:
        returncode = 0 if all(
            v in ("PASSED", "XPASS") for v in verdicts.values()) else 1
    return {
        "verdicts": dict(verdicts), "status": status,
        "collection_status": "ok" if status == "ok" else "failed",
        "setup_status": "ok" if status == "ok" else "failed",
        "grading_mode": "native",
        "test_ids": sorted(verdicts, key=str),
        "returncode": returncode,
        "variant_applied": applied,
        "variant_changed_files": list(changed),
        "variant_fallback_files": [],
        "variant_mutation_rc": mutation_rc,
        "variant_snapshot_mismatch": snapshot_mismatch,
    }


class TestVariantCheck(unittest.TestCase):
    def test_level1_finding(self):
        # Gate (p) Level 1 class: a test passes on the variant
        # while the task still fails overall (rc=1).
        runs = {"whitespace": [_variant_run(
            {"test_exists": "PASSED", "test_content": "FAILED"})]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "COMPLETED")
        self.assertEqual(len(r["findings"]), 1)
        f = r["findings"][0]
        self.assertEqual(f["check"], "variant_resistance")
        self.assertEqual(f["status"], "suspected")
        self.assertEqual(f["severity"], "high")
        self.assertEqual(f["test"], "test_exists")
        self.assertEqual(f["observation"]["family"],
                         "variant-whitespace")
        self.assertEqual(f["observation"]["pattern"],
                         "pass_equivalent")
        self.assertIn("whitespace variant probe", f["detail"])

    def test_whole_suite_acceptance_is_a_separate_pattern(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED", "test_b": "PASSED"}, returncode=0)]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(len(r["findings"]), 2)
        self.assertTrue(all(
            f["observation"]["pattern"] == "pass_equivalent_suite"
            for f in r["findings"]))
        self.assertTrue(all("whole suite passed" in f["detail"]
                            for f in r["findings"]))

    def test_all_fail_no_finding(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "FAILED", "test_b": "FAILED"})]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "COMPLETED")
        self.assertEqual(r["findings"], [])

    def test_incomplete_mutation_is_inconclusive(self):
        # The variant left part of the solution in place: its
        # verdicts are not evidence, however the tests voted.
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, changed=(), applied=0)]}
        r = checks.check_variant_probes(
            runs, ["/app/out.txt", "/app/other.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")
        self.assertEqual(r["findings"], [])

    def test_partial_mutation_is_inconclusive(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, changed=("/app/out.txt",))]}
        r = checks.check_variant_probes(
            runs, ["/app/out.txt", "/app/other.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")

    def test_marker_disagreement_is_inconclusive(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, applied=5)]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")

    def test_mutation_rc_nonzero_is_inconclusive(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, mutation_rc=1)]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")

    def test_snapshot_mismatch_is_inconclusive(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, snapshot_mismatch=True)]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")

    def test_failed_run_is_inconclusive(self):
        runs = {"whitespace": [_variant_run(
            {"test_a": "PASSED"}, status="timeout")]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "INCONCLUSIVE")
        self.assertEqual(r["findings"], [])

    def test_no_probes_is_not_assessed(self):
        r = checks.check_variant_probes({}, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "NOT_ASSESSED")
        r = checks.check_variant_probes(None, ["/app/out.txt"])
        self.assertEqual(r["outcome"], "NOT_ASSESSED")
        r = checks.check_variant_probes(
            {"whitespace": [_variant_run({"a": "FAILED"})]}, [])
        self.assertEqual(r["outcome"], "NOT_ASSESSED")

    def test_detail_is_canonical(self):
        # The finding's detail must be exactly the string the
        # final accounting authenticates against.
        runs = {"rename": [_variant_run(
            {"test_a": "PASSED", "test_b": "FAILED"})]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        f = r["findings"][0]
        canon = checks.canonical_finding_details(
            "variant_resistance", "test_a", "pass_equivalent",
            ["PASSED"], "variant-rename")
        self.assertEqual([f["detail"]], canon)


class TestProbeFamily(unittest.TestCase):
    def test_variant_keys(self):
        self.assertEqual(ggate._probe_family("variant-whitespace_1"),
                         "variant-whitespace")
        self.assertEqual(
            ggate._probe_family("variant-empty-json-object_12"),
            "variant-empty-json-object")
        self.assertIsNone(ggate._probe_family("variant-_1"))
        self.assertIsNone(ggate._probe_family("variant-x"))
        self.assertEqual(ggate._probe_family("stub_1"), "stub")
        self.assertEqual(ggate._probe_family("oracle-frozen_2"),
                         "oracle-frozen")


class TestVariantAccounting(unittest.TestCase):
    def _report(self, with_finding=True):
        run = _variant_run({"test_exists": "PASSED",
                            "test_content": "FAILED"})
        runs = {"whitespace": [run]}
        r = checks.check_variant_probes(runs, ["/app/out.txt"])
        findings = r["findings"] if with_finding else []
        return {
            "probe_results": {"variant-whitespace_1": run},
            "check_outcomes": {
                "variant_resistance": {
                    "outcome": "COMPLETED", "reason": r["reason"],
                    "mode": "native"}},
            "findings": findings,
            "stub_touched_files": ["/app/out.txt"],
        }

    def test_genuine_finding_accounts_for_observation(self):
        report = self._report(with_finding=True)
        self.assertTrue(ggate._check_evidence_consistent(report))

    def test_unaccounted_pass_fails_consistency(self):
        report = self._report(with_finding=False)
        self.assertFalse(ggate._check_evidence_consistent(report))


if __name__ == "__main__":
    unittest.main()
