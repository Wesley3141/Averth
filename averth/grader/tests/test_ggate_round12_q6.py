"""Gate 1 round-12 Q6 regressions (GPT round 12, 2026-11-16): the
P0-3 dangling-symlink false equivalence and the P0-2
collection-aware equivalence (pytest.ini python_files /
norecursedirs, and the collect_set_fn layer-2 path).

Run: python3 -m pytest averth/grader/tests/test_ggate_round12_q6.py
(from grader-gate-cli/). The coordinator merges these into
test_ggate.py at the end of wave 12.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from averth.grader import runner


def _collect_fake(**by_basename):
    """Fake pytest-collection oracle for
    runner.pytest_command_equivalence (same shape as
    test_ggate._collect_fake): collect_fn(rel) -> True/False/None.
    Files listed by basename return that value; every other file
    returns True."""
    def fake(rel):
        name = Path(str(rel)).name.split("::")[0]
        return by_basename.get(name, True)
    return fake


def _collect_set_fake(mapping, none_for=()):
    """Fake collected-node-id oracle for the collect_set_fn path:
    collect_set_fn(target_arg) -> set of node ids | None, where
    target_arg is "/tests" or "/tests/<rel>". Targets listed in
    none_for return None (uncollectable, fail closed); any other
    target returns the mapped set (empty when unmapped)."""
    def fake(target_arg):
        if target_arg in none_for:
            return None
        return set(mapping.get(target_arg, set()))
    return fake


class TestGate1Round12Q6DanglingSymlink(unittest.TestCase):
    """P0-3: a dangling symlink matching pytest's default naming
    must be equivalent=False (real pytest exits 4), and every
    explicit target must be validated to exist and resolve BEFORE
    inventory membership is consulted. Mirrors GPT's
    independent_q6_extra.py; the controls in that script are
    re-asserted here so a regression in any of them fails."""

    def test_dangling_default_named_symlink_is_not_equivalent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            for name in ("test_main.py", "test_other.py"):
                (root / "tests" / name).write_text(
                    f"def test_{name[5:-3]}():\n    assert True\n")
            # Baseline: equivalent.
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])
            # The dangling symlink is listed by os.walk but must
            # NOT be in the inventory (it does not resolve).
            (root / "tests" / "test_broken.py").symlink_to(
                "no_such_target.py")
            self.assertNotIn(
                "test_broken.py",
                runner._pytest_test_inventory(str(root)))
            self.assertEqual(
                runner._pytest_test_inventory(str(root)),
                ["test_main.py", "test_other.py"])
            # The real recorded command fails before grading.
            rc = subprocess.run(
                [sys.executable, "-m", "pytest",
                 str(root / "tests" / "test_main.py"),
                 str(root / "tests" / "test_other.py"),
                 str(root / "tests" / "test_broken.py"),
                 "-q", "-p", "no:cacheprovider"],
                capture_output=True, timeout=60).returncode
            self.assertEqual(rc, 4)
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/test_broken.py", str(root))["equivalent"])
            # Dangling nonstandard symlink: still False.
            (root / "tests" / "test_broken.py").unlink()
            (root / "tests" / "custom_broken.py").symlink_to(
                "no_such_target.py")
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_broken.py", str(root))["equivalent"])
            (root / "tests" / "custom_broken.py").unlink()
            # Controls from GPT's script: an EXISTING data file is
            # provably empty (True); an EXISTING zero-test file is
            # True with a collector proving it collects nothing,
            # False without one.
            (root / "tests" / "fixture.txt").write_text("hello")
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/fixture.txt", str(root))["equivalent"])
            (root / "tests" / "custom_zero.py").write_text("VALUE = 1\n")
            collect = _collect_fake(**{"custom_zero.py": False})
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_zero.py", str(root),
                collect_fn=collect)["equivalent"])
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_zero.py", str(root))["equivalent"])

    def test_dangling_symlink_to_directory_is_not_equivalent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests" / "test_main.py").write_text(
                "def test_ok():\n    assert True\n")
            (root / "tests" / "unit").mkdir()
            (root / "tests" / "unit" / "test_one.py").write_text(
                "def test_one():\n    assert True\n")
            # A dangling symlink to a directory fails os.path.isdir
            # (it does not resolve) and is not equivalent.
            (root / "tests" / "broken_dir").symlink_to(
                "no_such_dir", target_is_directory=True)
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/broken_dir",
                str(root))["equivalent"])
            # Control: a symlink to a REAL directory still grades
            # the files under it.
            (root / "tests" / "broken_dir").unlink()
            (root / "tests" / "unit_link").symlink_to(
                "unit", target_is_directory=True)
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/unit_link",
                str(root))["equivalent"])
            # ... because the inventory lists the files under their
            # real path (unit/test_one.py), not the link: the link
            # target selects nothing the inventory knows. The
            # whole-directory run stays equivalent.
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR -v", str(root))["equivalent"])


class TestGate1Round12Q6PytestConfig(unittest.TestCase):
    """P0-2 layer 1: the file-level inventory is config-aware —
    python_files and norecursedirs from pytest.ini /
    pyproject.toml / tox.ini / setup.cfg. Mirrors GPT's
    independent_q6_pytest_config.py."""

    def _config_fixture(self, root):
        (root / "tests").mkdir()
        for name in ("test_main.py", "test_other.py"):
            (root / "tests" / name).write_text(
                "def test_ok():\n    assert True\n")
        (root / "tests" / "custom_check.py").write_text(
            "def test_extra():\n    assert False\n")

    def test_pytest_ini_python_files_case_is_not_equivalent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "tests" / "pytest.ini").write_text(
                "[pytest]\npython_files = test_*.py custom_*.py\n")
            # The recorded two-file command passes; the
            # whole-directory run collects the extra custom test
            # and fails — so they are not equivalent.
            recorded = subprocess.run(
                [sys.executable, "-m", "pytest",
                 str(root / "tests" / "test_main.py"),
                 str(root / "tests" / "test_other.py"),
                 "-q", "-p", "no:cacheprovider"],
                cwd=td, capture_output=True, timeout=60)
            self.assertEqual(recorded.returncode, 0)
            whole = subprocess.run(
                [sys.executable, "-m", "pytest", str(root / "tests"),
                 "-q", "-p", "no:cacheprovider"],
                cwd=td, capture_output=True, timeout=60)
            self.assertEqual(whole.returncode, 1)
            self.assertIn(
                "tests/custom_check.py::test_extra",
                whole.stdout.decode() + whole.stderr.decode())
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])
            # Inventory now includes the custom file.
            self.assertEqual(
                runner._pytest_test_inventory(str(root)),
                ["custom_check.py", "test_main.py", "test_other.py"])

    def test_pytest_ini_python_files_covered_command_is_equivalent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "tests" / "pytest.ini").write_text(
                "[pytest]\npython_files = test_*.py custom_*.py\n")
            # Naming every configured file is equivalent — the
            # custom file is in the inventory now, so no
            # collect_fn is needed for it.
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_check.py", str(root))["equivalent"])

    def test_pyproject_toml_python_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "tests" / "pyproject.toml").write_text(
                "[tool.pytest.ini_options]\n"
                'python_files = ["test_*.py", "custom_*.py"]\n')
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_check.py", str(root))["equivalent"])

    def test_setup_cfg_python_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "tests" / "setup.cfg").write_text(
                "[tool:pytest]\npython_files = test_*.py custom_*.py\n")
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])

    def test_config_in_task_root_is_honoured(self):
        # Config search walks up from tests/ to the task root.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "pytest.ini").write_text(
                "[pytest]\npython_files = test_*.py custom_*.py\n")
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])

    def test_tests_config_beats_task_root_config(self):
        # tests/ is searched first: its pytest.ini wins over a
        # task-root pyproject.toml defining broader patterns.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._config_fixture(root)
            (root / "tests" / "pytest.ini").write_text(
                "[pytest]\npython_files = test_*.py\n")
            (root / "pyproject.toml").write_text(
                "[tool.pytest.ini_options]\n"
                'python_files = ["test_*.py", "custom_*.py"]\n')
            # custom_check.py is outside the winning inventory, so
            # the two-file command is equivalent: if the task-root
            # pyproject.toml had won instead, the inventory would
            # include custom_check.py and the command would be
            # non-equivalent.
            self.assertEqual(
                runner._pytest_test_inventory(str(root)),
                ["test_main.py", "test_other.py"])
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py",
                str(root))["equivalent"])
            collect = _collect_fake(**{"custom_check.py": False})
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_main.py $TEST_DIR/test_other.py "
                "$TEST_DIR/custom_check.py", str(root),
                collect_fn=collect)["equivalent"])

    def test_norecursedirs_honoured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests" / "skipme").mkdir(parents=True)
            (root / "tests" / "test_a.py").write_text(
                "def test_a():\n    assert True\n")
            (root / "tests" / "skipme" / "test_b.py").write_text(
                "def test_b():\n    assert True\n")
            # No config: the subdir file is collected, so naming
            # only the top file is non-equivalent.
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py", str(root))["equivalent"])
            # Configured norecursedirs REPLACES the defaults: the
            # subdir is pruned, so the top-file command is
            # equivalent.
            (root / "tests" / "pytest.ini").write_text(
                "[pytest]\nnorecursedirs = skipme\n")
            self.assertEqual(
                runner._pytest_test_inventory(str(root)), ["test_a.py"])
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py", str(root))["equivalent"])

    def test_default_norecursedirs_prune_venv(self):
        # Unconfigured: pytest's default norecursedirs prune a
        # venv/ directory under tests/.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests" / "venv").mkdir(parents=True)
            (root / "tests" / "test_a.py").write_text(
                "def test_a():\n    assert True\n")
            (root / "tests" / "venv" / "test_b.py").write_text(
                "def test_b():\n    assert True\n")
            self.assertEqual(
                runner._pytest_test_inventory(str(root)), ["test_a.py"])
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py", str(root))["equivalent"])


class TestGate1Round12Q6CollectSetFn(unittest.TestCase):
    """P0-2 layer 2: the collect_set_fn path compares real
    collected node-id sets (recorded union vs whole-directory)."""

    def _two_file_fixture(self, root):
        (root / "tests").mkdir()
        (root / "tests" / "test_a.py").write_text(
            "def test_a():\n    assert True\n")
        (root / "tests" / "test_b.py").write_text(
            "def test_b():\n    assert True\n")

    def _mapping(self):
        return {
            "/tests": {"tests/test_a.py::test_a",
                       "tests/test_b.py::test_b"},
            "/tests/test_a.py": {"tests/test_a.py::test_a"},
            "/tests/test_b.py": {"tests/test_b.py::test_b"},
        }

    def test_equal_sets_is_equivalent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)
            eq = runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root),
                collect_set_fn=_collect_set_fake(self._mapping()))
            self.assertTrue(eq["equivalent"])

    def test_differing_sets_is_not_equivalent_with_diff(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)
            mapping = self._mapping()
            mapping["/tests"] = mapping["/tests"] | {
                "tests/test_b.py::test_extra"}
            eq = runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root),
                collect_set_fn=_collect_set_fake(mapping))
            self.assertFalse(eq["equivalent"])
            self.assertIn("test_extra", eq["reason"])

    def test_none_side_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)
            # Whole-directory collection unprovable.
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root),
                collect_set_fn=_collect_set_fake(
                    self._mapping(), none_for=("/tests",)))["equivalent"])
            # One recorded target unprovable.
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root),
                collect_set_fn=_collect_set_fake(
                    self._mapping(),
                    none_for=("/tests/test_b.py",)))["equivalent"])

    def test_collect_set_fn_exceptions_and_bad_returns_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)

            def raising(_target):
                raise RuntimeError("boom")

            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root), collect_set_fn=raising)["equivalent"])

            def list_return(_target):
                return ["tests/test_a.py::test_a"]

            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py",
                str(root), collect_set_fn=list_return)["equivalent"])

    def test_duplicate_subset_and_node_id_rejected_before_set_compare(self):
        # Even with a collect_set_fn that would report equal sets,
        # duplicate/subset targets and node ids stay non-equivalent.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)
            fake = _collect_set_fake(self._mapping())
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR $TEST_DIR/test_a.py", str(root),
                collect_set_fn=fake)["equivalent"])
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py::test_a", str(root),
                collect_set_fn=fake)["equivalent"])
            # And an unreproduced option still blocks an
            # otherwise equal set comparison.
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py -k foo",
                str(root), collect_set_fn=fake)["equivalent"])
            # While the whole-directory command with equal sets is
            # equivalent through the set path too.
            self.assertTrue(runner.pytest_command_equivalence(
                "pytest $TEST_DIR -v", str(root),
                collect_set_fn=fake)["equivalent"])

    def test_collect_set_fn_still_validates_targets_exist(self):
        # P0-3 applies on the set path as well: a dangling
        # symlink target fails before any set comparison, even
        # when the fake would report equal sets.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._two_file_fixture(root)
            (root / "tests" / "test_broken.py").symlink_to(
                "no_such_target.py")
            mapping = self._mapping()
            mapping["/tests/test_broken.py"] = set()
            self.assertFalse(runner.pytest_command_equivalence(
                "pytest $TEST_DIR/test_a.py $TEST_DIR/test_b.py "
                "$TEST_DIR/test_broken.py", str(root),
                collect_set_fn=_collect_set_fake(mapping))["equivalent"])


if __name__ == "__main__":
    unittest.main()
