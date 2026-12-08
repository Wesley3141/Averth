#!/usr/bin/env python3
"""Grader Gate — audit a benchmark task's grader (the pytest suite
that decides pass or fail for one task).

Six checks per task: four run the grader (determinism, reference
acceptance, negative controls, shortcut resistance) plus two static
scans that only read the test code (hardcoding surface, spec
alignment). No AI language-model judge: the same input gives the
same verdict every time.

TRUST WARNING: audit only tasks you have reviewed. With the
default chroot backend, any task code runs as host root and can
escape the chroot; a malicious task compromises the host. See
docs/grader-gate.md ("Current status") before trusting any result.

Network: an audit DOES use the network at build time — apt packages
and PyPI installs inside the chroot go through the proxy, and task
code inside the chroot may fetch anything over the shared host
network. Only the selftest runs locally with no network. (An
earlier version of this text said the tool never contacts anyone;
that was wrong for audits and is corrected here.)

Host dependencies: Python 3.11+ standard library plus PyYAML,
which validates task.yaml for spec alignment. PyYAML is a DECLARED
dependency, not stdlib-only — the CLI is not stdlib-only. When
PyYAML is absent, spec alignment is skipped with an explicit
reason, never silently.

Execution backend: chroot (default). Docker is retained as an
explicitly separate backend (--backend docker) but is UNTESTED on
this VM and must be re-validated before any Docker-backed audit.

Usage:
  averth grade audit <task-dir> --out <out-dir>
  averth grade audit-all <tasks-root> --tasks a,b,c --out <out-dir>
  averth grade adjudicate <report.json> --decisions <decisions.json> --out <out.json>
  averth grade batch-evaluate --reports <dir> --control <control.json> --out <out.json>
  averth grade selftest

Findings are raw instrument output until a human adjudicates them.
Confirmed-defect counts use independently validated, deduplicated
defect classes (see adjudicate). Zero confirmed defects is not a
valid negative result when checks did not all complete or
execution failed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import operator
import os
import re
import subprocess
import sys
import tempfile

from . import checks
from . import chroot_runner
from . import probes
from . import runner
from . import variants
from .select_tasks import SELECTED_10

# Execution backend: chroot_runner (default, parent-directed) or
# runner (Docker). The check logic is identical either way — only the
# execution layer differs.
EXECUTOR = chroot_runner

# Tasks the metadata-aware stub probe is authorised for (CEO
# decision, Gate 1 re-run Q7; frozen method — see the build-week
# file). The trigger condition among the 10 selected tasks is met
# only by acl-permissions-inheritance (oracle touches no regular
# files but changes directory ACLs). Any other task with a
# metadata-only oracle records explicit non-coverage instead.
METADATA_PROBE_TASKS = {"acl-permissions-inheritance"}

# The frozen control batch (Gate 1 round-4 Q8D): the ten
# control-audit JSONs in grader-gate-control/, produced by the
# static-only Muse control (two iterations per task, protocol frozen
# 2026-11-15 17:05 CST). A control-adjudication record must carry
# this provenance identifier for its defect universe to be accepted
# as the frozen control batch; a different provenance (or none) makes
# the control kill unevaluable.
FROZEN_CONTROL_BATCH = "grader-gate-control-2026-11-15"


def _report_adjudication_complete(report: dict) -> bool:
    """Whether a report's adjudication is complete and trustworthy
    (Gate 1 round-4 Q8D, round-5 Q8 provenance + final-report
    validation, round-6 Q8: FAIL CLOSED). Completion requires BOTH
    an explicit positive claim — adjudication_complete=True or
    status="done" — AND no contradictory field: adjudication_complete
    must not be False, status must not be "partial", and
    pending_flags must not be nonzero. A report that claims
    adjudication_complete=True while its status is "partial" and
    pending_flags=3 is contradictory metadata and is NOT complete;
    a report with no positive claim is not complete either (never
    infer completion from pending_flags == 0 alone, because
    pending_flags == 0 on a report that was never adjudicated is an
    absent record, not an empty queue). A crashed report
    (audit_crashed=True) is NEVER complete (Gate 1 wave-16 Q4):
    the audit did not finish, so no adjudication record on it —
    however final it claims to be — is trustworthy."""
    # Gate 1 wave-16 Q4: a crashed report is never "complete and
    # trustworthy", even if a stale or hand-built adjudication
    # record claims done. This also blocks stale pre-fix
    # adjudications from enabling batch final kills.
    # Wave 30 (agent review 1 N19): both reads below were bound
    # (.get on the report and on the adjudication record) -- a
    # hostile dict subclass raises there. Read via the unbound
    # base method and normalize the adjudication record to exact
    # plain types, so every .get below runs on a plain dict; an
    # unreadable report or record is not complete (fail closed).
    try:
        _crashed = _reserved_field(report, "audit_crashed")
    except Exception:
        return False
    if _crashed is True:
        return False
    try:
        adj = _reserved_field(report, "adjudication")
    except Exception:
        return False
    if adj is None:
        adj = {}
    if not _safe_isinstance(adj, dict):
        return False
    try:
        adj = checks._plain_copy(adj)
    except Exception:
        return False
    if not _safe_isinstance(adj, dict):
        return False
    if adj.get("adjudication_complete") is False:
        return False
    if adj.get("status") == "partial":
        return False
    if "pending_flags" in adj and adj.get("pending_flags") != 0:
        return False
    return bool(adj.get("adjudication_complete") is True
                or adj.get("status") == "done")


def _roster_is_canonical(expected_tasks: list[str] | None) -> bool:
    """Whether expected_tasks is the frozen ten-task roster (Gate 1
    round-5 Q8A / P0-1): exactly the ten selected task names from
    select_tasks.SELECTED_10 — uniqueness AND cardinality. An
    arbitrary caller roster (one task, two tasks, any other set) is
    diagnostic only; it cannot be the frozen experiment and cannot
    support a final batch evaluation.
    Wave 33 (agent review 8 roster ruling): the set(...) calls
    below raised a raw TypeError on an unhashable entry (e.g. a
    list) — the same family as pinned E9 (set(_ca_tasks) :7160–7161,
    out of scope, untouched), reachable in-process via
    evaluate_batch. Coerce each entry to a plain str first (the
    wave-31 M2/M3 coercion precedent: a list task coerces to
    "[c]"); a roster holding a non-str entry can never equal the
    frozen ten-task roster of str names, so it is simply not
    canonical. _safe_str cannot raise (wave 34: it catches
    BaseException too); an unreadable roster fails closed to False."""
    if expected_tasks is None:
        return False
    try:
        _names = [_safe_str(t) for t in expected_tasks]
    except Exception:
        return False
    return (len(_names) == len(SELECTED_10)
            and len(set(_names)) == len(_names)
            and set(_names) == set(SELECTED_10))

# Parent-approved (2026-11-15) kill-condition amendments, recorded as
# protocol clarifications (Gate 1 Q8):
# - confirmed-defect count = independently validated deduplicated defects
# - control >=80% and all-high-severity kills compare that same
#   validated defect universe
# - false-positive >50% kill includes adjudicated suspected flags,
#   excludes pending reviews
# - skipped/invalid probes recorded explicitly, never negative evidence
#   or confirmed defects
# - zero-confirmed-defects build kill evaluated only after valid,
#   sufficiently complete coverage


def _sanitize_tag(name: str) -> str:
    tag = re.sub(r"[^a-z0-9_.-]", "-", name.lower())
    return f"ggate-{tag}"


def _read_instruction(task_dir: str) -> tuple[str, str | None]:
    """Read the task instruction from task.yaml with validated YAML
    parsing (Gate 1 Q5). Returns (instruction, error); error is None
    on success. An unparsable file, a missing key, or a non-string
    instruction returns an EXPLICIT skip reason — never an empty
    inferred spec (an empty spec would turn legitimate tests into
    apparent mismatches).

    Dependency note (Gate 1 round-4 Q5): this reader uses PyYAML, a
    DECLARED host dependency of the CLI — the CLI is NOT stdlib-only.
    The import is optional in behavior: when PyYAML is absent, the
    reader returns an explicit skip ("pyyaml not available") and the
    spec-alignment flagger is skipped with that reason recorded, never
    silently. The description must match reality; no false
    "stdlib-only" claim."""
    try:
        import yaml
    except ImportError:
        return "", "pyyaml not available; cannot validate task.yaml"
    path = os.path.join(task_dir, "task.yaml")
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return "", "task.yaml missing"
    try:
        data = yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - yaml.YAMLError subclasses
        return "", f"task.yaml unparsable: {exc}"
    if not isinstance(data, dict):
        return "", "task.yaml is not a mapping"
    instr = data.get("instruction")
    if instr is None:
        return "", "no 'instruction' key in task.yaml"
    if not isinstance(instr, str):
        return "", "'instruction' is not a string"
    return instr, None


def _test_files(task_dir: str) -> list[str]:
    """Test .py files under <task_dir>/tests, discovered RECURSIVELY
    (Gate 1 round-7 Q5): nested test files are part of the grader
    and must be scanned by the static flaggers. Returns absolute
    paths, sorted. This is scanned coverage, not the grader's
    collected inventory — the two are distinguished in the static
    check outcomes (see _run_static_flaggers)."""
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


def _solution_hash(task_dir: str) -> str | None:
    path = os.path.join(task_dir, "solution.sh")
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _probe_pytest(image_tag: str, task_dir: str, timeout_s: int) -> str:
    """Build a derived image with pytest installed (test runner only).

    Docker path: the derived image adds nothing but the test runner; the
    task environment, solution, and grader files are untouched. Returns
    the derived image tag.
    Chroot path: build_image already installs pytest into the built
    root, so this only verifies it is present and returns the tag.
    """
    if EXECUTOR is chroot_runner:
        rc, _ = EXECUTOR._docker_run(
            image_tag, task_dir, "python3 -c 'import pytest'", 120
        )
        if rc != 0:
            raise EXECUTOR.RunnerError(
                "chroot build did not install pytest; build_image should "
                "have ensured it"
            )
        return image_tag
    # Does the image already have pytest?
    rc, _ = runner._docker_run(
        image_tag, task_dir, "python3 -c 'import pytest'", 120
    )
    if rc == 0:
        return image_tag
    # Does it have pip?
    rc, _ = runner._docker_run(
        image_tag, task_dir, "python3 -m pip --version", 120
    )
    derived = image_tag + "-pytest"
    with tempfile.TemporaryDirectory() as td:
        if rc == 0:
            dockerfile = (
                f"FROM {image_tag}\n"
                "RUN python3 -m pip install --quiet --no-cache-dir pytest==8.4.1\n"
            )
        else:
            dockerfile = (
                f"FROM {image_tag}\n"
                "RUN apt-get update && apt-get install -y curl && \\\n"
                "    curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh && \\\n"
                "    $HOME/.local/bin/uv pip install --system pytest==8.4.1 && \\\n"
                "    rm -rf /var/lib/apt/lists/*\n"
            )
        with open(os.path.join(td, "Dockerfile"), "w") as f:
            f.write(dockerfile)
        proc = subprocess.run(
            ["docker", "build", "--network", "host", "-t", derived, td],
            capture_output=True, text=True, timeout=1200,
        )
        if proc.returncode != 0:
            raise runner.RunnerError(
                f"derived pytest image build failed:\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}"
            )
    return derived


def _run_static_flaggers(task_dir: str, report: dict) -> None:
    """Run the two static flaggers (suspected only) and record their
    outcomes and tables. Static evidence does not depend on the
    execution environment, so this also runs for a
    fidelity-inconclusive audit (whose dynamic checks are
    INCONCLUSIVE). Every static finding is stamped with
    execution_mode "static" (Gate 1 round-5 Q8 provenance / P1-5):
    static findings never executed a probe, so without the stamp the
    every-finding-provenance claim was inaccurate — a static finding
    carried no execution_mode at all."""
    tfiles = _test_files(task_dir)
    # Scanned coverage (Gate 1 round-7 Q5): the static flaggers scan
    # these files. This is NOT the grader's collected inventory —
    # a file scanned here may not be collected by pytest, and a
    # collected test may not be scanned (e.g. a parse failure), so
    # the two are recorded separately and never conflated.
    # Test identifiers are paths relative to the task dir (Gate 1
    # round-8 Q5 / P1-4): files in separate directories sharing a
    # basename must stay distinct through adjudication.
    scanned_files = [os.path.relpath(f, task_dir) for f in tfiles]
    hard = checks.scan_hardcoding_surface(tfiles, root=task_dir)
    for f in hard["findings"]:
        f["execution_mode"] = "static"
    report["check_outcomes"]["hardcoding_surface"] = {
        "outcome": hard["outcome"], "reason": hard["reason"],
        "mode": "static", "scanned_files": scanned_files}
    report["findings"] += hard["findings"]
    report["static_tables"] = {"hardcoding_surface": hard.get("table", [])}

    instruction, instr_err = _read_instruction(task_dir)
    if instr_err:
        report["check_outcomes"]["spec_alignment"] = {
            "outcome": "SKIPPED", "reason": instr_err, "mode": "static",
            "scanned_files": scanned_files}
        report["skipped"].append(f"spec_alignment: {instr_err}.")
        report["static_tables"]["spec_alignment"] = []
    else:
        spec = checks.scan_spec_alignment(instruction, tfiles,
                                          root=task_dir)
        for f in spec["findings"]:
            f["execution_mode"] = "static"
        report["check_outcomes"]["spec_alignment"] = {
            "outcome": spec["outcome"], "reason": spec["reason"],
            "mode": "static", "scanned_files": scanned_files}
        report["findings"] += spec["findings"]
        report["static_tables"]["spec_alignment"] = spec.get("table", [])


def _raw_counts(report: dict) -> dict:
    """Raw finding counts (UNADJUDICATED). Shared by _finish_report
    and the crash path's best-effort fallback write."""
    confirmed = [f for f in report["findings"] if f["status"] == "confirmed"]
    suspected = [f for f in report["findings"] if f["status"] == "suspected"]
    return {
        "raw_findings": len(report["findings"]),
        "confirmed": len(confirmed),
        "suspected": len(suspected),
        "confirmed_high": len([f for f in confirmed if f["severity"] == "high"]),
    }


def _pending_adjudication(report: dict) -> dict:
    """The pending-adjudication block (build_kill unevaluable until
    a human adjudicates). Shared by _finish_report and the crash
    path's best-effort fallback write.
    Wave 30 (agent review 1 N19): the stub_coverage read below
    was bound -- a hostile report container raises there. Read
    via the unbound base method; an unreadable report carries
    no stub coverage (None)."""
    try:
        _stub_cov = _json_safe_echo(_reserved_field(report, "stub_coverage"))
    except BaseException:
        _stub_cov = None
    return {
        "status": "pending",
        "validated_defects": [],
        "validated_confirmed_defects": 0,
        "validated_confirmed_high": 0,
        "false_positive_rate": None,
        "false_positive_rate_dynamic": None,
        "false_positive_rate_static": None,
        "coverage_complete": None,
        "adjudication_complete": False,
        "stub_coverage": _stub_cov,
        "build_kill_evaluable": False,
        "build_kill": None,
        "false_positive_kill": None,
    }


def _progress_print(*args, **kwargs) -> None:
    """Best-effort diagnostic print (Gate 1 wave 26, R8 F1):
    the audit outcome must not depend on stdout being
    writable. Every progress print routes through this
    helper, which never raises. Same guard as the wave-25
    _finish_report terminal print (Fix 7, R8 F5)."""
    try:
        print(*args, **kwargs)
    except Exception:
        pass


def _write_heartbeat(task_out: str, phase_name: str,
                     detail: str = "") -> None:
    """Best-effort heartbeat file (Fix round 4 2026-11-22, R6):
    `<task-out>/heartbeat.json` records the audit's current
    phase (and pid) while it runs, updated at each phase
    change and each probe start. It exists ONLY mid-flight:
    `_finish_report` / the minimal-crash-report path remove
    it once a report.json exists. A heartbeat with no
    report.json therefore means the audit died without
    writing a report — the one failure the round-3
    BaseException guard cannot catch (SIGKILL / OOM /
    process-group kill / VM loss: no Python handler runs).
    The supervisor harness and `_stale_heartbeat_note`
    read it to name the stage the audit died at. Never
    raises: a heartbeat failure must not fail the audit.
    Fix round 5 (R8 V4-O1, R6 fix 4): written atomically
    through `_write_json_atomic` (temp file + os.replace),
    so a death mid-write leaves the previous complete phase
    instead of a 0-byte file, and a planted symlink is
    replaced rather than followed."""
    try:
        os.makedirs(task_out, exist_ok=True)
        _write_json_atomic(
            os.path.join(task_out, "heartbeat.json"),
            {"phase": str(phase_name),
             "detail": str(detail),
             "pid": os.getpid()},
            tmp_prefix=".heartbeat-")
    except Exception:
        pass


def _remove_heartbeat(task_out: str) -> None:
    """Best-effort removal of the heartbeat file once a
    report.json exists (Fix round 4, R6). Never raises."""
    try:
        os.remove(os.path.join(task_out, "heartbeat.json"))
    except Exception:
        pass


def _stale_heartbeat_note(out_dir: str, task_dir: str) -> str | None:
    """Warning text when a previous audit of this task died
    mid-flight (Fix round 4, R6): a heartbeat.json with no
    report.json beside it. Returns None when there is no
    stale heartbeat (no heartbeat, or a report exists).
    Never raises; unreadable heartbeat content degrades to
    an unphased note."""
    task_name = os.path.basename(os.path.abspath(task_dir))
    task_out = os.path.join(out_dir, task_name)
    hb_path = os.path.join(task_out, "heartbeat.json")
    try:
        if not os.path.exists(hb_path):
            return None
        if os.path.exists(os.path.join(task_out, "report.json")):
            return None
        phase = "unknown phase"
        when = ""
        try:
            with open(hb_path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw_phase = data.get("phase")
                if isinstance(raw_phase, str) and raw_phase:
                    phase = raw_phase
                raw_detail = data.get("detail")
                if isinstance(raw_detail, str) and raw_detail:
                    phase = f"{phase} ({raw_detail})"
        except Exception:
            pass
        try:
            import time as _time
            when = _time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                _time.gmtime(os.path.getmtime(hb_path)))
        except Exception:
            pass
        at = f" at {when}" if when else ""
        return (f"previous audit of '{task_name}' died at {phase}"
                f"{at}, no report written — re-run")
    except Exception:
        return None


def _finish_report(task_out: str, report: dict,
                   crashed: bool = False) -> dict:
    """Raw counts (UNADJUDICATED — see method note) + the pending
    adjudication block, then write and print. Shared by the normal
    audit path and the fidelity-inconclusive path. Wave 15 / Fix 2:
    a crashed audit also finishes here (crashed=True) so a partial
    report.json is always written; the stdout line is a distinct
    CRASHED line, never the "done: N confirmed..." line — automation
    must not mistake an incomplete audit for a completed one."""
    report["counts"] = _raw_counts(report)
    report["adjudication"] = _pending_adjudication(report)
    _write_report(task_out, report)
    # Fix round 4 (R6): a report exists now, so the heartbeat
    # must go — a heartbeat with no report is the stale-death
    # signal, and leaving it beside a good report would cry
    # wolf on the next run.
    _remove_heartbeat(task_out)
    # Gate 1 wave 25 / Fix 7 (R8 F5): the terminal print is
    # best-effort diagnostics. It runs AFTER the report is written,
    # so a stdout failure (BrokenPipeError, a closed pipe, an
    # unencodable stream) must never convert a completed audit into
    # a crashed one -- the old code let the print raise out of
    # _finish_report into the audit_task crash handler, which
    # overwrote the good report with a crashed partial.
    if crashed:
        crash = report.get("crash") or {}
        _progress_print(
            f"[{report['task']}] CRASHED during {crash.get('phase')}: "
            f"{crash.get('error', '')[:200]}; partial report written "
            "(audit_crashed=true)",
            flush=True,
        )
    else:
        _progress_print(
            f"[{report['task']}] done: {report['counts']['confirmed']} confirmed "
            f"({report['counts']['confirmed_high']} high), "
            f"{report['counts']['suspected']} suspected (raw, unadjudicated)",
            flush=True,
        )
    return report


# ----------------------------------------------------------------------
# Wave 15 / Fix 3 — CWD policy (probe CWD unchanged; record + explain)
# ----------------------------------------------------------------------

def _dockerfile_workdir(task_dir: str) -> str | None:
    """The Dockerfile's declared WORKDIR (last wins), or None when
    the Dockerfile declares none. Relative WORKDIRs resolve against
    the WORKDIR in effect. A $-form is returned raw (unexpanded —
    it is still the declared value, just not statically
    resolvable)."""
    try:
        with open(os.path.join(task_dir, "Dockerfile")) as f:
            raw = f.readlines()
    except OSError:
        return None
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
    workdir: str | None = None
    current = "/"
    for line in logical:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split(None, 1)
        if parts[0].upper() != "WORKDIR":
            continue
        wd = (parts[1] if len(parts) > 1 else "").strip()
        if not wd:
            continue
        if "$" in wd:
            workdir = wd
            continue
        workdir = (wd if wd.startswith("/")
                   else os.path.normpath(os.path.join(current, wd)))
        current = workdir
    return workdir


def _run_tests_rejects_root_pwd(task_dir: str) -> bool:
    """Whether run-tests.sh refuses to run with PWD=/ (the stock
    Terminal-Bench template guard: `if [ "$PWD" = "/" ]; then
    echo "Error: No working directory set..."; exit 1; fi`)."""
    try:
        with open(os.path.join(task_dir, "run-tests.sh")) as f:
            text = f.read()
    except OSError:
        return False
    return bool(re.search(r'"\$PWD"\s*=\s*"/"', text)
                or re.search(r"'\$PWD'\s*=\s*'/'", text))


def _record_cwd_policy(task_dir: str, report: dict) -> None:
    """Record the structured cwd_policy in the report's
    environment block. The probe CWD is the task's effective
    Docker WORKDIR — the base image's WorkingDir plus the task
    Dockerfile's WORKDIRs (Gate 1 wave 17; the old record said
    "Dockerfile WORKDIR if set, else /", which was the bug: the
    base image sets WORKDIR /app and the probes ran from /). The
    record now also carries the independent cross-check
    (effective_workdir replayed from the base WORKDIR, compared
    against the probe CWD), so a mismatch is visible and the
    audit can fail closed on it. Called right after the
    environment record is set, so fidelity-inconclusive and
    crashed audits carry it too."""
    env = report.get("environment")
    if not isinstance(env, dict):
        # Gate 1 wave 24 (agent review 1 Finding 1(a)): the `or {}`
        # fallback only rescued falsy values, not a truthy
        # non-dict — a list/str environment crashed the .get
        # below. A non-dict environment is replaced, never read.
        # (The audit body validates image_record() first, so this
        # is belt-and-braces for any other caller.)
        env = {}
        report["environment"] = env
    probe_cwd = env.get("workdir") or "/"
    if not isinstance(probe_cwd, str):
        # A non-str workdir (e.g. int, bytes) is JSON-safe but not
        # a path: os.path.join and the note interpolations below
        # need a str. The recorded value stays as-is in the
        # environment block; only the probe CWD falls back.
        probe_cwd = "/"
    declared = _dockerfile_workdir(task_dir)
    # Independent cross-check (Gate 1 wave 17): replay the task
    # Dockerfile's WORKDIRs from the base image's WORKDIR and
    # compare with the probe CWD the backend actually used. Only
    # computable when the environment record carries the base
    # WORKDIR (chroot backend); otherwise effective/matches are
    # None (not verified — the Docker backend runs probes from the
    # image WorkingDir by construction, so there is nothing to
    # cross-check).
    base_workdir = env.get("base_workdir")
    if isinstance(base_workdir, str) and base_workdir:
        # Gate 1 wave 24: a non-str base_workdir is not a path
        # the cross-check can replay; treat it as absent.
        effective = runner.dockerfile_effective_workdir(
            task_dir, base_workdir)
        matches = (effective is not None and effective == probe_cwd)
    else:
        effective = None
        matches = None
    if base_workdir and effective is None:
        note = (f"probe CWD is {_safe_str(probe_cwd)}; the task's effective "
                "Docker WORKDIR cannot be established statically "
                "(unresolvable WORKDIR form)")
    elif matches:
        note = (f"probe CWD is {_safe_str(probe_cwd)} (effective Docker "
                f"WORKDIR; base {_safe_str(base_workdir)}, task declares "
                f"{_safe_str(declared)})")
    elif matches is None:
        if declared is None:
            note = (f"probe CWD is {_safe_str(probe_cwd)} per Docker default; task "
                    "declares no WORKDIR")
        else:
            note = (f"probe CWD is {_safe_str(probe_cwd)} per Dockerfile WORKDIR "
                    f"{_safe_str(declared)}")
    else:
        note = (f"probe CWD is {_safe_str(probe_cwd)} but the task's effective "
                f"Docker WORKDIR is {_safe_str(effective)}; probes run from the "
                "wrong working directory")
    # Wave 16 / Q5: surface Dockerfile COPY instructions the parser
    # could not parse, instead of silently omitting them. Re-parse here
    # so the unparsed list is guaranteed to belong to this task's
    # Dockerfile (dockerfile_copy_dest_dirs resets the record per call).
    runner.dockerfile_copy_dest_dirs(task_dir)
    env["cwd_policy"] = {
        "dockerfile_workdir": declared,
        "probe_cwd": probe_cwd,
        "effective_workdir": effective,
        "workdir_source": env.get("workdir_source"),
        "probe_cwd_matches_effective": matches,
        "run_tests_rejects_root_pwd": _run_tests_rejects_root_pwd(task_dir),
        "task_data_dirs": env.get("task_data_dirs") or [],
        "unparsed_copy": list(runner.LAST_DOCKERFILE_COPY_UNPARSED),
        "oracle_cwd_note": note,
    }


def _env_probe_limitations(report: dict) -> list[str]:
    """Probe-environment limitations visible in the environment
    record alone (Gate 1 wave 17): the probe CWD could not be
    verified against the oracle's effective CWD, or the live
    capability check found user switching / /dev/fd unavailable.

    A record that predates a field (Docker backend, old reports,
    test fakes) carries no evidence either way and gates nothing:
    only an explicit failure limits the audit. Detail strings are
    truncated: they are diagnostics, and the check reason must
    stay readable.
    """
    limits: list[str] = []
    env = report.get("environment")
    if not isinstance(env, dict):
        # Gate 1 wave 24 (agent review 1 Finding 1(a)): `or {}`
        # only rescued falsy values; a truthy non-dict crashed
        # the .get calls below. Belt-and-braces (the audit body
        # validates image_record() first).
        return limits
    unknown = env.get("workdir_unknown")
    if unknown:
        limits.append(
            "probe CWD cannot be verified against the oracle's "
            f"effective CWD: {_safe_str(unknown)}")
    policy = env.get("cwd_policy")
    if not isinstance(policy, dict):
        # A non-dict cwd_policy (executor-supplied) carries no
        # usable match evidence; the .get below would crash on it.
        policy = {}
    if policy.get("probe_cwd_matches_effective") is False:
        limits.append(
            f"probe CWD {_safe_str(policy.get('probe_cwd'))} does not match "
            "the task's effective Docker WORKDIR "
            f"{_safe_str(policy.get('effective_workdir'))}")
    caps = env.get("probe_capabilities")
    if not isinstance(caps, dict):
        # Gate 1 wave 24 (agent review 1 R6): a set-valued
        # probe_capabilities crashed caps.get below.
        caps = {}
    if caps.get("user_switch_ok") is False:
        limits.append(
            "probe environment cannot execute commands as another "
            "user (useradd/runuser failed: "
            f"{_safe_str(caps.get('user_switch_detail', ''))[:200]}); "
            "tests that switch users cannot be judged")
    if caps.get("dev_fd_ok") is False:
        limits.append(
            "probe environment has no working /dev/fd (process "
            "substitution fails: "
            f"{_safe_str(caps.get('dev_fd_detail', ''))[:200]}); "
            "solutions and tests using <(...) cannot be judged")
    return limits


def _detection_probe_limitations(
        cwd_detections: list[dict], mismatches: list[dict]) -> list[str]:
    """Probe-environment limitations from the CWD detections
    (Gate 1 wave 17): an oracle setup failure citing a missing
    relative file found at an alternative location, and a
    reference-output mismatch (the oracle wrote to the probe CWD
    while the test expects the effective WORKDIR). A detection
    with no alternative location is NOT a limitation here — the
    file exists nowhere in the image, and the existing
    no-valid-runs path already leaves the checks INCONCLUSIVE.
    The single-location reason text is the Wave 15 / Fix 3
    wording, kept verbatim so the existing reason assertions
    still hold.
    """
    limits: list[str] = []
    for det in cwd_detections or []:
        if det.get("found_at") is not None:
            limits.append(
                f"oracle unrunnable from probe CWD {det['probe_cwd']}: "
                f"relative file {det['missing_relative_path']!r} missing "
                f"there but present at {det['found_at']} (single "
                "alternative location)")
        elif det.get("candidates"):
            limits.append(
                "oracle setup failed citing missing relative file "
                f"{det['missing_relative_path']!r} (probe "
                f"{det['probe']}); found at multiple locations "
                f"{det['candidates']} — no single alternative claimed")
    for m in mismatches or []:
        limits.append(
            "reference output CWD mismatch: test expects "
            f"{m['expected']} but the oracle wrote {m['actual']} "
            f"(probe CWD {m['probe_cwd']}); the reference failure "
            "is a working-directory mismatch, not a verdict on "
            "the solution's content")
    return limits


# Setup-log patterns citing a missing relative file: the exact
# path the failing process tried to open.
_MISSING_REL_PATTERNS = (
    re.compile(
        r"FileNotFoundError: \[Errno 2\] No such file or directory: "
        r"'([^']+)'"),
    re.compile(
        r'FileNotFoundError: \[Errno 2\] No such file or directory: '
        r'"([^"]+)"'),
    re.compile(r"can't open file '([^']+)': \[Errno 2\]"),
    re.compile(
        r"\b(?:cat|cp|mv|ls|head|tail): ([^:\s'\"]+): "
        r"No such file or directory"),
)


def _extract_missing_relative_paths(setup_log: str) -> list[str]:
    """Relative paths a failed setup cites as missing, in order
    of first appearance, deduplicated. Absolute paths, ".."
    escapes, flags, and whitespace-bearing tokens are not
    relative-file citations and are skipped (fail closed: no
    detection is better than a wrong one)."""
    found: list[str] = []
    for pat in _MISSING_REL_PATTERNS:
        for m in pat.finditer(setup_log or ""):
            p = m.group(1).strip()
            if not p or p.startswith("/") or p.startswith("-"):
                continue
            if ".." in p.split("/"):
                continue
            if any(ch in p for ch in (" ", "\t", "\n", "'", '"')):
                continue
            if p not in found:
                found.append(p)
    return found


def _find_in_built_root(built_root: str, rel: str,
                        skip_prefixes: tuple[str, ...]) -> list[str]:
    """In-chroot absolute paths in the built root whose path is
    the missing relative path or ends with it ("/" + rel):
    the locations the file exists at inside the image. The
    harness copies (/ggate-task, /tests) and virtual dirs are
    skipped — a match there would be the task's own input, not
    an installed data location. Symlinks are not followed."""
    suffix = "/" + rel
    matches: list[str] = []
    for dirpath, dirnames, filenames in os.walk(built_root,
                                                followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                dirnames.remove(d)
        for fn in filenames:
            host_path = os.path.join(dirpath, fn)
            in_root = "/" + os.path.relpath(
                host_path, built_root).replace(os.sep, "/")
            if runner._is_skipped_path(in_root, skip_prefixes):
                continue
            if "__pycache__" in in_root or in_root.endswith(".pyc"):
                continue
            if os.path.islink(host_path):
                continue
            if in_root == suffix or in_root.endswith(suffix):
                matches.append(in_root)
    return sorted(matches)


def _detect_oracle_unrunnable_cwd(probe_runs: list[tuple[str, dict]],
                                  image_tag: str,
                                  probe_cwd: str) -> list[dict]:
    """Oracle-unrunnable-from-CWD detection (oracle probe only).

    For each oracle probe whose setup failed citing a missing
    relative file: search the built image for that file. Returns
    one record per distinct missing path:
    {probe, missing_relative_path, found_at (the single
    alternative location, or None), candidates (all alternative
    locations found), probe_cwd}. found_at is set ONLY when
    exactly one alternative location exists — multiple locations
    or none are recorded as candidates (or absence) without
    claiming one. The location the oracle looked
    (probe_cwd + relative path) is excluded: it is not an
    alternative. Only the chroot backend can search the built
    image; any other backend (or an unknown image tag) yields
    no detections. This is a recorded outcome, distinct from a
    grader finding; it never changes a check's verdict, only
    the INCONCLUSIVE reason (see audit_task).
    """
    # Resolve the backend from EXECUTOR itself, never from the bare
    # "chroot_runner" sys.modules key (fix round 2026-11-22, R8 F4):
    # a stray top-level chroot_runner module (a stale standalone
    # snapshot on sys.path, or any embedding that imported one)
    # used to satisfy the old sys.modules lookup while EXECUTOR was
    # the real averth.grader.chroot_runner, silently disabling the
    # detection with no limitation recorded. A backend counts as
    # chroot when it exposes the chroot backend's _IMAGES registry
    # and SKIP_PREFIXES (the Docker runner exposes neither, so the
    # detector stays off there exactly as before); a stub EXECUTOR
    # without them also disables detection instead of reading
    # _IMAGES off a fake.
    backend = EXECUTOR
    if (backend is None or not hasattr(backend, "_IMAGES")
            or not hasattr(backend, "SKIP_PREFIXES")):
        return []
    info = backend._IMAGES.get(image_tag)
    if not info or not info.get("root"):
        return []
    built_root = info["root"]
    skip = backend.SKIP_PREFIXES
    detections: list[dict] = []
    seen: set[str] = set()
    for key, result in probe_runs:
        if not isinstance(result, dict):
            continue
        if (result.get("setup_status") != "failed"
                and result.get("status") != "setup_failed"):
            continue
        setup_log = result.get("setup_log") or result.get("log") or ""
        # Gate 1 wave 22: a mistyped setup_log (e.g. a list) raised
        # TypeError in _extract_missing_relative_paths below
        # (re.finditer needs a str). A malformed log is no usable
        # detection evidence, exactly as a missing one — so the
        # detector normalizes it to "" and finds nothing. Gate 1
        # wave 23: that normalization is still correct for the
        # detector itself, but a malformed log on a setup-FAILED
        # record is NOT benign the way a missing log on a valid
        # record is — it destroys the one signal that would have
        # fail-closed the audit (agent review 4, §2). The caller
        # flags it as a probe-environment limitation via
        # _malformed_setup_log_limitations below; the detector
        # keeps normalizing so it never crashes.
        if not isinstance(setup_log, str):
            setup_log = ""
        for rel in _extract_missing_relative_paths(setup_log):
            if rel in seen:
                continue
            seen.add(rel)
            candidates = _find_in_built_root(built_root, rel, skip)
            direct = os.path.normpath(os.path.join(probe_cwd, rel))
            candidates = [c for c in candidates if c != direct]
            detections.append({
                "probe": key,
                "missing_relative_path": rel,
                "found_at": (candidates[0]
                             if len(candidates) == 1 else None),
                "candidates": candidates,
                "probe_cwd": probe_cwd,
            })
    return detections


def _malformed_setup_log_limitations(
        probe_runs: list[tuple[str, dict]]) -> list[str]:
    """Probe-environment limitations for setup-FAILED records whose
    setup log is malformed (Gate 1 wave 23, agent review 4, §2).
    _detect_oracle_unrunnable_cwd normalizes a non-string setup_log
    to "" so the detector never crashes — but on a setup-FAILED
    record that normalization destroys the one signal that would
    have fail-closed the audit: the CWD detector cannot read the
    missing-file citation, so no limitation would be recorded and
    the record would otherwise stand as valid evidence for CWD
    purposes. A malformed log on a setup-OK record is harmless
    (the log is not detection evidence there) and yields no
    limitation. The effective log mirrors the detector's own
    `setup_log or log or ""` chain, so a falsy setup_log that
    falls through to a well-formed log is not flagged. This
    helper needs no backend: it flags unreadable evidence, it
    does not search the built image, so it runs for every
    executor (the detector itself is chroot-only by design).
    One limitation string per affected probe."""
    limits: list[str] = []
    for key, result in probe_runs or []:
        if not isinstance(result, dict):
            continue
        # Wave 25 / Fix 6: coerce before comparing -- a str subclass
        # status with a hostile __eq__/__ne__ (R1 H2i) raises on a
        # raw !=. _safe_str returns a plain str (identity for plain
        # values). The log chain below avoids `or` (raw truthiness
        # calls a hostile __bool__) and falls through only on None
        # or an empty plain string.
        try:
            _setup_status = dict.get(result, "setup_status")
            _status = dict.get(result, "status")
        except Exception:
            continue
        if (_safe_str(_setup_status) != "failed"
                and _safe_str(_status) != "setup_failed"):
            continue
        try:
            effective = dict.get(result, "setup_log")
        except Exception:
            effective = None
        # Wave 26 / Fix F3: isinstance() on the untrusted
        # effective log raises on a hostile __getattribute__
        # (R1 F3c), and the limitation string itself was built
        # with type(effective).__name__. Guard the check and
        # use _safe_type_name for the message.
        try:
            _eff_is_str = isinstance(effective, str)
        except Exception:
            _eff_is_str = False
        if effective is None or (_eff_is_str
                                 and _safe_str(effective) == ""):
            try:
                effective = dict.get(result, "log")
            except Exception:
                effective = None
        try:
            _eff_is_str = isinstance(effective, str)
        except Exception:
            _eff_is_str = False
        if effective is None or (_eff_is_str
                                 and _safe_str(effective) == ""):
            effective = ""
            _eff_is_str = True
        if _safe_str(effective) != "" and not _eff_is_str:
            limits.append(
                "oracle setup failed but its setup log is malformed "
                f"(type {_safe_type_name(effective)}, not a string); "
                "the CWD detector could not read the missing-file "
                f"citation (probe {key}) — the record is not valid "
                "evidence for CWD purposes")
    return limits


_ABS_PATH_RE = re.compile(r"/[A-Za-z0-9_.\-/]+")


def _reference_output_cwd_mismatch(oracle_runs: list[dict],
                                   touched: list[str],
                                   probe_cwd: str) -> list[dict]:
    """Reference-output CWD mismatch notes (the dna pattern):
    an oracle test failure naming an absolute path /app/X while
    /X (the same leaf path at the probe CWD) is in the touched
    list — the oracle wrote the output to the probe CWD but the
    test expects it under /app. Generalised to any first-component
    directory: /<dir>/X with /X touched. Returns one record per
    distinct (expected, actual) pair:
    {expected: /app/X, actual: /X, probe_cwd}. Derived from the
    existing touched list + oracle JUnit failures only; a note,
    never a check-outcome change."""
    touched_set = set(
        t for t in (touched or []) if isinstance(t, str))
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for r in oracle_runs or []:
        # Gate 1 wave 21: (r or {}) rescues None but not a truthy
        # non-dict record ("PASSED".get raises AttributeError).
        # Gate 1 wave 22: the failures field itself must be a dict
        # of strings — a record with failures="oops" raised
        # AttributeError on .values() (GPT delta round 7 Q1(c),
        # parent repro). A malformed failures field is no usable
        # failure evidence, exactly as a missing one: skip it.
        # A non-string failure TEXT is likewise unusable (the
        # regex needs a str); skip that entry, keep the rest.
        failures = (r if isinstance(r, dict) else {}).get("failures") or {}
        if not isinstance(failures, dict):
            continue
        for text in failures.values():
            if not isinstance(text, str):
                continue
            for m in _ABS_PATH_RE.finditer(text or ""):
                p = m.group(0).rstrip(".,;:)]}'\"")
                parts = [seg for seg in p.split("/") if seg]
                if len(parts) < 2:
                    continue
                actual = "/" + "/".join(parts[1:])
                if actual == p or actual not in touched_set:
                    continue
                key = (p, actual)
                if key in seen:
                    continue
                seen.add(key)
                found.append({"expected": p, "actual": actual,
                              "probe_cwd": probe_cwd})
    return found


# The six checks, in the order they are recorded: the crash path
# (Wave 15 / Fix 2) marks every check not yet recorded as
# INCONCLUSIVE, so a partial report never silently omits one.
_ALL_CHECKS = ("determinism", "reference_acceptance",
               "negative_controls", "shortcut_resistance",
               "hardcoding_surface", "spec_alignment")


def _effective_grading_mode(record: dict) -> object:
    """The grading mode a probe record claims (Gate 1 wave 25,
    agent review 2 section 1, P0-1): the same fallback
    expression the three validity gates use — `grading_mode`
    when present, else the legacy `mode`. A record carrying
    neither claims no mode (None)."""
    if not isinstance(record, dict):
        return None
    return record.get("grading_mode", record.get("mode"))


def _modes_conflict(record) -> bool:
    """Both grading_mode and legacy mode present as strings that
    disagree (Gate 1 wave 27, agent review 2 section 4 F1): a stored
    run carrying grading_mode="native" + mode="frozen" is
    self-contradictory metadata that intake now rejects as unreadable
    as a run, so the adjudication layer must reject it too instead of
    applying grading-wins. _safe_isinstance (not raw isinstance) so a
    hostile-__getattribute__ mode value cannot raise here; the values
    are compared via str.__str__ (override-bypassing, the _plain_copy
    treatment) so a hostile-__str__ str subclass cannot hide a
    conflict behind a raising __str__ (Gate 1 wave 28, agent review 3
    section 6 O-N1), and a hostile-__eq__ str subclass cannot raise
    either. An unreadable record is not a conflict (callers fail
    closed on it separately)."""
    try:
        gm = record.get("grading_mode")
        lm = record.get("mode")
        return (_safe_isinstance(gm, str) and _safe_isinstance(lm, str)
                and str.__str__(gm) != str.__str__(lm))
    except Exception:
        return False


def _natural_probe_key(key) -> tuple:
    """Natural sort key for a probe key (Gate 1 wave 27, agent review 4
    section 5 Finding A; hardened Gate 1 wave 28, agent review 4
    section 7 Findings B/C): digit runs sort numerically, so
    oracle-frozen_10 sorts after _9, not after _1. Digit runs are
    compared by (length, text) — a longer run of ASCII digits is a
    larger number, and equal-length runs order lexicographically —
    so no integer is ever parsed: no 4300-digit cap on int(), and no
    isdigit()/int() mismatch on characters like U+00B2 that
    .isdigit() but int() cannot parse. A digit run is first
    stripped of leading ASCII zeros, because (length, text) is a
    numeric comparison only on zero-free runs: "01" and "1" are
    the same number and MUST tie on the natural key, so the raw-key
    tie-break at the _runs_in_families sort call orders them
    deterministically ("_01" < "_1") instead of the length
    comparison putting "01" after "1" and re-introducing Finding
    C in the other direction. Text parts sort as plain
    strings. Each part is tagged (digit parts (1, ...), text parts
    (0, ...)) so parts of different kinds never compare across
    types, and the key is a total order on its own. re.split with a
    capturing group alternates text / digit / text / ... starting
    at index 0, so odd indices are exactly the digit runs — no
    isdigit() test is needed anywhere. Non-str keys are coerced via
    _safe_str first so a hostile key cannot raise here. Gate 1
    wave 29 (agent review 4 section 9 O1): a str key is coerced
    via str.__str__ (override-bypassing, mirroring the R3 O-N1
    _modes_conflict fix) so a str subclass whose __str__ lies
    about its content cannot tie the natural key with a plain key
    of the lied-about content. str.__str__ on a genuine str
    returns its content without invoking the override and cannot
    raise; non-str keys still go through _safe_str."""
    text = str.__str__(key) if _safe_isinstance(key, str) else _safe_str(key)
    parts = re.split(r"(\d+)", text)
    return tuple(
        (1, len(p.lstrip("0") or "0"), p.lstrip("0") or "0")
        if i % 2 == 1 else (0, p)
        for i, p in enumerate(parts)
    )


def _mode_matching_runs(runs: list, expected_mode: str) -> list:
    """The runs in `runs` whose effective grading mode matches
    the family they were collected for (Gate 1 wave 25,
    agent review 2 section 1, P0-1, belt-and-braces): a run
    claiming the other family's mode is contradictory
    metadata and is excluded, never judged. Non-dict entries
    are excluded the same way. Wave 27 (agent review 2
    section 4 F1): a run whose grading_mode and legacy mode
    are both present strings that disagree is excluded too, so
    the filter's stated bypass guarantee holds for conflicts.
    A per-run guard keeps a hostile entry from raising out of
    the filter (fail closed, skip it)."""
    out = []
    for r in runs:
        try:
            if not _safe_isinstance(r, dict):
                continue
            if _modes_conflict(r):
                continue
            if _effective_grading_mode(r) == expected_mode:
                out.append(r)
        except Exception:
            continue
    return out


def audit_task(task_dir: str, out_dir: str, timeout_s: int = 600,
               oracle_runs: int = 3, variant_pass: bool = False) -> dict:
    """Audit one task directory and return the report dict.

    Wave 15 / Fix 2: the probe/check phase is wrapped so an
    exception (e.g. the Fix 1 arg-length OSError, which used to
    kill the audit with no report.json at all) instead produces
    a PARTIAL report.json: audit_crashed=true, a crash record
    naming the phase, every check INCONCLUSIVE and no findings
    emitted (a crashed audit emits no findings — findings from
    checks that completed before the crash are dropped, not
    shipped as a verdict for an unfinished audit), and a
    distinct CRASHED
    stdout line. main() returns exit code 1 for a crashed audit.
    Catches Exception only, not BaseException (a SIGTERM kill
    cannot write a report anyway)."""
    task_name = os.path.basename(os.path.abspath(task_dir))
    task_out = os.path.join(out_dir, task_name)
    os.makedirs(task_out, exist_ok=True)

    report: dict = {
        "task": task_name,
        "task_dir": os.path.abspath(task_dir),
        "backend": "chroot" if EXECUTOR is chroot_runner else "docker",
        "has_oracle": probes.has_oracle(task_dir),
        "has_tests": bool(_test_files(task_dir)),
        "findings": [],
        "probe_results": {},
        "check_outcomes": {},
        "skipped": [],
        "notes": [],
        "method": {
            "execution": "chroot on this VM (Docker blocked); isolation "
                         "is weaker than Docker (host namespaces/network) "
                         "and must NOT be described as equivalent",
            "scope": "four deterministic checks + two static flaggers "
                     "(suspected only). Does NOT certify comprehensive "
                     "grader trustworthiness; missing test coverage and "
                     "test-aware hardcoding by execution are out of scope.",
            "finding_accounting": "raw findings below are UNADJUDICATED. "
                "Confirmed-defect counts, the control comparison and the "
                "false-positive kill use independently validated, "
                "deduplicated defect classes (see adjudication).",
        },
    }

    phase = {"current": "init"}
    try:
        return _audit_task_impl(task_dir, out_dir, timeout_s, oracle_runs,
                                report, task_out, phase,
                                variant_pass=variant_pass)
    except Exception as exc:  # noqa: BLE001 - crash path, see docstring
        # Gate 1 wave 24: str()/repr() of the exception itself can
        # raise (an executor-raised exception with a hostile
        # __str__/__repr__), which would crash the crash path.
        short = _safe_str(exc)[:200]
        try:
            err_text = repr(exc)
        except Exception:
            err_text = _safe_str(exc)
        report["audit_crashed"] = True
        report["crash"] = {"error": err_text, "phase": phase["current"]}
        # Gate 1 wave 25 (agent review 8 F2): a crashed audit
        # emits no findings — findings from checks that happened
        # to complete before the crash must not ship as a verdict
        # for an unfinished audit. Drop them, and mark EVERY check
        # INCONCLUSIVE (not only the unrecorded ones);
        # _finish_report recomputes counts from the emptied
        # list (all zero).
        report["findings"] = []
        for name in _ALL_CHECKS:
            report["check_outcomes"][name] = {
                "outcome": "INCONCLUSIVE",
                "reason": f"audit crashed: {short}"}
        report["notes"].append(
            f"audit crashed during {phase['current']}: {short}")
        try:
            return _finish_report(task_out, report, crashed=True)
        except Exception as _write_exc:
            # The crash report itself could not be written (e.g.
            # the report still holds an unserializable value
            # despite validation, or a disk error): write a
            # MINIMAL valid crash report — task, crash record,
            # counts — built from plain strings only. Never
            # re-attempt the same failing dump (Gate 1 wave 23
            # did, and left a truncated partial report.json).
            # Either a parseable report.json or none at all.
            # Gate 1 wave 25 / Fix 7 (R8 F4): a DOUBLE fault -- the
            # audit crashed AND the crash-report write failed. The
            # minimal report must record the second failure: keep
            # the original phase/error and add write_failed,
            # write_error, and the original phase/error alongside,
            # so a reader can distinguish "crashed in checks, crash
            # report written fine" from "crashed in checks AND the
            # crash-report write failed".
            _orig_crash = report.get("crash")
            if not isinstance(_orig_crash, dict):
                _orig_crash = {}
            report["crash"] = {
                "error": _safe_str(_orig_crash.get("error", "")),
                "phase": _safe_str(_orig_crash.get("phase", "")),
                "original_phase": _safe_str(_orig_crash.get("phase", "")),
                "original_error": _safe_str(_orig_crash.get("error", "")),
                "write_failed": True,
                "write_error": _safe_str(_write_exc),
            }
            try:
                _write_minimal_crash_report(task_out, report)
            except Exception as _minimal_exc:
                # Fix round 4 (R6): TRIPLE fault — the audit
                # crashed, the crash report could not be written,
                # AND the minimal crash report could not be
                # written either. Until this round this returned
                # silently (exit 1, no report, no message — the
                # exact signature of the reproduced silent deaths:
                # a transient filesystem EPERM at the moment of
                # death fails both writes). Name it on stderr
                # before returning, so no death stays silent even
                # when no file can be written at all.
                _progress_print(
                    f"averth grade: error: audit died: crashed "
                    f"during {report.get('crash', {}).get('phase', '')} "
                    f"and no crash report could be written "
                    f"({_safe_str(_write_exc)[:200]}; minimal "
                    f"write failed: {_safe_str(_minimal_exc)[:200]}); "
                    f"no report written — re-run",
                    file=sys.stderr, flush=True)
            return report
    finally:
        # Fix round 2026-11-22 (R8 F8): evict the built image when
        # the audit finishes or its build fails — success, crash,
        # or double-fault write failure — so a stale (possibly
        # partial) root is never registered for a later reuse and
        # the per-run work directory is removed.
        _evict_built_image(task_name)


def _evict_built_image(task_name: str) -> None:
    """Evict the built image for one finished audit (R8 F8).

    Best-effort: executors without evict_image (stubs, the Docker
    runner) simply have nothing to evict, and an eviction error
    must never mask the audit's own outcome.
    """
    evict = getattr(EXECUTOR, "evict_image", None)
    if not callable(evict):
        return
    try:
        evict(_sanitize_tag(task_name))
    except Exception:
        pass


# The executor-result envelope run_probe depends on (Gate 1 wave 22):
# the fields it reads with brackets when logging a probe result, plus
# the one field the probe loop reads with brackets afterwards
# (oracle_results r["setup_returncode"], ggate.py:1388). A dict
# missing one of these, or carrying one with the wrong type, is
# malformed probe evidence — run_probe synthesizes an invalid
# record instead of storing it raw (a missing setup_returncode
# raised KeyError at ggate.py:1075 on the unfixed code, GPT delta
# round 7 Q1(c), parent repro). Fields NOT in this set are validated
# by their own consumers, not here: verdicts by checks._valid_runs
# (non-dict or non-string-valued maps are invalid runs), failures
# by _reference_output_cwd_mismatch. Gate 1 wave 24: grading_mode
# and test_ids JOIN the envelope (agent review 4 §1) — a record
# missing grading_mode (or legacy "mode") or test_ids, or
# carrying either with the wrong type, is malformed probe
# evidence and run_probe synthesizes an invalid record instead
# of storing it raw. The wave-22 comment's claim that test_ids
# "is validated by _probe_state_valid" was false as a
# description of the finding path: _probe_state_valid gates
# ggate-side evidence helpers, but the check that emits findings
# is checks._valid_runs, which did not read test_ids at all —
# so a record with no test_ids still yielded a CONFIRMED/high
# reference finding. test_ids is now validated here, in the
# envelope, and its consumer is checks._valid_runs (worker A
# aligns it there). Real runners always set both fields
# (runner.py / chroot_runner.py run_pytest set grading_mode and
# test_ids=sorted(verdicts) on every result).
_ENVELOPE_FIELDS = {
    "setup_returncode": (int, type(None)),
    "setup_status": (str,),
    "returncode": (int, type(None)),
    "status": (str,),
    "collection_status": (str,),
    "log": (str,),
    "grading_mode": (str,),
    "test_ids": (list,),
}


def _envelope_problems(result: dict) -> list[str]:
    """Envelope fields missing or mistyped on an executor result
    (Gate 1 wave 22). Returns the offending field names, [] when
    the envelope is complete and correctly typed.

    Gate 1 wave 23: bool is excluded from the int fields
    (setup_returncode, returncode). isinstance(True, int) is True
    in Python, so the wave-22 check admitted a bool — and a fake
    executor could smuggle returncode=False past run_probe, where
    _whole_suite_rc treats False == 0 as a successful suite
    (agent review 4, observation E). Numerically equivalent to 0,
    so benign in itself — but the envelope must not admit a bool
    where an int is required."""
    problems: list[str] = []
    # Wave 25 / Fix 6: result may be a dict subclass with hostile
    # .get/__getitem__/__contains__ (R1 H1b/H1c/H1f). Read via the
    # unbound base methods; any read failure counts the field as a
    # problem (fail closed). run_probe normalizes before calling
    # this, so these are defense-in-depth for direct callers.
    def _get(key, default=None):
        try:
            return dict.get(result, key, default)
        except Exception:
            return default

    def _has(key):
        try:
            return dict.__contains__(result, key)
        except Exception:
            return False

    for f, types in _ENVELOPE_FIELDS.items():
        if f == "grading_mode":
            # Legacy "mode" fallback (see _probe_state_valid):
            # a record carrying mode="native" but no grading_mode
            # is complete evidence, not malformed.
            mode = _get("grading_mode", _get("mode"))
            # Wave 27 (R1 N4): the raw isinstance() raises on a
            # hostile __getattribute__ mode -- use the guarded
            # check, so an unreadable mode counts as a problem
            # (fail closed) instead of crashing the validator.
            if not _safe_isinstance(mode, str):
                problems.append(f)
            continue
        if f == "test_ids":
            # A list of non-strings is not an inventory (see
            # _probe_state_valid): the per-family inventory check
            # builds sets from it, so mistyped entries are a
            # malformation here, not a downstream crash.
            ids = _get("test_ids")
            try:
                _ids_ok = (isinstance(ids, list)
                           and all(isinstance(t, str)
                                   for t in list.__getitem__(ids, slice(None))))
            except Exception:
                _ids_ok = False
            if not _ids_ok:
                problems.append(f)
            continue
        # Wave 28 (R1 N7): the raw isinstance() raises on a
        # hostile-__getattribute__ field value (status,
        # returncode) -- same class as the grading_mode branch
        # fixed in wave 27. Use the guarded check, so an
        # unreadable field counts as a problem (fail closed).
        if not _has(f) or not _safe_isinstance(_get(f), types):
            problems.append(f)
        elif f in ("setup_returncode", "returncode") \
                and _get(f) is not None \
                and _safe_isinstance(_get(f), bool):
            problems.append(f)
    return problems


def _safe_str(value: object) -> str:
    """str() that cannot raise (Gate 1 wave 24, agent review 1
    Finding 4): executor-supplied values may be str subclasses
    whose __str__ / __format__ / __repr__ raise, so interpolating
    them raw into a diagnostic, a .log line, or a validator's own
    error path would crash the audit in its own diagnostics.
    Falls back to repr, then to a type-only placeholder. The
    result is always an exact plain str: str() returns a str
    SUBCLASS unchanged when a hostile __str__ returns one, so
    the result is coerced via str.__str__ before it is
    returned. Wave 34 (agent review 1 F4): the guards catch
    BaseException as well as Exception, so a KeyboardInterrupt /
    SystemExit raised by a hostile __str__ / __repr__ degrades
    to the placeholder instead of killing the caller. A genuine
    user interrupt arriving inside str()/repr() of a hostile
    value is indistinguishable from a hostile one and is
    degraded the same way; that is the documented fail-closed
    trade-off for this diagnostic path."""
    try:
        _r = str(value)
    except BaseException:
        try:
            _r = repr(value)
        except BaseException:
            return f"<unrepresentable {_safe_type_name(value)}>"
    if type(_r) is str:
        return _r
    if _safe_isinstance(_r, str):
        try:
            return str.__str__(_r)
        except BaseException:
            return f"<unrepresentable {_safe_type_name(value)}>"
    # str()/repr() returned a non-str (CPython enforces a str
    # return for __str__, but a hostile __repr__ may return
    # anything) -- fall back to the placeholder rather than
    # trusting it.
    return f"<unrepresentable {_safe_type_name(value)}>"


def _is_unrenderable(value: object) -> bool:
    """True when a value's OWN str()/repr() both fail (or return
    a non-str) -- exactly the condition under which _safe_str
    degrades to "<unrepresentable ...>" (Gate 1 wave 37, agent
    review 1 F1). A lying __str__ that RETURNS a string is
    renderable, even when the lie spells "<unrepresentable ...>":
    the lie is a readable rendering, and the value is judged by
    its genuine content (str.__str__) instead. The old gate
    tested _safe_str(x).startswith("<unrepresentable ") and so
    rejected a LyingStr("b", "<unrepresentable fake>") key or
    reason although its genuine content was valid and evidenced,
    while adj2 (echo-normalized, genuine) accepted it -- an
    adj1/adj2 flip. The wave-28/29 pin is preserved: a reason
    whose __str__ AND __repr__ both raise (HostileStrStr) is
    still unreadable input here, exactly as
    test_r29c_adjudicate_unrepresentable_reason_raises pins."""
    try:
        _r = str(value)
    except BaseException:
        try:
            _r = repr(value)
        except BaseException:
            return True
        return not _safe_isinstance(_r, str)
    return not _safe_isinstance(_r, str)


# Wave 33 (agent review 1 F2 / R8 F1w32): the depth / size
# envelope _json_safe_echo holds a value to, mirroring
# checks._plain_copy's _PLAIN_MAX_DEPTH / _PLAIN_MAX_EXPANDED_NODES.
# The pipeline already treats nesting past 50 and expansion past
# 100k nodes as malformed evidence at intake and at validation;
# the echo must not bless values the pipeline itself rejects.
_JSON_SAFE_MAX_DEPTH = 50
_JSON_SAFE_MAX_EXPANDED_NODES = 100000

# Wave 34 (agent review 1 F5): bounded rendering for values the
# echo stringifies. The "too-big" branch returns the fixed
# placeholder without rendering the value at all; the bounded
# renderer returns a placeholder for anything whose expanded
# size is over budget (or cannot be measured), and truncates
# any rendered string to _JSON_SAFE_MAX_STR_LEN.
_JSON_SAFE_TOO_BIG_PLACEHOLDER = "<value exceeds 100000 expanded nodes>"
_JSON_SAFE_UNRENDERABLE_PLACEHOLDER = "<value too large to render safely>"
_JSON_SAFE_MAX_STR_LEN = 100000


def _exact_plain_status(value: object) -> str:
    """"plain" / "nonplain" / "too-big" for a value's structure
    (Gate 1 wave 33, agent review 1 F2/F3 + R8 F1w32).

    "plain" means the value is built ONLY from exact plain JSON
    types (dict/list/str/int/float/bool/None, exact types
    throughout, dict keys of exact plain key types), nesting at
    most _JSON_SAFE_MAX_DEPTH, expanding at most
    _JSON_SAFE_MAX_EXPANDED_NODES nodes, with no int over the
    4000-digit serialization cap. Such a value is exactly what
    json.dump writes, so _json_safe_echo may return it identical
    (the wave-32 control test pins that identity for a clean
    findings list). A non-finite float is still "plain" here: it
    passes through verbatim and fails loud at the write, per the
    wave-28 R28c policy -- the writer, not the echo, is the
    NaN/inf gate.

    "nonplain" means some leaf is not an exact plain type (a
    subclass, a set, a tuple key, an oversized int, a circular or
    too-deep container): the value needs the fresh-copy rebuild
    (checks._plain_copy) or the NaN-branch trial below. "too-big"
    means the walk aborted on the expanded-node budget alone
    (the value is otherwise exact): a trial dump would expand
    the same shared DAG, so the caller stringifies it without
    dumping.

    The walk invokes no untrusted code: dispatch is on exact
    type only, containers are read with the unbound C-level
    accessors (list.__getitem__ slice, dict.items), and shared
    nodes are memoized, so the walk is linear in DISTINCT nodes
    (the expanded count is what is budgeted). A hostile
    __len__/__iter__/__eq__ on a subclass is never consulted --
    the subclass fails the exact-type dispatch first."""
    _memo: dict[int, int] = {}
    _active: set[int] = set()

    def _walk(v: object, depth: int) -> tuple[str, int]:
        if depth > _JSON_SAFE_MAX_DEPTH:
            return "nonplain", 0
        if v is None or type(v) is bool or type(v) is str:
            return "plain", 1
        if type(v) is int:
            if checks._oversized_int(v):
                return "nonplain", 0
            return "plain", 1
        if type(v) is float:
            return "plain", 1
        if type(v) is list:
            _vid = id(v)
            if _vid in _active:
                return "nonplain", 0
            if _vid in _memo:
                return "plain", _memo[_vid]
            try:
                _items = list.__getitem__(v, slice(None))
            except Exception:
                return "nonplain", 0
            _active.add(_vid)
            _total = 1
            try:
                for _child in _items:
                    _st, _sz = _walk(_child, depth + 1)
                    if _st == "too-big":
                        return "too-big", 0
                    if _st != "plain":
                        return "nonplain", 0
                    _total += _sz
                    if _total > _JSON_SAFE_MAX_EXPANDED_NODES:
                        return "too-big", 0
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return "plain", _total
        if type(v) is dict:
            _vid = id(v)
            if _vid in _active:
                return "nonplain", 0
            if _vid in _memo:
                return "plain", _memo[_vid]
            try:
                _items = list(dict.items(v))
            except Exception:
                return "nonplain", 0
            _active.add(_vid)
            _total = 1
            try:
                for _k, _child in _items:
                    # Exact plain key types only (mirroring
                    # checks._plain_key, minus its str/float
                    # coercions, which do not apply to an exact
                    # value): a non-finite float key is still
                    # plain here -- it fails loud at the write,
                    # exactly as the trial used to leave it.
                    if _k is not None and type(_k) is not bool \
                            and type(_k) is not str \
                            and type(_k) is not float:
                        if type(_k) is int:
                            if checks._oversized_int(_k):
                                return "nonplain", 0
                        else:
                            return "nonplain", 0
                    _st, _sz = _walk(_child, depth + 1)
                    if _st == "too-big":
                        return "too-big", 0
                    if _st != "plain":
                        return "nonplain", 0
                    _total += _sz
                    if _total > _JSON_SAFE_MAX_EXPANDED_NODES:
                        return "too-big", 0
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return "plain", _total
        return "nonplain", 0

    try:
        _status, _ = _walk(value, 0)
    except BaseException:
        return "nonplain"
    return _status


def _expanded_size_capped(value: object, cap: int) -> int | None:
    """Expanded-node count of a value, capped (Gate 1 wave 34,
    agent review 1 F5): how many nodes str() / json.dump would
    expand the value to, counting each shared occurrence. The
    walk is linear in DISTINCT nodes (shared subtrees are
    memoized, as in _exact_plain_status) and returns cap + 1 as
    soon as the running total exceeds cap, so a 26-node shared
    DAG is measured in microseconds instead of expanded into a
    235 MB string. Returns None when the size cannot be
    measured (RecursionError on a very deep value, or any other
    failure): the caller then treats the value as unrenderable
    rather than guessing. Only exact-type dispatch and unbound
    C-level accessors are used, so no hostile __iter__ /
    __len__ / __eq__ is consulted; a set element or an
    arbitrary-object leaf counts as one node (its own __str__
    cost is the object's, not an expansion this walk can
    see -- the bounded renderer truncates the rendered result
    as well). Wave 35 (agent review 1 F2): the dispatch is on
    isinstance, not exact type -- a list/dict/tuple/set/
    frozenset SUBCLASS is read through the same unbound C
    accessors _plain_copy uses (list.__getitem__ slice,
    dict.items, set/frozenset.__iter__), so a subclass
    container can no longer shield a shared DAG from the
    measurement: str() of the subclass expands its contents
    exactly as the exact type's does. A circular reference
    counts as one node: str() renders cycles with [...] /
    {...} markers and does not expand them."""
    _memo: dict[int, int] = {}
    _active: set[int] = set()
    _state = {"over": False}

    def _walk(v: object) -> int:
        if _state["over"]:
            return cap + 1
        if v is None or type(v) is bool or type(v) is str \
                or type(v) is int or type(v) is float:
            return 1
        if type(v) is list or _safe_isinstance(v, list):
            _vid = id(v)
            if _vid in _active:
                return 1
            if _vid in _memo:
                return _memo[_vid]
            try:
                _items = list.__getitem__(v, slice(None))
            except BaseException:
                return 1
            _active.add(_vid)
            _total = 1
            try:
                for _child in _items:
                    _total += _walk(_child)
                    if _total > cap:
                        _state["over"] = True
                        return cap + 1
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        if type(v) is tuple or _safe_isinstance(v, tuple):
            _vid = id(v)
            if _vid in _active:
                return 1
            if _vid in _memo:
                return _memo[_vid]
            try:
                _items = tuple.__getitem__(v, slice(None))
            except BaseException:
                return 1
            _active.add(_vid)
            _total = 1
            try:
                for _child in _items:
                    _total += _walk(_child)
                    if _total > cap:
                        _state["over"] = True
                        return cap + 1
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        if type(v) is dict or _safe_isinstance(v, dict):
            _vid = id(v)
            if _vid in _active:
                return 1
            if _vid in _memo:
                return _memo[_vid]
            try:
                _items = list(dict.items(v))
            except BaseException:
                return 1
            _active.add(_vid)
            _total = 1
            try:
                for _k, _child in _items:
                    _total += _walk(_k)
                    _total += _walk(_child)
                    if _total > cap:
                        _state["over"] = True
                        return cap + 1
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        if type(v) is set or type(v) is frozenset \
                or _safe_isinstance(v, (set, frozenset)):
            _vid = id(v)
            if _vid in _active:
                return 1
            if _vid in _memo:
                return _memo[_vid]
            try:
                if _safe_isinstance(v, frozenset):
                    _items = list(frozenset.__iter__(v))
                else:
                    _items = list(set.__iter__(v))
            except BaseException:
                return 1
            _active.add(_vid)
            _total = 1
            try:
                for _child in _items:
                    _total += _walk(_child)
                    if _total > cap:
                        _state["over"] = True
                        return cap + 1
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        return 1

    try:
        return _walk(value)
    except BaseException:
        return None


class _RenderOverBudget(Exception):
    """Internal abort for _deterministic_render (Gate 1 wave 36,
    agent review 1 F1): the renderer's own occurrence count
    passed _JSON_SAFE_MAX_EXPANDED_NODES mid-render. Caught
    only by _deterministic_render, which returns the fixed
    unrenderable placeholder; it must never be caught by a
    generic fallback that would re-render the value."""


def _bounded_safe_str(value: object) -> str:
    """_safe_str with a bounded expansion (Gate 1 wave 34, agent
    review 1 F5): never str() a value whose expanded size is
    over the plain-model node budget -- return a fixed
    placeholder instead -- and truncate any rendered string to
    _JSON_SAFE_MAX_STR_LEN. The size estimate is measured on
    distinct nodes, so a shared DAG is rejected in linear time
    instead of being expanded. A value whose size cannot be
    measured is treated as over budget. Wave 35 (agent review
    4 F1/F2/F3): the rendering itself is deterministic --
    _deterministic_render, not str() -- so a set/frozenset
    element order can never depend on the process hash seed;
    str() of a dict/set would reintroduce seed order through
    nested reprs even if the top-level call were sorted. Wave
    36 (agent review 1 F1): the pre-render measurement alone
    is NOT the bound -- _deterministic_render enforces the
    same node budget during the render (a leaf __str__ that
    fires only inside the render can graft a DAG onto a
    not-yet-rendered sibling after the measurement), so this
    function stays bounded even when the value mutates
    between the two passes."""
    try:
        _size = _expanded_size_capped(
            value, _JSON_SAFE_MAX_EXPANDED_NODES)
    except BaseException:
        _size = None
    if _size is None or _size > _JSON_SAFE_MAX_EXPANDED_NODES:
        return _JSON_SAFE_UNRENDERABLE_PLACEHOLDER
    _s = _deterministic_render(value)
    if len(_s) > _JSON_SAFE_MAX_STR_LEN:
        return _s[:_JSON_SAFE_MAX_STR_LEN] + "... (truncated)"
    return _s


def _deterministic_render(value: object) -> str:
    """A repr-like rendering that is a deterministic function
    of the value's content (Gate 1 wave 35, agent review 4
    F1/F2/F3, review 1 F1): the same value renders byte-
    identically in every process, whatever the hash seed.
    Plain scalars, lists, tuples, and dicts render exactly as
    str()/repr() would (dicts in insertion order, which is
    content for a fixed input); sets and frozensets render
    with their elements sorted by their own renderings, so
    set-iteration order never leaks in. Container subclasses
    are read through the unbound C accessors and render as
    their exact-type shape, matching str() of the subclass.
    Circular containers render the Python-style [...] /
    {...} / (...) markers. A leaf that is not a plain scalar
    or a container renders through _safe_str (its own
    __str__/__repr__ cost is the object's, not an expansion
    this renderer performs). Wave 36 (agent review 4 F2
    RULING -- carried residual, not a fix): the leaf
    fallback STAYS _safe_str (__str__), deliberately. A
    repr-preferring leaf was implemented in this wave and
    REVERTED: it restores the N-E value case (an opaque leaf
    whose __str__ embeds str(set) renders via its constant
    __repr__, 12 distinct echo strings / 24 seeds -> 1),
    but it breaks 6 pinned tests that encode the sanctioned
    key-diversion contract -- test_w34b_fliphash_raises_2nd_
    call, _raises_3rd_call_del, _changes_value (stored key
    name is the leaf's __str__), test_w34a_r1_f2_str_subclass
    _probe_results (a lying __str__ spelling
    "probe_results" must divert to "probe_results ~2"),
    test_w35a_r3_canonical_tuple_vs_list_distinguished and
    test_w35c_sole_lying_object_pr_junk_set_no_credit (a
    lying-object key must land on "<non-plain key>").
    Those pins require the renderer to spell an opaque
    leaf's __str__, so the diversion machinery can see and
    divert the lie; a __repr__ leaf renders the same keys
    as "_W34aPRKey()" / "W34BFlipHash()" and the diversion
    never fires. No structural distinction fixes the leaf in
    KEY position, where the diversion pins require `__str__`
    to be spelled; the key/value split fixes only the value
    cell and breaks pinned contracts elsewhere (R1-F1 graft
    detection / quiet-leaf readability), so the leak is
    carried as a residual. The seed leak is carried as a
    residual: an opaque leaf whose
    __str__ embeds seed-dependent content leaks the seed
    into stored content (12 distinct stored echo strings
    and 12 distinct final key names / 24 seeds, same as
    wave 35; the value case was 1 distinct on wave 34 via
    str(dict) -> __repr__). It moves no adjudication
    boolean (coverage/adjudication agree across seeds) and
    real executor records are JSON-parsed plain types that
    never reach the leaf fallback. The mirror hazard stands
    with it: no renderer can deterministically render an
    arbitrary __str__/__repr__ pair, and swapping the leaf
    dunder only moves the hazard. Total and non-raising:
    any failure degrades to the
    _safe_str rendering or, failing that, to a type-only
    placeholder. Wave 36 (agent review 1 F1): the renderer
    ALSO enforces the expanded-node budget during the
    render -- every visited occurrence is counted exactly
    as _expanded_size_capped counts it, and the render
    aborts to the unrenderable placeholder as soon as the
    count passes _JSON_SAFE_MAX_EXPANDED_NODES. The
    pre-render measurement in _bounded_safe_str is still
    the fast path for a value that is already over budget,
    but it is no longer the only bound: a leaf dunder that
    fires only inside the render and grafts a shared DAG
    onto a not-yet-rendered sibling is caught here, before
    the DAG is expanded."""
    _active: set[int] = set()
    _count = {"n": 0}

    def _tick() -> None:
        _count["n"] += 1
        if _count["n"] > _JSON_SAFE_MAX_EXPANDED_NODES:
            raise _RenderOverBudget()

    def _render(v: object, depth: int) -> str:
        _tick()
        if depth > 200:
            return "<...>"
        if v is None or type(v) is bool or type(v) is int \
                or type(v) is float:
            try:
                return repr(v)
            except BaseException:
                return _safe_str(v)
        if _safe_isinstance(v, str):
            try:
                return repr(str.__str__(v))
            except BaseException:
                return repr(_safe_str(v))
        if _safe_isinstance(v, (bytes, bytearray)):
            try:
                return repr(v)
            except BaseException:
                return _safe_str(v)
        if _safe_isinstance(v, (list, tuple)):
            _is_tuple = _safe_isinstance(v, tuple) \
                and not _safe_isinstance(v, list)
            _vid = id(v)
            if _vid in _active:
                return "(...)" if _is_tuple else "[...]"
            try:
                if _is_tuple:
                    _items = tuple.__getitem__(v, slice(None))
                else:
                    _items = list.__getitem__(v, slice(None))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _parts = [_render(_c, depth + 1) for _c in _items]
            finally:
                _active.discard(_vid)
            if _is_tuple:
                _body = ", ".join(_parts)
                if len(_parts) == 1:
                    _body += ","
                return "(" + _body + ")"
            return "[" + ", ".join(_parts) + "]"
        if _safe_isinstance(v, dict):
            _vid = id(v)
            if _vid in _active:
                return "{...}"
            try:
                _items = list(dict.items(v))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _parts = [_render(_k, depth + 1) + ": "
                          + _render(_child, depth + 1)
                          for _k, _child in _items]
            finally:
                _active.discard(_vid)
            return "{" + ", ".join(_parts) + "}"
        if _safe_isinstance(v, (set, frozenset)):
            _is_frozen = _safe_isinstance(v, frozenset)
            _vid = id(v)
            if _vid in _active:
                return "{...}"
            try:
                if _is_frozen:
                    _items = list(frozenset.__iter__(v))
                else:
                    _items = list(set.__iter__(v))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _parts = sorted(_render(_c, depth + 1)
                                for _c in _items)
            finally:
                _active.discard(_vid)
            _body = "{" + ", ".join(_parts) + "}"
            return "frozenset(" + _body + ")" if _is_frozen else _body
        return _safe_str(v)

    try:
        return _render(value, 0)
    except _RenderOverBudget:
        # Wave 36 (agent review 1 F1): the render itself went
        # over budget (a leaf dunder grafted a DAG mid-render).
        # Return the placeholder directly -- the generic
        # fallback below would _safe_str the value and expand
        # the DAG a second time.
        return _JSON_SAFE_UNRENDERABLE_PLACEHOLDER
    except BaseException:
        try:
            return _safe_str(value)
        except BaseException:
            return f"<unrepresentable {_safe_type_name(value)}>"


def _type_tagged_render(value: object) -> str:
    """A deterministic rendering that keeps the type
    distinctions json.dumps erases (Gate 1 wave 35, agent
    review 3 #6 / review 4 F4): a tuple renders tagged
    "tuple:" where a list renders "list:", and a dict key
    renders tagged with its own type ("int:1" vs "str:'1'"),
    so two runs that json.dumps renders identically but that
    the readers treat differently still differ here. Dict
    entries sort by (key type name, tagged key, tagged
    value); set/frozenset elements sort by their own tagged
    renderings. Total and non-raising: any failure degrades
    to the bounded deterministic rendering."""
    _active: set[int] = set()

    def _tag(v: object, depth: int) -> str:
        if depth > 200:
            return "deep"
        if v is None:
            return "null"
        if type(v) is bool:
            return "bool:true" if v else "bool:false"
        if type(v) is int:
            try:
                return "int:" + repr(v)
            except BaseException:
                return "int:<unrepresentable>"
        if type(v) is float:
            try:
                return "float:" + repr(v)
            except BaseException:
                return "float:<unrepresentable>"
        if _safe_isinstance(v, str):
            try:
                return "str:" + repr(str.__str__(v))
            except BaseException:
                return "str:" + repr(_safe_str(v))
        if _safe_isinstance(v, (bytes, bytearray)):
            try:
                return "bytes:" + repr(v)
            except BaseException:
                return "bytes:" + repr(_safe_str(v))
        if _safe_isinstance(v, (list, tuple)):
            _is_tuple = _safe_isinstance(v, tuple) \
                and not _safe_isinstance(v, list)
            _vid = id(v)
            if _vid in _active:
                return "tuple:(...)" if _is_tuple else "list:[...]"
            try:
                if _is_tuple:
                    _items = tuple.__getitem__(v, slice(None))
                else:
                    _items = list.__getitem__(v, slice(None))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _parts = [_tag(_c, depth + 1) for _c in _items]
            finally:
                _active.discard(_vid)
            if _is_tuple:
                return "tuple:(" + ", ".join(_parts) + ")"
            return "list:[" + ", ".join(_parts) + "]"
        if _safe_isinstance(v, dict):
            _vid = id(v)
            if _vid in _active:
                return "dict:{...}"
            try:
                _items = list(dict.items(v))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _tagged = sorted(
                    (_safe_type_name(_k), _tag(_k, depth + 1),
                     _tag(_child, depth + 1))
                    for _k, _child in _items)
                _parts = [_tk + ": " + _tv
                          for _tn, _tk, _tv in _tagged]
            finally:
                _active.discard(_vid)
            return "dict:{" + ", ".join(_parts) + "}"
        if _safe_isinstance(v, (set, frozenset)):
            _is_frozen = _safe_isinstance(v, frozenset)
            _vid = id(v)
            if _vid in _active:
                return "set:{...}"
            try:
                if _is_frozen:
                    _items = list(frozenset.__iter__(v))
                else:
                    _items = list(set.__iter__(v))
            except BaseException:
                return _safe_str(v)
            _active.add(_vid)
            try:
                _parts = sorted(_tag(_c, depth + 1)
                                for _c in _items)
            finally:
                _active.discard(_vid)
            _body = "{" + ", ".join(_parts) + "}"
            return "frozenset:" + _body if _is_frozen else \
                "set:" + _body
        return ("obj:" + _safe_type_name(v) + ":"
                + _bounded_safe_str(v))

    try:
        return _tag(value, 0)
    except BaseException:
        try:
            return _bounded_safe_str(value)
        except BaseException:
            return f"<unrepresentable {_safe_type_name(value)}>"


def _plain_copy_keep_nonfinite(value: object) -> object:
    """Fresh plain rebuild of a value that checks._plain_copy
    rejects ONLY because of non-finite floats (Gate 1 wave 34,
    agent review 1 F1). The single difference from
    checks._plain_copy is that exact and coerced float leaves
    and float keys may be non-finite (NaN/inf); everything else
    is identical -- the same guarded reads (unbound C-level
    accessors, never a hostile __iter__ / items()), depth cap
    50, expanded-node budget 100000, memoized sharing,
    circular rejection, oversized-int rejection. The result is
    exact-plain by construction, so it can only fail loud at
    the write with ValueError (the wave-28 R28c policy) --
    never with a TypeError from a stateful flip, because the
    original object is never stored. Raises
    checks._NormalizationError for any other blocker (a set, a
    tuple key, circularity, too-deep nesting, an oversized int,
    an unreadable leaf). Wave 36 (agent review 1 O1): the
    guards catch BaseException as well as Exception, and the
    outer wrapper converts any BaseException escaping _copy
    (e.g. a KeyboardInterrupt / SystemExit from a hostile
    __class__ during the bare isinstance dispatch) to
    _NormalizationError -- the same guards checks._plain_copy
    got in wave 35. Its sole in-repo caller (_json_safe_echo)
    already catches BaseException, so this is defense-in-depth
    for a future direct caller; a genuine user interrupt
    arriving inside a hostile dunder is indistinguishable
    from a hostile one and is degraded the same way, the
    documented fail-closed trade-off for this path."""
    _memo: dict[int, object] = {}
    _sizes: dict[int, int] = {}
    _active: set[int] = set()

    def _copy(v: object, depth: int) -> tuple[object, int]:
        if depth > checks._PLAIN_MAX_DEPTH:
            raise checks._NormalizationError(
                "value too deeply nested")
        if v is None or type(v) is bool:
            return v, 1
        if type(v) is str:
            return v, 1
        if isinstance(v, str):
            try:
                return str.__str__(v), 1
            except BaseException:
                raise checks._NormalizationError(
                    "unreadable str value "
                    f"(type {_safe_type_name(v)})")
        if type(v) is int:
            if checks._oversized_int(v):
                raise checks._NormalizationError(
                    "integer exceeds the 4000-digit serialization "
                    "limit")
            return v, 1
        if isinstance(v, int):
            try:
                _plain_int = operator.index(v)
            except BaseException:
                raise checks._NormalizationError(
                    "unreadable int value "
                    f"(type {_safe_type_name(v)})")
            if checks._oversized_int(_plain_int):
                raise checks._NormalizationError(
                    "integer exceeds the 4000-digit serialization "
                    "limit")
            return _plain_int, 1
        if type(v) is float:
            return v, 1
        if isinstance(v, float):
            try:
                _plain_float = float(v)
            except BaseException:
                raise checks._NormalizationError(
                    "unreadable float value "
                    f"(type {_safe_type_name(v)})")
            return _plain_float, 1
        if isinstance(v, dict):
            vid = id(v)
            if vid in _active:
                raise checks._NormalizationError("circular value")
            if vid in _memo:
                return _memo[vid], _sizes[vid]
            try:
                items = list(dict.items(v))
            except BaseException:
                raise checks._NormalizationError(
                    "unreadable dict value "
                    f"(type {_safe_type_name(v)})")
            out: dict = {}
            _memo[vid] = out
            _active.add(vid)
            total = 1
            try:
                for k, child in items:
                    # Non-finite float keys are kept (they fail
                    # loud at the write, as a non-finite float
                    # leaf does); every other key goes through
                    # checks._plain_key as usual.
                    if type(k) is float:
                        pk = k
                    elif isinstance(k, float):
                        try:
                            pk = float(k)
                        except BaseException:
                            raise checks._NormalizationError(
                                "unreadable float dict key "
                                f"(type {_safe_type_name(k)})")
                    else:
                        pk = checks._plain_key(k)
                    pv, sz = _copy(child, depth + 1)
                    total += sz
                    if total > checks._PLAIN_MAX_EXPANDED_NODES:
                        raise checks._NormalizationError(
                            "expanded size exceeds budget")
                    # Wave 35 (agent review 2 F2): the same
                    # collision guard as checks._plain_copy --
                    # without it this rebuild would silently
                    # re-collapse a dict _plain_copy rejected
                    # for colliding keys, and _json_safe_echo
                    # would return the collapsed dict instead
                    # of falling through to the per-run echo.
                    if pk in out:
                        raise checks._NormalizationError(
                            "plain dict key collision: two "
                            "distinct keys normalize to the same "
                            "plain key "
                            f"(type {_safe_type_name(k)})")
                    out[pk] = pv
            finally:
                _active.discard(vid)
            _sizes[vid] = total
            return out, total
        if isinstance(v, (list, tuple)):
            vid = id(v)
            if vid in _active:
                raise checks._NormalizationError("circular value")
            if vid in _memo:
                return _memo[vid], _sizes[vid]
            try:
                if isinstance(v, list):
                    seq = list.__getitem__(v, slice(None))
                else:
                    seq = tuple.__getitem__(v, slice(None))
            except BaseException:
                raise checks._NormalizationError(
                    "unreadable sequence value "
                    f"(type {_safe_type_name(v)})")
            out_list: list = []
            _memo[vid] = out_list
            _active.add(vid)
            total = 1
            try:
                for child in seq:
                    pv, sz = _copy(child, depth + 1)
                    total += sz
                    if total > checks._PLAIN_MAX_EXPANDED_NODES:
                        raise checks._NormalizationError(
                            "expanded size exceeds budget")
                    out_list.append(pv)
            finally:
                _active.discard(vid)
            if isinstance(v, tuple):
                out_t = tuple(out_list)
                _memo[vid] = out_t
                _sizes[vid] = total
                return out_t, total
            _sizes[vid] = total
            return out_list, total
        raise checks._NormalizationError(
            "non-serializable value "
            f"(type {_safe_type_name(v)})")

    # Wave 36 (agent review 1 O1): mirror the checks._plain_copy
    # outer wrapper -- the bare isinstance() dispatch above can
    # itself raise on a hostile __getattribute__ / __class__
    # before any of _copy's own handlers run. A raise here is
    # unreadable evidence, never a crash: convert it to
    # _NormalizationError like every other unreadable shape.
    try:
        _plain, _size = _copy(value, 0)
    except checks._NormalizationError:
        raise
    except BaseException:
        raise checks._NormalizationError(
            "unreadable value "
            f"(type {_safe_type_name(value)})")
    return _plain


def _w41_value_expanded_size(value: object) -> object:
    """Expanded-node size of one exact-plain value, counting the
    same way _exact_plain_status does (a scalar is 1 node, a list
    is 1 + its children, a dict is 1 + its values -- dict keys
    are uncounted), or None when the value is not exact-plain
    (a subclass leaf, a set, a tuple key, a circular or too-deep
    container, an oversized int). Shared nodes inside the value
    are memoized, so a shared DAG counts once, exactly as the
    whole-map walk counts it. Gate 1 wave 41, worker D
    (R1-F3 / R3-F7): the per-entry budget for the
    assessed_exceptions map needs each entry's size on the same
    scale the whole-map budget uses, so the truncated map's
    expanded size (1 for the map + the kept values) is known to
    stay within _JSON_SAFE_MAX_EXPANDED_NODES without ever
    rendering the dropped entries. Only ever called on values
    that survived the per-entry _plain_copy oracle (so they are
    plain-copyable) or on an otherwise-exact too-big map (so
    they are exact-plain); the None return is a fail-closed
    guard for a value that turns out not to be measurable."""

    def _walk(v: object, depth: int) -> object:
        if depth > _JSON_SAFE_MAX_DEPTH:
            return None
        if v is None or type(v) is bool or type(v) is str:
            return 1
        if type(v) is int:
            if checks._oversized_int(v):
                return None
            return 1
        if type(v) is float:
            return 1
        if type(v) is list:
            _vid = id(v)
            if _vid in _active:
                return None
            if _vid in _memo:
                return _memo[_vid]
            try:
                _items = list.__getitem__(v, slice(None))
            except Exception:
                return None
            _active.add(_vid)
            _total = 1
            try:
                for _child in _items:
                    _sz = _walk(_child, depth + 1)
                    if _sz is None:
                        return None
                    _total += _sz
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        if type(v) is dict:
            _vid = id(v)
            if _vid in _active:
                return None
            if _vid in _memo:
                return _memo[_vid]
            try:
                _items = list(dict.items(v))
            except Exception:
                return None
            _active.add(_vid)
            _total = 1
            try:
                for _k, _child in _items:
                    if _k is not None and type(_k) is not bool \
                            and type(_k) is not str \
                            and type(_k) is not float:
                        if type(_k) is int:
                            if checks._oversized_int(_k):
                                return None
                        else:
                            return None
                    _sz = _walk(_child, depth + 1)
                    if _sz is None:
                        return None
                    _total += _sz
            finally:
                _active.discard(_vid)
            _memo[_vid] = _total
            return _total
        return None

    _memo: dict = {}
    _active: set = set()
    try:
        return _walk(value, 0)
    except BaseException:
        return None


def _w41_truncate_pairs(pairs: list) -> list:
    """Longest in-order prefix of (key, value) pairs whose
    expanded size as a flat map (1 for the map + each kept
    value's _w41_value_expanded_size, keys uncounted) stays
    within _JSON_SAFE_MAX_EXPANDED_NODES. A pair whose value
    is not measurable (size None) ends the prefix: it and
    everything after it are dropped, the fail-closed direction
    -- the kept map is then exact-plain and within budget, so
    _json_safe_echo returns it as a dict instead of
    stringifying the whole field. Gate 1 wave 41, worker D
    (R1-F3 / R3-F7)."""
    _kept: list = []
    _total = 1
    for _pair in pairs:
        _sz = _w41_value_expanded_size(_pair[1])
        if _sz is None:
            break
        if _total + _sz > _JSON_SAFE_MAX_EXPANDED_NODES:
            break
        _total += _sz
        _kept.append(_pair)
    return _kept


def _drop_unrepresentable_exceptions(key: object,
                                     value: object) -> object:
    """Echo input for the assessed_exceptions field with entries
    the reader rejects as unrepresentable removed (Gate 1 wave 37,
    worker C, R3-F2): _valid_coverage_exceptions rejects a str
    key/reason whose __str__ AND __repr__ both raise -- _safe_str
    degrades it to "<unrepresentable ...>" -- so adj1 coverage
    stays False; but the echo normalized the same map through
    checks._plain_copy / _plain_key, which read the str subclass
    via str.__str__ (genuine content, override-bypassing) and
    wrote clean plain text, so re-adjudication accepted it and
    coverage flipped False -> True. Dropping exactly the
    unrepresentable entries (the predicate is _is_unrenderable,
    the same gate _valid_coverage_exceptions uses -- wave 37
    merge: a _safe_str marker-prefix test over-matches a lying
    __str__ that RETURNS a string spelling "<unrepresentable
    ...", which the reader accepts, so the echo must keep it
    too) keeps adj2's valid set identical to adj1's: dropped
    entries were invalid at adj1 and stay absent at adj2, while
    every surviving entry echoes to its genuine content,
    exactly as _valid read it.
    Only the assessed_exceptions field is filtered (genuine key
    content "assessed_exceptions" -- the field adj1's readers
    consult by exact lookup); every other value is returned
    untouched, by identity, so the general echo path is
    unchanged. A repr-only str (W3 boundary: __str__ raises but
    __repr__ returns a string) is renderable and is kept, as is
    a LyingStr reason whose lie spells the marker text (V11:
    the lie is a readable rendering, so the reader accepts the
    genuine content at adj1 and the echo stores that genuine
    content, so adj2 accepts it the same way -- no flip either
    way).
    Wave 40 (worker D, R3-F3 echo laundering): the str-only
    predicate above misses every NON-str unrepresentable entry,
    and any such entry poisons the WHOLE field: the echo's
    _json_safe_echo rebuilds the map through checks._plain_copy,
    which rejects a non-str unrepresentable key/reason (an
    arbitrary object whose __str__/__repr__ both raise), a
    tuple key, a set value, or any other non-plain entry, and
    then stringifies the entire map with _bounded_safe_str --
    so adj1 accepted the genuine entry ('b', coverage True,
    build_kill False) while adj2 read a string, accepted
    nothing (coverage False, build_kill None), and the disk
    artifact permanently stored the stringified field. The
    reader (_valid_coverage_exceptions) accepts only str/str
    entries, so a non-str entry contributes nothing at adj1;
    dropping exactly the entries the echo cannot represent
    keeps adj2's valid set identical to adj1's. The drop test
    is therefore extended with a per-entry plain-copyability
    oracle: an entry is dropped when a single-entry
    checks._plain_copy of it raises (any BaseException), which
    is precisely the condition that would make the whole-map
    rebuild fail and the field stringify. Entries that survive
    are stored under their PLAIN key/value from that per-entry
    copy (genuine str.__str__ content for str subclasses, exact
    plain int/float/bool/None keys kept as-is), so a hostile
    __hash__ on a neighbouring key cannot abort the rebuild
    and the stored field is exactly what _json_safe_echo would
    have stored for those entries. Plain-key collisions
    resolve last-wins, matching _valid_coverage_exceptions'
    own valid[test] = reason loop; a collision can only
    produce a str plain key from two str keys with the same
    genuine content (which _valid also resolves last-wins),
    while non-str plain keys are invisible to _valid either
    way. When nothing is dropped the value is still returned
    untouched, by identity, so the general echo path and every
    all-plain map (including an int-keyed entry, which
    _plain_copy represents and _valid ignores) are unchanged.
    Any failure reading the map returns the value untouched --
    the echo's own fallbacks then apply, exactly as before.
    Wave 41 (worker D, R1-F3 / R3-F7): the oracle above
    cannot help a map whose every entry copies fine singly
    but whose whole-map size exceeds the plain-model budget
    (1 + entry count for a flat map) -- nothing is dropped,
    the map returns untouched, and _json_safe_echo stringifies
    it whole. The tail below therefore truncates such a map
    per entry (longest in-order prefix within the budget, via
    _w41_truncate_pairs) instead of returning it untouched,
    so the stored field stays a dict and the genuine entries
    in the prefix survive the echo and the disk round-trip;
    the same truncation applies to the kept set when the
    oracle already dropped entries."""
    try:
        if not _safe_isinstance(key, str):
            return value
        if str.__str__(key) != "assessed_exceptions":
            return value
        if not _safe_isinstance(value, dict):
            return value
        _items = list(dict.items(value))
    except BaseException:
        return value
    _dropped = False
    _plain_entries: list = []
    for _k, _v in _items:
        if _safe_isinstance(_k, str) and _is_unrenderable(_k):
            _dropped = True
            _plain_entries.append(None)
            continue
        if _safe_isinstance(_v, str) and _is_unrenderable(_v):
            _dropped = True
            _plain_entries.append(None)
            continue
        try:
            _one = checks._plain_copy({_k: _v})
            _plain_entries.append(next(iter(dict.items(_one))))
        except BaseException:
            _dropped = True
            _plain_entries.append(None)
    # Wave 41 (worker D, R1-F3 / R3-F7 whole-map budget): the
    # oracle above drops entries that fail singly, but a map
    # whose every entry copies fine singly can still exceed the
    # plain-model expanded-node budget as a whole (a flat map's
    # copy size is 1 + entry count, keys uncounted), and then
    # the whole-map rebuild in _json_safe_echo raises and the
    # field stringifies, losing every genuine entry -- adj1
    # accepts 'b' while adj2 accepts nothing, and the disk
    # artifact permanently stores the string. Instead of
    # returning such a map untouched, truncate it per entry:
    # keep the longest in-order prefix that fits the budget, so
    # the stored field stays a dict and the genuine entries in
    # the prefix survive the echo and the disk round-trip.
    # The same truncation applies to the kept set when the
    # oracle already dropped entries (R3-F7 mixed leg: 100,000
    # filler + one unrepresentable entry -- dropping the bad
    # entry alone leaves the kept map over budget).
    _kept_pairs = [pair for pair in _plain_entries
                   if pair is not None]
    if not _dropped:
        if _exact_plain_status(value) != "too-big":
            return value
        _dropped = True
    else:
        _kept_probe: dict = {}
        for _pair in _kept_pairs:
            _kept_probe[_pair[0]] = _pair[1]
        if _exact_plain_status(_kept_probe) != "too-big":
            return _kept_probe
    _kept_pairs = _w41_truncate_pairs(_kept_pairs)
    try:
        _kept: dict = {}
        for _pair in _kept_pairs:
            _kept[_pair[0]] = _pair[1]
        return _kept
    except BaseException:
        return value


def _json_safe_echo(value: object) -> object:
    """Echo an executor-supplied value into a result/artifact record
    only in a JSON-serializable form (Gate 1 wave 31, agent review 1
    M6 + sweep S5/S6): a set / arbitrary object stored verbatim
    survives the evaluation itself and then crashes main()'s
    json.dumps (allow_nan=False) when the artifact is written, so
    the crash lands after all the work is done and with no artifact.

    Wave 33 (agent review 1 F2/F3, R8 F1w32): the wave-31/32 rule
    -- "a list/dict passes through only when it dumps cleanly
    under the same allow_nan=False rule main() writes with" --
    was false for deep structures and for stateful ones, because
    the trial used json.dumps (C encoder: tolerates ~5000-deep
    nesting, never calls __len__) while the real write uses
    json.dump(..., indent=2) (pure-Python encoder: dies at ~994
    depth, consults __len__), and a stateful value can pass one
    dump and crash the next. The true rule, implemented here:

    - Plain JSON scalars pass through unchanged (a str subclass
      is coerced to a plain str, and a float -- including NaN/inf
      -- passes through verbatim).
    - A container built only from exact plain JSON types within
      the depth / expanded-node envelope (see
      _exact_plain_status) passes through identical.
    - Any other container is rebuilt as a FRESH plain container
      via checks._plain_copy (guarded reads that bypass hostile
      __len__/__iter__/items, depth capped at 50, circular and
      oversized values rejected): the stored value is plain
      storage, so no later dump can observe a different value
      than the echo saw. A _plain_copy success guarantees the
      write succeeds (plain types, depth <= 50, ints <= 4000
      digits, finite floats).
    - Only a container _plain_copy rejects whose ONLY blocker
      is a NaN/inf float passes through in NaN form -- and
      never as the original object: it is rebuilt FRESH with
      non-finite leaves kept (_plain_copy_keep_nonfinite, the
      same guarded reads as _plain_copy), so the stored value
      is exact-plain by construction and still FAILS LOUD at
      the write with ValueError under the wave-28 R28c policy
      (seeded out file intact), deterministically. Everything
      else _plain_copy rejects (a set, an arbitrary object, a
      tuple key, too-deep nesting, a stateful value) is
      coerced to a plain str via the bounded renderer
      _bounded_safe_str, which never expands a shared DAG.
      Wave 34 (agent review 1 F1): the wave-33 code
      distinguished the NaN case with trial json.dumps calls
      on the original value and returned it verbatim on a
      ValueError -- unsound for a stateful value, which can
      fail a trial with the NaN ValueError and flip to a set
      on the real write, so no trial dump can bless it."""
    if value is None or type(value) is bool or type(value) is int \
            or type(value) is float:
        return value
    if _safe_isinstance(value, str):
        return _safe_str(value)
    _status = _exact_plain_status(value)
    if _status == "plain":
        return value
    if _status == "too-big":
        # Otherwise exact but expanding past the plain-model
        # budget: checks._plain_copy would reject it too, and a
        # trial dump / str() would expand the same shared DAG
        # (wave 34, agent review 1 F5: a 26-node DAG cost 26 s
        # and a 235 MB string). Return a fixed placeholder
        # without rendering the value at all.
        return _JSON_SAFE_TOO_BIG_PLACEHOLDER
    try:
        return checks._plain_copy(value)
    except BaseException:
        pass
    # _plain_copy rejected it. Never return the original from
    # this branch: rebuild it fresh with non-finite float leaves
    # kept. The rebuild uses the same guarded reads as
    # _plain_copy, so a stateful __iter__ / items() is never
    # consulted, and the stored value is exact-plain by
    # construction. It succeeds exactly when the only blocker
    # was NaN/inf, in which case the fresh copy still fails loud
    # at the write with ValueError (R28c); any other blocker (a
    # set, a tuple key, circularity, depth, oversized int) makes
    # the rebuild raise too, and the value is stringified
    # through the bounded renderer.
    try:
        return _plain_copy_keep_nonfinite(value)
    except BaseException:
        return _bounded_safe_str(value)


# Wave 34 (agent review 2 F1 / review 3 #1/#3, review 1 F2):
# the key a _plain_key-rejected entry is stored under when its
# readable rendering would earn family credit. It starts with
# "<", so _probe_family returns None for it and for every
# " ~2" / " ~3" suffixed repeat (no family prefix starts with
# "<"). It is NOT unproducible by _plain_key: the exact genuine
# str "<non-plain key>" normalizes to itself, so a genuine key
# of that text and a rejected key share one collision group and
# the group suffixing in _assign_report_keys keeps both -- the
# marker's safety is its family-freedom plus the full-set
# collision guard, never uniqueness by itself.
_NON_PLAIN_KEY_MARKER = "<non-plain key>"


# Wave 36 (agent review 2 F1): sentinel default for the
# general-path reachability lookup. A bare dict.get miss
# returns None, which IS a legitimate stored field value, so
# the miss must be distinguishable from a stored None.
_W36_MISSING = object()


# Wave 35 (agent review 3, six items, one shared guard gap):
# the top-level report field names any reader consults by
# exact dict.get / dict[] (adjudication, coverage, stub
# readers, evaluate_batch). A _plain_key-rejected key whose
# rendering spells one of these names would be PROMOTED to
# that plain field by _report_key_base's old rule ("family-
# free, so keep the readable rendering") even when no
# genuine field of that name exists -- the first
# adjudication's record is built from the pre-promotion
# report, so adj1 and adj2 then disagree. _assign_report_
# keys diverts such a lone hostile rendering to
# _NON_PLAIN_KEY_MARKER instead; the diversion is group-
# aware, so a hostile rendering that collides WITH a
# genuine field keeps its " ~2" suffix (wave-34 pin) and
# only the lone shape is diverted.
_RESERVED_FIELD_NAMES = frozenset({
    "probe_results", "check_outcomes", "findings",
    "stub_coverage", "stub_touched_files", "variant_families",
    "metadata_touched_dirs", "assessed_exceptions",
    "audit_crashed", "adjudication", "task",
    "noop_validation", "environment", "crash", "counts",
    "execution_modes", "has_oracle", "has_tests", "notes",
    "skipped", "static_tables", "stub_touched_meta",
    "metadata_touched_meta", "oracle_unrunnable_cwd",
    "probe_environment_limitations",
    "reference_output_cwd_mismatch", "fidelity_inconclusive",
})


def _report_key_base(key: object) -> tuple:
    """Base normalized key for one report / run key, plus whether
    checks._plain_key accepted it (Gate 1 wave 34, agent review
    2 F1 / review 3 #1/#3 / review 1 F2).

    Accepted keys keep their _plain_key result, with any str
    instance coerced to an exact plain str via str.__str__ (a
    str subclass's genuine content, never its lying __str__).

    A key _plain_key rejects is NEVER normalized into a
    family-creditable string: its rendering is used
    as the base only when _probe_family returns None for it
    (the wave-33 readable-key behavior for tuple / frozenset /
    bytes / plain-object keys, whose renderings can never spell
    a family prefix); when the rendering WOULD earn family
    credit -- a lying __str__ / __repr__ spelling "stub_a",
    "oracle_1", or any other family prefix -- the entry is
    stored under _NON_PLAIN_KEY_MARKER instead. Wave 35
    (agent review 1 F1): the rendering is the BOUNDED
    deterministic rendering (_bounded_safe_str), never the
    unbounded _safe_str -- a shared-DAG key is measured in
    linear time and lands on the fixed over-budget
    placeholder instead of being expanded into a stored key
    hundreds of megabytes long. Wave 35 merge (reviews 1 F1
    + 2 F1, reconciled): the bounded rendering quotes
    str(-spoofed) keys ("'oracle_2'"), so a lying __str__
    spelling a family prefix looks family-free in the bounded
    form while its raw _safe_str form ("oracle_2") IS
    family-creditable -- and wave 34 stores exactly that
    shape under the marker (review 2 F1 / T6d). Non-container
    keys therefore ALSO check the raw form; either form
    earning family credit lands the entry on the marker.
    Containers skip the raw check: their bounded rendering is
    structural (bracket / brace / quote first) and can never
    spell a family prefix, and the raw form is the unbounded
    expansion the wave-35 bound exists to prevent. A " ~2" suffix
    does not de-family a run key ("stub_a ~2" still starts with
    "stub_"), so suffixing a hostile run key is not a fix; the
    marker lands the hostile run outside all family prefixes.
    Either way the returned base is an exact plain JSON key
    (exact str / int / float / bool / None) and cannot raise
    (BaseException aside, out of model). Collision with a
    genuine key of the same base is NOT resolved here -- the
    caller resolves it against the full key set in
    _assign_report_keys; a base alone is never a promise of
    uniqueness. A rendering that spells a reserved top-level
    field name is likewise NOT diverted here -- the diversion
    needs the whole group (whether a genuine field of that
    name is present), so _assign_report_keys applies it; see
    _RESERVED_FIELD_NAMES."""
    try:
        _pk = checks._plain_key(key)
        _accepted = True
    except Exception:
        _accepted = False
    if _accepted:
        if _safe_isinstance(_pk, str):
            try:
                _pk = str.__str__(_pk)
            except Exception:
                return _NON_PLAIN_KEY_MARKER, False
        return _pk, True
    try:
        _rendering = _bounded_safe_str(key)
    except Exception:
        return _NON_PLAIN_KEY_MARKER, False
    if _safe_isinstance(_rendering, str):
        try:
            _rendering = str.__str__(_rendering)
        except Exception:
            return _NON_PLAIN_KEY_MARKER, False
    else:
        return _NON_PLAIN_KEY_MARKER, False
    try:
        if _probe_family(_rendering) is not None:
            return _NON_PLAIN_KEY_MARKER, False
    except Exception:
        return _NON_PLAIN_KEY_MARKER, False
    # Merge reconciliation (wave 35 reviews 1 F1 + 2 F1): the
    # bounded rendering quotes str(-spoofed) keys
    # ("'oracle_2'"), so a lying __str__ that spells a family
    # prefix looks family-free in the bounded form while its raw
    # _safe_str form ("oracle_2") is family-creditable -- and
    # wave 34 stores exactly that shape under the marker
    # (review 2 F1 / T6d). For non-container keys (cheap to
    # render raw -- the R1-F1 DAG expansion is a container
    # shape, never a leaf __str__), also check the raw form;
    # either form earning family credit lands the entry on the
    # marker. Containers skip the raw check: their bounded
    # rendering is structural and can never spell a family
    # prefix, and the raw form is the unbounded expansion the
    # wave-35 bound exists to prevent.
    if not _safe_isinstance(
            key, (list, tuple, dict, set, frozenset,
                  bytes, bytearray)):
        try:
            _raw = _safe_str(key)
        except Exception:
            return _NON_PLAIN_KEY_MARKER, False
        try:
            if _safe_isinstance(_raw, str) and \
                    _probe_family(str.__str__(_raw)) is not None:
                return _NON_PLAIN_KEY_MARKER, False
        except Exception:
            return _NON_PLAIN_KEY_MARKER, False
    return _rendering, False


def _type_eq_slot(key: object) -> object:
    """The __eq__ slot a dict lookup actually consults for
    ``key`` (Gate 1 wave 37, agent review 1 F3): the first
    "__eq__" found in a class __dict__ walking type(key).__mro__.
    The MRO and each class __dict__ are read via
    type.__getattribute__ directly, never through attribute
    access on the class -- attribute access on a class goes
    through the metaclass's __getattribute__, so a metaclass
    returning str.__eq__ for the "__eq__" lookup masks a
    counting __eq__ defined in the class body (the wave-36
    _key_eq_is_stable read type(key).__eq__ and was fooled
    into the stable branch). Returns None when the slot cannot
    be read. object.__eq__ is found at worst, so None means
    the MRO itself was unreadable."""
    try:
        _cls = type(key)
        _mro = type.__getattribute__(_cls, "__mro__")
    except BaseException:
        return None
    try:
        for _c in _mro:
            try:
                _d = type.__getattribute__(_c, "__dict__")
            except BaseException:
                continue
            try:
                return _d["__eq__"]
            except BaseException:
                continue
    except BaseException:
        return None
    return None


def _key_eq_is_stable(key: object) -> bool:
    """True when a dict key's __eq__ is the exact builtin __eq__
    of its plain type (Gate 1 wave 36, agent review 2 F3): an
    exact str/int/float/bool/None key, or a subclass that does
    not override __eq__ at all (its __eq__ IS the base type's
    slot). A subclass overriding __eq__ -- lying, raising, or
    counting -- is NEVER stable, however its __eq__ behaves on
    any one call: a counting __eq__ can answer False to adj1's
    readers and True to the echo's lookup (or the reverse), so
    no fresh lookup can tell whether adj1 saw the field. A
    stateless always-True override is not stable either -- it
    is rescued only through the coverage-consequence check in
    _promotion_preserves_adjudication, never through a fresh
    lookup. Returns False when the __eq__ cannot be read.
    Wave 37 (agent review 1 F3): the slot is read from the
    class __dict__ along the MRO (_type_eq_slot), never via
    type(key).__eq__ -- a metaclass can mask that lookup with
    str.__eq__ while the class body defines a counting __eq__.
    A key whose type has a custom metaclass is unstable outright
    (backstop: the MRO walk above already bypasses the mask, but
    a metaclass that subverts attribute lookup cannot be trusted
    to have left any other slot readable either)."""
    try:
        if type(type(key)) is not type:
            return False
    except BaseException:
        return False
    _eq = _type_eq_slot(key)
    if _eq is None:
        return False
    if _safe_isinstance(key, str):
        return _eq is str.__eq__
    if type(key) is bool:
        return _eq is bool.__eq__
    if _safe_isinstance(key, int):
        return _eq is int.__eq__
    if _safe_isinstance(key, float):
        return _eq is float.__eq__
    if key is None:
        try:
            return _eq is type(None).__eq__
        except BaseException:
            return False
    return False


def _reserved_field(report: dict, name: str, default=None):
    """The value of reserved top-level field ``name`` on
    ``report``, resolved by genuine plain content (Gate 1 wave
    37, agent review 1 F2 / review 2 F2): the ONE shared reader
    for every reserved-field lookup on a hostile report. It
    iterates dict.items ONCE and never calls dict.get -- a
    dict.get(report, name) consults EVERY key in the hash
    bucket, so a bystander key with genuine content "zzz"
    (never reserved) whose __hash__ collides with the field
    name and whose __eq__ lies hijacks the lookup and hands
    adj1 a fabricated field, while the echo (which iterates
    items) stores the bystander harmlessly under "zzz" and
    adj2 sees the truth. Matching is by genuine plain content
    (checks._plain_key, i.e. str.__str__ for str keys), never
    by a lying __str__ and never by __eq__.

    Ownership mirrors the echo's keep rule, so adj1 and adj2
    read the same entry: among genuine-content matches the
    owner wins -- an exact plain str key first, else a
    _key_eq_is_stable key. A lone UNSTABLE match on any field
    outside _W37_CONSEQUENCE_FIELDS is invisible: the echo
    diverts such an entry outright, so adj1 must not see it
    either -- reading it would flip against the diverted adj2.
    Two stable matches are likewise invisible: the echo's owner
    rule diverts each when another stable same-base entry
    exists, so neither survives bare. For the
    consequence-checked fields (_W37_CONSEQUENCE_FIELDS), a
    lone unstable match is PROBED (one ``key == name`` call
    per match, insertion order, first True wins): those fields
    carry the consequence check, so the echo reconciles
    whatever adj1 reads -- and the probe preserves the pinned
    counting behavior (THRESH 0, stateless always-True, is read
    on every lookup, coverage True and dict preserved; THRESH
    3-5 flip after adj1's early reads, coverage False and
    the field stays stringified; always-False is never read).
    The probe consults __eq__ exactly once per read, as a
    dict.get would, so the flip points do not move. A raising
    __eq__ propagates, as it would out of dict.get (callers
    fail closed). Returns ``default`` when no owner matches.

    Raises checks._NormalizationError when the report container
    is unreadable, or when a lookup-relevant key is unreadable
    AND its __eq__ probe raises: a key whose hash collides with
    the target name and whose genuine content cannot be read,
    whose __eq__ a dict.get for the name would consult and
    which raises there (a __class__-spoofed key whose
    str.__eq__ slot rejects it, e.g. Evil2 on "findings":
    wave-36 V4 must stay a clean ValueError). A hash-colliding
    unreadable key whose __eq__ answers cleanly (LyingObj) is
    passed by, exactly as dict.get passes it by. A key whose
    hash raises is skipped, not raised: dict.get never
    re-hashes a stored key, so an armed-hash key is never
    consulted by a lookup either.
    Callers keep their fail-closed guards around this call."""
    try:
        _items = list(dict.items(report))
    except BaseException:
        raise checks._NormalizationError(
            "unreadable report container "
            f"(type {_safe_type_name(report)})")
    _first_stable = None
    _stable_count = 0
    _unstable_matches: list = []
    try:
        _target_hash = hash(name)
    except BaseException:
        _target_hash = None
    for _k, _v in _items:
        try:
            _pk = checks._plain_key(_k)
        except BaseException:
            # Wave 38 (agent review 1 F2 / review 8 F1 / review
            # 6 section 1 / review 7 D1-D2): a _plain_key-
            # rejected key whose bounded rendering is over budget
            # is a shared-DAG-scale key -- hashing it walks the
            # full expansion (~2**25 leaves for the 26-node DAG,
            # ~0.4 s per hash) on EVERY reserved-field read (7
            # hashes per adjudication on wave 37). The bounded
            # renderer measures distinct nodes only, so it
            # rejects the DAG in linear time; skip the
            # hash-and-probe for such a key. The echo stores it
            # under exactly this placeholder, never as a
            # reserved field, so passing it by matches adj2.
            # The check is identity against the placeholder
            # constant itself: only the renderer's over-budget
            # paths return that object, so a small key whose
            # genuine rendering merely spells the placeholder
            # text keeps the old path. A key small enough to
            # render keeps the exact old hash-and-probe below
            # (the __class__-spoofed Evil2 shape is small and
            # is unaffected -- wave-36 V4 stays a clean
            # ValueError). A rendering failure falls through to
            # the old path. Residual: a crafted over-budget key
            # whose hash collides with a reserved name and
            # whose __eq__ raises or answers True loses the
            # dict.get-mirror probe here; no existing test
            # covers that shape (it needs a hash-collision
            # preimage inside an over-budget expansion).
            try:
                if _bounded_safe_str(_k) \
                        is _JSON_SAFE_UNRENDERABLE_PLACEHOLDER:
                    continue
            except BaseException:
                pass
            # Unreadable key: only lookup-relevant when its
            # hash collides with the target name -- then mirror
            # dict.get exactly: probe its __eq__ once. If the
            # probe raises, a dict.get for the name would raise
            # too, so this read raises (fail closed -- the
            # __class__-spoofed Evil2 shape, whose str.__eq__
            # slot rejects a non-str: wave-36 V4 must stay a
            # clean ValueError). If the probe answers (True or
            # False), the key is passed by: a _plain_key-
            # rejected key is never the field's owner (the echo
            # never promotes one to a reserved field), and a
            # lying __str__ that spells the field name with a
            # well-behaved __eq__ (LyingObj) is exactly what
            # dict.get skips past on its way to the genuine key.
            # A key whose hash raises is skipped, not raised:
            # dict.get never re-hashes a stored key.
            if _target_hash is not None:
                try:
                    _kh = hash(_k)
                except BaseException:
                    continue
                if _kh == _target_hash:
                    try:
                        _hit = _w38_probe_checked(_k, name, report)
                    except BaseException:
                        raise checks._NormalizationError(
                            "unreadable lookup-relevant report key "
                            f"(type {_safe_type_name(_k)})")
            continue
        if _pk != name:
            continue
        if type(_k) is str:
            return _v
        if _key_eq_is_stable(_k):
            _stable_count += 1
            if _first_stable is None:
                _first_stable = _v
        else:
            _unstable_matches.append((_k, _v))
    if _stable_count == 1:
        return _first_stable
    if _stable_count == 0 and name in _W37_CONSEQUENCE_FIELDS:
        # Consequence-checked fields only: probe each lone
        # unstable genuine match once, insertion order, first
        # __eq__-True wins -- the dict.get probe the echo's
        # consequence check reconciles. Any other reserved
        # field falls through to default: the echo diverts a
        # lone unstable entry there outright, so adj1 must not
        # read it. (Wave 37 merge: the set is the nine
        # _W37_CONSEQUENCE_FIELDS, not just probe_results /
        # audit_crashed -- worker B's R2-F1 fix puts the
        # consequence check on all nine, so adj1 must read a
        # lone unstable genuine match on any of them, exactly
        # as dict.get would, or the check has nothing to keep.)
        for _k, _v in _unstable_matches:
            if _w38_probe_checked(_k, name, report):
                return _v
    return default


def _reserved_field_by_identity(report: dict, key: object):
    """The value stored under the exact key OBJECT ``key``
    (Gate 1 wave 37, agent review 2 F2): the reachability
    lookup for the echo. It iterates dict.items once and
    matches by identity (``is``), never by dict.get -- a
    dict.get for the field name consults a counting twin
    inserted first and returns the LYING twin's value, so the
    genuine entry's own reachability test answers about the
    wrong entry and the genuine entry is diverted along with
    the lying one. Returns _W36_MISSING when the exact object
    is absent (or the container is unreadable)."""
    try:
        _items = list(dict.items(report))
    except BaseException:
        return _W36_MISSING
    for _k, _v in _items:
        if _k is key:
            return _v
    return _W36_MISSING


# Wave 37 (agent review 2 R2-F1): the reserved fields whose
# diversion can move adj1's adjudication record -- the fields
# the adjudication / coverage path reads (via _reserved_field):
# probe_results, check_outcomes, stub_coverage, audit_crashed,
# findings, assessed_exceptions (adjudicate_report,
# _coverage_complete, _check_evidence_consistent,
# _valid_coverage_exceptions), plus stub_touched_files and
# metadata_touched_dirs (the stub-mutation corroboration in
# _stub_content_mutated / _stub_metadata_mutated, both read by
# _coverage_complete) and noop_validation (read by
# _noop_validation_consistent, also read by
# _coverage_complete). Every other reserved field is read by
# no adjudication record computation, so an unstable key on
# one of those is still diverted outright. An unstable key on
# a field in this set may keep its base when the consequence
# check proves the promotion leaves adj1's adjudication
# unchanged.
_W37_CONSEQUENCE_FIELDS = frozenset({
    "probe_results", "audit_crashed", "findings",
    "check_outcomes", "stub_coverage", "assessed_exceptions",
    "stub_touched_files", "metadata_touched_dirs",
    "noop_validation",
})


# Wave 37 (agent review 2 R2-F1): re-entrancy depth of
# _promotion_preserves_adjudication. The full-record stage
# runs a nested adjudicate_report, whose echo re-enters this
# check for any other unstable reserved entry; those nested
# calls fail closed immediately (their report is discarded,
# only the outer record is compared), which bounds the work
# to one nested adjudication per top-level call instead of a
# factorial blowup over the unstable reserved bases.
_W37_CONSEQUENCE_DEPTH = 0


# Wave 38 (worker B, R1-F1 D3-mutating-b): bound on adjudication
# attempts in adjudicate_report. A report key whose __eq__
# mutates the report mid-computation (plants audit_crashed,
# deletes probe_results) makes the first attempt's record a
# computation over a moving target, so the attempt is discarded
# and the adjudication re-runs on the mutated report; each
# re-run re-snapshots, so a key that mutates on every read
# terminates here instead of recursing forever (fail closed
# with ValueError, the corrupt-input rejection).
_W38_MAX_ADJUDICATION_ATTEMPTS = 4


# Wave 40 (worker C, defects 3 + 4 -- digest blindness and
# counting-key + mixed-keys comparison): content digests that
# never go blind on the shapes _w39_canonical_digest cannot
# render. _w39_canonical_digest keeps its exact wave-39
# contract (json.dumps(sort_keys=True) of the echo, or the
# _W39_DIGEST_UNRENDERABLE sentinel on any failure -- panel
# scripts pin the sentinel return), so the detector pairs
# each primary digest with a second digest taken at the same
# entry moment: _w40_canonical_digest. The second digest is
# total -- it never returns the sentinel and never raises --
# so a nested mutation inside a value the primary digest
# cannot render is still visible to the detector. Two blind
# shapes, two mechanisms:
# (a) mixed int/str keys (or any other unorderable keys): the
# echo keeps them and sort_keys=True raises, so the primary
# digest is the sentinel at both ends. The secondary digest
# falls back to _w40_tolerant_dumps, a canonical
# serialization that sorts dict keys by (type name, repr)
# instead of by the keys themselves, so it can never raise
# on key order and still distinguishes content (a verdict
# flipped or an entry deleted inside the value changes the
# rendering).
# (b) the echo is a fixed placeholder string (too-big: the
# value expands past 100000 nodes; unrenderable: the bounded
# renderer gave up): the primary digest is the JSON of that
# constant, identical for every value of the shape. The
# secondary digest is _w40_content_hash, a sha256 over a
# bounded walk of the ORIGINAL value that counts DISTINCT
# nodes (a shared node is visited once and referenced after,
# so a doubling DAG costs linear time, never the expanded
# size) and caps depth at 50 and distinct nodes at 1000000.
# A nested verdict flip inside a 100001-element padded value
# changes the hash; an unchanged value hashes identically.
# The cyclic stub_coverage shape that motivated the wave-39
# carve-out is unaffected: its echo is a content rendering
# (not a placeholder), so both digests are that rendering's
# JSON at entry and at check and it still converges with no
# spurious re-run (pinned by
# test_w39a_cyclic_stub_coverage_no_spurious_rerun).
_W40_DIGEST_MAX_DEPTH = 50
_W40_DIGEST_MAX_NODES = 1000000
_W40_CONTENT_DIGEST_PREFIX = "__w40content:"
_W40_CANON_DIGEST_PREFIX = "__w40canon:"
_W40_PLACEHOLDER_DIGESTS = frozenset({
    json.dumps(_JSON_SAFE_TOO_BIG_PLACEHOLDER),
    json.dumps(_JSON_SAFE_UNRENDERABLE_PLACEHOLDER),
})


def _w40_structural_token(value: object) -> str:
    """Structural token for a container: type, length, and the
    type names of the first few elements/keys. Never expands
    the container and never renders a nested value -- repr()
    of a nested / shared structure expands it (a doubling DAG
    renders 2**22 leaves), so a bounded repr must never call
    repr() on a container."""
    try:
        _n = len(value)
    except BaseException:
        _n = -1
    _names: list = []
    try:
        if _safe_isinstance(value, dict):
            _names = [type(_k).__name__
                      for _k in list(dict.keys(value))[:8]]
        elif _safe_isinstance(value, (list, tuple)):
            if _safe_isinstance(value, tuple):
                _get = tuple.__getitem__
                _ln = tuple.__len__(value)
            else:
                _get = list.__getitem__
                _ln = list.__len__(value)
            _names = [type(_get(value, _j)).__name__
                      for _j in range(min(_ln, 8))]
        else:
            for _x in value:
                _names.append(type(_x).__name__)
                if len(_names) >= 8:
                    break
    except BaseException:
        _names = []
    return "<%s:%s:%s>" % (type(value).__name__, _n,
                           ",".join(_names))


def _w40_bounded_repr(value: object) -> str:
    """Guarded repr, truncated to 500 chars (plus length).
    Never raises; used only for sort tokens and leaf
    renderings inside the wave-40 digests. Containers render
    as structural tokens (see _w40_structural_token), never
    via repr(), and a str is sliced before it is repr'd --
    repr() of a nested / shared container, or of a huge
    string, builds the whole expansion first and only then
    truncates (a doubling DAG key cost 9 s that way)."""
    try:
        if _safe_isinstance(value, str):
            try:
                _s = str.__str__(value)
            except BaseException:
                return "<unrepresentable str>"
            if len(_s) > 500:
                return repr(_s[:500]) + "...<%d chars>" % len(_s)
            return repr(_s)
        if _safe_isinstance(value, (dict, list, tuple, set, frozenset)):
            return _w40_structural_token(value)
        _r = repr(value)
    except BaseException:
        return "<unrepresentable %s>" % _safe_type_name(value)
    if not _safe_isinstance(_r, str):
        return "<unrepresentable %s>" % _safe_type_name(value)
    try:
        _r = str.__str__(_r)
    except BaseException:
        return "<unrepresentable %s>" % _safe_type_name(value)
    if len(_r) > 500:
        return _r[:500] + "...<%d chars>" % len(_r)
    return _r


def _w40_key_sort_token(key: object) -> tuple:
    """Total sort key for a dict key: (type name, bounded
    repr). Never raises and never consults the key's
    __eq__ or __hash__ -- the ordering json.dumps
    (sort_keys=True) cannot provide for mixed-type keys."""
    try:
        return (str(type(key)), _w40_bounded_repr(key))
    except BaseException:
        return ("<unknown>", "")


def _w40_tolerant_dumps(value: object) -> str:
    """Canonical serialization of ``value`` that never raises
    on key order (wave 40, defects 3 + 4): dict keys sort by
    _w40_key_sort_token instead of by the keys themselves, so
    mixed int/str keys (which raise TypeError under
    json.dumps(sort_keys=True)) serialize deterministically.
    Keys render type-tagged (["int", 1] vs ["str", "1"]) so
    the int/str key tie json.dumps erases stays
    distinguished; tuples render tagged ({"$tuple": [...]})
    so a tuple stays distinct from a list; sets render with
    elements sorted by their own rendering, so hash-seed
    order never leaks in. Total: cycles render as
    "<w40-cycle>", depth past 50 as "<w40-depth>", past
    1000000 visited nodes as "<w40-nodes>"; a shared node
    renders in full once and as "<w40-ref:N>" after, so a
    doubling DAG costs linear time in distinct nodes, never
    the expanded size; any unexpected failure degrades to a
    type-plus-id token (distinct objects stay distinct, so
    an equality comparison using this rendering fails
    closed)."""
    _active: set = set()
    _seen: dict = {}
    _count = {"n": 0}

    def _render(v: object, depth: int) -> str:
        _count["n"] += 1
        if _count["n"] > _W40_DIGEST_MAX_NODES:
            return '"<w40-nodes>"'
        if depth > _W40_DIGEST_MAX_DEPTH:
            return '"<w40-depth>"'
        if v is None:
            return "null"
        if type(v) is bool:
            return "true" if v else "false"
        if type(v) is int:
            try:
                return repr(v)
            except BaseException:
                try:
                    _n = v.bit_length()
                    _h = hashlib.sha256(
                        v.to_bytes((_n + 8) // 8 or 1, "little",
                                   signed=True)).hexdigest()
                    return '"<int:%d:%s>"' % (_n, _h)
                except BaseException:
                    return '"<int>"'
        if type(v) is float:
            try:
                return repr(v)
            except BaseException:
                return '"<float>"'
        if _safe_isinstance(v, str):
            try:
                return json.dumps(str.__str__(v))
            except BaseException:
                return '"<str>"'
        if _safe_isinstance(v, dict):
            _i = id(v)
            if _i in _active:
                return '"<w40-cycle>"'
            if _i in _seen:
                return '"<w40-ref:%d>"' % _seen[_i]
            try:
                _items = list(dict.items(v))
            except BaseException:
                return '"<w40-unreadable-dict>"'
            _seen[_i] = len(_seen)
            _active.add(_i)
            try:
                _keyed = []
                for _k, _val in _items:
                    try:
                        _kr = json.dumps([type(_k).__name__, _k])
                    except BaseException:
                        _kr = json.dumps([type(_k).__name__,
                                          _w40_bounded_repr(_k)])
                    _keyed.append((_w40_key_sort_token(_k), _kr,
                                   _render(_val, depth + 1)))
                _keyed.sort(key=lambda _t: _t[0])
                return "{" + ",".join(
                    _kr + ":" + _vr for _, _kr, _vr in _keyed) + "}"
            finally:
                _active.discard(_i)
        if _safe_isinstance(v, (list, tuple)):
            _i = id(v)
            if _i in _active:
                return '"<w40-cycle>"'
            if _i in _seen:
                return '"<w40-ref:%d>"' % _seen[_i]
            try:
                if _safe_isinstance(v, tuple):
                    _n = tuple.__len__(v)
                    _items = [tuple.__getitem__(v, _j)
                              for _j in range(_n)]
                else:
                    _n = list.__len__(v)
                    _items = [list.__getitem__(v, _j)
                              for _j in range(_n)]
            except BaseException:
                try:
                    _items = list(v)
                except BaseException:
                    return '"<w40-unreadable-seq>"'
            _seen[_i] = len(_seen)
            _active.add(_i)
            try:
                _parts = [_render(_x, depth + 1) for _x in _items]
            finally:
                _active.discard(_i)
            if _safe_isinstance(v, tuple):
                return '{"$tuple":[' + ",".join(_parts) + "]}"
            return "[" + ",".join(_parts) + "]"
        if _safe_isinstance(v, (set, frozenset)):
            _i = id(v)
            if _i in _active:
                return '"<w40-cycle>"'
            if _i in _seen:
                return '"<w40-ref:%d>"' % _seen[_i]
            try:
                if type(v) is set:
                    _items = list(set.__iter__(v))
                elif type(v) is frozenset:
                    _items = list(frozenset.__iter__(v))
                else:
                    _items = list(v)
            except BaseException:
                return '"<w40-unreadable-set>"'
            _seen[_i] = len(_seen)
            _active.add(_i)
            try:
                _parts = sorted(_render(_x, depth + 1)
                                for _x in _items)
            finally:
                _active.discard(_i)
            _tag = "$set" if type(v) is set else "$frozenset"
            return '{"%s":[%s]}' % (_tag, ",".join(_parts))
        return json.dumps("<%s:%s>" % (type(v).__name__,
                                       _w40_bounded_repr(v)))

    try:
        return _render(value, 0)
    except BaseException:
        return '"<w40-error:%s:%d>"' % (type(value).__name__,
                                        id(value))


def _w40_content_hash(value: object) -> str:
    """sha256 hex over a bounded walk of ``value``'s content
    (wave 40, defect 3 -- the too-big / unrenderable
    placeholder shapes): the walk counts DISTINCT nodes (a
    shared node is fed in full once and referenced by index
    after, so a doubling DAG costs linear time in distinct
    nodes, never the expanded size), caps depth at 50 and
    visited nodes at 1000000, and never consults a hostile
    __eq__ / __hash__ / __len__ / __iter__ (unbound C
    accessors only, everything guarded). Dict keys sort by
    _w40_key_sort_token; set elements sort the same way.
    Total: any unexpected failure returns an error token
    naming the value's type and id (distinct objects stay
    distinct)."""
    _h = hashlib.sha256()
    _active: dict = {}
    _seen: dict = {}
    _count = {"n": 0}

    def _feed(v: object, depth: int) -> None:
        _count["n"] += 1
        if _count["n"] > _W40_DIGEST_MAX_NODES:
            _h.update(b"\x00nodes")
            return
        if depth > _W40_DIGEST_MAX_DEPTH:
            _h.update(b"\x00depth")
            return
        if v is None:
            _h.update(b"\x00none")
            return
        if type(v) is bool:
            _h.update(b"\x00bool1" if v else b"\x00bool0")
            return
        if type(v) is int:
            try:
                _h.update(b"\x00int" + repr(v).encode("utf-8"))
            except BaseException:
                try:
                    _n = v.bit_length()
                    _h.update(b"\x00int#" + str(_n).encode("utf-8") +
                              hashlib.sha256(
                                  v.to_bytes((_n + 8) // 8 or 1,
                                             "little",
                                             signed=True)).digest())
                except BaseException:
                    _h.update(b"\x00int?")
            return
        if type(v) is float:
            try:
                _h.update(b"\x00float" + repr(v).encode("utf-8"))
            except BaseException:
                _h.update(b"\x00float?")
            return
        if _safe_isinstance(v, str):
            try:
                _s = str.__str__(v)
            except BaseException:
                _h.update(b"\x00str?")
                return
            _h.update(b"\x00str" + str(len(_s)).encode("utf-8") + b":")
            for _i in range(0, len(_s), 65536):
                try:
                    _h.update(_s[_i:_i + 65536].encode(
                        "utf-8", "surrogatepass"))
                except BaseException:
                    _h.update(_s[_i:_i + 65536].encode(
                        "utf-8", "replace"))
            return
        if _safe_isinstance(v, (dict, list, tuple, set, frozenset)):
            _i = id(v)
            if _i in _active:
                _h.update(b"\x00cycle" +
                          str(_active[_i]).encode("utf-8"))
                return
            if _i in _seen:
                _h.update(b"\x00ref" + str(_seen[_i]).encode("utf-8"))
                return
            _idx = len(_seen)
            _seen[_i] = _idx
            _active[_i] = _idx
            try:
                if _safe_isinstance(v, dict):
                    try:
                        _n = dict.__len__(v)
                    except BaseException:
                        _n = -1
                    _h.update(b"\x00dict" + str(_n).encode("utf-8"))
                    try:
                        _items = list(dict.items(v))
                    except BaseException:
                        _h.update(b"\x00unreadable")
                        return
                    _items.sort(
                        key=lambda _kv: _w40_key_sort_token(_kv[0]))
                    for _k, _val in _items:
                        _h.update(b"\x00key")
                        _feed(_k, depth + 1)
                        _feed(_val, depth + 1)
                elif _safe_isinstance(v, (list, tuple)):
                    _tag = b"\x00tuple" if _safe_isinstance(v, tuple) \
                        else b"\x00list"
                    try:
                        if _safe_isinstance(v, tuple):
                            _n = tuple.__len__(v)
                            _items = [tuple.__getitem__(v, _j)
                                      for _j in range(_n)]
                        else:
                            _n = list.__len__(v)
                            _items = [list.__getitem__(v, _j)
                                      for _j in range(_n)]
                    except BaseException:
                        try:
                            _items = list(v)
                        except BaseException:
                            _h.update(b"\x00unreadable")
                            return
                    _h.update(_tag + str(len(_items)).encode("utf-8"))
                    for _x in _items:
                        _feed(_x, depth + 1)
                else:  # set / frozenset
                    _tag = b"\x00frozenset" if \
                        _safe_isinstance(v, frozenset) else b"\x00set"
                    try:
                        if type(v) is set:
                            _items = list(set.__iter__(v))
                        elif type(v) is frozenset:
                            _items = list(frozenset.__iter__(v))
                        else:
                            _items = list(v)
                    except BaseException:
                        _h.update(b"\x00unreadable")
                        return
                    _h.update(_tag + str(len(_items)).encode("utf-8"))
                    _items.sort(key=_w40_key_sort_token)
                    for _x in _items:
                        _feed(_x, depth + 1)
            finally:
                del _active[_i]
            return
        try:
            _r = _w40_bounded_repr(v)
        except BaseException:
            _r = ""
        _h.update(b"\x00obj" + type(v).__name__.encode(
            "utf-8", "replace") + b":" + _r.encode("utf-8", "replace"))

    try:
        _feed(value, 0)
        return _h.hexdigest()
    except BaseException:
        return "error:%s:%d" % (type(value).__name__, id(value))


def _w40_canonical_digest(value: object) -> str:
    """Never-blind content digest of ``value`` (wave 40,
    defect 3): the second digest adjudicate_report pairs with
    _w39_canonical_digest's primary at entry. Total: never
    raises, never returns _W39_DIGEST_UNRENDERABLE. For
    ordinary values it is exactly the primary's rendering, so
    entry and check agree exactly when the primaries agree;
    it only differs from the primary where the primary is
    blind -- a fixed-placeholder echo hashes the original
    value's content, and a dumps failure falls back to the
    key-type-tolerant _w40_tolerant_dumps of the echo."""
    try:
        _echo = _json_safe_echo(value)
    except BaseException:
        return _W40_CANON_DIGEST_PREFIX + _w40_tolerant_dumps(value)
    if _echo is _JSON_SAFE_TOO_BIG_PLACEHOLDER or \
            _echo is _JSON_SAFE_UNRENDERABLE_PLACEHOLDER:
        try:
            return _W40_CONTENT_DIGEST_PREFIX + _w40_content_hash(value)
        except BaseException:
            return _W40_CANON_DIGEST_PREFIX + _w40_tolerant_dumps(value)
    try:
        return json.dumps(_echo, sort_keys=True, default=repr)
    except BaseException:
        return _W40_CANON_DIGEST_PREFIX + _w40_tolerant_dumps(_echo)


def _w37_records_equal(a, b) -> bool:
    """True when two adjudication records are content-equal
    (Gate 1 wave 37, agent review 2 R2-F1): the full-record
    comparison for _promotion_preserves_adjudication. Both
    records are plain JSON-safe dicts built by
    adjudicate_report, so a canonical JSON digest (sorted
    keys, hostile values repr'd) is an exact content
    comparison; any failure (an unreadable record, a
    circular value) is unequal, fail closed.
    Wave 40 (worker C, defect 4): a record carrying mixed
    int/str dict keys makes json.dumps(sort_keys=True) raise
    TypeError, so the old except returned False for a record
    compared to ITSELF -- the promotion check failed closed
    and diverted a genuine probe_results entry. The fast path
    is unchanged; on failure the comparison falls back to
    _w40_tolerant_dumps, which sorts keys by (type, repr)
    and can never raise on key order. Only a failure of the
    fallback itself still returns False, fail closed."""
    try:
        _da = json.dumps(a, sort_keys=True, default=repr)
        _db = json.dumps(b, sort_keys=True, default=repr)
    except BaseException:
        try:
            return _w40_tolerant_dumps(a) == _w40_tolerant_dumps(b)
        except BaseException:
            return False
    return _da == _db


def _promotion_preserves_adjudication(items, base, candidate,
                                      record, decisions=None) -> bool:
    """True when storing ``candidate`` under the exact bare
    ``base`` key would leave adj1's adjudication unchanged
    (Gate 1 wave 36, agent review 2 F1/F3): the consequence
    check for a key whose __eq__ is NOT identity-stable, where
    a fresh dict.get lookup cannot tell whether adj1 saw the
    field (a counting __eq__ answers differently on different
    calls, and by echo time its counter has already passed
    the flip point, so it is indistinguishable from a
    stateless always-True __eq__).

    The check rebuilds the report from the echo snapshot with
    only this entry overridden to the exact bare key, then
    compares the two adjudication fields the overridden field
    can move -- coverage_complete (via _coverage_complete,
    which a crashed report fails by definition) and
    adjudication_complete (pending flags are unchanged by the
    override; a crash flag override moves it exactly when the
    candidate is True). The rebuild EXCLUDES every snapshot
    entry sharing the target base before storing the exact key:
    adj2's report never contains the hostile key object (the
    echo rebuild stores exact plain keys only), so the
    hypothetical must not consult its __eq__ either -- keeping
    it would let a raising __eq__ break the store, and would
    let a lying __eq__ answer the hypothetical's own lookup
    instead of the candidate. Excluding the genuine owner too
    is deliberate: the check answers "candidate wins the bare
    name", the one outcome the genuine entry cannot already
    guarantee (if the genuine entry wins, adj2 trivially
    repeats adj1, which read exactly that value). For
    "probe_results" the crash flag is unchanged, so the pair
    reduces to coverage; for "audit_crashed" both components
    are live, which matters: a True crash entry promoted into
    a report whose adj1 coverage is False for an unrelated
    reason (incomplete checks, no pending flags) would flip
    adjudication_complete True -> False even though coverage
    stays False, so a coverage-only comparison would wrongly
    keep it. The hypothetical is built from the snapshot,
    never by mutating the live report, and every step is
    guarded: any failure (a raising __eq__ during
    construction, an unreadable record) returns False, fail
    closed. The pair above is a NECESSARY condition only,
    never the verdict (wave 37, agent review 2 R2-F1): a
    findings / check_outcomes / stub_coverage /
    assessed_exceptions promotion also moves validated-defect
    / flag counts, accepted_coverage_exceptions, and the
    record's own stub_coverage field, none of which the pair
    can see (an assessed_exceptions promotion flips
    accepted_coverage_exceptions with coverage unchanged).
    When the pair passes, the check therefore rebuilds the
    FULL adjudication of the hypothetical report (a nested
    adjudicate_report under the same decisions -- the outer
    call's decisions, already normalized to a plain copy
    without coverage_exceptions by echo time; the exceptions
    themselves were applied to the report, so the
    hypothetical carries them) and compares the whole record
    with adj1's: the promotion preserves adjudication exactly
    when every record field matches. The nested call's echo
    runs after its record is built and echoes the plain
    record through unchanged, so the record compared here
    carries the pre-echo record's content; the nested call
    may re-enter
    this check for another unstable reserved entry, but those
    calls fail closed at the depth guard below (their report
    is discarded), so the nesting costs one adjudication per
    top-level call. Any failure (a raising nested
    adjudication, an unreadable record) returns False, fail
    closed. Only the fields in _W37_CONSEQUENCE_FIELDS use
    this check -- they are exactly the reserved fields whose
    diversion can move the adjudication record; an unstable
    key on any other reserved field is diverted outright.
    This closes the wave-36 documented residual (a stateless
    always-True __eq__ on findings / check_outcomes /
    stub_coverage / assessed_exceptions was diverted though
    adj1 saw it)."""
    global _W37_CONSEQUENCE_DEPTH
    if _W37_CONSEQUENCE_DEPTH:
        # Re-entrant call from the echo of a nested
        # adjudication started by this check: the nested
        # report is discarded, so fail closed without running
        # another nested adjudication.
        return False
    _W37_CONSEQUENCE_DEPTH += 1
    try:
        return _w37_promotion_check(items, base, candidate,
                                    record, decisions)
    finally:
        _W37_CONSEQUENCE_DEPTH -= 1


def _w37_promotion_check(items, base, candidate, record,
                         decisions=None) -> bool:
    """The pair + full-record stages of
    _promotion_preserves_adjudication (Gate 1 wave 37, agent
    review 2 R2-F1), split out so the depth guard in the
    public function stays a thin wrapper. The pair stage is
    the wave-36 check verbatim -- a necessary condition, kept
    as a cheap short-circuit so a promotion the pair already
    blocks never pays for a nested adjudication. The
    full-record stage runs only when the pair passes: rebuild
    the adjudication of the hypothetical report (candidate
    under the exact bare key) under the same decisions and
    compare the whole record with adj1's."""
    try:
        _adj1_cov = record["coverage_complete"]
        _adj1_complete = record["adjudication_complete"]
        _pending = record["pending_flags"]
    except BaseException:
        return False
    try:
        _hypo_items = []
        for _hk, _hv in items:
            try:
                _hb, _ = _report_key_base(_hk)
            except BaseException:
                _hypo_items.append((_hk, _hv))
                continue
            try:
                _same = (_hb == base)
            except BaseException:
                _same = False
            if not _same:
                _hypo_items.append((_hk, _hv))
        _hypo = dict(_hypo_items)
    except BaseException:
        return False
    try:
        _w40_store_checked(_hypo, base, candidate)
    except BaseException:
        return False
    try:
        _hypo_cov = _coverage_complete(_hypo)
    except BaseException:
        return False
    if _pending:
        _hypo_complete = False
    elif base == "audit_crashed":
        _hypo_complete = candidate is not True
    else:
        _hypo_complete = bool(_adj1_complete)
    if _hypo_cov != _adj1_cov or \
            _hypo_complete != _adj1_complete:
        return False
    # Full-record stage: the pair passed, so the promotion
    # is a candidate keep -- prove it preserves every record
    # field, not just the pair. The nested adjudication reads
    # the hypothetical exactly as adj1 read the live report
    # (same decisions, same values bar the one override), and
    # its record is built before its echo runs, so the echo's
    # own keep/divert decisions cannot move the comparison.
    # The nested call re-enters _promotion_preserves_
    # adjudication for any other unstable reserved entry;
    # the depth guard fails those closed (their report is
    # discarded), so this stage costs one adjudication.
    try:
        _hypo_result = adjudicate_report(_hypo, decisions or {})
    except BaseException:
        return False
    try:
        _hypo_record = dict.get(_hypo_result, "adjudication")
    except BaseException:
        return False
    return _w37_records_equal(_hypo_record, record)


def _collision_sort_key(old_key: object, echoed_value: object,
                        was_plain: bool) -> tuple:
    """Deterministic order of the entries colliding on one base
    key (Gate 1 wave 34, agent review 4 F1): _plain_key-accepted
    entries first (a genuine key never loses its bare name to a
    rejected key rendering the same text), then by
    _canonical_run_key of the stored (echoed) value, then by the
    bounded deterministic rendering of the original key, then
    by type name, then by the deterministic rendering of the
    stored (echoed) value. Probe-results insertion order is
    never consulted: two reports holding the same entries in
    different orders assign the same final keys. (Wave 35
    docstring said "insertion order is never consulted" with no
    qualifier; that was false -- two runs tying on every
    component fell through to stable sort, i.e. probe-results
    insertion order decided the bare key. Wave 36, agent review
    4 F1, closes that hole with the final component below.)
    Wave 35 (agent review 4 F1/F4, review 1 F1, review 3 #6): the key rendering is the bounded
    deterministic one, never the unbounded _safe_str (a shared-
    DAG key was re-expanded here a second time), and
    _canonical_run_key carries a type-tagged suffix, so runs
    differing only tuple-vs-list or int-key-vs-str-key no
    longer tie on every component. Wave 36 (agent review 4 F1):
    the final component is _deterministic_render of the echoed
    value, which preserves dict insertion order inside the run
    (the canonical form sorts dict entries, so it erases the
    only difference between two runs differing solely in dict
    order, e.g. failures {"a": 1, "b": 2} vs {"b": 2, "a": 1}).
    It is a function of the run's own content, never of
    probe-results entry order, so it breaks the tie by run
    content while keeping insertion-order independence across
    reports. The echoed value is already plain (or a bounded
    string), so the render is budgeted by the echo path; the
    fallback keeps the key total/non-raising if the render
    ever raised. The earlier components only break ties
    between observationally identical entries (same key
    rendering, same type, same run content), where either
    order yields the same report; the final component breaks
    ties between entries whose stored bytes would otherwise
    differ only by dict order inside the run. Wave 36 (agent review 2
    F2): for a RESERVED top-level field group, a dict echo
    ranks above a non-dict echo. A stringified hostile field
    used to win the bare name over the genuine dict because
    its JSON canonical form starts with '"' (0x22) while a
    JSON object starts with '{' (0x7B), demoting the genuine
    evidence to the reader-invisible " ~2" suffix; the
    canonical component is therefore prefixed "0" for a dict
    echo and "1" otherwise, but ONLY when the key's plain
    content is a reserved field name -- the prefix keeps [1]
    as the canonical form (callers index [1]) and leaves
    run-level ordering untouched (run keys are
    never reserved names, so no prefix applies there) and
    preserves the was_plain-first rule (a _plain_key-accepted
    entry still never loses its bare name to a rejected key).
    Within one kind (dict-vs-dict, str-vs-str) the prefix is
    constant, so the canonical order is unchanged."""
    try:
        _pk = checks._plain_key(old_key)
        _reserved = _safe_isinstance(_pk, str) and \
            _pk in _RESERVED_FIELD_NAMES
    except Exception:
        _reserved = False
    _canon = _canonical_run_key(echoed_value)
    if _reserved:
        _canon = ("0" if _safe_isinstance(echoed_value, dict)
                  else "1") + _canon
    try:
        _rendered = _deterministic_render(echoed_value)
    except BaseException:
        _rendered = _bounded_safe_str(echoed_value)
    return (0 if was_plain else 1,
            _canon,
            _bounded_safe_str(old_key),
            _safe_type_name(old_key),
            _rendered)


def _assign_report_keys(entries: list) -> tuple:
    """Assign final keys to snapshot entries, against the FULL
    key set (Gate 1 wave 34, agent review 3 #2 / review 2 F2 /
    review 8 F1w33 / review 4 F1/F2).

    entries: [(old_key, echoed_value, base, was_plain), ...]
    from one snapshot. Returns (finals, apply_order): finals is
    aligned with entries (finals[i] is entries[i]'s final key),
    apply_order is the entry indices in the order the caller
    must store/delete them. Groups share one base; inside a
    group _collision_sort_key decides who keeps the bare base
    and who takes " ~2" / " ~3" ...; a suffixed final that
    lands on another group's base pushes that group's entries
    further out (never the reverse: appending " ~n" only grows
    the natural/raw sort key, so the second adjudication's run
    order still matches the first). `taken` holds every final
    assigned so far, so no final ever equals another final.
    Wave 35 (agent review 2 F4): non-str bases (int/float/
    bool/None) DO take a suffix when they collide -- the
    wave-34 docstring's "a dict cannot hold both 1 and True"
    assumed honest __eq__, but a dict CAN hold two distinct
    BadEqInt(1) keys, and the old no-suffix rule silently
    destroyed one. A colliding non-str base keeps the bare
    base for its first member (by content order) and stores
    later members under suffixed exact-str finals from the
    base's bounded deterministic rendering ("1 ~2"); a
    single-member non-str group still keeps its bare base.
    Wave 35 (agent review 3): a group whose base spells a
    reserved top-level field name (_RESERVED_FIELD_NAMES)
    and that holds NO _plain_key-accepted member -- a lone
    hostile rendering, no genuine field present -- is
    rebased to the family-free "<non-plain key>" marker
    before grouping, so the rendering is never promoted to
    that plain field; a group WITH a genuine member keeps
    the field base and suffixes the hostile entries as
    before (wave-34 pin: genuine "probe_results" intact,
    hostile under "probe_results ~2")."""
    _groups: dict = {}
    for _i, _entry in enumerate(entries):
        _base = _entry[2]
        if _safe_isinstance(_base, str) and _base in \
                _RESERVED_FIELD_NAMES and not any(
                    _e[3] for _e in entries
                    if _e[2] == _base):
            _base = _NON_PLAIN_KEY_MARKER
        _groups.setdefault(_base, []).append(_i)
    try:
        _group_bases = sorted(
            _groups,
            key=lambda _b: (_bounded_safe_str(_b),
                            _safe_type_name(_b)))
    except Exception:
        _group_bases = list(_groups)
    _finals: list = [None] * len(entries)
    _apply_order: list = []
    _taken: set = set()
    for _base in _group_bases:
        _members = sorted(
            _groups[_base],
            key=lambda _i: _collision_sort_key(
                entries[_i][0], entries[_i][1], entries[_i][3]))
        for _i in _members:
            _final = _normalize_report_key(_base, _taken)
            _taken.add(_final)
            _finals[_i] = _final
            _apply_order.append(_i)
    return _finals, _apply_order


def _normalize_report_key(key: object, placed: dict) -> object:
    """One top-level report key coerced to an exact plain JSON
    key type (Gate 1 wave 33, agent review 1 F1 / R2-O2 /
    R3-O2; corrected wave 34, agent review 2 F1 / review 3
    #1/#3 / review 1 F2).

    checks._plain_key normalizes when it can; a key it rejects
    is stored under its readable _safe_str rendering ONLY when
    that rendering earns no family credit, and under the
    family-free marker "<non-plain key>" when it would
    (a lying __str__ / __repr__ spelling a family prefix).
    The wave-33 docstring's claim -- "distinct dict keys
    cannot normalize to one plain key" -- was false on both
    paths: _plain_key itself is many-to-one (a str subclass
    and its plain content normalize together, as do an int
    subclass and its plain int), and the _safe_str fallback
    can produce ANY string at all, including a family prefix
    and including an existing key. Collisions are therefore
    expected, not impossible, and are resolved by suffixing
    " ~2" / " ~3" ... -- but only against the keys in `placed`,
    which the caller must seed with EVERY key that must not be
    collided with (the full final-key set, see
    _assign_report_keys): this function alone cannot see
    unprocessed genuine keys. A str-subclass result is coerced
    to an exact plain str before the guard (wave 34, review 1
    F2): str(obj) returns a str subclass unchanged, so the old
    `type(_pk) is str` guard never fired for one and a hostile
    key could silently overwrite a genuine entry. Wave 35
    (agent review 2 F4): a NON-str base that is already taken
    is suffixed the same way -- the later entry is stored
    under an exact plain str final from the base's bounded
    deterministic rendering ("1 ~2"), which survives a JSON
    round-trip distinctly from 1 (which reloads as "1");
    a non-str base that is NOT taken still returns bare, so
    single-member non-str groups are unchanged."""
    _base, _ = _report_key_base(key)
    if _safe_isinstance(_base, str):
        _candidate = _base
        _n = 2
        try:
            _taken = _candidate in placed
        except Exception:
            _taken = False
        while _taken:
            _candidate = f"{_base} ~{_n}"
            _n += 1
            try:
                _taken = _candidate in placed
            except Exception:
                _taken = False
        return _candidate
    try:
        _taken = _base in placed
    except Exception:
        _taken = False
    if not _taken:
        return _base
    _rendered = _bounded_safe_str(_base)
    _candidate = f"{_rendered} ~2"
    _n = 3
    try:
        _taken = _candidate in placed
    except Exception:
        _taken = False
    while _taken:
        _candidate = f"{_rendered} ~{_n}"
        _n += 1
        try:
            _taken = _candidate in placed
        except Exception:
            _taken = False
    return _candidate


def _echo_probe_results(value: object) -> dict | None:
    """Per-run echo of a probe_results dict (Gate 1 wave 33,
    item 6 / R2-O1 / R3-O1 / R4-E6; key handling corrected wave
    34, agent review 2 F1 / review 3 #1-#3 / review 4 F1):
    echo each run's record through _json_safe_echo and rebuild
    the dict with normalized keys, so one bad run is stringified
    alone instead of the whole field being replaced by a str. A
    second adjudication on the returned report then still sees
    the clean runs, and its coverage record matches the first.
    Returns None when the rebuild itself fails (the caller keeps
    the whole-field echo). Only the run level is echoed per-run:
    a bad leaf inside one run still stringifies that run
    wholesale. Wave 34: run keys normalize through
    _report_key_base (never a lying __str__ into a family
    prefix -- a rejected key whose rendering would earn family
    credit lands under the family-free "<non-plain key>"
    marker), and collisions resolve against the ORIGINAL
    run-key set with suffixes assigned by run content
    (_collision_sort_key), never insertion order, so the renamed
    keys' natural/raw sort order still agrees with the first
    adjudication's content order."""
    if not _safe_isinstance(value, dict):
        return None
    try:
        _items = list(dict.items(value))
    except Exception:
        return None
    _entries = []
    for _k, _v in _items:
        try:
            _ev = _json_safe_echo(_v)
        except Exception:
            return None
        try:
            _base, _was_plain = _report_key_base(_k)
        except Exception:
            return None
        _entries.append((_k, _ev, _base, _was_plain))
    try:
        _finals, _apply_order = _assign_report_keys(_entries)
    except Exception:
        return None
    # Wave 36 (agent review 4 F1 companion to the
    # _collision_sort_key render component): rebuild in
    # apply order, not entries order. _assign_report_keys
    # documents apply_order as "the order the caller must
    # store/delete them" and the top-level echo caller already
    # stores in apply order; this per-run rebuild discarded
    # it, so the sort key could decide the bare holder by run
    # content while the stored top-level key order still
    # followed probe_results insertion order -- the N-B1b /
    # N-B2d bytes then differed across orders and the wave-34
    # O1 cell inverted (it passed on pristine only because the
    # bare-name swap kept the key-name order identical while
    # the runs under the names swapped). Apply order is a
    # function of group bases and _collision_sort_key, both
    # insertion-order independent, so stored bytes are now
    # identical across insertion orders for the same entries.
    # Guard: if apply order ever failed to cover every entry
    # exactly once, fall back to entries order rather than
    # silently dropping a run.
    try:
        if sorted(_apply_order) != list(range(len(_entries))):
            _apply_order = list(range(len(_entries)))
    except Exception:
        _apply_order = list(range(len(_entries)))
    _out: dict = {}
    for _i in _apply_order:
        try:
            _out[_finals[_i]] = _entries[_i][1]
        except Exception:
            return None
    return _out


def _safe_type_name(value: object) -> str:
    """type(value).__name__ that cannot raise (Gate 1 wave 26,
    agent review 1 Finding 1): a metaclass with a hostile
    __getattribute__ makes type(x).__name__ raise, which turned
    the fail-closed _NormalizationError path into an uncaught
    RuntimeError. Returns "unknown" when the name cannot be
    read (or is not a plain str). Wave 34 (agent review 1 F4):
    the guard catches BaseException as well as Exception, so a
    KeyboardInterrupt / SystemExit from a hostile metaclass
    degrades to "unknown" instead of escaping."""
    try:
        name = type(value).__name__
        if type(name) is str:
            return name
        return str.__str__(name)
    except BaseException:
        return "unknown"


def _safe_isinstance(value: object, types) -> bool:
    """isinstance() that cannot raise (Gate 1 wave 26, agent
    review 1 Finding 2): isinstance() looks up __class__ via
    __getattribute__ when the fast subtype check fails, so a
    hostile __getattribute__ raises inside the check itself.
    Returns False when the check raises: the value is treated
    as not being of the queried type(s), which is the
    fail-closed branch at every call site below. Wave 34
    (agent review 1 F4): the guard catches BaseException as
    well as Exception."""
    try:
        return isinstance(value, types)
    except BaseException:
        return False


# Expanded-node budget for _non_json_serializable_paths (Gate 1
# wave 25, agent review 1 Finding 4): a shared (DAG) value expands
# exponentially when json.dump serializes it, so a value whose
# EXPANDED node count exceeds this cap is malformed evidence even
# when every distinct node is JSON-safe. 100k nodes is far above
# any real probe record (verdict maps, logs) and far below the
# ~16M nodes a depth-24 shared DAG would expand to.
_NON_JSON_MAX_EXPANDED_NODES = 100000
# Bad-path list budget: a shared bad/oversize subtree is reached
# once per path, so the raw bad list would itself grow
# exponentially on a DAG. The verdict only needs bad to be
# non-empty, so the list is capped (plus one truncation note).
_NON_JSON_MAX_BAD_PATHS = 100


def _non_json_serializable_paths(value: object, path: str = "$",
                                 _seen: set[int] | None = None,
                                 _depth: int = 0) -> list[str]:
    """Paths in a value json.dump cannot serialize (Gate 1 wave 23,
    agent review 1 Finding 3). run_probe stores the verbatim
    executor record in report["probe_results"], and _finish_report
    json.dumps the whole report — so a bytes / set / complex /
    tuple-keyed value in ANY stored field on ANY probe crashed the
    audit AFTER all six checks completed. Returns the offending
    paths (dotted from "$"), [] when the value is JSON-safe.
    Allowed: None, bool, int, float, str (including lone
    surrogates — json escapes them with ensure_ascii), list/tuple
    (a tuple VALUE serializes as an array), and dicts whose keys
    are str/int/float/bool/None. Rejected: bytes, bytearray, set,
    frozenset, complex, arbitrary objects, dicts with other key
    types (a tuple KEY is not serializable), circular structures,
    nesting deeper than 50 (json would fail first), and values
    whose EXPANDED node count exceeds
    _NON_JSON_MAX_EXPANDED_NODES (a shared/DAG value expands
    exponentially under json.dump even when every distinct node
    is JSON-safe). Gate 1 wave 27 (agent review 1 Findings N1/N2):
    an int over 4000 digits is rejected too (json.dump raises
    ValueError past the 4300-digit int->str cap), and a non-finite
    float is rejected too (json.dump would emit it as a bare NaN /
    Infinity token, which is not strict JSON) -- both are
    malformed evidence, matching checks._plain_copy, so a record
    the normalizer rejects is rejected here as well. The bad list
    itself is capped at
    _NON_JSON_MAX_BAD_PATHS entries (plus a truncation note).
    Gate 1 wave 25 (agent review 1 Finding 4): the wave-23
    validator copied its `_seen` set per branch, so a shared node
    was re-walked once per path reaching it — O(2^depth) on a
    branching DAG (depth 24 hung the audit). `_seen` is now a
    GLOBAL visited set shared across the whole traversal, and
    _non_json_walk memoizes every distinct container once it is
    fully accounted (safe, bad, or oversize) — a later encounter
    reuses the memo from the parent loop without recursing, so
    the walk is linear in the number of DISTINCT nodes and edges.
    Circularity is still detected per path, via the separate
    `_active` ancestor set — a shared node is not a circular one
    (ancestors are never memoized). This does NOT pass default=str
    to json.dump — that would silently mangle evidence into
    strings and could turn a bytes verdict into the
    plausible-looking string "b'PASSED'"."""
    if _seen is None:
        _seen = set()
    out: list[str] = []
    _non_json_walk(value, path, _seen, set(), {}, out, _depth)
    return out


def _append_bad_path(out: list[str], entry: str) -> None:
    """Append one bad path, capping the list (see
    _NON_JSON_MAX_BAD_PATHS): the verdict only needs bad to be
    non-empty, and an uncapped list would itself grow
    exponentially on a shared bad/oversize subtree."""
    if len(out) < _NON_JSON_MAX_BAD_PATHS:
        out.append(entry)
    elif len(out) == _NON_JSON_MAX_BAD_PATHS:
        out.append("(and more bad paths — truncated)")


def _non_json_walk(value: object, path: str,
                   seen: set[int], active: set[int],
                   sizes: dict[int, tuple[int, int, str]],
                   out: list[str],
                   depth: int) -> tuple[bool, int, int]:
    """One node of _non_json_serializable_paths. Returns
    (has_bad, expanded_size, height) and appends bad paths to
    `out` (capped — see _append_bad_path):
    - expanded_size is the node count of the value with shared
      references expanded (what json.dump would emit), saturated
      at _NON_JSON_MAX_EXPANDED_NODES + 1.
    - height is the container depth from this node to its deepest
      container descendant (1 for a container with no container
      children, 0 for a leaf); it makes the depth-50 rule sound
      for a memoized node revisited at a deeper path.
    `seen` (global, mutated in place) holds the ids of containers
    already fully accounted; `active` holds the ancestor ids on
    the current path, for circularity; `sizes` memoizes every
    accounted container as (expanded_size, height, kind) with
    kind "ok" / "bad" / "oversize". The parent loop consults the
    memo BEFORE recursing, so each distinct container is
    recursed into exactly once — a shared bad or oversize
    subtree is never re-walked, and the bad list never grows
    with the number of paths reaching it."""
    if value is None or _safe_isinstance(value, (bool, str)):
        return False, 1, 0
    if _safe_isinstance(value, int):
        # Gate 1 wave 27 (R1 N1): an int over 4000 digits is not
        # JSON-safe -- json.dump raises ValueError past the
        # 4300-digit int->str cap. (bool is an int subclass but
        # was accepted above.)
        if checks._oversized_int(value):
            _append_bad_path(
                out, f"{path} (integer exceeds 4000 digits)")
            return True, 1, 0
        return False, 1, 0
    if _safe_isinstance(value, float):
        # Gate 1 wave 27 (R1 N2): a non-finite float is not
        # strict JSON -- json.dump would emit it as a bare NaN /
        # Infinity token.
        try:
            _finite = math.isfinite(value)
        except Exception:
            _finite = False
        if not _finite:
            _append_bad_path(
                out, f"{path} (non-finite float is not strict JSON)")
            return True, 1, 0
        return False, 1, 0
    is_dict = _safe_isinstance(value, dict)
    if not is_dict and not _safe_isinstance(value, (list, tuple)):
        _append_bad_path(out, path)
        return True, 1, 0
    if id(value) in active or depth > 50:
        _append_bad_path(
            out, f"{path} (circular or too deeply nested)")
        return True, 1, 1
    key_bad: list[str] = []
    children: list[tuple[str, object]] = []
    if is_dict:
        # Wave 25 (worker D, Fix 6): read via the unbound
        # dict.items — a dict subclass with a hostile .items
        # must not crash the validator while it is validating.
        try:
            _items = list(dict.items(value))
        except Exception:
            _append_bad_path(out, f"{path} (unreadable container)")
            return True, 1, 1
        for k, v in _items:
            if not _safe_isinstance(k, (str, int, float, bool)) \
                    and k is not None:
                # Gate 1 wave 24 (agent review 1 N50): {k!r} in
                # this error path called __repr__ on the bad key
                # itself — a hostile key crashed the validator
                # while it was reporting the bad key. Report the
                # key's type only, never its repr.
                key_bad.append(
                    f"{path} (non-serializable key of type "
                    f"{_safe_type_name(k)})")
            elif _safe_isinstance(k, int) \
                    and not _safe_isinstance(k, bool) \
                    and checks._oversized_int(k):
                # Gate 1 wave 27 (R1 N1): an oversized int KEY
                # crashes json.dump too (int keys are str()'d).
                key_bad.append(
                    f"{path} (integer key exceeds 4000 digits)")
            elif _safe_isinstance(k, float):
                # Gate 1 wave 27 (R1 N2): a non-finite float key
                # is malformed evidence, matching _plain_key.
                try:
                    _key_finite = math.isfinite(k)
                except Exception:
                    _key_finite = False
                if not _key_finite:
                    key_bad.append(
                        f"{path} (non-finite float key is not "
                        "strict JSON)")
                else:
                    children.append((f"{path}.{_safe_str(k)}", v))
            else:
                # Gate 1 wave 24: building the child path with
                # {k} would call __format__ on the key — a str
                # subclass key with a hostile __format__ crashed
                # the validator the same way (N49 class). Coerce
                # through _safe_str, which cannot raise.
                children.append((f"{path}.{_safe_str(k)}", v))
    else:
        # Wave 25 (worker D, Fix 6): base-class slice copy —
        # a list/tuple subclass with a hostile __iter__ must
        # not crash the validator while it is validating.
        try:
            if _safe_isinstance(value, list):
                _seq = list.__getitem__(value, slice(None))
            else:
                _seq = tuple.__getitem__(value, slice(None))
        except Exception:
            _append_bad_path(out, f"{path} (unreadable container)")
            return True, 1, 1
        children = [(f"{path}[{i}]", item)
                    for i, item in enumerate(_seq)]
    for _p in key_bad:
        _append_bad_path(out, _p)
    active.add(id(value))
    has_bad = bool(key_bad)
    total = 1
    height = 1
    for child_path, child in children:
        if _safe_isinstance(child, (list, tuple, dict)) \
                and id(child) in sizes:
            # Memo hit: this container is already fully
            # accounted — reuse it without recursing (this is
            # what makes the walk linear on a DAG; a plain
            # memo check inside the recursive call would still
            # pay one call per path reaching the node).
            size, ch, kind = sizes[id(child)]
            if depth + 1 + ch > 51:
                _append_bad_path(
                    out,
                    f"{child_path} (circular or too deeply nested)")
                child_has_bad, child_size, child_height = True, 1, 1
            elif kind == "oversize":
                _append_bad_path(
                    out,
                    f"{child_path} (expanded size exceeds "
                    f"{_NON_JSON_MAX_EXPANDED_NODES} nodes)")
                child_has_bad, child_size, child_height = True, size, ch
            elif kind == "bad":
                _append_bad_path(
                    out,
                    f"{child_path} (non-serializable value below)")
                child_has_bad, child_size, child_height = True, size, ch
            else:
                child_has_bad, child_size, child_height = (
                    False, size, ch)
        else:
            child_has_bad, child_size, child_height = _non_json_walk(
                child, child_path, seen, active, sizes, out, depth + 1)
        has_bad = has_bad or child_has_bad
        total = min(total + child_size,
                    _NON_JSON_MAX_EXPANDED_NODES + 1)
        height = max(height, 1 + child_height)
    active.discard(id(value))
    if total > _NON_JSON_MAX_EXPANDED_NODES:
        _append_bad_path(
            out,
            f"{path} (expanded size exceeds "
            f"{_NON_JSON_MAX_EXPANDED_NODES} nodes)")
        kind = "oversize"
    elif has_bad:
        kind = "bad"
    else:
        kind = "ok"
    seen.add(id(value))
    sizes[id(value)] = (total, height, kind)
    return kind != "ok", total, height


def _unencodable_str_fields(result: dict) -> list[str]:
    """Executor-supplied string fields run_probe interpolates into
    the probe .log file that are not encodable as UTF-8 (Gate 1
    wave 23, agent review 1 Finding 2). The .log file is written
    with default utf-8 encoding, so a lone surrogate in any of
    these fields raises UnicodeEncodeError and kills the audit on
    the first probe run carrying it. Returns the offending field
    names, [] when every interpolated string encodes. Only the
    fields the .log write interpolates are checked — a surrogate
    elsewhere (a verdict, setup_log, failures text) is JSON-safe
    and survives, as the reviewer's controls show."""
    bad: list[str] = []
    for f in ("setup_status", "status", "collection_status", "log",
              "grading_mode", "native_preparation"):
        try:
            v = dict.get(result, f)
        except Exception:
            continue
        if _safe_isinstance(v, str):
            # Wave 25 / Fix 6 (R8 F1a): never call the value's own
            # .encode() -- a str subclass can LIE (return b"ok"
            # while carrying a lone surrogate). Test encodability
            # on the plain-str coercion: str.__str__ reads the
            # content without calling the subclass .encode, and
            # .encode on the plain str is honest. run_probe
            # normalizes before calling this; the coercion here is
            # defense-in-depth for direct callers.
            try:
                str.__str__(v).encode("utf-8")
            except Exception:
                # Gate 1 wave 24 (agent review 1 N48): only
                # UnicodeEncodeError was caught, so a str subclass
                # whose encode() raises anything else propagated
                # out of the validator and killed run_probe.
                bad.append(f)
    return bad


def _malformed_probe_record(grading_mode: str, log: str,
                            malformed_fields: list[str] | None = None,
                            ) -> dict:
    """The minimal invalid record run_probe substitutes for a
    malformed executor result (Gate 1 wave 21: a non-dict result;
    Gate 1 wave 22: a dict with a missing/mistyped envelope field;
    Gate 1 wave 23: a dict with a non-JSON-serializable value or
    a non-UTF-8-encodable string in a .log-interpolated field).
    Status "malformed", no verdicts, collection failed — the
    pipeline continues and the checks return INCONCLUSIVE on it,
    with the malformation recorded in the probe result itself.
    malformed_fields names the envelope fields that failed
    validation ([] for a non-dict result, whose whole shape is
    wrong rather than any one field)."""
    return {
        "setup_returncode": None,
        "setup_status": "malformed",
        "returncode": None,
        "grading_mode": grading_mode,
        "status": "malformed",
        "collection_status": "failed",
        "verdicts": {},
        "test_ids": [],
        "failures": {},
        "log": log,
        "setup_log": "",
        "malformed_probe_result": True,
        "malformed_fields": list(malformed_fields or []),
    }


def _validate_environment_record(raw: object) -> tuple[dict, list[str]]:
    """Validate EXECUTOR.image_record() (Gate 1 wave 24, agent
    review 1 Finding 1): the environment record is stored in
    report["environment"] and read with bare .get calls, so a
    non-dict record crashed _record_cwd_policy / the fidelity
    gate and a non-serializable value inside a dict record
    crashed _write_report AFTER all six checks completed.
    Returns (env, problems): a well-formed dict record is
    returned as-is; anything else yields a minimal malformed
    marker dict (JSON-safe; no executor value stored verbatim)
    plus plain-string problem descriptions. The caller takes the
    fidelity-inconclusive path on any problem: no probes run on
    an unverified environment. Same depth/circular rules as the
    run_probe intake (_non_json_serializable_paths)."""
    try:
        _raw_is_dict = isinstance(raw, dict)
    except Exception:
        _raw_is_dict = False
    if not _raw_is_dict:
        return ({
            "malformed_environment": True,
            "malformed_fields": ["environment (not a record)"],
        }, [f"environment record is not a dict "
            f"(type {_safe_type_name(raw)})"])
    # Wave 25 / Fix 6: normalize to exact plain types BEFORE any
    # validation or storage. The record may be a dict subclass with
    # hostile .get/.items/__iter__ (R1 H1a/H1j/H1k, D5) and may carry
    # hostile str/int values; every consumer below (.get, the
    # fidelity gate, grader_setup reads) assumes plain types. A
    # record that cannot be normalized is malformed, never stored.
    try:
        raw = checks._plain_copy(raw)
    except checks._NormalizationError as exc:
        return ({
            "malformed_environment": True,
            "malformed_fields": ["environment (could not be normalized)"],
        }, [f"environment record could not be normalized to plain "
            f"types ({exc}); malformed probe evidence cannot be stored"])
    bad = _non_json_serializable_paths(raw)
    if bad:
        top_fields: set[str] = set()
        for _p in bad:
            _m = re.match(r"^\$\.([^.\[]+)", _p)
            if _m:
                top_fields.add(_m.group(1))
        return ({
            "malformed_environment": True,
            "malformed_fields": sorted(top_fields) or
            ["environment (non-JSON-serializable values)"],
        }, ["environment record has non-JSON-serializable values "
            "at " + ", ".join(bad[:5])
            + (" (and more)" if len(bad) > 5 else "")])
    return raw, []


def _validate_touched_return(raw: object, what: str
                             ) -> tuple[list[str], dict, list[str]]:
    """Validate an EXECUTOR.solution_touched_files /
    solution_touched_metadata return (Gate 1 wave 24, agent
    review 1 Finding 2): require a 2-tuple of (list-of-str,
    dict) with JSON-serializable values. Returns (touched, meta,
    problems). On any problem returns ([], a malformed marker
    meta with oracle_ok False, problems) so the audit treats
    touched detection as failed (stub not applicable) instead of
    storing the raw return — a wrong-arity return crashed the
    unpack, a non-dict meta crashed .get, non-string entries
    crashed shell_quote / set(), and non-serializable values
    crashed _write_report after all six checks. A string return
    is rejected explicitly: "ab" unpacks as a 2-tuple of chars.
    Entries are normalised to plain str via _safe_str so a str
    subclass with a hostile __repr__/__format__ cannot crash a
    downstream interpolation or sort."""
    problems: list[str] = []
    # Wave 25 / Fix 6: normalize BEFORE the arity check -- len() /
    # unpacking / .get on the raw return call hostile __len__ /
    # __iter__ / .get (R1 H1g, D6). A return that cannot be
    # normalized is malformed touched detection.
    try:
        raw = checks._plain_copy(raw)
    except checks._NormalizationError as exc:
        return ([], {
            "oracle_ok": False,
            "detection_malformed": True,
            "malformed_fields": [f"{what} (could not be normalized)"],
        }, [f"{what} return could not be normalized to plain types "
            f"({exc}); touched detection failed, stub not applicable."])
    if isinstance(raw, str) or not isinstance(raw, (tuple, list)) \
            or len(raw) != 2:
        return ([], {
            "oracle_ok": False,
            "detection_malformed": True,
            "malformed_fields": [f"{what} (not a 2-tuple)"],
        }, [f"{what} return is not a 2-tuple "
            f"(type {_safe_type_name(raw)})"])
    touched, meta = raw
    if not isinstance(touched, list) or not all(
            isinstance(p, str) for p in touched):
        problems.append(f"{what} touched files is not a list of str")
    if not isinstance(meta, dict):
        problems.append(f"{what} metadata is not a dict")
    if not problems:
        bad = (_non_json_serializable_paths(touched)
               + _non_json_serializable_paths(meta))
        if bad:
            problems.append(
                f"{what} has non-JSON-serializable values at "
                + ", ".join(bad[:5])
                + (" (and more)" if len(bad) > 5 else ""))
    if problems:
        return ([], {
            "oracle_ok": False,
            "detection_malformed": True,
            "malformed_fields": problems,
        }, problems)
    return ([_safe_str(p) for p in touched], dict(meta), [])


def _audit_task_impl(task_dir: str, out_dir: str, timeout_s: int,
                     oracle_runs: int, report: dict, task_out: str,
                     phase: dict, variant_pass: bool = False) -> dict:
    """The audit body (called by audit_task inside the crash
    wrapper). report/task_out are created by the caller; phase is
    a {"current": str} holder updated as the audit proceeds so a
    crash names where it happened (build_image, probe_pytest,
    oracle, touched_detection, noop, stub, checks,
    static_flaggers)."""
    task_name = report["task"]
    # Fix round 4 (R6): heartbeat from the first moment the
    # audit is mid-flight, so a death anywhere below — even
    # during the image build, before any probe — leaves a
    # stage, not silence.
    _write_heartbeat(task_out, "init")

    if not report["has_tests"]:
        report["notes"].append("No tests/*.py found; audit skipped.")
        report["check_outcomes"] = {
            c: {"outcome": "NOT_APPLICABLE", "reason": "no tests"}
            for c in ("determinism", "reference_acceptance",
                      "negative_controls", "shortcut_resistance",
                      "hardcoding_surface", "spec_alignment")
        }
        if variant_pass:
            # Variant pass (2026-12-03): recorded only when the
            # pass was requested, so a default report is
            # byte-identical to the pre-variant report shape.
            report["check_outcomes"]["variant_resistance"] = {
                "outcome": "NOT_APPLICABLE", "reason": "no tests"}
        report["stub_coverage"] = {
            "content_mutation_coverage": "none",
            "metadata_mutation_coverage": "none",
            "noncoverage_reason": "no tests found",
        }
        # Gate 1 wave 23: a write-time crash must be reported as
        # such, not as the last probe phase (see the other two
        # _finish_report sites below).
        phase["current"] = "report_write"
        return _finish_report(task_out, report)

    image_tag = _sanitize_tag(task_name)
    phase["current"] = "build_image"
    _write_heartbeat(task_out, "build_image")
    _progress_print(f"[{task_name}] building image {image_tag} ...", flush=True)
    # Fix round 2026-11-22 (R6 F5): stream per-step build progress.
    # The executor exposes an optional set_build_progress hook
    # (chroot_runner); stub executors have none and stay silent.
    # The hook is cleared in a finally so a failed build never
    # leaves a stale callback behind.
    _set_progress = getattr(EXECUTOR, "set_build_progress", None)
    if callable(_set_progress):
        _set_progress(
            lambda msg: _progress_print(f"[{task_name}] {msg}",
                                        flush=True))
    try:
        build_log = EXECUTOR.build_image(task_dir, image_tag)
    finally:
        if callable(_set_progress):
            _set_progress(None)
    # Gate 1 wave 23: the build log is executor-supplied text
    # written raw to a file (same sink class as the probe .log
    # write in run_probe) — a lone surrogate in it would raise
    # UnicodeEncodeError and kill the audit before any probe
    # runs. errors="replace" sanitizes at write time; there is no
    # probe record to mark malformed here, and the build log is
    # diagnostic text, not evidence.
    # Gate 1 wave 24 (agent review 1 Finding 3): str(build_log)
    # itself can raise (an object whose __str__ raises) — coerce
    # through _safe_str, which falls back to repr and then to a
    # placeholder instead of killing the audit.
    with open(os.path.join(task_out, "build.log"), "w",
              errors="replace") as f:
        f.write(build_log if _safe_isinstance(build_log, str)
                else _safe_str(build_log))
    # Gate 1 wave 24 (agent review 1 Finding 1): validate the
    # environment record at its storage site — require a dict
    # with JSON-serializable values, same rules as the run_probe
    # intake. A malformed environment is never stored verbatim:
    # the record is replaced by a minimal malformed marker and
    # the audit takes the fidelity-inconclusive path below (no
    # probes run on an unverified environment).
    _env_problems: list[str] = []
    _raw_env = EXECUTOR.image_record(image_tag, task_dir)
    report["environment"], _env_problems = \
        _validate_environment_record(_raw_env)
    _env_malformed_reason = (
        "; ".join(_env_problems) if _env_problems else None)
    if _env_malformed_reason:
        report["notes"].append(
            "environment record malformed: "
            f"{_env_malformed_reason}; no probes run on an "
            "unverified environment.")
    _record_cwd_policy(task_dir, report)

    # Wave 17 fail-closed gate (environment half): limitations
    # visible in the environment record are recorded now, so even
    # a fidelity-inconclusive or crashed audit carries them; the
    # check-time gate below reads them back.
    _env_limits = _env_probe_limitations(report)
    if _env_malformed_reason:
        _env_limits.append(
            "environment record malformed: "
            f"{_env_malformed_reason}; no probes run on an "
            "unverified environment")
    if _env_limits:
        report["probe_environment_limitations"] = list(_env_limits)
        for _lim in _env_limits:
            report["notes"].append(
                f"probe environment limitation: {_lim}")

    # Pytest-fidelity gate (Gate 1 re-run Q6-B): if the required
    # pytest version could not be reproduced in the chroot, NO probe
    # may run on an arbitrary runner version. The audit is marked
    # fidelity-inconclusive, the dynamic checks are INCONCLUSIVE, and
    # only the (environment-independent) static flaggers run. The
    # same gate covers the declared test dependencies (Gate 1
    # round-3 Q6A): if they could not be installed, the tests cannot
    # import them and no probe may run on a partial environment.
    # Gate 1 wave 24: a malformed environment is a third trigger
    # for this gate (see _env_malformed_reason above).
    _env = report["environment"]
    if not isinstance(_env, dict):
        _env = {}
    fidelity = _env.get("pytest_fidelity")
    deps_fidelity = _env.get("test_deps_fidelity")
    bad_fidelity = None
    if _env_malformed_reason:
        bad_fidelity = (
            "environment record malformed: "
            f"{_env_malformed_reason}")
    if fidelity and fidelity != "ok":
        _fid_text = f"pytest fidelity: {_safe_str(fidelity)}"
        bad_fidelity = (
            f"{bad_fidelity}; {_fid_text}" if bad_fidelity
            else _fid_text)
    if deps_fidelity and deps_fidelity != "ok":
        _dep_text = (f"test-deps fidelity: {_safe_str(deps_fidelity)}")
        bad_fidelity = (
            f"{bad_fidelity}; {_dep_text}"
            if bad_fidelity else _dep_text)
    if bad_fidelity:
        report["fidelity_inconclusive"] = True
        report["notes"].append(
            f"{bad_fidelity}; no probes run on an unreproduced "
            "runner version or partial test environment.")
        report["check_outcomes"] = {
            c: {"outcome": "INCONCLUSIVE",
                "reason": bad_fidelity}
            for c in ("determinism", "reference_acceptance",
                      "negative_controls", "shortcut_resistance")
        }
        if variant_pass:
            report["check_outcomes"]["variant_resistance"] = {
                "outcome": "INCONCLUSIVE", "reason": bad_fidelity}
        report["stub_coverage"] = {
            "content_mutation_coverage": "none",
            "metadata_mutation_coverage": "none",
            # Gate 1 wave 24: a malformed environment has no
            # fidelity value (None) — name the malformation
            # instead of "no probes run: None".
            "noncoverage_reason": (
                f"no probes run: {bad_fidelity}"
                if _env_malformed_reason
                else f"no probes run: {_safe_str(fidelity)}"),
        }
        phase["current"] = "static_flaggers"
        _run_static_flaggers(task_dir, report)
        # Gate 1 wave 23: a write-time crash must be reported as
        # such (agent review 1 Finding 3 note) — phase was last
        # "static_flaggers" and never updated before the write,
        # so a _write_report crash was misattributed to it.
        phase["current"] = "report_write"
        return _finish_report(task_out, report)

    phase["current"] = "probe_pytest"
    _write_heartbeat(task_out, "probe_pytest")
    _progress_print(f"[{task_name}] building derived pytest image ...", flush=True)
    test_image = _probe_pytest(image_tag, task_dir, timeout_s)

    # Execution modes (Gate 1 round-4 Q6B, CEO decision 1): the
    # task's declared grader preparation is replayed per probe in
    # native-fidelity mode; frozen-input mode tests determinism on
    # equivalent inputs. The data-generation command comes from the
    # recorded grader_setup (run-tests.sh parse); when the image
    # record has none (a backend that does not record it), parse
    # run-tests.sh directly. When the task has no data-generation
    # step, native and frozen are the same execution and a single
    # probe set serves both modes.
    prep = report["environment"].get("grader_setup") or {}
    if not isinstance(prep, dict):
        # Gate 1 wave 24 (agent review 1 R12): a bytes/str
        # grader_setup is truthy, so `or {}` did not rescue it
        # and prep.get below crashed. Belt-and-braces (the
        # environment validator rejects non-serializable values,
        # but a JSON-safe non-dict grader_setup still reaches
        # here). Fall back to the run-tests.sh parse below.
        prep = {}
    if not prep:
        prep = runner.grading_preparation(task_dir)
    if not isinstance(prep, dict):
        prep = {}
    # data_generation is an ORDERED LIST of step dicts (Gate 1
    # round-5 Q6); a legacy singular dict (wave-3 shape) is wrapped
    # defensively. data_gen_commands is the ordered command list the
    # executor replays, in order.
    data_gen = prep.get("data_generation") or []
    if isinstance(data_gen, dict):
        data_gen = [data_gen]
    if not isinstance(data_gen, list):
        # A JSON-safe non-list data_generation (e.g. a string)
        # is not a step list; iterating it would feed chars to
        # .get below. Treat as no data generation.
        data_gen = []
    data_gen_commands = prep.get("data_generation_commands")
    if data_gen_commands is None:
        data_gen_commands = [s.get("command") for s in data_gen
                             if isinstance(s, dict) and s.get("command")]
    elif not isinstance(data_gen_commands, list):
        data_gen_commands = []
    else:
        # Commands must be strings; drop non-str entries rather
        # than handing the executor garbage.
        data_gen_commands = [c for c in data_gen_commands
                             if isinstance(c, str)]
    has_data_gen = bool(data_gen_commands)
    if has_data_gen:
        steps_desc = "; ".join(
            f"{_safe_str(s.get('script'))} (randomness "
            f"{_safe_str(s.get('randomness'))})"
            for s in data_gen if isinstance(s, dict))
        mode_note = (
            "task regenerates inputs per native run "
            f"({len(data_gen_commands)} generation step(s): "
            f"{steps_desc}); oracle probes run in BOTH "
            "modes (native for reference acceptance, frozen for "
            "determinism); negative controls and shortcut resistance "
            "run in native mode only; frozen-mode results never feed "
            "shortcut-resistance coverage")
    else:
        mode_note = (
            "task has no data-generation step; native and frozen modes "
            "are the same execution and one probe set serves both")
    report["execution_modes"] = {
        "determinism": "frozen-input",
        "reference_acceptance": "native",
        "negative_controls": "native",
        "shortcut_resistance": "native",
        "frozen_results_feed_shortcut_resistance": False,
        "data_generation": data_gen,
        "data_generation_commands": list(data_gen_commands),
        "has_data_generation": has_data_gen,
        "note": mode_note,
    }
    # Pytest-command equivalence (Gate 1 round-5 Q6): whether the
    # recorded native pytest command matches what the CLI actually
    # invokes (target + selected options). Recorded in the report so
    # a non-equivalent task is visible, not silently run as if
    # equivalent. A non-equivalent command also goes on the notes
    # (it is not a hard gate — the frozen ten are all equivalent).
    pytest_eq = prep.get("pytest_command_equivalence")
    _pytest_cmd = prep.get("pytest_command")
    if not isinstance(_pytest_cmd, str):
        # A non-str recorded command is not a command the
        # equivalence check can parse; treat as absent.
        _pytest_cmd = None
    if EXECUTOR is chroot_runner and _pytest_cmd:
        # Gate 1 round-10 Q6 P0-1: grading_preparation computed its
        # equivalence WITHOUT a collection function, so any
        # explicitly named nonstandard file fails closed there.
        # Always recompute with collection inside the chroot (the
        # closure binds test_image, built above): this overrides
        # prep's fail-closed value, and collection runs only in a
        # discarded probe copy, never on the host.
        # Gate 1 round-12 Q6 P0-2 layer 2: also pass a
        # collect_set_fn, so the recorded command's collected set
        # is compared against the whole-directory collected set by
        # REAL collection inside the chroot (chroot_collect_set) —
        # whole-directory collection is the canonical set, and an
        # inventory heuristic alone cannot see config-driven
        # collection (e.g. pytest.ini python_files). Either side
        # uncollectable fails closed inside runner.
        pytest_eq = runner.pytest_command_equivalence(
            _pytest_cmd, task_dir,
            collect_fn=lambda rel: chroot_runner.chroot_collects_tests(
                test_image, rel),
            collect_set_fn=lambda target: (
                chroot_runner.chroot_collect_set(test_image, target)))
    elif pytest_eq is None and _pytest_cmd:
        pytest_eq = runner.pytest_command_equivalence(
            _pytest_cmd, task_dir)
    if not isinstance(pytest_eq, dict):
        # Gate 1 wave 24: a non-dict recorded equivalence (e.g. a
        # string) crashed pytest_eq.get below. No usable
        # equivalence evidence — record None, never crash.
        pytest_eq = None
    if pytest_eq is not None:
        report["execution_modes"]["pytest_command_equivalence"] = pytest_eq
        if not pytest_eq.get("equivalent"):
            report["notes"].append(
                "pytest-command equivalence: recorded native pytest "
                f"command is NOT equivalent to the invoked grading "
                f"command: {_safe_str(pytest_eq.get('reason'))}")
    else:
        report["execution_modes"]["pytest_command_equivalence"] = None

    def run_probe(name: str, setup_cmd: str, run_no: int = 1,
                  expect_absent: list[str] | None = None,
                  setup_stages: list[str] | None = None,
                  grading_mode: str = "native") -> dict:
        _progress_print(f"[{task_name}] probe {name} (run {run_no}, "
              f"mode={grading_mode}) ...", flush=True)
        # Fix round 4 (R6): heartbeat per probe start, so a
        # death inside a probe names the probe and run.
        _write_heartbeat(task_out, phase["current"],
                         detail=f"probe {name} run {run_no}")
        if setup_stages is not None and EXECUTOR is chroot_runner:
            result = EXECUTOR.run_pytest(
                test_image, task_dir, setup_cmd, timeout_s,
                expect_absent=expect_absent, setup_stages=setup_stages,
                grading_mode=grading_mode,
                data_generation_commands=data_gen_commands)
        else:
            result = EXECUTOR.run_pytest(
                test_image, task_dir, setup_cmd, timeout_s,
                expect_absent=expect_absent, grading_mode=grading_mode,
                data_generation_commands=data_gen_commands)
        # Gate 1 wave 25 / Fix 6: normalize the executor result
        # to exact plain types BEFORE any validation. The result
        # may be a dict subclass with hostile .get/.items/
        # __contains__ (R8 F1b/F1c/F1d, R1 H1b/H1c), carry
        # str-subclass values with hostile __eq__/__format__/
        # __repr__/__hash__ (R8 F1f/F1g/F1h, R1 H2), or carry a
        # verdict key with a hostile __hash__ (R8 F1e, via a
        # state-dependent __hash__ armed after insertion -- the
        # naive {BadHashStr(k): v} literal raises in fixture
        # construction, and __class__ reassignment is impossible
        # on str; see the wave-25 D report). Normalization strips
        # every hostile dunder by rebuilding the record from
        # override-bypassing primitives. A result that cannot be
        # normalized (bytes/set/circular/oversized) is malformed
        # evidence, never a crash. Every check below then runs on
        # plain values only.
        _normalize_failed = None
        # Wave 26 / Fix F2: isinstance() on the untrusted
        # result raises on a hostile __getattribute__ (R1
        # A-G1/A-G6). Guard the gate: a raise means "not a
        # dict", so the malformed-record branch below runs.
        try:
            _result_is_dict = isinstance(result, dict)
        except Exception:
            _result_is_dict = False
        if _result_is_dict:
            try:
                result = checks._plain_copy(result)
            except checks._NormalizationError as exc:
                _normalize_failed = exc
        if not _result_is_dict:
            # Gate 1 wave 21: a probe result that is not a record
            # is malformed evidence, never an exception. The
            # bracket accesses below (and every .get on probe
            # results downstream) would raise AttributeError /
            # TypeError on it and abort the audit. Synthesize a
            # minimal invalid record — status "malformed", no
            # verdicts — so the pipeline continues and the checks
            # return INCONCLUSIVE on it, with the malformation
            # recorded in the probe result itself.
            bad_type = _safe_type_name(result)
            result = _malformed_probe_record(
                grading_mode,
                f"probe result was not a record (type {bad_type}); "
                "malformed probe evidence cannot be read as a run")
        elif _normalize_failed is not None:
            result = _malformed_probe_record(
                grading_mode,
                "probe result could not be normalized to plain "
                f"types ({_safe_str(_normalize_failed)}); malformed "
                "probe evidence cannot be read as a run",
                malformed_fields=["result (could not be normalized)"])
        else:
            # Gate 1 wave 22: a dict result must also carry the
            # envelope fields the bracket accesses below (and the
            # probe loop's r["setup_returncode"]) depend on, with
            # the right types. A dict missing setup_returncode
            # raised KeyError at ggate.py:1075 on the unfixed code
            # (GPT delta round 7 Q1(c), parent repro); a dict
            # with a mistyped field is the same malformation.
            bad_fields = _envelope_problems(result)
            if bad_fields:
                result = _malformed_probe_record(
                    grading_mode,
                    "probe result missing or mistyped envelope "
                    f"fields ({', '.join(bad_fields)}); malformed "
                    "probe evidence cannot be read as a run",
                    malformed_fields=bad_fields)
            else:
                # Gate 1 wave 23: the stored record must be
                # JSON-serializable (agent review 1 Finding 3)
                # and its .log-interpolated strings UTF-8
                # encodable (Finding 2). A bytes/set/complex/
                # tuple-keyed value anywhere in the record would
                # otherwise crash _write_report AFTER all six
                # checks completed, and a lone surrogate in the
                # log would crash the .log write below. Either
                # malformation gets the same synthesized invalid
                # record as a bad envelope — never a crash, never
                # a silently mangled value (no default=str).
                bad_json = _non_json_serializable_paths(result)
                bad_enc = _unencodable_str_fields(result)
                if bad_json or bad_enc:
                    top_fields = set()
                    for _p in bad_json:
                        _m = re.match(r"^\$\.([^.\[]+)", _p)
                        if _m:
                            top_fields.add(_m.group(1))
                    detail = []
                    if bad_json:
                        detail.append(
                            "non-JSON-serializable values at "
                            + ", ".join(bad_json[:5])
                            + (" (and more)" if len(bad_json) > 5
                               else ""))
                    if bad_enc:
                        detail.append(
                            "non-UTF-8-encodable strings in "
                            + ", ".join(bad_enc))
                    result = _malformed_probe_record(
                        grading_mode,
                        "probe result malformed ("
                        + "; ".join(detail)
                        + "); malformed probe evidence cannot be "
                        "stored or written as a run",
                        malformed_fields=(
                            sorted(top_fields)
                            + [f"{f} (unencodable)"
                               for f in bad_enc]))
        # Gate 1 wave 24 (agent review 4 §1): run_probe injects
        # grading_mode into the returned record when absent — it
        # knows the mode it requested (the grading_mode argument),
        # and the envelope admits a legacy "mode" in its place.
        # A record that carried only mode="native" now also
        # carries grading_mode="native", so downstream consumers
        # never read a missing key.
        if "grading_mode" not in result:
            _legacy_mode = result.get("mode")
            result["grading_mode"] = (
                _legacy_mode if isinstance(_legacy_mode, str)
                else grading_mode)
        # Gate 1 wave 25 (agent review 2 section 1, P0-1):
        # compare the returned record's effective mode
        # against the mode this probe requested. A correct
        # executor always returns the mode it was asked to
        # run; a record claiming the other mode is
        # contradictory metadata per _family_runs' own rule
        # ("counts for neither family — fail closed") and
        # must never be stored as a run. Substitute the
        # malformed record, as for an envelope failure.
        _gm = result.get("grading_mode")
        _lm = result.get("mode")
        if (isinstance(_gm, str) and isinstance(_lm, str)
                and _gm != _lm):
            _progress_print(f"[{task_name}] probe {name} (run "
                f"{run_no}): grading_mode {_gm!r} disagrees with "
                f"legacy mode {_lm!r}; malformed probe evidence "
                f"cannot be read as a run", flush=True)
            result = _malformed_probe_record(
                grading_mode,
                f"probe result grading_mode {_gm!r} disagrees "
                f"with legacy mode {_lm!r}; contradictory "
                "metadata cannot be read as a run",
                malformed_fields=["grading_mode", "mode"])
        _returned_mode = _effective_grading_mode(result)
        if _returned_mode != grading_mode:
            _progress_print(f"[{task_name}] probe {name} (run {run_no}): "
                  f"grading_mode mismatch (requested "
                  f"{grading_mode!r}, returned "
                  f"{_returned_mode!r}); malformed probe "
                  f"evidence cannot be read as a run",
                  flush=True)
            result = _malformed_probe_record(
                grading_mode,
                f"probe result grading_mode mismatch: requested "
                f"{grading_mode!r}, returned "
                f"{_returned_mode!r}; malformed probe evidence "
                "cannot be read as a run",
                malformed_fields=["grading_mode"])
        log_path = os.path.join(task_out, f"{name}_{run_no}.log")
        # Wave 25 / Fix 6: errors="replace" (R8 defense-in-depth):
        # a probe log carrying a hostile str (or any unencodable
        # content) must never crash the write of its own record.
        with open(log_path, "w", errors="replace") as f:
            # Gate 1 wave 24 (agent review 1 N49): the .log write
            # f-stringed the raw values — a str subclass whose
            # __format__ raises (grading_mode, native_preparation,
            # log, or any status field) crashed run_probe on the
            # first oracle run. Every interpolated value is
            # coerced through _safe_str, which cannot raise.
            f.write(f"setup: {_safe_str(setup_cmd)}\n"
                    f"setup_returncode: "
                    f"{_safe_str(result['setup_returncode'])}\n"
                    f"setup_status: {_safe_str(result['setup_status'])}\n"
                    f"returncode: {_safe_str(result['returncode'])}\n"
                    f"grading_mode: {_safe_str(result.get('grading_mode'))}\n"
                    f"native_preparation: "
                    f"{_safe_str(result.get('native_preparation'))}\n"
                    f"status: {_safe_str(result['status'])}\n"
                    f"collection_status: "
                    f"{_safe_str(result['collection_status'])}\n\n"
                    f"{_safe_str(result['log'])}")
        result["log_path"] = log_path
        report["probe_results"][f"{name}_{run_no}"] = {
            k: v for k, v in result.items() if k != "log"
        }
        return result

    # ---- probes (order matters: oracle first, then touched detection,
    # then no-op validated against the touched list, then stub) ----
    # Execution modes (Gate 1 round-4 Q6B, CEO decision 1): the oracle
    # probes run in NATIVE mode for reference acceptance and, when the
    # task regenerates inputs, ALSO in FROZEN mode for determinism
    # (equivalent inputs are required for a determinism claim).
    # Negative controls and the stub probe run in native mode (the
    # grader as the task defines it). When the task has no
    # data-generation step, native and frozen are the same execution
    # and one oracle set serves both checks.
    oracle_results, oracle_frozen_results, noop_results = [], [], []
    oracle_meta = {
        "solution_sha256": _solution_hash(task_dir),
        "workdir": report["environment"].get("workdir"),
    }
    phase["current"] = "oracle"
    if report["has_oracle"]:
        for i in range(1, oracle_runs + 1):
            oracle_results.append(run_probe(
                "oracle", probes.oracle_cmd(), i, grading_mode="native"))
        oracle_meta["setup_returncodes"] = [
            r["setup_returncode"] for r in oracle_results
        ]
        if has_data_gen:
            for i in range(1, oracle_runs + 1):
                oracle_frozen_results.append(run_probe(
                    "oracle-frozen", probes.oracle_cmd(), i,
                    grading_mode="frozen"))
    else:
        report["skipped"].append(
            "reference_acceptance: no solution.sh; no reference solution "
            "exists, so the check is skipped (no reference invented)."
        )

    # Wave 15 / Fix 3: oracle-unrunnable-from-CWD detection (oracle
    # probe only — see _detect_oracle_unrunnable_cwd). A setup
    # failure citing a missing relative file is recorded
    # explicitly, distinct from a grader finding; determinism and
    # reference acceptance stay INCONCLUSIVE with this reason
    # (applied after the checks are recorded, below).
    _oracle_probe_runs = (
        [(f"oracle_{i + 1}", r) for i, r in enumerate(oracle_results)]
        + [(f"oracle-frozen_{i + 1}", r)
           for i, r in enumerate(oracle_frozen_results)])
    # Gate 1 wave 24: the probe CWD must be a str for
    # _detect_oracle_unrunnable_cwd (os.path.join below) — a
    # JSON-safe non-str workdir (e.g. int) is not a path.
    _probe_cwd = report["environment"].get("workdir") or "/"
    if not isinstance(_probe_cwd, str):
        _probe_cwd = "/"
    cwd_detections = _detect_oracle_unrunnable_cwd(
        _oracle_probe_runs, image_tag, _probe_cwd)
    if not cwd_detections and EXECUTOR is runner:
        # Fix round 2026-11-22 (R8 F4): the detector is skipped
        # because the backend is not chroot — record it in the
        # report notes so "no detections" is distinguishable from
        # "detection disabled". (Only the real Docker backend gets
        # this note; stub executors in tests stay silent.)
        report["notes"].append(
            "oracle-CWD detection skipped: backend is not chroot "
            "(only the chroot backend can search the built image)")
    if cwd_detections:
        report["oracle_unrunnable_cwd"] = cwd_detections
        for det in cwd_detections:
            key = det["probe"]
            if key in report["probe_results"]:
                report["probe_results"][key]["oracle_unrunnable_cwd"] = det
            if det["found_at"] is not None:
                report["notes"].append(
                    "oracle unrunnable from probe CWD "
                    f"{det['probe_cwd']}: setup failed citing missing "
                    f"relative file {det['missing_relative_path']!r}, "
                    "found at single alternative location "
                    f"{det['found_at']} (probe {key})")
            elif det["candidates"]:
                report["notes"].append(
                    "oracle setup failed citing missing relative file "
                    f"{det['missing_relative_path']!r} (probe {key}); "
                    "found at multiple locations "
                    f"{det['candidates']} — no single alternative "
                    "claimed")
            else:
                report["notes"].append(
                    "oracle setup failed citing missing relative file "
                    f"{det['missing_relative_path']!r} (probe {key}); "
                    "not found anywhere else in the built image")

    touched: list[str] = []
    touched_meta: dict = {}
    stub_result = None
    stub_changed: list[str] = []
    if report["has_oracle"]:
        phase["current"] = "touched_detection"
        _progress_print(f"[{task_name}] detecting oracle-touched files ...", flush=True)
        # Gate 1 wave 24 (agent review 1 Finding 2): validate the
        # return at the call site — require a 2-tuple of
        # (list-of-str, dict) with JSON-serializable values. A
        # malformed return is treated as failed touched detection
        # (stub not applicable), never stored verbatim and never
        # unpacked/.get'd raw.
        _touched_raw = EXECUTOR.solution_touched_files(
            test_image, task_dir, timeout_s)
        touched, touched_meta, _touched_problems = \
            _validate_touched_return(
                _touched_raw, "solution_touched_files")
        report["stub_touched_files"] = touched
        report["stub_touched_meta"] = touched_meta
        if _touched_problems:
            report["skipped"].append(
                "stub probe: touched-file detection returned a "
                "malformed result "
                f"({'; '.join(_touched_problems)}); touched "
                "detection failed, stub not applicable."
            )
        if not touched_meta.get("oracle_ok"):
            report["skipped"].append(
                "stub probe: oracle failed during touched-file detection "
                f"(returncode {_safe_str(touched_meta.get('oracle_returncode'))}); "
                "the diff of a failed oracle is not a solution's outputs."
            )

    phase["current"] = "noop"
    for i in range(1, 3):
        noop_results.append(run_probe("noop", probes.noop_cmd(), i,
                                      expect_absent=touched or None))
    # Gate 1 wave 23 (agent review 1, observation G9): the gate
    # requires state_validated to BE True, not merely truthy — a
    # non-bool truthy value like "yes" used to satisfy it. A
    # boolean gate must not accept a string as validation.
    noop_validated = all(r.get("state_validated") is True
                         for r in noop_results)
    # Validation evidence passed through to the check (Gate 1 re-run
    # Q3): the check itself now gates on noop_validated, and the
    # report records the per-run evidence.
    report["noop_validation"] = {
        "noop_validated": noop_validated,
        "unexpected_present": [r.get("unexpected_present")
                               for r in noop_results],
        "state_validated": [r.get("state_validated", False)
                            for r in noop_results],
    }
    if not noop_validated:
        report["notes"].append(
            "no-op state validation: some oracle-touched files were "
            "present in a no-op probe copy "
            f"({_safe_str([r.get('unexpected_present') for r in noop_results])}); "
            "the no-op may not represent an unsolved task state."
        )

    # Wave 15 / Fix 3: reference-output CWD mismatch note (the dna
    # pattern): an oracle test failure naming an absolute path
    # /app/X while /X is in the touched list. A note only — no
    # check outcome changes (see _reference_output_cwd_mismatch).
    mismatches = _reference_output_cwd_mismatch(
        oracle_results + oracle_frozen_results, touched, _probe_cwd)
    if mismatches:
        report["reference_output_cwd_mismatch"] = mismatches
        for m in mismatches:
            report["notes"].append(
                "reference output CWD mismatch: test expects "
                f"{m['expected']} but the oracle wrote {m['actual']} "
                f"(probe CWD {m['probe_cwd']}); the reference failure "
                "is a working-directory mismatch, not a verdict on "
                "the solution's content")

    # Wave 17 fail-closed gate (detection half): CWD detections
    # join the limitations list. Their notes were already appended
    # by the blocks above, so nothing is re-noted here.
    _det_limits = _detection_probe_limitations(cwd_detections, mismatches)
    if _det_limits:
        report.setdefault("probe_environment_limitations", []).extend(
            _det_limits)

    # Gate 1 wave 23: malformed setup logs on setup-FAILED oracle
    # records join the limitations list too (see
    # _malformed_setup_log_limitations). Unlike the detections
    # above, no earlier block notes them, so each limitation is
    # also appended as a note. A limitation here fail-closes the
    # negative-controls / stub checks below via _fail_closed,
    # exactly as a CWD detection does.
    # File-nowhere decision (reviewer 4, §2, revisited): the
    # "no alternative location -> no limitation" rule in
    # _detection_probe_limitations is KEPT unchanged. Its
    # justification ("the existing no-valid-runs path already
    # leaves the checks INCONCLUSIVE") was FALSE for the
    # contradictory record of review 4 §1, because _valid_runs
    # included it — but wave 23 fix 1 makes it TRUE again for
    # every setup-failed record: any record whose setup failed is
    # now an invalid run, so the checks are INCONCLUSIVE whether
    # or not the missing file exists elsewhere, and the detection
    # still records a visible note ("not found anywhere else in
    # the built image"). Adding a limitation for the file-nowhere
    # case would double-count the same INCONCLUSIVE. Verified by
    # composition: the fake-executor audit test with a
    # file-nowhere contradictory oracle record yields
    # INCONCLUSIVE checks and zero confirmed findings.
    # Gate 1 wave 24: verified to hold for stub records too —
    # check_stub_probe now applies the same _valid_runs rule
    # before either branch (checks.py), so a setup-failed stub
    # record is INCONCLUSIVE with zero findings, exactly as the
    # list checks are. The comment's claim is no longer
    # list-checks-only.
    _malformed_log_limits = _malformed_setup_log_limitations(
        _oracle_probe_runs)
    if _malformed_log_limits:
        report.setdefault("probe_environment_limitations", []).extend(
            _malformed_log_limits)
        for _lim in _malformed_log_limits:
            report["notes"].append(
                f"probe environment limitation: {_lim}")

    # ---- stub probe: content mutation, else metadata mutation ----
    # Explicit stub-coverage accounting (Gate 1 re-run Q7/Q8):
    # content_mutation_coverage / metadata_mutation_coverage are each
    # full (every touched item mutated), partial (some mutated), or
    # none; noncoverage_reason says why anything is missing. For acl
    # the present outcome is content: none, metadata: full/partial
    # via the frozen metadata probe; without it, shortcut-resistance
    # coverage is incomplete and the zero-defect build kill is not
    # evaluable for that task.
    phase["current"] = "stub"
    stub_coverage = {
        "content_mutation_coverage": "none",
        "metadata_mutation_coverage": "none",
        "noncoverage_reason": "",
    }
    report["stub_coverage"] = stub_coverage
    metadata_touched: list[str] = []
    metadata_meta: dict = {}
    if report["has_oracle"] and touched_meta.get("oracle_ok") and touched:
        if EXECUTOR is chroot_runner:
            chroot_runner.set_stub_snapshot_files(test_image, touched)
            # Stage-split execution (Gate 1 round-3 Q7A): the oracle
            # and mutation stages run separately in the same probe
            # copy, with the touched-file snapshot taken between
            # them, so a file the oracle wrote from an originally
            # empty state is correctly seen as changed by the
            # truncation. The Docker backend keeps the single-command
            # form (its run_pytest has no stage-split path).
            # Wave 15 / Fix 1: the mutation runs in byte-bounded
            # chunk stages (probes.stub_mutation_stage_cmds) — the
            # single mutation command for a 1,549-file touched
            # list is ~400 KB and would exceed MAX_ARG_STRLEN.
            stub_result = run_probe(
                "stub", probes.stub_cmd(touched), 1,
                setup_stages=[probes.stub_oracle_stage_cmd()]
                + probes.stub_mutation_stage_cmds(touched))
        else:
            stub_result = run_probe("stub", probes.stub_cmd(touched), 1)
        # Gate 1 wave 25 / Fix 8 (R3 section 4d): test list-ness
        # BEFORE the `or []` coercion -- a falsy non-list (0, "",
        # {}, ()) used to degrade to [] and land in the == 0 / empty
        # branch below (NOT_APPLICABLE); it is malformed evidence
        # and must take the malformed-changed-files branch instead.
        # Only a missing (None) value defaults to [].
        stub_changed = stub_result.get("stub_changed_files")
        if stub_changed is None:
            stub_changed = []
        if isinstance(stub_changed, list) and all(
                isinstance(f, str) for f in stub_changed):
            # Gate 1 wave 24: normalise changed entries to plain
            # str so a str subclass with a hostile __repr__ cannot
            # crash the sorted()/f-string accounting below. A
            # malformed list is left raw for the malformed branch
            # below to report.
            stub_changed = [_safe_str(f) for f in stub_changed]
        _truncated = stub_result.get("stub_truncated")
        if _truncated is None:
            report["skipped"].append(
                "stub probe: GGATE_STUB_TRUNCATED marker missing or "
                "malformed; probe invalid, never recorded as a pass."
            )
            stub_coverage["noncoverage_reason"] = (
                "content stub invalid (marker missing/malformed)")
        elif not isinstance(stub_changed, list) or not all(
                isinstance(f, str) for f in stub_changed):
            # Gate 1 wave 22: a mistyped stub_changed_files (e.g.
            # an int, or a list of non-strings) raised TypeError
            # in set()/sorted() below. Malformed changed-files
            # evidence is an invalid probe, never a pass.
            report["skipped"].append(
                "stub probe: stub_changed_files malformed (not a list "
                "of file paths); probe invalid, never recorded as a pass."
            )
            stub_coverage["noncoverage_reason"] = (
                "content stub invalid (changed-files malformed)")
        elif not isinstance(_truncated, int) \
                or isinstance(_truncated, bool) \
                or _truncated < 0:
            # Gate 1 wave 23: a mistyped truncation marker ("1",
            # True, 1.5 — and sharpest, "0", which evades the
            # == 0 check below while meaning zero files
            # truncated) is malformed probe evidence, never a
            # pass (agent review 1 Finding 4). The check itself
            # returns INCONCLUSIVE for it; this branch records
            # the same invalidity in the coverage accounting
            # instead of letting the == 0 branch — or the else
            # branch — treat the string as a count. stub_result
            # is deliberately NOT set to None here (unlike the
            # == 0 branch): None would make the check
            # NOT_APPLICABLE, but a mistyped marker is invalid
            # evidence, INCONCLUSIVE. bool is excluded
            # explicitly: isinstance(True, int) is True.
            # Gate 1 wave 24 (agent review 1 Finding 5, checks.py
            # already gates it there): a NEGATIVE int is the same
            # invalid marker — a negative truncation count is
            # impossible from a real runner. A real int 0 is NOT
            # covered here: it still falls through to the == 0
            # branch below (nothing was gutted → NOT_APPLICABLE).
            # The `< 0` comparison is safe: the first two
            # disjuncts short-circuit for every non-int value.
            report["skipped"].append(
                "stub probe: GGATE_STUB_TRUNCATED marker mistyped "
                f"(type {_safe_type_name(_truncated)}); "
                "the truncation count must be a positive integer; "
                "probe invalid, never recorded as a pass."
            )
            stub_coverage["noncoverage_reason"] = (
                "content stub invalid (marker mistyped)")
        elif _truncated == 0 or not stub_changed:
            # Gate 1 wave 25 / Fix 8 (R3 section 4e): consult
            # validity BEFORE nulling. An invalid record that also
            # has zero/empty mutation is INCONCLUSIVE (the check's
            # own order says validity first), not NOT_APPLICABLE:
            # nulling here used to pre-empt the check and hide the
            # invalid record. A VALID zero-mutation record still
            # nulls to NOT_APPLICABLE exactly as before.
            if not checks._valid_runs([stub_result]):
                report["skipped"].append(
                    "stub probe: stub record fails the validity rule "
                    "(record invalid); probe invalid, never recorded "
                    "as a pass."
                )
                stub_coverage["noncoverage_reason"] = (
                    "content stub invalid (record fails the validity rule)")
            else:
                report["skipped"].append(
                    "stub probe: oracle touched no file content "
                    f"({_safe_str(touched)}); nothing truncated, probe not applicable."
                )
                stub_result = None
                stub_coverage["noncoverage_reason"] = (
                    "oracle touched no file content")
        else:
            # Gate 1 wave 25 / Fix 8 (R3 sections 4a/4b/4c/4f):
            # "full" is gated on the stub record being valid
            # evidence in the FULL sense -- _valid_runs AND
            # _valid_probe_evidence (an empty or all-unknown-verdicts
            # record passes _valid_runs by design but is not
            # substantive evidence, section 4a), no snapshot
            # mismatch (section 4b), and marker agreement
            # (truncated == len(changed), section 4c) — plus the
            # wave-25 P0-1 family-mode gate (worker A): the
            # effective mode must be native. A "partial"
            # label now names its real cause instead of claiming a
            # partial mutation that did not happen (section 4f).
            _stub_valid_runs = bool(checks._valid_runs([stub_result]))
            _stub_evidence = _valid_probe_evidence(stub_result)
            _stub_mismatch = bool(stub_result.get("stub_snapshot_mismatch"))
            _stub_agree = (_truncated == len(stub_changed))
            _stub_mode_ok = (_effective_grading_mode(stub_result)
                             == "native"
                             and not _modes_conflict(stub_result))
            _stub_valid = (_stub_valid_runs and _stub_evidence
                           and not _stub_mismatch and _stub_agree
                           and _stub_mode_ok)
            stub_coverage["content_mutation_coverage"] = (
                "full" if _stub_valid
                and set(stub_changed) == set(touched) else "partial")
            if stub_coverage["content_mutation_coverage"] == "partial":
                if not _stub_valid_runs:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub invalid (record fails the validity rule)")
                elif not _stub_evidence:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub has no exercised verdict evidence "
                        "(empty or all-unknown verdicts)")
                elif _stub_mismatch:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub invalid (snapshot mismatch)")
                elif not _stub_agree:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub invalid (truncation marker "
                        "disagrees with changed-files count)")
                elif not _stub_mode_ok:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub invalid (family-mode mismatch)")
                else:
                    stub_coverage["noncoverage_reason"] = (
                        "content stub truncated only "
                        f"{sorted(stub_changed)} of {sorted(touched)}")
    elif report["has_oracle"] and touched_meta.get("oracle_ok") and not touched:
        # Metadata-only oracle: no regular files to truncate. Detect
        # the directories whose ACLs the oracle changed, and — for
        # the authorised task only — run the frozen metadata probe.
        _progress_print(f"[{task_name}] detecting oracle-touched metadata ...",
              flush=True)
        # Gate 1 wave 24 (agent review 1 Finding 2): same
        # call-site validation as solution_touched_files above.
        _metadata_raw = EXECUTOR.solution_touched_metadata(
            test_image, task_dir, timeout_s)
        metadata_touched, metadata_meta, _metadata_problems = \
            _validate_touched_return(
                _metadata_raw, "solution_touched_metadata")
        report["metadata_touched_dirs"] = metadata_touched
        report["metadata_touched_meta"] = metadata_meta
        if _metadata_problems:
            report["skipped"].append(
                "metadata probe: metadata detection returned a "
                "malformed result "
                f"({'; '.join(_metadata_problems)}); metadata "
                "detection failed."
            )
        if not metadata_meta.get("oracle_ok"):
            report["skipped"].append(
                "metadata probe: oracle failed during metadata "
                f"detection (returncode "
                f"{_safe_str(metadata_meta.get('oracle_returncode'))}); the "
                "metadata of a failed oracle is not a solution's outputs."
            )
            stub_coverage["noncoverage_reason"] = (
                "oracle failed during metadata detection")
        elif not metadata_touched:
            report["skipped"].append(
                "stub probe: oracle touched no regular files and no "
                "directory ACLs; nothing to mutate, probe not applicable."
            )
            stub_coverage["noncoverage_reason"] = (
                "oracle touched no regular files and no directory ACLs")
        elif task_name not in METADATA_PROBE_TASKS:
            report["skipped"].append(
                "stub probe: oracle is metadata-only, but the metadata "
                "probe is authorised for acl-permissions-inheritance "
                "only, not this task; shortcut-resistance coverage is "
                "incomplete."
            )
            stub_coverage["noncoverage_reason"] = (
                "metadata-only oracle; metadata probe authorised for "
                "acl-permissions-inheritance only")
        else:
            stub_result = run_probe(
                "stub-meta", probes.metadata_stub_cmd(metadata_touched), 1)
            # Gate 1 wave 25 / Fix 8 (R3 section 4d): list-ness
            # before the `or []` coercion (same as the content
            # branch above).
            changed_dirs = stub_result.get("metadata_changed_dirs")
            if changed_dirs is None:
                changed_dirs = []
            if isinstance(changed_dirs, list) and all(
                    isinstance(d, str) for d in changed_dirs):
                # Gate 1 wave 24: normalise to plain str (same
                # hostile-__repr__ class as the content branch).
                changed_dirs = [_safe_str(d) for d in changed_dirs]
            invalidated = stub_result.get("metadata_invalidated")
            if stub_result.get("status") != "ok":
                report["skipped"].append(
                    "metadata stub probe: run was not valid "
                    f"(status={_safe_str(stub_result.get('status'))}); probe "
                    "invalid, never recorded as a pass."
                )
                stub_coverage["noncoverage_reason"] = (
                    "metadata stub probe run invalid "
                    f"(status={_safe_str(stub_result.get('status'))})")
            elif not isinstance(changed_dirs, list) or not all(
                    isinstance(d, str) for d in changed_dirs):
                # Gate 1 wave 22: same malformed-changed-dirs guard
                # as the content stub branch above — a mistyped
                # value raised TypeError in set()/sorted() below.
                report["skipped"].append(
                    "metadata stub probe: metadata_changed_dirs "
                    "malformed (not a list of directory paths); "
                    "probe invalid, never recorded as a pass."
                )
                stub_coverage["noncoverage_reason"] = (
                    "metadata stub invalid (changed-dirs malformed)")
            elif not changed_dirs:
                # Gate 1 wave 25 / Fix 8 (R3 section 4e): validity
                # before nulling (same as the content branch above):
                # an invalid record with no changed directories is
                # INCONCLUSIVE, not NOT_APPLICABLE.
                _meta_trunc_kind = checks._classify_stub_truncated(
                    stub_result.get("stub_truncated"))
                if _meta_trunc_kind in ("mistyped", "negative"):
                    report["skipped"].append(
                        "metadata stub probe: GGATE_STUB_TRUNCATED marker "
                        f"{_meta_trunc_kind}; probe invalid, never recorded as a pass.")
                    stub_coverage["noncoverage_reason"] = (
                        "metadata stub invalid (stub_truncated marker "
                        f"{_meta_trunc_kind})")
                    # do NOT null stub_result: the check returns INCONCLUSIVE
                elif not checks._valid_runs([stub_result]):
                    report["skipped"].append(
                        "metadata stub probe: stub record fails the "
                        "validity rule (record invalid); probe invalid, "
                        "never recorded as a pass."
                    )
                    stub_coverage["noncoverage_reason"] = (
                        "metadata stub invalid (record fails the validity rule)")
                else:
                    report["skipped"].append(
                        "metadata stub probe: no directory ACL changed; "
                        "nothing mutated, probe not applicable."
                    )
                    stub_result = None
                    stub_coverage["noncoverage_reason"] = (
                        "metadata probe changed no directory ACLs")
            elif invalidated is not True:
                report["skipped"].append(
                    "metadata stub probe: mutation did not verify "
                    "invalidation; probe inconclusive, never recorded "
                    "as a pass."
                )
                stub_coverage["noncoverage_reason"] = (
                    "metadata mutation invalidation not verified")
            else:
                # Gate 1 wave 25 / Fix 8 (R3 sections 4a/4b/4f):
                # same full-sense validity gate as the content
                # branch above -- _valid_runs AND
                # _valid_probe_evidence, no snapshot mismatch --
                # plus the wave-25 P0-1 family-mode gate (worker A)
                # and the worker-B stub_truncated marker gate --
                # and a "partial" reason that names its real cause
                # (section 4f).
                _meta_valid_runs = bool(
                    checks._valid_runs([stub_result]))
                _meta_evidence = _valid_probe_evidence(stub_result)
                _meta_mismatch = bool(
                    stub_result.get("stub_snapshot_mismatch"))
                _meta_mode_ok = (_effective_grading_mode(stub_result)
                                 == "native"
                                 and not _modes_conflict(stub_result))
                _meta_stub_valid = (_meta_valid_runs and _meta_evidence
                                    and not _meta_mismatch
                                    and _meta_mode_ok)
                # Gate 1 wave 25 (worker B, agent review 3 §1):
                # "full" also requires the stub_truncated marker,
                # when present, to be a positive plain int — a
                # present-but-invalid marker (mistyped, negative,
                # zero) cannot corroborate full mutation. Absent
                # (None/missing) stays accepted: real metadata
                # probes never emit the marker.
                _meta_trunc_kind = checks._classify_stub_truncated(
                    stub_result.get("stub_truncated"))
                _meta_trunc_ok = _meta_trunc_kind in (
                    "absent", "positive")
                stub_coverage["metadata_mutation_coverage"] = (
                    "full" if _meta_stub_valid and _meta_trunc_ok
                    and set(changed_dirs) == set(metadata_touched)
                    else "partial")
                if stub_coverage["metadata_mutation_coverage"] == "partial":
                    if not _meta_valid_runs:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub invalid (record fails the validity rule)")
                    elif not _meta_evidence:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub has no exercised verdict "
                            "evidence (empty or all-unknown verdicts)")
                    elif _meta_mismatch:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub invalid (snapshot mismatch)")
                    elif not _meta_mode_ok:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub invalid (family-mode mismatch)")
                    elif not _meta_trunc_ok:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub invalid (stub_truncated "
                            f"marker {_meta_trunc_kind})")
                    else:
                        stub_coverage["noncoverage_reason"] = (
                            "metadata stub mutated only "
                            f"{sorted(changed_dirs)} of "
                            f"{sorted(metadata_touched)}")
    elif report["has_oracle"] and not touched:
        report["skipped"].append(
            "stub probe: no oracle-touched files detected; probe not "
            "applicable."
        )
        stub_coverage["noncoverage_reason"] = (
            "no oracle-touched files detected")

    # ---- variant probes (opt-in variant pass, 2026-12-03) ----
    # One probe per applicable mutation family (variants.py):
    # replay the oracle, then mutate EVERY oracle-touched file
    # with the family's deterministic mutation (files the family
    # does not specifically cover take the whitespace fallback),
    # so the submission stays substantively wrong while differing
    # from the exact gutted case the stub probe presents. Same
    # gating as the stub probe: oracle present, touched
    # detection OK, non-empty touched set. The probes run only
    # when the pass was requested (--variants); a default audit
    # is unchanged.
    variant_runs: dict[str, list[dict]] = {}
    if variant_pass:
        phase["current"] = "variants"
        report["notes"].append(
            "variant pass enabled (--variants): deterministic "
            "close variants of the gutted submission were graded "
            "as extra probes and reported as the "
            "variant_resistance check")
        report["variant_families"] = {}
        if report["has_oracle"] and touched_meta.get("oracle_ok") \
                and touched:
            if EXECUTOR is chroot_runner:
                chroot_runner.set_stub_snapshot_files(
                    test_image, touched)
            for family_id in variants.VARIANT_FAMILIES:
                if not variants.family_applies(family_id, touched):
                    continue
                if EXECUTOR is chroot_runner:
                    v_result = run_probe(
                        f"variant-{family_id}",
                        variants.variant_cmd(family_id, touched), 1,
                        setup_stages=[probes.stub_oracle_stage_cmd()]
                        + variants.variant_mutation_stage_cmds(
                            family_id, touched))
                else:
                    v_result = run_probe(
                        f"variant-{family_id}",
                        variants.variant_cmd(family_id, touched), 1)
                if isinstance(v_result, dict):
                    v_result["variant_family"] = family_id
                    _stored = report["probe_results"].get(
                        f"variant-{family_id}_1")
                    if isinstance(_stored, dict):
                        _stored["variant_family"] = family_id
                    report["variant_families"][family_id] = {
                        "applied": v_result.get("variant_applied"),
                        "changed_files": v_result.get(
                            "variant_changed_files"),
                        "fallback_files": v_result.get(
                            "variant_fallback_files"),
                    }
                variant_runs.setdefault(family_id, []).append(v_result)
        else:
            report["skipped"].append(
                "variant pass: no oracle or no oracle-touched "
                "files detected; variant probes not applicable.")

    # ---- checks (validity-gated; see checks.py) ----
    phase["current"] = "checks"
    _write_heartbeat(task_out, "checks")
    # Mode assignment (Gate 1 round-4 Q6B, CEO decision 1):
    # determinism runs on the FROZEN oracle set (equivalent inputs);
    # reference acceptance, negative controls, and shortcut resistance
    # run on the NATIVE sets (the grader as the task defines it).
    # When the task has no data-generation step, native and frozen are
    # the same execution. Every finding records the mode that produced
    # it, and every check outcome records its mode, so frozen-mode
    # results can never be conflated with native-mode coverage.
    def _record_check(name: str, result: dict, mode: str) -> None:
        for f in result.get("findings", []):
            f["execution_mode"] = mode
        # Per-check unassessed evidence is PRESERVED in the outcome
        # entry (Gate 1 round-5 Q2/Q3/Q7/Q8B): the old code recorded
        # only outcome/reason/mode and discarded unassessed_tests,
        # unexercised_tests, non_rejection_tests, errored_tests, and
        # partial_observations — so _coverage_complete could not see
        # which tests were never judged and a permanently unassessed
        # test silently counted as covered.
        entry: dict = {
            "outcome": result["outcome"], "reason": result["reason"],
            "mode": mode}
        for key in ("unassessed_tests", "unexercised_tests",
                    "non_rejection_tests", "errored_tests",
                    "partial_observations", "differing_environments",
                    "differing_artifacts", "input_conditions",
                    "inconclusive_families"):
            if key in result:
                entry[key] = result[key]
        report["check_outcomes"][name] = entry
        report["findings"] += result.get("findings", [])

    if oracle_frozen_results:
        _det_raw = oracle_frozen_results
        det_mode = "frozen-input"
    elif oracle_results:
        _det_raw = oracle_results
        det_mode = ("native" if has_data_gen
                    else "native=frozen (identical)")
    else:
        _det_raw = noop_results
        det_mode = ("native" if has_data_gen
                    else "native=frozen (identical)")
        if has_data_gen:
            report["notes"].append(
                "determinism baseline is the native no-op runs (no "
                "oracle exists, so no frozen oracle set); on unseeded "
                "regenerated data the baseline is unevaluable as input "
                "instability, never a defect.")
    # Gate 1 wave 25 (agent review 2 section 1, P0-1):
    # belt-and-braces family-mode filter. run_probe (above)
    # already replaces a mode-mismatched record with a
    # malformed record, so the lists reaching here should
    # already be mode-clean; filter anyway so a mismatched
    # run can never reach a check even if intake is
    # bypassed. The mode/family recorded for the check
    # (det_mode / det_family) still describe the SELECTED
    # set, even when the filter empties it — the check then
    # reports the mismatch (below) instead of silently
    # judging another family's runs.
    det_baseline = _mode_matching_runs(
        _det_raw, "frozen" if oracle_frozen_results else "native")
    # The determinism finding's observation binding (Gate 1 round-11
    # Q8 / P0-3) records the probe family the baseline came from:
    # the frozen oracle set, the native oracle set, or the no-op
    # set when no oracle exists.
    det_family = ("oracle-frozen" if oracle_frozen_results
                  else "oracle" if oracle_results else "noop")
    # Wave 17 fail-closed gate: when the probe environment cannot
    # be verified sound (report["probe_environment_limitations"]),
    # determinism and reference acceptance are INCONCLUSIVE with
    # the mechanism as the reason, and NO finding is drawn from
    # them — a probe that could not execute correctly must never
    # produce a confirmed reference finding (Wave B: all 18
    # raw-confirmed findings were probe-environment artifacts).
    # This replaces the Wave 15 / Fix 3 reason rewrite: the old
    # code only renamed an already-INCONCLUSIVE reason, so a
    # valid-but-failing oracle run (the dna pattern: the oracle
    # wrote /X while the test expects /app/X) still produced a
    # confirmed finding. No-oracle stays SKIPPED: there is no
    # reference to judge, so the environment cannot misjudge it.
    ref_mode = ("native" if has_data_gen
                else "native=frozen (identical)")
    _fail_closed = report.get("probe_environment_limitations") or []
    if _fail_closed:
        _fc_reason = "; ".join(_fail_closed)
        det = {"outcome": "INCONCLUSIVE", "reason": _fc_reason,
               "findings": []}
        if oracle_results:
            ref = {"outcome": "INCONCLUSIVE", "reason": _fc_reason,
                   "findings": []}
        else:
            ref = {"outcome": "SKIPPED",
                   "reason": "no oracle (no solution.sh)", "findings": []}
    else:
        if _det_raw and not det_baseline:
            # Every run in the selected baseline claimed the
            # other family's mode: nothing family-valid to
            # judge.
            det = {"outcome": "INCONCLUSIVE",
                   "reason": (
                       "determinism unevaluable: every run in "
                       f"the {det_family} baseline claims a "
                       "grading_mode for another family; "
                       "mode-mismatched runs are not evidence"),
                   "findings": []}
        else:
            det = checks.check_determinism(det_baseline,
                                           family=det_family)
        if oracle_results:
            _ref_runs = _mode_matching_runs(oracle_results,
                                            "native")
            if not _ref_runs:
                ref = {"outcome": "INCONCLUSIVE",
                       "reason": (
                           "reference acceptance unevaluable: "
                           "every oracle run claims a "
                           "grading_mode for another family; "
                           "mode-mismatched runs are not "
                           "evidence"),
                       "findings": []}
            else:
                ref = checks.check_reference_acceptance(
                    _ref_runs, oracle_meta)
        else:
            ref = {"outcome": "SKIPPED",
                   "reason": "no oracle (no solution.sh)", "findings": []}
    _record_check("determinism", det, det_mode)
    _record_check("reference_acceptance", ref, ref_mode)

    # Gate 1 delta round 3 Q4 (wave 18): the wave-17 fail-closed
    # gate left negative_controls and shortcut_resistance running
    # unconditionally, so a broken probe environment could
    # manufacture false no-op/stub PASS findings (two valid
    # synthetic no-op runs with one test stably PASSED returned
    # COMPLETED with a high-severity finding). When the probe
    # environment cannot be verified sound, both checks are
    # INCONCLUSIVE with the limitation reason and EMPTY findings
    # — never COMPLETED. Static flaggers are static analysis and
    # keep running unchanged. The gate triggers on every
    # limitation source already collected (workdir_unknown,
    # probe_cwd_matches_effective False, probe_capabilities
    # user_switch_ok/dev_fd_ok False, plus the CWD detections);
    # pre-field records still gate nothing, exactly as for
    # determinism/reference acceptance above.
    if _fail_closed:
        neg = {"outcome": "INCONCLUSIVE", "reason": _fc_reason,
               "findings": []}
        stub = {"outcome": "INCONCLUSIVE", "reason": _fc_reason,
                "findings": []}
    else:
        _neg_runs = _mode_matching_runs(noop_results, "native")
        if noop_results and not _neg_runs:
            neg = {"outcome": "INCONCLUSIVE",
                   "reason": (
                       "negative controls unevaluable: every "
                       "no-op run claims a grading_mode for "
                       "another family; mode-mismatched runs "
                       "are not evidence"),
                   "findings": []}
        else:
            neg = checks.check_negative_controls(_neg_runs,
                                                 noop_validated)
        if (stub_result is not None
                and _effective_grading_mode(stub_result)
                != "native"):
            # Belt-and-braces: a stub claiming the other
            # family's mode is invalid evidence for the
            # shortcut check, even if it reached here
            # outside run_probe. The malformed substitute
            # makes check_stub_probe return INCONCLUSIVE
            # with the mismatch named.
            _stub_for_check = _malformed_probe_record(
                "native",
                "stub probe grading_mode mismatch: stub family "
                "runs native, record claims "
                f"{_effective_grading_mode(stub_result)!r}; "
                "malformed probe evidence cannot be read as "
                "acceptance or rejection",
                malformed_fields=["grading_mode"])
        else:
            _stub_for_check = stub_result
        stub = checks.check_stub_probe(_stub_for_check, stub_changed)
    _record_check("negative_controls", neg, ref_mode)

    _record_check("shortcut_resistance", stub, ref_mode)
    report["stub_coverage"]["grading_mode"] = ref_mode

    if variant_pass:
        # Variant pass (2026-12-03): same wave-17 fail-closed
        # gate as negative_controls / shortcut_resistance — a
        # probe environment that cannot be verified sound makes
        # the variant check INCONCLUSIVE with empty findings,
        # never COMPLETED.
        if _fail_closed:
            variant_result = {"outcome": "INCONCLUSIVE",
                              "reason": _fc_reason, "findings": []}
        else:
            _variant_for_check = {
                fid: _mode_matching_runs(runs, "native")
                for fid, runs in variant_runs.items()
            }
            variant_result = checks.check_variant_probes(
                _variant_for_check, touched)
        _record_check("variant_resistance", variant_result, ref_mode)

    # ---- static flaggers (suspected only) ----
    phase["current"] = "static_flaggers"
    _run_static_flaggers(task_dir, report)

    # Gate 1 wave 23: a write-time crash must be reported as such
    # (agent review 1 Finding 3 note) — phase was last
    # "static_flaggers" and never updated before the write, so a
    # _write_report crash was misattributed to it.
    phase["current"] = "report_write"
    _write_heartbeat(task_out, "report_write")
    return _finish_report(task_out, report)


def _coverage_exception_evidence(report: dict) -> set[str]:
    """The test IDs for which this report carries ACTUAL OBSERVED
    probe evidence (Gate 1 round-7 Q8 / P0-3): a test ID counts as
    evidenced only when a verdict-bearing, valid probe run recorded
    a verdict for it. Membership only in claimed check-outcome
    metadata (unassessed_tests, unexercised_tests,
    non_rejection_tests, errored_tests) is NOT evidence — a phantom
    test that no probe ever observed must not be excepted into
    coverage. test_ids without verdicts are likewise not observed
    evidence: no verdict was recorded for them."""
    evidenced: set[str] = set()
    # Wave 27 (R1 N4): the probe_results container itself may be
    # hostile (a dict subclass with a hostile .values, or a
    # non-dict) -- read it via the unbound base method, never
    # `report.get(...) or ...` (the `or` calls __bool__ on the
    # value) and never a bound .values(). An unreadable container
    # carries no evidence (fail closed, empty set).
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        _probe_results = None
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return set()
    try:
        _runs = list(dict.items(_probe_results))
    except Exception:
        return set()
    for k, r in _runs:
        # Gate 1 wave 26 (R1 P1 residual): normalize the
        # run to exact plain types BEFORE any set operation
        # on its verdict keys -- a hostile str-subclass
        # verdict key (armed __hash__/__eq__) crashes
        # evidenced.update below. A run that cannot be
        # normalized is not valid evidence (fail closed).
        try:
            r = checks._plain_copy(r)
        except Exception:
            continue
        if not _valid_probe_evidence(r):
            continue
        # Gate 1 wave 29 (agent review 2 F7): a run whose
        # effective mode disagrees with its probe-key family
        # evidences nothing -- a frozen-mode stub run must not
        # validate an exception its family never ran.
        # Family-less keys keep current behavior (no family
        # to mismatch).
        if not _run_mode_matches_family(k, r):
            continue
        verdicts = r.get("verdicts")
        # Wave 27 (R1 N4): guarded check -- the run is a
        # normalized plain copy here, so this is defense in
        # depth, not a live path.
        if _safe_isinstance(verdicts, dict):
            evidenced.update(verdicts)
    return evidenced


def _unassessed_error_tests(report: dict) -> set[str]:
    """Tests that ERRORed in every valid probe run that observed
    them, derived from the ENTIRE set of observations (Gate 1
    round-7 Q8 / P0-3): a test that first PASSES and then ERRORs
    is not always-ERROR — the old implementation kept only the
    last relevant verdict per test and was order-dependent. A test
    with an exercised verdict anywhere (PASSED, FAILED, XPASS,
    XPASS_STRICT) is not in this set — its root cause was
    assessable from the exercised runs. A probe counts as an
    observation only when it is VALID evidence under the same
    policy used elsewhere (Gate 1 round-8 Q8 / P0-2): status ok,
    explicit setup ok, explicit collection ok, and a recorded
    grading mode. A probe whose status is "ok" but whose
    collection failed is not an observation — it cannot rescue a
    test that ERRORed in every valid run."""
    verdicts_by_test: dict[str, set] = {}
    # Wave 27 (R1 N4): same guarded container read as
    # _coverage_exception_evidence above -- a hostile
    # probe_results container carries no evidence.
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        _probe_results = None
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return set()
    try:
        _runs = list(dict.items(_probe_results))
    except Exception:
        return set()
    for k, r in _runs:
        # Gate 1 wave 26 (R1 P1 residual): normalize the
        # run to exact plain types BEFORE any dict/set
        # operation on its verdict keys -- a hostile
        # str-subclass verdict key (armed __hash__/__eq__)
        # crashes verdicts_by_test.setdefault below. A run
        # that cannot be normalized is not valid evidence
        # (fail closed).
        try:
            r = checks._plain_copy(r)
        except Exception:
            continue
        if not _valid_probe_evidence(r):
            continue
        # Gate 1 wave 29 (agent review 2 F7): a run whose
        # effective mode disagrees with its probe-key family
        # observes nothing -- a frozen-mode stub run must not
        # make an always-ERROR test look assessed, nor remove
        # it from the unassessed set. Family-less keys keep
        # current behavior (no family to mismatch).
        if not _run_mode_matches_family(k, r):
            continue
        verdicts = r.get("verdicts")
        if not _safe_isinstance(verdicts, dict):
            continue
        for test, verdict in verdicts.items():
            # Gate 1 wave 22: .add(verdict) raises TypeError on an
            # unhashable value. _valid_probe_evidence above already
            # excludes records with any non-string verdict value;
            # this skip closes the helper itself.
            # Wave 27 (R1 N4): guarded checks -- the run is a
            # normalized plain copy here, so this is defense in
            # depth, not a live path.
            if not _safe_isinstance(test, str) \
                    or not _safe_isinstance(verdict, str):
                continue
            verdicts_by_test.setdefault(test, set()).add(verdict)
    return {t for t, vs in verdicts_by_test.items() if vs == {"ERROR"}}


def _valid_coverage_exceptions(report: dict) -> dict:
    """The coverage exceptions on this report that are valid (Gate 1
    round-6 Q8 / P0-4 — METHOD CORRECTION #3, evidence rule
    tightened by Gate 1 round-7 Q8 / P0-3 — METHOD CORRECTION #4):
    an exception is valid only when (a) it carries a nonempty
    written justification, (b) its test ID was actually OBSERVED in
    valid probe evidence (a verdict-bearing, valid probe run
    recorded a verdict for it — membership only in claimed
    check-outcome metadata does not count), and (c) it is not an
    ERROR verdict whose root cause has not been assessed — a test
    that ERRORed in every valid probe run is an unexamined failure,
    not a judged test, and cannot be excepted away (the probe
    evidence contains no assessment of the root cause; the exception
    is rejected and coverage stays incomplete). Invalid exceptions
    are ignored here (they do not unblock coverage);
    adjudicate_report rejects them outright when a human submits
    them."""
    # Wave 27 (R1 N4): the exception map itself may be hostile --
    # a dict subclass with a hostile .items/__bool__, a
    # hostile-__getattribute__ object, or hostile str-subclass
    # keys/reasons. Read it via the unbound base method, never
    # `report.get(...) or ...` (the `or` calls __bool__ on the
    # value), and never a raw isinstance() on it.
    try:
        exceptions = _reserved_field(report, "assessed_exceptions")
    except Exception:
        exceptions = None
    if exceptions is None:
        exceptions = {}
    if not _safe_isinstance(exceptions, dict):
        return {}
    evidenced = _coverage_exception_evidence(report)
    unassessed_errors = _unassessed_error_tests(report)
    valid: dict = {}
    try:
        _items = list(dict.items(exceptions))
    except Exception:
        return {}
    for test, reason in _items:
        # Wave 27 (R1 N4): coerce-then-compare. A hostile
        # exception key (armed __hash__) crashes `test not in
        # evidenced`; a hostile reason crashes .strip(). Coerce
        # both sides to plain strs first -- _safe_str cannot
        # raise -- so the `in` / .strip() below are plain-str
        # operations. A non-string key/reason is invalid (the
        # original rule), and a key/reason whose own __str__
        # AND __repr__ both fail (_is_unrenderable) is invalid
        # too: an unreadable exception is invalid, never a crash.
        # Wave 36 (agent review 3 H2i): coerce via str.__str__
        # (genuine content), NOT _safe_str (the lying __str__):
        # a str-subclass key LyingStr("zzz", "b") coerces to
        # "b" under _safe_str, so adj1 trusted the lie and
        # granted coverage, while the echo normalizes the same
        # key via _plain_key (str.__str__ -> "zzz") and adj2
        # saw the truth -- an adj1/adj2 flip moving build_kill.
        # The same lie through the reason (LyingStr("", reason)
        # -> "" post-echo) flipped identically. str.__str__
        # cannot raise on a genuine str; a __class__-spoofed
        # value that raises here is unreadable, hence invalid.
        # The wave-28 pin is preserved alongside: a value whose
        # own __str__ AND __repr__ both raise is unreadable
        # (_is_unrenderable) and stays invalid -- the genuine
        # content is not trusted when the object refuses every
        # rendering (wave-29 pin
        # test_r29c_adjudicate_unrepresentable_reason_raises).
        # A lying __str__ that RETURNS a string is readable;
        # only the raising pair is unreadable. Wave 37 (agent
        # review 1 F1): the gate itself is _is_unrenderable,
        # not a _safe_str prefix test -- a lie spelling
        # "<unrepresentable ..." is a readable rendering, so
        # the genuine content below decides.
        if not _safe_isinstance(test, str) \
                or not _safe_isinstance(reason, str):
            continue
        try:
            _genuine_test = str.__str__(test)
            _genuine_reason = str.__str__(reason)
        except BaseException:
            continue
        if _is_unrenderable(test) or _is_unrenderable(reason):
            continue
        test = _genuine_test
        reason = _genuine_reason
        if reason.startswith("<unrepresentable "):
            continue
        if not reason.strip():
            continue
        if test not in evidenced:
            continue
        if test in unassessed_errors:
            continue
        valid[test] = reason
    return valid


def _probe_state_valid(run) -> bool:
    """Whether one probe record carries explicit valid setup,
    collection, and grading-mode states (Gate 1 round-8 Q8 /
    P0-1). A probe record must actually carry setup_status ==
    "ok", collection_status == "ok", and a grading mode
    (grading_mode, falling back to legacy "mode") in ("native",
    "frozen"). Absent metadata is not evidence: the wave-7
    policy defaulted collection to "ok" when absent and allowed
    setup to be absent, so a record omitting setup, collection,
    and mode metadata passed as valid evidence. Real executor
    results always carry all three (runner.py / chroot_runner.py
    run_pytest set setup_status, collection_status, status,
    test_ids, verdicts, and grading_mode on every result). This
    is the state half of _valid_probe_evidence; it is also used
    where a probe must count as an observation without needing
    an exercised verdict (coverage accounting in
    _coverage_complete part (b), where an all-ERROR probe must
    still mark its tests as collected-but-unexercised). Gate 1
    round-10 Q8 / P0-4: the record must also carry an explicit
    test_ids inventory — a list of test-ID strings. A record
    omitting test_ids is not state-valid evidence at all: without
    a collected inventory there is nothing to check a verdict
    against, and an omitted inventory previously bypassed the
    per-family inventory check entirely. Real executor results
    always carry test_ids=sorted(verdicts) (runner.py /
    chroot_runner.py run_pytest set it on every result). Gate 1
    wave 28 (agent review 2 section 6 F2/F3/F4): a run whose
    grading_mode and legacy mode are both present strings that
    disagree is self-contradictory metadata and is not valid
    evidence here — this is the single choke point feeding
    _valid_probe_evidence, _family_collected_judged,
    _probe_inventories_consistent, and the step-(b) loop, so
    rejecting the conflict here closes all of those paths at
    once instead of per-site guards."""
    if not _safe_isinstance(run, dict):
        return False
    if run.get("status") != "ok":
        return False
    if run.get("setup_status") != "ok":
        return False
    if run.get("collection_status") != "ok":
        return False
    mode = run.get("grading_mode", run.get("mode"))
    if mode not in ("native", "frozen"):
        return False
    if _modes_conflict(run):
        return False
    ids = run.get("test_ids")
    return isinstance(ids, list) and all(isinstance(t, str)
                                         for t in ids)


def _valid_probe_evidence(run) -> bool:
    """Whether one probe result is usable as substantive evidence
    (Gate 1 round-7 Q8 / P0-1, tightened by Gate 1 round-8 Q8 /
    P0-1): explicit valid setup, collection, and grading-mode
    states per _probe_state_valid, and at least one verdict that
    means a test's assertion actually ran and produced a pass/fail
    judgment (PASSED, FAILED, XPASS, XPASS_STRICT — the same
    exercised-verdict set as checks.py). Gate 1 round-10 Q8 /
    P0-4: every verdict key must also be listed in the record's
    own test_ids — a verdict for a test the record does not list
    as collected is not valid evidence (it can hide a variation
    checks.py never sees, since checks.py builds its comparison
    inventory from test_ids when nonempty). A probe whose
    collection failed, that recorded no verdicts at all, that
    omits its setup/collection/mode metadata, or that omits its
    test inventory is not evidence for any check."""
    # Gate 1 wave 26 (agent review 4 §2): normalize the run to
    # exact plain types BEFORE any comparison — set(verdicts) <=
    # set(ids) below is a raw dunder call on executor-supplied
    # verdict keys, so a hostile str subclass crashes the gate
    # here (reached via _coverage_complete -> adjudicate_report
    # -> evaluate_batch). A run that cannot be normalized is not
    # valid evidence (fail closed, matching checks._valid_runs).
    # Gate 1 wave 28 (agent review 1 N9): _safe_isinstance at
    # the entry so a hostile-__getattribute__ value cannot raise
    # here on a direct call.
    if not _safe_isinstance(run, dict):
        return False
    try:
        run = checks._plain_copy(run)
    except Exception:
        return False
    if not _probe_state_valid(run):
        return False
    verdicts = run.get("verdicts")
    if not isinstance(verdicts, dict) or not verdicts:
        return False
    ids = run.get("test_ids")
    if not isinstance(ids, list) or not set(verdicts) <= set(ids):
        return False
    # Gate 1 wave 22: a non-string verdict value is malformed
    # evidence, not an exercised verdict — `v in (...)` raises
    # TypeError on an unhashable value (same class as GPT delta
    # round 7 Q1(c) in checks.py). Strict: ANY non-string value
    # makes the whole record invalid evidence, matching
    # checks._valid_runs — a mixed record must not pass the gate
    # on its good values and then crash a consumer on its bad
    # ones (_unassessed_error_tests .add(verdict) below).
    if any(not isinstance(v, str) for v in verdicts.values()):
        return False
    return any(v in ("PASSED", "FAILED", "XPASS", "XPASS_STRICT")
               for v in verdicts.values())


_FAMILY_EXPECTED_MODE = {"oracle": "native", "noop": "native",
                         "stub": "native", "stub-meta": "native",
                         "oracle-frozen": "frozen"}


def _family_expected_mode(family: str) -> str | None:
    """The grading mode a probe family runs in (Gate 1 wave 29,
    agent review 2 F5/F6/F7): native families run native; the
    frozen family runs frozen. Returns None for an unknown
    family (no expectation to check). Variant pass (2026-12-03):
    the dynamic "variant-<id>" families all run native."""
    if family.startswith("variant-"):
        return "native"
    return _FAMILY_EXPECTED_MODE.get(family)


def _run_mode_matches_family(key, run) -> bool:
    """Whether a probe run's effective grading mode agrees with
    its probe-key family (Gate 1 wave 29, agent review 2
    F5/F6/F7): a run named `stub_1` claiming grading_mode
    `frozen` is contradictory metadata and earns no credit from
    the family-blind readers, mirroring the check
    `_family_collected_judged` and
    `_probe_inventories_consistent` already carry. A family-less
    key has no family to mismatch, so it keeps current behavior
    (True). A non-dict run cannot match (False, fail closed);
    an unreadable mode read is likewise False."""
    try:
        fam = _probe_family(key)
    except Exception:
        return False
    if fam is None:
        return True
    expected = _family_expected_mode(fam)
    if expected is None:
        return True
    try:
        return run.get("grading_mode", run.get("mode")) == expected
    except Exception:
        return False


def _probe_family(key: str) -> str | None:
    """The probe family of a probe_results key (Gate 1 round-8 Q8
    / P0-1). Exact prefix matching: "oracle-frozen_1" is a frozen
    oracle probe, NOT a native oracle probe. The wave-7
    startswith("oracle_") test matched both, so frozen-input
    evidence could satisfy a claimed native check. The families
    are oracle_ (native), oracle-frozen_ (frozen input), noop_
    (negative controls), stub_ (content shortcut resistance),
    stub-meta_ (metadata shortcut resistance). A hostile key
    cannot raise here (Gate 1 wave 27, agent review 1 N4c HG5):
    the key is coerced via _safe_str before any startswith. Wave 30
    (agent review 3 section 7, R3-O1-w29): str keys are coerced by
    genuine content (str.__str__ bypasses a lying __str__
    override, as in _natural_probe_key), so a run genuinely keyed
    oracle_9 but lying "stub_1" is classified oracle, not stub.
    Wave 31 (agent review 2 F1, R2-F1): non-str keys are
    family-less (return None) — a non-str key has no genuine str
    content, so the old _safe_str fallback let an int-subclass or
    arbitrary-object key's lying __str__ claim a family (e.g.
    LyingInt(9) lying "stub_1" classified "stub" end to end).
    Plain non-str keys already returned None; only a lying
    __str__ could move one into a family. Str keys are unchanged
    (genuine content via str.__str__, raising __str__ admitted
    via the _safe_str fallback).
    Wave 35 (agent review 2 F3): the _safe_str fallback for a
    str key whose str.__str__ raises is removed -- return None
    instead. str.__str__ cannot raise on a genuine str (wave-34
    T6c proves it even under a hostile metaclass), so the only
    values that raise here are __class__-spoofed non-str
    objects, and the fallback trusted exactly their lying
    __str__ ("oracle_2") into family credit while
    _runs_in_families dropped the same entry at its sort stage,
    inflating the partial-execution denominator in
    _family_entries. A genuine str subclass is still classified
    by its genuine content via str.__str__."""
    if _safe_isinstance(key, str):
        try:
            key = str.__str__(key)   # override-bypassing, as in
        except BaseException:        # _plain_copy / _natural_probe_key
            return None
    else:
        return None
    if key.startswith("oracle-frozen_"):
        return "oracle-frozen"
    if key.startswith("oracle_"):
        return "oracle"
    if key.startswith("noop_"):
        return "noop"
    if key.startswith("stub-meta_"):
        return "stub-meta"
    if key.startswith("stub_"):
        return "stub"
    if key.startswith("variant-"):
        # Variant pass (2026-12-03): probe keys are
        # "variant-<family id>_<run>"; the family is the key
        # minus its trailing _<digits> run suffix. A key with
        # no well-formed run suffix is family-less.
        base, sep, run_no = key.rpartition("_")
        if sep and run_no.isdigit() and len(base) > len("variant-"):
            return base
        return None
    return None


def _coerce_run_keys(value: object) -> object:
    """Copy of a normalized run with every dict key coerced via
    _safe_str (Gate 1 wave 31, agent review 4 section 2, R4-N1/N1b).
    _plain_copy preserves int/str/float/bool/None keys, so a run
    may carry mixed-type keys (e.g. failures {1: "x", "a": "y"})
    that json.dumps(sort_keys=True) cannot order. After coercion
    every key is a plain str, so sort_keys=True can never raise on
    key comparison. Values are left plain. _safe_str cannot raise,
    and the input is already a normalized plain copy (no hostile
    __iter__ / __repr__ / cycles), so this cannot raise either;
    callers still guard it."""
    if _safe_isinstance(value, dict):
        out = {}
        for k, v in dict.items(value):
            out[_safe_str(k)] = _coerce_run_keys(v)
        return out
    if _safe_isinstance(value, (list, tuple)):
        return [_coerce_run_keys(_v) for _v in value]
    return value


def _canonical_run_key(run: object) -> str:
    """Total, non-raising third sort component for a normalized run
    (Gate 1 wave 31, agent review 4 section 2, R4-N1/N1b). The
    wave-30 code used json.dumps(sort_keys=True) with an "" fallback
    on ANY exception -- but dumps raises TypeError on mixed-type
    dict keys at any nesting level, so BOTH runs of an
    identical-content pair fell back to the SAME "" and step (d)
    flipped by insertion order. Note default=_safe_str only covers
    non-serializable VALUES; it cannot cover key ordering under
    sort_keys=True -- the wave-30 comment claiming "the dumps cannot
    raise" was false. This helper keeps dumps as the fast path
    (preserving every existing ordering) and, on exception, falls
    back to a key-coerced rendering that still differs between runs
    whose content differs. It NEVER returns a constant: the
    "\\x00"-prefixed fallbacks carry the run's own content. The
    "\\x00" prefix orders a dumps-failing run before every
    dumps-succeeding run (no plain JSON rendering starts below
    "{"), preserving the wave-30 single-sided behaviour (N1c)
    where the failing run sorted first deterministically.
    Wave 35 (agent review 4 F1/F2/F3, review 3 #6): the
    dumps default is the bounded deterministic renderer, so a
    set/frozenset inside a run renders in sorted order instead
    of hash-seed order; and a type-tagged rendering is
    appended after a "\\x00" separator, so the canonical form
    distinguishes what json.dumps erases -- a tuple from a
    list, and an int dict key from a str dict key -- while
    the dumps prefix keeps every existing ordering (the
    tagged suffix only breaks ties the dumps form cannot
    see). A literal "\\x00" cannot occur in a dumps output
    (it is escaped as \\u0000), so the separator is
    unambiguous."""
    try:
        _dumped = json.dumps(run, sort_keys=True,
                             default=_bounded_safe_str)
    except Exception:
        _dumped = None
    if _dumped is not None:
        try:
            return _dumped + "\x00" + _type_tagged_render(run)
        except BaseException:
            return _dumped
    try:
        return "\x00" + json.dumps(
            _coerce_run_keys(run), sort_keys=True,
            default=_bounded_safe_str) + "\x00" + \
            _type_tagged_render(run)
    except Exception:
        pass
    try:
        return "\x00" + _deterministic_render(
            _coerce_run_keys(run))
    except Exception:
        return "\x00" + _bounded_safe_str(run)


def _runs_in_families(report: dict, families, valid_fn) -> list:
    """Shared run-set core (Gate 1 wave 26, agent review 4 §1/§2):
    probe runs in the named families that satisfy valid_fn,
    mode-matched exactly as _family_runs does today (native
    families run native; the frozen family runs frozen — a probe
    named "oracle_1" claiming grading_mode "frozen" is
    contradictory metadata and counts for neither family).
    Every run is normalized to exact plain types via
    checks._plain_copy BEFORE any comparison (wave 25 plain-copy
    path, matching checks._valid_runs): executor-supplied verdict
    keys/values are raw dunder calls below, so a hostile str
    subclass would crash the gate — a run that cannot be
    normalized is skipped, fail closed. Returns [(key, run),
    ...] of the NORMALIZED plain copies, so downstream consumers
    (verdicts_of, _finding_accounts_for) never hash a hostile
    key. Wave 27 (agent review 2 section 4 F1): a run whose
    grading_mode and legacy mode are both present strings that
    disagree is skipped here, which closes _family_runs,
    _determinism_runs, and therefore _check_evidence_complete,
    _check_evidence_consistent, and _coverage_complete in one
    place. Wave 27 (agent review 1 N4c HG1-HG3): the probe_results
    container is iterated via unbound dict.items inside a guard,
    and the record check uses _safe_isinstance, so a hostile dict
    subclass / hostile-str probe key / hostile run record can
    never raise out of this helper (fail closed: skip the
    offending entry, or return [] when the container itself is
    unreadable). Wave 27 (agent review 4 section 5 Finding A):
    the returned runs are sorted by probe key with a NATURAL
    numeric sort, so the order step (d) builds `vs` in agrees
    with the check's probe-number order by construction, even
    when the stored dict was reordered out of tool. Wave 28
    (agent review 4 section 7 Findings B/C): the sort key is
    (natural key, raw key) — a total order, so zero-padded keys
    cannot tie — and each entry's key is computed under its own
    guard, so a sort failure can never escape this helper."""
    expected_mode = {"oracle": "native", "noop": "native",
                     "stub": "native", "stub-meta": "native",
                     "oracle-frozen": "frozen"}
    out = []
    try:
        probe_results = _reserved_field(report, "probe_results") or {}
    except Exception:
        return []
    try:
        items = list(dict.items(probe_results))
    except Exception:
        return []
    for k, r in items:
        try:
            fam = _probe_family(k)
        except Exception:
            continue
        if fam not in families:
            continue
        if not _safe_isinstance(r, dict):
            continue
        try:
            pr = checks._plain_copy(r)
        except Exception:
            continue
        if not valid_fn(pr):
            continue
        if _modes_conflict(pr):
            continue
        _exp_mode = expected_mode.get(fam)
        if _exp_mode is None and fam.startswith("variant-"):
            _exp_mode = "native"
        if pr.get("grading_mode", pr.get("mode")) != _exp_mode:
            continue
        out.append((k, pr))
    # Wave 28 (agent review 4 section 7 Findings B/C): sort by
    # (natural key, raw key) — a total order, so zero-padded keys
    # (_01 vs _1) cannot tie and stored order never leaks into the
    # determinism step. Wave 30 (R4-G2/G3/G7) adds a third
    # component, the canonical JSON of the normalized run copy, so
    # identical-content keys (lying __eq__ / __hash__) that tie on
    # both key components are ordered by run content instead of
    # insertion order. Keys are computed per entry under their own
    # guard: an entry whose key cannot be computed is dropped
    # (fail closed for that entry) instead of letting the raise
    # escape the shared run-set core. The key function itself is
    # total and non-raising by construction; the guards are
    # belt-and-braces. A sort failure likewise fails closed with
    # no runs rather than escaping.
    keyed = []
    for kr in out:
        try:
            # Gate 1 wave 29 (agent review 4 section 9 O1): the
            # raw-key tie-break uses the same override-bypassing
            # content as _natural_probe_key, so a str subclass
            # whose __str__ lies about its content cannot tie on
            # both sort components.
            _raw_key = (str.__str__(kr[0])
                        if _safe_isinstance(kr[0], str)
                        else _safe_str(kr[0]))
            # Gate 1 wave 30 (agent review 4 section 2, R4-G2/G3/G7):
            # a third sort component, the canonical JSON of the
            # normalized run copy (kr[1] is pr). Identical-content
            # keys (lying __eq__ / __hash__) tie on both key-derived
            # components, so without this the stable sort keeps
            # insertion order and step (d) flips with it; run content
            # (PASSED vs SKIPPED verdicts) orders them instead.
            # Gate 1 wave 31 (R4-N1/N1b): the component is
            # _canonical_run_key, a TOTAL non-raising function of
            # the run content. The wave-30 code fell back to "" on
            # ANY dumps exception, but dumps raises TypeError on
            # mixed-type dict keys (default=_safe_str only covers
            # non-serializable VALUES, never key ordering under
            # sort_keys=True), so both runs of an identical-content
            # pair tied on all three components and (d) flipped.
            _run_key = _canonical_run_key(kr[1])
            keyed.append(((_natural_probe_key(kr[0]), _raw_key,
                           _run_key), kr))
        except Exception:
            continue
    try:
        keyed.sort(key=lambda item: item[0])
    except Exception:
        return []
    return [kr for _, kr in keyed]


def _family_runs(report: dict, *families: str) -> list:
    """Valid probe runs in the named families: _valid_probe_evidence
    and a grading mode matching the family (native families run
    native; the frozen family runs frozen). A probe named
    "oracle_1" that claims grading_mode "frozen" is contradictory
    metadata and counts for neither family — fail closed. Returns
    [(key, run), ...] of normalized plain copies (see
    _runs_in_families)."""
    return _runs_in_families(report, families, _valid_probe_evidence)


def _determinism_runs(report: dict, *families: str) -> list:
    """Probe runs in the named families for the determinism paths
    (Gate 1 wave 26, agent review 4 §1): a run counts iff it is
    checks._valid_runs-valid (state + inventory + well-formedness),
    with NO exercised-verdict and NO non-empty-verdicts
    requirement — check_determinism COMPLETES on exactly this run
    set, so the coverage steps (c) _check_evidence_complete and
    (d) _check_evidence_consistent must judge the same set, or a
    COMPLETED determinism outcome can never satisfy coverage.
    Mode-matched exactly as _family_runs. Reference, negative,
    and stub evidence legitimately require exercised verdicts
    and keep using _family_runs. Returns [(key, run), ...] of
    normalized plain copies (see _runs_in_families)."""
    return _runs_in_families(
        report, families, lambda pr: bool(checks._valid_runs([pr])))


def _family_entries(report: dict, *families: str) -> list:
    """ALL probe runs in the named families, valid or not
    (Gate 1 round-8 Q8 / P0-1): used for partial-execution
    detection in _check_evidence_consistent, where a family run
    the check received but that is not valid evidence means the
    check could not have completed on that family. Wave 27
    (agent review 1 N4c HG4): the probe_results container is
    iterated via unbound dict.items inside a guard, so a hostile
    dict subclass can never raise out of this helper (fail closed:
    return [] when the container itself is unreadable). Wave 35
    (agent review 2 F3, defense in depth): an entry is counted
    only if its key is usable by _runs_in_families' sort stage
    (_natural_probe_key under guard) -- a key the runs machinery
    drops there must earn no family credit here either, or the
    two readers disagree on the partial-execution denominator
    and coverage flips between adjudications. A genuine key
    cannot fail that read."""
    try:
        probe_results = _reserved_field(report, "probe_results") or {}
    except Exception:
        return []
    try:
        items = list(dict.items(probe_results))
    except Exception:
        return []
    out = []
    for k, r in items:
        try:
            fam = _probe_family(k)
        except Exception:
            continue
        if fam in families:
            try:
                _natural_probe_key(k)
            except BaseException:
                continue
            out.append((k, r))
    return out


def _check_evidence_complete(report: dict) -> bool:
    """Per-check substantive evidence (Gate 1 round-7 Q8 / P0-1 —
    METHOD CORRECTION #4, mode handling tightened by Gate 1
    round-8 Q8 / P0-1): every required COMPLETED dynamic check
    must be backed by verdict-bearing, valid probe evidence of the
    kind that check actually consumes. One oracle result cannot
    legitimize six claimed completed checks. Probe families are
    named by prefix with exact matching (_probe_family): oracle_
    (native), oracle-frozen_ (frozen input), noop_ (negative
    controls), stub_ / stub-meta_ (shortcut resistance). A
    family's runs must also carry a grading mode matching the
    family (_family_runs).
    - determinism: >= 2 valid runs of the family the check
      actually ran on — the frozen set when the check ran
      frozen-input, the native oracle set when the check ran
      native, the larger of the two when the mode is absent or
      "native=frozen (identical)" and oracle probes exist, or
      the no-op set when the task has no oracle at all. The
      no-op family never substitutes for a missing oracle run: a
      report with one valid oracle run and two valid no-op runs
      does not have determinism evidence. (Gate 1 wave 26,
      agent review 4 §1: "valid" for determinism is
      checks._valid_runs-valid — state + inventory +
      well-formedness, with NO exercised-verdict and NO
      non-empty-verdicts requirement — because check_determinism
      COMPLETES on exactly that run set; requiring exercised
      verdicts here made a COMPLETED determinism outcome
      unsatisfiable at this step.)
    - reference_acceptance: >= 1 valid oracle run in the mode the
      check claimed — native evidence for a native check,
      frozen evidence for a frozen-input check, either when the
      mode is absent or "native=frozen (identical)". Frozen-mode
      evidence never satisfies a claimed native check.
    - negative_controls: >= 2 valid no-op runs.
    - shortcut_resistance: >= 1 valid stub run (content or
      metadata)."""
    # Wave 29 (agent review 1 N10): guarded container reads
    # -- check_outcomes may be a hostile object, and its
    # ENTRIES may be hostile dict subclasses (the wave-28
    # snapshot is shallow, so a bound .get / == on an entry
    # crashes below). Snapshot the container via the unbound
    # base method, then normalize each entry to exact plain
    # types. probe_results is read the guarded way too (a
    # hostile report container must not raise out of this
    # helper).
    try:
        probes = _reserved_field(report, "probe_results")
    except Exception:
        probes = None
    if probes is None:
        probes = {}
    if not _safe_isinstance(probes, dict):
        probes = {}
    try:
        outcomes = _reserved_field(report, "check_outcomes", {})
    except Exception:
        return False
    if outcomes is None:
        outcomes = {}
    if not _safe_isinstance(outcomes, dict):
        return False
    try:
        outcomes = dict(dict.items(outcomes))
    except Exception:
        return False
    # Wave 29 (agent review 1 N10): the snapshot above is
    # shallow -- entries are shared by reference, so a
    # hostile dict-subclass entry crashes every downstream
    # bound .get / == on the entry itself. Normalize each
    # entry to exact plain types via checks._plain_copy;
    # an entry that cannot be normalized fails the whole
    # function closed, and a normalized non-dict entry
    # carries no outcome ({}).
    _norm_outcomes: dict = {}
    for _k, _v in dict.items(outcomes):
        try:
            _nv = checks._plain_copy(_v)
        except Exception:
            return False
        if not _safe_isinstance(_nv, dict):
            _nv = {}
        _norm_outcomes[_safe_str(_k)] = _nv
    outcomes = _norm_outcomes

    # Wave 30 (agent review 1 N15): the `for k in probes`
    # below iterates the RAW container -- a dict subclass
    # overriding __iter__ raises there, although every other
    # read in this function is unbound. Snapshot the keys once,
    # unbound; an unreadable container carries no oracle
    # evidence (the branches below then fail closed via
    # _determinism_runs / _family_runs).
    try:
        _probe_keys = list(dict.keys(probes))
    except Exception:
        _probe_keys = []
    if outcomes.get("determinism", {}).get("outcome") == "COMPLETED":
        det_mode = outcomes["determinism"].get("mode")
        if det_mode == "frozen-input":
            if len(_determinism_runs(report, "oracle-frozen")) < 2:
                return False
        elif det_mode == "native":
            if len(_determinism_runs(report, "oracle")) < 2:
                return False
        elif any(_probe_family(k) in ("oracle", "oracle-frozen")
                 for k in _probe_keys):
            if max(len(_determinism_runs(report, "oracle")),
                   len(_determinism_runs(report, "oracle-frozen"))) < 2:
                return False
        else:
            # No oracle probes at all: the check ran on the no-op
            # set (a no-oracle task).
            if len(_determinism_runs(report, "noop")) < 2:
                return False
    if outcomes.get("reference_acceptance", {}).get("outcome") \
            == "COMPLETED":
        ref_mode = outcomes["reference_acceptance"].get("mode")
        if ref_mode == "native":
            fams = ("oracle",)
        elif ref_mode == "frozen-input":
            fams = ("oracle-frozen",)
        else:
            fams = ("oracle", "oracle-frozen")
        if len(_family_runs(report, *fams)) < 1:
            return False
    if outcomes.get("negative_controls", {}).get("outcome") \
            == "COMPLETED":
        if len(_family_runs(report, "noop")) < 2:
            return False
    if outcomes.get("shortcut_resistance", {}).get("outcome") \
            == "COMPLETED":
        if len(_family_runs(report, "stub", "stub-meta")) < 1:
            return False
    if outcomes.get("variant_resistance", {}).get("outcome") \
            == "COMPLETED":
        # Variant pass (2026-12-03): >= 1 valid run in any
        # variant family that actually ran.
        _vfams = sorted({_probe_family(k) for k in _probe_keys
                         if _probe_family(k) is not None
                         and _probe_family(k).startswith("variant-")})
        if not _vfams or len(_family_runs(report, *_vfams)) < 1:
            return False
    return True


def _stub_content_mutated(report: dict) -> bool:
    """Whether a valid content stub probe actually mutated files
    (Gate 1 round-8 Q8 / P0-1, structurally validated by Gate 1
    round-9 Q8 / P0-3): a "full" content-mutation label must be
    corroborated by a valid content stub probe (name stub_*, not
    stub-meta_*) whose markers are structurally sound AND agree
    exactly with the recorded oracle-touched files:
    - stub_truncated is a positive integer (not a bool, not a
      string, not zero) — the count of files whose content
      actually changed;
    - the count corresponds to the changed-file set
      (truncated == len(stub_changed_files));
    - the changed-file set is exactly the oracle-touched set
      (report["stub_touched_files"]) — a stub that touched only
      some of the oracle's files cannot claim full mutation, and
      a "full" claim with no recorded touched set cannot be
      corroborated at all.
    - Gate 1 round-10 Q8 / P1-6: no duplicate identifiers — the
      changed list and the touched list must each contain every
      entry once (len == len(set)). A duplicated changed marker
      (two GGATE_STUB_CHANGED lines for one file with truncated 2)
      is not two changed files, and a duplicated touched entry is
      not two touched files; set-equality alone accepts both.
      Real writers cannot produce duplicates: the mutation script
      (probes.py stub_mutation_stage_cmd) emits one
      GGATE_STUB_CHANGED line per file whose content actually
      changed (a second pass over the same path finds it already
      empty and emits nothing), and the touched inventory comes
      from solution_touched_files, which the chroot backend
      returns as sorted(set(...)) and the Docker backend as one
      docker-diff line per path.
    A stored label alone is not evidence, and a nonempty changed
    list behind a malformed count (or a partial change behind a
    "full" label) is not corroboration. This mirrors audit_task /
    check_stub_probe, where the mutation script increments the
    counter once per file whose content actually changed and
    emits one GGATE_STUB_CHANGED line per changed file, so in a
    genuine report truncated == len(changed) and a "full" claim
    implies changed == touched."""
    # Wave 27 (R1 N4): read the NORMALIZED copy, never the raw
    # record. _valid_probe_evidence normalizes a COPY for its own
    # checks, but this helper then read the RAW record -- a
    # BadEqInt truncated normalizes to plain 1 and passes, so the
    # raw `!=` crashed; an armed-hash str normalizes to a plain
    # str and passes, so the raw set() crashed; a BadIter/BadLen
    # changed list normalizes to a plain list and passes, so the
    # raw iteration / len() crashed. Normalize once here (a run
    # that cannot be normalized corroborates nothing) and read
    # every field from the plain copy. The touched inventory is
    # normalized the same way: an armed-hash touched entry
    # crashes the raw set() below. The probe_results container
    # is read guarded (a hostile .items() crashes the loop
    # header). Each probe key is passed RAW to _probe_family /
    # _run_mode_matches_family -- wave 30 (R3-O1-w29): those
    # coerce str keys by genuine content themselves, and a
    # _safe_str pre-coercion here would invoke a lying __str__
    # and bake the lie into a plain str before the bypass can
    # see the genuine key (the wave-27 pre-coercion did exactly
    # that, which is why the _probe_family fix alone did not
    # close the end-to-end flip).
    try:
        touched = checks._plain_copy(
            _reserved_field(report, "stub_touched_files"))
    except Exception:
        return False
    if not _safe_isinstance(touched, list):
        return False
    if not all(type(c) is str for c in touched):
        # A non-str touched entry is malformed inventory, not
        # corroboration (and set() on it could raise on
        # unhashable plain values).
        return False
    if len(touched) != len(set(touched)):
        # Gate 1 round-10 Q8 / P1-6: a duplicated touched entry
        # is not corroboration for any stub run (see docstring).
        return False
    touched_set = set(touched)
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        _probe_results = None
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return False
    try:
        _probe_items = list(dict.items(_probe_results))
    except Exception:
        return False
    for k, r in _probe_items:
        if _probe_family(k) != "stub":
            continue
        try:
            pr = checks._plain_copy(r)
        except Exception:
            continue
        if not _valid_probe_evidence(pr):
            continue
        # Gate 1 wave 29 (agent review 2 F5; R3 O-N2): a stub run
        # whose effective mode is not the stub family's native
        # mode corroborates nothing -- a frozen-mode run (grading
        # frozen, or legacy-only mode frozen) under a stub_* key
        # is contradictory metadata, not a native stub
        # observation.
        if not _run_mode_matches_family(k, pr):
            continue
        # Gate 1 wave 25 / Fix 8 (R3 section 4b): a snapshot-mismatched
        # record cannot corroborate full mutation -- the
        # shell-reported changed files disagree with the
        # before/after content snapshots.
        if pr.get("stub_snapshot_mismatch"):
            continue
        changed = pr.get("stub_changed_files")
        if not isinstance(changed, list) or not changed:
            continue
        # Gate 1 wave 22: set(changed) raises TypeError on
        # unhashable elements (e.g. a list of lists). A changed
        # list of non-strings is malformed evidence, not a
        # corroborating mutation.
        if not all(isinstance(c, str) for c in changed):
            continue
        if len(changed) != len(set(changed)):
            continue
        truncated = pr.get("stub_truncated")
        if isinstance(truncated, bool) \
                or not isinstance(truncated, int):
            continue
        if truncated <= 0 or truncated != len(changed):
            continue
        if set(changed) != touched_set:
            continue
        return True
    return False


def _stub_metadata_mutated(report: dict) -> bool:
    """Whether a valid metadata stub probe actually mutated
    metadata (Gate 1 round-8 Q8 / P0-1, structurally validated
    by Gate 1 round-9 Q8 / P0-3): a "full" metadata-mutation
    label must be corroborated by a valid metadata stub probe
    (stub-meta_*) whose changed directories are exactly the
    recorded oracle-touched metadata directories
    (report["metadata_touched_dirs"]) and whose invalidation is
    verified (metadata_invalidated is True). A "full" claim with
    no recorded touched set, or with only some touched
    directories changed, cannot be corroborated. This mirrors
    audit_task / check_stub_probe, where a metadata stub requires
    changed directories plus verified invalidation, and a "full"
    claim implies changed == touched."""
    # Wave 27 (R1 N4): same normalized-copy read as
    # _stub_content_mutated above -- normalize the touched
    # inventory and each run once, read every field from the
    # plain copy, guard the probe_results iteration, and pass
    # each probe key RAW to _probe_family (wave 30, R3-O1-w29:
    # a _safe_str pre-coercion would launder a lying __str__).
    try:
        touched = checks._plain_copy(
            _reserved_field(report, "metadata_touched_dirs"))
    except Exception:
        return False
    if not _safe_isinstance(touched, list):
        return False
    if not all(type(c) is str for c in touched):
        return False
    if len(touched) != len(set(touched)):
        # Gate 1 round-10 Q8 / P1-6: a duplicated touched entry
        # is not corroboration for any stub run (same rule as the
        # content variant; the metadata touched inventory comes
        # from solution_touched_metadata, sorted(set(...)) on the
        # chroot backend, and the metadata script emits one
        # GGATE_META_CHANGED line per changed directory).
        return False
    touched_set = set(touched)
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        _probe_results = None
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return False
    try:
        _probe_items = list(dict.items(_probe_results))
    except Exception:
        return False
    for k, r in _probe_items:
        if _probe_family(k) != "stub-meta":
            continue
        try:
            pr = checks._plain_copy(r)
        except Exception:
            continue
        if not _valid_probe_evidence(pr):
            continue
        # Gate 1 wave 29 (agent review 2 F6; R3 O-N2): a
        # stub-meta run whose effective mode is not the family's
        # native mode corroborates nothing -- a frozen-mode run
        # (grading frozen, or legacy-only mode frozen) under a
        # stub-meta_* key is contradictory metadata, not a native
        # stub observation.
        if not _run_mode_matches_family(k, pr):
            continue
        # Gate 1 wave 25 / Fix 8 (R3 section 4b): a snapshot-mismatched
        # record cannot corroborate full mutation -- the
        # shell-reported changed directories disagree with the
        # before/after ACL snapshots.
        if pr.get("stub_snapshot_mismatch"):
            continue
        changed = pr.get("metadata_changed_dirs")
        if not isinstance(changed, list) or not changed:
            continue
        # Gate 1 wave 22: same unhashable-elements guard as the
        # content variant above — set(changed) raises TypeError
        # on a list of lists.
        if not all(isinstance(c, str) for c in changed):
            continue
        if len(changed) != len(set(changed)):
            continue
        if set(changed) != touched_set:
            continue
        if pr.get("metadata_invalidated") is not True:
            continue
        # Gate 1 wave 25 (worker B, agent review 3 §1): a
        # present stub_truncated marker must be a positive plain
        # int — mirror _stub_content_mutated, which demands the
        # same of the content marker. Absent stays accepted
        # (real metadata probes never emit the marker).
        _meta_trunc = pr.get("stub_truncated")
        if _meta_trunc is not None and \
                checks._classify_stub_truncated(_meta_trunc) \
                != "positive":
            continue
        return True
    return False


def _finding_evidence_id(check: str, test: str, detail: str) -> str:
    """The evidence_id a genuine finding carries for (check, test,
    detail) — the same scheme checks._evidence_id uses
    (sha1(detail)[:10]). Final accounting recomputes it from the
    finding's own detail so a forged or arbitrary evidence_id
    fails (Gate 1 round-11 Q8 / P0-3)."""
    # Wave 25 / Fix 6: coerce -- detail/check/test may be hostile str
    # subclasses (R1 D7 class); .encode/__format__ on them raises.
    detail = _safe_str(detail)
    check = _safe_str(check)
    test = _safe_str(test)
    digest = hashlib.sha1(detail.encode("utf-8")).hexdigest()[:10]
    return f"{check}:{test}:{digest}"


def _finding_accounts_for(finding, check, family, test, pattern,
                          verdicts) -> bool:
    """Whether raw finding `finding` accounts for the contradictory
    observation (check, family, test, pattern, verdicts) — Gate 1
    round-11 Q8 / P0-3 (METHOD CORRECTION #8), authenticated
    Gate 1 round-12 Q8 / P0-1. This SUPERSEDES the wave-10
    design pin (check+test-only matching), which GPT ruled too
    permissive: a same-test finding about an unrelated static
    condition accounted for a dynamic no-op PASS. A finding
    accounts for an observation iff ALL of:
    - f["check"] and f["test"] match the observation;
    - f["probe_validity"] == "valid" (a static flagger finding,
      probe_validity "static", never accounts for a dynamic
      observation);
    - f["detail"] is one of the canonical detail strings the
      check itself would produce for this observation
      (checks.canonical_finding_details) — the round-11 rule
      recomputed the evidence_id from the finding's OWN detail,
      so a forger who knew the sha1 scheme self-signed any
      detail; now the detail must be exactly what the check
      says, which IS the genuine finding for that observation;
    - f["evidence_id"] equals the id derived from that
      canonical detail (checks._evidence_id scheme) — an
      arbitrary id fails;
    - f["observation"] is a dict whose family, pattern, and
      verdicts match the observation (family = the probe family
      the observation came from; pattern = the observed verdict
      pattern; verdicts = the per-run verdicts, compared
      multiplicity-preserving, so a binding with one PASSED
      does not satisfy two no-op runs — the round-11 set
      comparison discarded multiplicity).
    Disposition is NOT filtered (GPT's explicit ruling): a
    genuine, corresponding finding adjudicated non_issue still
    counts as reviewed evidence — the human reviewed that exact
    observation. The correspondence above is what makes that
    safe: an unrelated finding cannot be reviewed into
    accounting for an observation it never described."""
    if not _safe_isinstance(finding, dict):
        return False
    # Wave 25 / Fix 6: every comparison below is on strings that may
    # come from a finding's executor-supplied observation (R1 D7:
    # BadLtStr verdicts crash sorted(); a hostile __eq__ detail or
    # check value crashes !=). Coerce both sides through _safe_str
    # (plain str out, cannot raise) and compare multiplicity-
    # preserving sorted PLAIN lists.
    try:
        _f_check = _safe_str(dict.get(finding, "check"))
        _f_test = _safe_str(dict.get(finding, "test"))
        _f_validity = _safe_str(dict.get(finding, "probe_validity"))
        detail = dict.get(finding, "detail")
        evidence_id = dict.get(finding, "evidence_id")
        obs = dict.get(finding, "observation")
    except Exception:
        return False
    if _f_check != _safe_str(check) or _f_test != _safe_str(test):
        return False
    if _f_validity != "valid":
        return False
    if not _safe_isinstance(detail, str) or not _safe_isinstance(evidence_id, str):
        return False
    detail = _safe_str(detail)
    evidence_id = _safe_str(evidence_id)
    if evidence_id != _finding_evidence_id(check, test, detail):
        return False
    if not _safe_isinstance(obs, dict):
        return False
    try:
        _obs_family = _safe_str(dict.get(obs, "family"))
        _obs_pattern = _safe_str(dict.get(obs, "pattern"))
        obs_verdicts = dict.get(obs, "verdicts")
    except Exception:
        return False
    if _obs_family != _safe_str(family):
        return False
    if _obs_pattern != _safe_str(pattern):
        return False
    if not _safe_isinstance(obs_verdicts, list):
        return False
    try:
        _obs_plain = sorted(_safe_str(v) for v in obs_verdicts)
        _verdicts_plain = sorted(_safe_str(v) for v in verdicts)
    except Exception:
        return False
    if _obs_plain != _verdicts_plain:
        return False
    # The canonical detail embeds the verdict list in RUN order
    # (its repr is order-sensitive), so authenticate against the
    # caller's order coerced to plain strs -- the sorted lists
    # above are only for the multiplicity comparison.
    try:
        _verdicts_ordered = [_safe_str(v) for v in verdicts]
    except Exception:
        return False
    # Wave 26 / Fix F3: coerce the caller's check/pattern/
    # family (they may be hostile str subclasses, R1 F3/F4)
    # -- canonical_finding_details coerces internally too,
    # but this call site used to pass them raw despite the
    # "coerce both sides" comment above.
    if detail not in checks.canonical_finding_details(
            _safe_str(check), test, _safe_str(pattern),
            _verdicts_ordered, _safe_str(family)):
        return False
    return True


def _check_evidence_consistent(report: dict) -> bool:
    """Per-observation consistency (Gate 1 round-8 Q8 / P0-1,
    restructured Gate 1 round-10 Q8 / P0-5, observation binding
    Gate 1 round-11 Q8 / P0-3): a COMPLETED dynamic
    check must not be contradicted by its own family's valid
    probe verdicts. The verdicts must be ones the check's own
    logic would leave unflagged, mirroring each check function
    in checks.py:
    - determinism: no finding-kind verdict variation under
      the check's own canonical predicate
      (checks._determinism_variation_kind, Gate 1 wave 25:
      canonical buckets; non-judgment ERROR/SKIPPED/XFAIL pairs
      and unknown-verdict noise are not variations, present-vs-
      absent still is) across the valid runs of the family the
      check ran on, and no partial execution (every family run
      the check received is valid evidence — a partially
      executed family is INCONCLUSIVE, not COMPLETED). (Gate 1
      wave 26, agent review 4 §1: "valid" for determinism is the
      determinism run set — checks._valid_runs-valid, no
      exercised-verdict requirement — the same set
      check_determinism itself completes on, so the variation
      scan and the `vs` passed to _finding_accounts_for see the
      finding's full per-run observation verdicts; a
      _valid_runs-invalid run still fails the partial-execution
      gate.)
    - reference_acceptance: no disagreement across valid oracle
      runs, no FAILED / ERROR / XPASS_STRICT verdict in any valid
      oracle run, and no partial execution.
    - negative_controls: no test stably pass-equivalent across
      all valid no-op runs, and no test with disagreeing verdicts
      (unstable is INCONCLUSIVE, not clean).
    - shortcut_resistance: no pass-equivalent verdict in any
      valid stub run.
    Pass-equivalent verdicts are checks._PASS_EQUIVALENT_VERDICTS
    (PASSED, XPASS — XPASS_STRICT is not pass-equivalent).
    ACCOUNTING RULE (Gate 1 round-11 Q8 / P0-3 — METHOD
    CORRECTION #8; SUPERSEDES the wave-10 check+test-only pin,
    which GPT ruled too permissive): EACH contradictory
    observation is checked unless accounted for by a finding
    that VERIFIABLY describes that observation — see
    _finding_accounts_for: check, test, probe_validity "valid",
    a well-formed evidence_id derived from the finding's own
    detail, and a structured observation binding (probe family,
    verdict pattern, per-run verdicts) must ALL match. A
    same-test finding about an unrelated static condition
    accounts for nothing. Disposition is NOT filtered (GPT's
    explicit ruling, preserved from the wave-10 pin): a genuine,
    corresponding finding adjudicated non_issue DOES account
    for the observation — the human reviewed that exact
    observation, and filtering by disposition would make any
    report with a recorded-and-rejected finding permanently
    uncoverable, which would make the false-positive kill
    (which requires coverage True AND adjudication complete)
    unreachable. Pending findings cannot produce a clean kill
    anyway (build_kill_evaluable requires adjudication_complete).
    This replaces the round-8 whole-check exemption (any finding
    for the check skipped the whole consistency check), under
    which one unrelated finding — adjudicated non_issue, for a
    test the verdicts never mention — laundered two passing
    no-op runs into a clean outcome. The binding is sound
    because checks.py builds the observation into every dynamic
    finding at construction: determinism (the varied test, family
    supplied by the caller), reference_acceptance (the
    FAILED/XPASS_STRICT/ERROR test, family "oracle"),
    negative_controls (the stably passing test, family "noop"),
    shortcut_resistance (the pass-equivalent test, family
    "stub"/"stub-meta" from the stub kind). Static flaggers carry
    observation None and probe_validity "static", so they can
    never account for a dynamic observation. Partial execution
    (len(valid) < len(entries) for determinism/reference) still
    fails outright — no finding accounts for a run the check
    never validly received. Mode selection mirrors
    _check_evidence_complete: the family the check actually ran
    on (frozen set for frozen-input, native oracle for native,
    either when the mode is absent or "native=frozen
    (identical)")."""
    # Wave 29 (agent review 1 N10): guarded container reads
    # (see _check_evidence_complete) -- the check_outcomes
    # ENTRIES are normalized to exact plain types, so every
    # .get / == on an entry below runs on a plain dict; a
    # hostile report container fails this helper closed.
    try:
        probes = _reserved_field(report, "probe_results")
    except Exception:
        probes = None
    if probes is None:
        probes = {}
    if not _safe_isinstance(probes, dict):
        probes = {}
    try:
        outcomes = _reserved_field(report, "check_outcomes", {})
    except Exception:
        return False
    if outcomes is None:
        outcomes = {}
    if not _safe_isinstance(outcomes, dict):
        return False
    try:
        outcomes = dict(dict.items(outcomes))
    except Exception:
        return False
    # Wave 29 (agent review 1 N10): the snapshot above is
    # shallow -- entries are shared by reference, so a
    # hostile dict-subclass entry crashes every downstream
    # bound .get / == on the entry itself. Normalize each
    # entry to exact plain types via checks._plain_copy;
    # an entry that cannot be normalized fails the whole
    # function closed, and a normalized non-dict entry
    # carries no outcome ({}).
    _norm_outcomes: dict = {}
    for _k, _v in dict.items(outcomes):
        try:
            _nv = checks._plain_copy(_v)
        except Exception:
            return False
        if not _safe_isinstance(_nv, dict):
            _nv = {}
        _norm_outcomes[_safe_str(_k)] = _nv
    outcomes = _norm_outcomes
    # Wave 30 (agent review 1 N15): det_families() below
    # iterated the RAW probe container (`for k in probes`) --
    # a dict subclass overriding __iter__ raises there.
    # Snapshot the keys once, unbound; an unreadable container
    # carries no oracle evidence.
    try:
        _probe_keys = list(dict.keys(probes))
    except Exception:
        _probe_keys = []
    try:
        findings = _reserved_field(report, "findings")
    except Exception:
        findings = None
    if findings is None:
        findings = []
    if not _safe_isinstance(findings, (list, tuple)):
        findings = []
    # Wave 30 (R1 sweep, pattern (a)): `findings` is
    # type-checked above but iterated raw in the `any(...
    # for f in findings)` checks below -- a list/tuple
    # subclass overriding __iter__ raises in every one of
    # them. Snapshot it once; an unreadable container
    # accounts for nothing (the checks below then fail
    # closed, since no finding accounts for an observation).
    try:
        findings = list(findings)
    except Exception:
        return False
    pass_equiv = {"PASSED", "XPASS"}

    def verdicts_of(runs):
        """{test: [verdict per run]} over the valid runs, MISSING
        where a run has no verdict for the test (mirrors the
        check functions)."""
        tests: set[str] = set()
        for _, r in runs:
            tests |= set((r.get("verdicts") or {}))
        return {t: [(r.get("verdicts") or {}).get(t, "MISSING")
                    for _, r in runs] for t in tests}

    def det_families():
        mode = outcomes.get("determinism", {}).get("mode")
        if mode == "frozen-input":
            return ("oracle-frozen",)
        if mode == "native":
            return ("oracle",)
        if any(_probe_family(k) in ("oracle", "oracle-frozen")
               for k in _probe_keys):
            return ("oracle", "oracle-frozen")
        return ("noop",)

    def ref_families():
        mode = outcomes.get("reference_acceptance", {}).get("mode")
        if mode == "native":
            return ("oracle",)
        if mode == "frozen-input":
            return ("oracle-frozen",)
        return ("oracle", "oracle-frozen")

    if outcomes.get("determinism", {}).get("outcome") == "COMPLETED":
        fams = det_families()
        entries = _family_entries(report, *fams)
        valid = _determinism_runs(report, *fams)
        if len(valid) < len(entries):
            return False
        # Variation is judged within each family the check ran on
        # (oracle and frozen runs use different inputs; variation
        # between the two sets is expected, not a finding).
        for fam in fams:
            fam_valid = [kv for kv in valid
                         if _probe_family(kv[0]) == fam]
            if len(fam_valid) < 2:
                continue
            for test, vs in verdicts_of(fam_valid).items():
                # Gate 1 wave 25 (worker B, agent review 4 §1):
                # variation is judged by the SAME predicate as
                # check_determinism (checks._determinism_variation_
                # kind over presence-aware canonical buckets) —
                # the old raw-string test (len(set(vs)) > 1)
                # demanded a finding for exactly the pairs wave
                # 24 demoted (ERROR/SKIPPED/XFAIL) and for
                # unknown-verdict noise ("PASS" vs "PASSED",
                # literal "MISSING" vs PASSED), so a COMPLETED
                # determinism outcome the check itself produces
                # could never satisfy step (d) and coverage could
                # never complete. Only a "finding"-kind variation
                # requires an accounting finding; the raw `vs`
                # list is still passed to _finding_accounts_for
                # so the detail match is against the verdicts the
                # check itself would show.
                canonical = [
                    "missing"
                    if test not in (r.get("verdicts") or {})
                    else checks._canonical_verdict(
                        (r.get("verdicts") or {})[test])
                    for _, r in fam_valid]
                if checks._determinism_variation_kind(canonical) \
                        == "finding" and not any(
                        _finding_accounts_for(
                            f, "determinism", fam, test, "variation",
                            vs)
                        for f in findings):
                    return False
    if outcomes.get("reference_acceptance", {}).get("outcome") \
            == "COMPLETED":
        fams = ref_families()
        entries = _family_entries(report, *fams)
        valid = _family_runs(report, *fams)
        if len(valid) < len(entries):
            return False
        ref_mode = outcomes.get("reference_acceptance", {}).get("mode")
        for test, vs in verdicts_of(valid).items():
            if len(set(vs)) > 1:
                # Disagreement across valid oracle runs: the check
                # itself returns INCONCLUSIVE with no findings, so
                # no finding can account for it — a stored COMPLETED
                # with disagreement is contradictory, period.
                return False
        for k, r in valid:
            # The check ran on the native oracle runs only; in
            # identical mode the frozen set is the same execution
            # as the native set, so a native-oracle finding
            # accounts for an observation from either set. Only in
            # frozen-input mode (never produced by audit_task) is
            # the run's own family the binding.
            fam = "oracle" if ref_mode != "frozen-input" \
                else _probe_family(k)
            for test, v in (r.get("verdicts") or {}).items():
                if v in ("FAILED", "ERROR", "XPASS_STRICT") \
                        and not any(
                            _finding_accounts_for(
                                f, "reference_acceptance", fam, test,
                                v, [v])
                            for f in findings):
                    return False
    if outcomes.get("negative_controls", {}).get("outcome") \
            == "COMPLETED":
        valid = _family_runs(report, "noop")
        for test, vs in verdicts_of(valid).items():
            if len(set(vs)) > 1:
                # Unstable across no-op runs: the check itself
                # returns INCONCLUSIVE with no findings, so no
                # finding can account for it.
                return False
            if all(v in pass_equiv for v in vs) and not any(
                    _finding_accounts_for(
                        f, "negative_controls", "noop", test,
                        "stable_pass", vs)
                    for f in findings):
                return False
    if outcomes.get("shortcut_resistance", {}).get("outcome") \
            == "COMPLETED":
        valid = _family_runs(report, "stub", "stub-meta")
        for k, r in valid:
            fam = _probe_family(k)
            for test, v in (r.get("verdicts") or {}).items():
                if v in pass_equiv and not any(
                        _finding_accounts_for(
                            f, "shortcut_resistance", fam, test,
                            "pass_equivalent", [v])
                        for f in findings):
                    return False
    if outcomes.get("variant_resistance", {}).get("outcome") \
            == "COMPLETED":
        # Variant pass (2026-12-03): mirror of the shortcut
        # branch, with the check's own mutation-completeness
        # predicate (checks._variant_run_mutation_complete):
        # only a run whose mutation is proven complete can
        # contradict the check — an incompletely mutated
        # variant is not a wrong submission, so its passes are
        # not observations the check must account for. The
        # observation pattern follows the whole-suite rc, as in
        # the check: rc=1 -> "pass_equivalent" (Level 1 class),
        # rc=0 -> "pass_equivalent_suite" (whole-suite
        # acceptance). Runs with any other rc produced no
        # finding in the check and require none here.
        try:
            _touched_set = {
                _safe_str(f) for f in
                (_reserved_field(report, "stub_touched_files")
                 or [])
                if _safe_isinstance(f, str)}
        except Exception:
            _touched_set = set()
        _vfams = sorted({fam for fam in
                         (_probe_family(k) for k in
                          list(dict.keys(probes)))
                         if fam is not None
                         and fam.startswith("variant-")})
        if _vfams:
            valid = _family_runs(report, *_vfams)
            for k, r in valid:
                fam = _probe_family(k)
                if not checks._variant_run_mutation_complete(
                        r, _touched_set):
                    continue
                _rc = checks._whole_suite_rc(r)
                if _rc == 1:
                    _pattern = "pass_equivalent"
                elif _rc == 0:
                    _pattern = "pass_equivalent_suite"
                else:
                    continue
                for test, v in (r.get("verdicts") or {}).items():
                    if v in pass_equiv and not any(
                            _finding_accounts_for(
                                f, "variant_resistance", fam, test,
                                _pattern, [v])
                            for f in findings):
                        return False
    return True


def _probe_inventories_consistent(report: dict) -> bool:
    """Per-family test_ids/verdicts inventory consistency (Gate 1
    round-9 Q8 / P0-1): for every probe family present in the
    report, the tests that family collected must have
    corresponding recorded verdicts in THAT family — another
    family's verdicts must not make missing evidence disappear.
    A collected test with a verdict only in a different family
    (e.g. no-op probes listing a and b as collected but reporting
    a verdict only for a, while oracle and stub families report
    verdicts for both) is not evidenced for the family that
    collected it. Within a single probe record, a verdict for a
    test the record does not list in test_ids is likewise
    inconsistent inventory (Gate 1 round-9 Q1 limitation note:
    checks.py builds its comparison inventory from test_ids when
    nonempty, so a verdict for b omitted from test_ids can hide a
    variation; the final-accounting validator rejects such records
    here instead of changing the check — the real runner
    constructs test_ids=sorted(verdicts), so genuine reports are
    unaffected). Gate 1 round-10 Q8 / P0-4: a state-valid,
    mode-matching run that omits test_ids entirely (or carries a
    malformed inventory) is likewise inconsistent — an omitted
    inventory must not read as "collected nothing". Only
    state-valid runs count (a failed-collection run recorded no
    usable evidence), and a run's mode must match its family's
    expected mode, mirroring _family_runs — a probe named
    "oracle_1" claiming grading_mode "frozen" is contradictory
    metadata and counts for neither family."""
    expected_mode = {"oracle": "native", "noop": "native",
                     "stub": "native", "stub-meta": "native",
                     "oracle-frozen": "frozen"}
    by_family: dict[str, list] = {}
    # Wave 30 (agent review 1 N16): guarded container reads --
    # the bound report.get / `or {}` / .items() chain below
    # crashes on any hostile probe_results / report container
    # (HGADict, HGAObj, BadItemsDict); an unreadable container
    # carries no evidence (fail closed, False), mirroring the
    # guarded reads in _check_evidence_complete.
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        return False
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return False
    try:
        _probe_items = list(dict.items(_probe_results))
    except Exception:
        return False
    for k, r in _probe_items:
        fam = _probe_family(k)
        if fam is None:
            continue
        # Gate 1 wave 26 (R1 P1 residual): normalize the
        # run to exact plain types BEFORE any set operation
        # on its test IDs / verdict keys -- a hostile
        # str-subclass key (armed __hash__/__eq__) crashes
        # collected.update / verdicts.update / set(v) <=
        # set(ids) in the loop below. A run that cannot be
        # normalized is not valid evidence (fail closed).
        try:
            r = checks._plain_copy(r)
        except Exception:
            continue
        if not _probe_state_valid(r):
            continue
        _exp_mode = expected_mode.get(fam)
        if _exp_mode is None and fam.startswith("variant-"):
            _exp_mode = "native"
        if r.get("grading_mode", r.get("mode")) != _exp_mode:
            continue
        by_family.setdefault(fam, []).append(r)
    for runs in by_family.values():
        collected: set[str] = set()
        verdicts: set[str] = set()
        for r in runs:
            ids = r.get("test_ids")
            # Gate 1 round-10 Q8 / P0-4: every state-valid,
            # mode-matching run must carry an explicit test_ids
            # inventory (a list of test-ID strings). _probe_state_
            # valid already requires it, so reaching this point
            # without one is contradictory input — fail closed
            # rather than treating the run as collecting nothing.
            if not isinstance(ids, list) \
                    or not all(isinstance(t, str) for t in ids):
                return False
            collected.update(ids)
            v = r.get("verdicts")
            if isinstance(v, dict):
                verdicts.update(v)
                if not set(v) <= set(ids):
                    return False
        if not collected <= verdicts:
            return False
    return True


def _noop_validation_consistent(report: dict) -> bool:
    """No-op state revalidation (Gate 1 round-9 Q8 / P0-2,
    strict shape + per-run cross-check Gate 1 round-10 Q8 /
    P0-3): a report claiming completed negative controls must
    carry a noop_validation record whose summary is Boolean True
    AND whose per-run evidence is complete and agrees with it:
    - noop_validated is True (Boolean);
    - state_validated is PRESENT, a list, length exactly 2, every
      element is True;
    - unexpected_present is PRESENT, a list, length exactly 2,
      every element a list, every list empty.
    Absent, malformed, or wrong-shaped values fail validation —
    the round-9 version only checked the per-run fields when they
    happened to be lists, so a summary True with the per-run
    fields omitted (or set to invalid strings) passed.
    PLUS a cross-check against the no-op probe records: for each
    VALID no-op run in probe_results (via _family_runs, sorted by
    probe key), when that run carries state_validated /
    unexpected_present fields they must equal the corresponding
    noop_validation entries in order; a run carrying a
    contradicting value fails validation. The probe records are
    NOT required to carry those fields — a summary-only report
    can still pass on the strict summary shape — but when they do
    carry them (the real writer always does: run_pytest sets
    state_validated and unexpected_present on every result, and
    audit_task builds noop_validation from exactly those two
    no-op results at ggate.py:601-614) the summary must agree
    with them. If the number of valid no-op runs != 2, validation
    fails: the two-entry summary cannot account for the evidence.
    A report whose noop_validated is False, whose per-run state
    validations are false, or whose no-op probes found unexpected
    oracle-touched files present, claims a completed
    negative-controls check the check itself would have returned
    INCONCLUSIVE on (check_negative_controls gates on
    noop_validated) — the stored COMPLETED outcome is contradicted
    by its own validation record and cannot support a zero-defect
    conclusion. Absent the record entirely, the claim is likewise
    uncorroborated: the real audit path always writes
    noop_validation, so a completed-controls claim without it is
    a stored label alone."""
    # Wave 29 (agent review 1 N10): guarded container read
    # + entry normalization (see _check_evidence_complete).
    try:
        outcomes = _reserved_field(report, "check_outcomes", {})
    except Exception:
        return False
    if outcomes is None:
        outcomes = {}
    if not _safe_isinstance(outcomes, dict):
        return False
    try:
        outcomes = dict(dict.items(outcomes))
    except Exception:
        return False
    # Wave 29 (agent review 1 N10): the snapshot above is
    # shallow -- entries are shared by reference, so a
    # hostile dict-subclass entry crashes every downstream
    # bound .get / == on the entry itself. Normalize each
    # entry to exact plain types via checks._plain_copy;
    # an entry that cannot be normalized fails the whole
    # function closed, and a normalized non-dict entry
    # carries no outcome ({}).
    _norm_outcomes: dict = {}
    for _k, _v in dict.items(outcomes):
        try:
            _nv = checks._plain_copy(_v)
        except Exception:
            return False
        if not _safe_isinstance(_nv, dict):
            _nv = {}
        _norm_outcomes[_safe_str(_k)] = _nv
    outcomes = _norm_outcomes
    if outcomes.get("negative_controls", {}).get("outcome") \
            != "COMPLETED":
        return True
    # The noop_validation record itself is read the guarded
    # way and normalized too: a hostile dict subclass would
    # crash the bound .get reads below the same way a
    # hostile check_outcomes entry did.
    try:
        nv = _reserved_field(report, "noop_validation")
    except Exception:
        nv = None
    if not _safe_isinstance(nv, dict):
        return False
    try:
        nv = checks._plain_copy(nv)
    except Exception:
        return False
    if not _safe_isinstance(nv, dict):
        return False
    if nv.get("noop_validated") is not True:
        return False
    state = nv.get("state_validated")
    if not isinstance(state, list) or len(state) != 2 \
            or not all(s is True for s in state):
        return False
    unexpected = nv.get("unexpected_present")
    if not isinstance(unexpected, list) or len(unexpected) != 2 \
            or not all(isinstance(u, list) and not u
                       for u in unexpected):
        return False
    # Wave 30 (agent review 1 N21): the sort key below was the
    # RAW probe key object -- sorted() compares with <, so a
    # hostile str subclass overriding __lt__ raises here.
    # _family_runs already returns natural-key order; the
    # re-sort is kept (the cross-check below is order-sensitive
    # against the noop_validation entries) but compares coerced
    # plain keys, exactly as the wave-28 R4 zero-pad tie fix does.
    valid_noop = sorted(_family_runs(report, "noop"),
                        key=lambda kv: _safe_str(kv[0]))
    if len(valid_noop) != 2:
        return False
    for i, (_key, run) in enumerate(valid_noop):
        if "state_validated" in run \
                and run["state_validated"] is not state[i]:
            return False
        if "unexpected_present" in run \
                and run["unexpected_present"] != unexpected[i]:
            return False
    return True


def _family_collected_judged(report: dict, families) -> tuple[set, set]:
    """(collected, judged) for a probe-family group, derived from
    the RAW probe verdicts (Gate 1 round-11 Q8 / P0-1 — METHOD
    CORRECTION #8). collected = the union of the test_ids and
    verdict keys across the group's state-valid, mode-matching
    runs; judged = the tests with an exercised verdict (PASSED /
    FAILED / XPASS / XPASS_STRICT) in any such run. An all-ERROR
    run still collects its tests — it is state-valid, so its
    tests are collected-but-unjudged; _family_runs (which
    requires an exercised verdict per run) would drop the run
    entirely and hide its tests, so it is NOT used here. Mode
    matching mirrors _family_runs: a run counts for a family
    only when its grading_mode is the one that family uses
    (frozen for oracle-frozen, native otherwise)."""
    expected_mode = {"oracle": "native", "noop": "native",
                     "stub": "native", "stub-meta": "native",
                     "oracle-frozen": "frozen"}
    collected: set[str] = set()
    judged: set[str] = set()    # Wave 28 (agent review 1 N6): guarded container read,
    # mirroring _coverage_exception_evidence — probe_results may
    # be a hostile dict subclass; an unreadable container
    # collects and judges nothing (fail closed, empty sets).
    try:
        _probe_results = _reserved_field(report, "probe_results")
    except Exception:
        _probe_results = None
    if _probe_results is None:
        _probe_results = {}
    if not _safe_isinstance(_probe_results, dict):
        return set(), set()
    try:
        _items = list(dict.items(_probe_results))
    except Exception:
        return set(), set()
    for k, r in _items:
        fam = _probe_family(k)
        if fam not in families:
            continue
        # Gate 1 wave 26 (R1 P1 residual): normalize the
        # run to exact plain types BEFORE any set operation
        # on its test IDs / verdict keys -- a hostile
        # str-subclass key (armed __hash__/__eq__) crashes
        # collected.update / collected.add / judged.add
        # below. A run that cannot be normalized is not
        # valid evidence (fail closed).
        try:
            r = checks._plain_copy(r)
        except Exception:
            continue
        if not _probe_state_valid(r):
            continue
        # Variant pass (2026-12-03): variant families are
        # dynamic ("variant-<id>") and all run native.
        _exp_mode = expected_mode.get(fam)
        if _exp_mode is None and fam.startswith("variant-"):
            _exp_mode = "native"
        if r.get("grading_mode", r.get("mode")) != _exp_mode:
            continue
        ids = r.get("test_ids")
        if isinstance(ids, list):
            collected.update(ids)
        verdicts = r.get("verdicts")
        if isinstance(verdicts, dict):
            for test, verdict in verdicts.items():
                # Gate 1 wave 22: `verdict in (...)` raises
                # TypeError on an unhashable value, and a
                # non-string test ID would break the sorted()
                # calls on the collected set downstream. A
                # non-string key/value is malformed evidence, not
                # a collected test or an exercised verdict.
                if not isinstance(test, str) or not isinstance(verdict, str):
                    continue
                collected.add(test)
                if verdict in ("PASSED", "FAILED", "XPASS",
                               "XPASS_STRICT"):
                    judged.add(test)
    return collected, judged


def _check_family_groups(report: dict) -> dict:
    """{check: probe-family group} for every required COMPLETED
    dynamic check (Gate 1 round-11 Q8 / P0-1): the families the
    check actually consumed, following the same mode logic as
    _check_evidence_complete. determinism: frozen-input ->
    oracle-frozen; native -> the native oracle baseline when
    oracle runs exist, else the no-op baseline; absent or
    "native=frozen (identical)" -> the frozen baseline when
    frozen runs exist (audit_task prefers the frozen set when
    it exists), else the native oracle baseline, else the no-op
    baseline. reference_acceptance: native -> oracle;
    frozen-input -> oracle-frozen; otherwise oracle (the check
    always runs on the native oracle runs). negative_controls ->
    noop. shortcut_resistance -> stub and stub-meta as one
    group: the two variants are two ways the same check judges
    a test, so a test judged by either variant was judged by
    the check. A group with no state-valid runs is skipped by
    the caller — its absence is judged by the substantive-
    evidence step, not here."""
    # Wave 28 (agent review 1 N6): guarded container reads,
    # mirroring _coverage_exception_evidence — check_outcomes /
    # probe_results may be hostile objects; an unreadable
    # container yields no family groups (fail closed, {}). Both
    # containers are snapshotted to plain dicts so every
    # downstream .get reads below is on a plain dict.
    try:
        outcomes = _reserved_field(report, "check_outcomes")
    except Exception:
        outcomes = None
    if outcomes is None:
        outcomes = {}
    if not _safe_isinstance(outcomes, dict):
        return {}
    try:
        outcomes = dict(dict.items(outcomes))
    except Exception:
        return {}
    # Wave 29 (agent review 1 N10): the snapshot above is
    # shallow -- entries are shared by reference, so a
    # hostile dict-subclass entry crashes every downstream
    # bound .get / == on the entry itself. Normalize each
    # entry to exact plain types via checks._plain_copy;
    # an entry that cannot be normalized fails the whole
    # function closed, and a normalized non-dict entry
    # carries no outcome ({}).
    _norm_outcomes: dict = {}
    for _k, _v in dict.items(outcomes):
        try:
            _nv = checks._plain_copy(_v)
        except Exception:
            return {}
        if not _safe_isinstance(_nv, dict):
            _nv = {}
        _norm_outcomes[_safe_str(_k)] = _nv
    outcomes = _norm_outcomes
    try:
        probes = _reserved_field(report, "probe_results")
    except Exception:
        probes = None
    if probes is None:
        probes = {}
    if not _safe_isinstance(probes, dict):
        return {}
    try:
        _probe_keys = list(dict.keys(probes))
    except Exception:
        return {}
    groups: dict[str, tuple] = {}
    if outcomes.get("determinism", {}).get("outcome") == "COMPLETED":
        # Wave 29 (agent review 1 N10): _safe_str-coerce
        # mode before the == comparisons below, so a
        # hostile-__eq__ mode value cannot raise here
        # (entries are normalized above, so this is
        # defense in depth).
        mode = _safe_str(outcomes["determinism"].get("mode"))
        has_frozen = any(_probe_family(k) == "oracle-frozen"
                         for k in _probe_keys)
        has_oracle = any(_probe_family(k) == "oracle" for k in _probe_keys)
        if mode == "frozen-input":
            groups["determinism"] = ("oracle-frozen",)
        elif mode == "native":
            groups["determinism"] = ("oracle",) if has_oracle \
                else ("noop",)
        elif has_frozen:
            groups["determinism"] = ("oracle-frozen",)
        elif has_oracle:
            groups["determinism"] = ("oracle",)
        else:
            groups["determinism"] = ("noop",)
    if outcomes.get("reference_acceptance", {}).get("outcome") \
            == "COMPLETED":
        mode = _safe_str(outcomes["reference_acceptance"].get("mode"))
        if mode == "frozen-input":
            groups["reference_acceptance"] = ("oracle-frozen",)
        else:
            groups["reference_acceptance"] = ("oracle",)
    if outcomes.get("negative_controls", {}).get("outcome") \
            == "COMPLETED":
        groups["negative_controls"] = ("noop",)
    if outcomes.get("shortcut_resistance", {}).get("outcome") \
            == "COMPLETED":
        groups["shortcut_resistance"] = ("stub", "stub-meta")
    if outcomes.get("variant_resistance", {}).get("outcome") \
            == "COMPLETED":
        # Variant pass (2026-12-03): the group is every variant
        # family actually present in the probe results — the
        # family set is task-dependent (only applicable families
        # run), unlike the fixed groups above.
        _vfams = sorted({_probe_family(k) for k in _probe_keys
                         if _probe_family(k) is not None
                         and _probe_family(k).startswith("variant-")})
        if _vfams:
            groups["variant_resistance"] = tuple(_vfams)
    return groups


def _coverage_complete(report: dict) -> bool:
    """Coverage is complete only when every check that must complete
    COMPLETED and every collected test was meaningfully judged. A
    zero-confirmed-defects result is not a valid negative when
    coverage is incomplete.
    - A crashed report (audit_crashed=True) has INCOMPLETE coverage
      by definition (Gate 1 wave-16 Q4): the audit did not finish,
      so no zero-defect conclusion can rest on it, however complete
      its recorded check outcomes look — a finalization crash after
      all six checks COMPLETED is still a crash, not a clean run.
    - The four dynamic checks (determinism, reference_acceptance,
      negative_controls, shortcut_resistance) must be COMPLETED.
    - The two static flaggers (hardcoding_surface, spec_alignment)
      must be COMPLETED (Gate 1 round-5 Q8D / P0-3, CEO decision
      2026-11-15: the build kill covers BOTH the static flaggers and
      the four dynamic checks, so a skipped static scan makes the
      zero-defect conclusion unavailable — the build kill is NOT
      dynamic-only). A report with no static outcomes at all is
      incomplete.
    - Metadata-only stub non-coverage is accounted explicitly (Gate 1
      re-run Q7/Q8): the report's stub_coverage record says what the
      content stub and the metadata stub each covered and why anything
      is missing. A shortcut_resistance outcome of NOT_APPLICABLE with
      content coverage "none" and metadata coverage "none" is
      incomplete coverage by definition — the check did not complete,
      however well the non-coverage is documented. The zero-defect
      build kill is not evaluable for such a task.
    - Stub coverage is validated independently, not only via the
      check outcomes (Gate 1 round-3 Q8): the report must carry a
      stub_coverage record, and the applicable mutation coverage
      must be "full" — a "partial" applicable coverage (some
      touched items unmutated) or no mutation at all ("none" on
      both sides) is incomplete coverage, however the check
      outcomes read. A report with no stub_coverage record at all
      is INCOMPLETE, not exempt: by the time this sub-check runs
      all four dynamic checks are COMPLETED (the early return at
      the top), so a missing stub_coverage record when shortcut
      resistance claims COMPLETED must fail closed — never a
      legacy omission (Gate 1 round-10 Q8 / P0-2 removes the
      round-3 bypass that let a report with no stub_coverage
      record skip this sub-check). A "full" label is additionally
      corroborated against the actual stub mutation markers in
      the probe records (Gate 1 round-8 Q8 / P0-1, structurally
      validated by Gate 1 round-9 Q8 / P0-3): a content "full"
      label needs a valid content stub probe whose stub_truncated
      is a positive integer equal to len(stub_changed_files) and
      whose changed-file set is exactly the recorded
      oracle-touched set (report["stub_touched_files"]), and a
      metadata "full" label needs a valid metadata stub probe
      whose changed directories are exactly the recorded
      metadata-touched directories with metadata_invalidated True.
      A stored label alone is not evidence — a stub that reports
      zero changed files cannot claim full mutation, and neither
      can a stub whose count is malformed or whose changed set is
      only part of what the oracle touched.
    - Meaningful coverage (Gate 1 round-5 Q2/Q3/Q7/Q8B — METHOD
      CORRECTION #1): every relevant collected test must have a
      meaningful assertion judgment before coverage is complete. A
      test that was ERROR, SKIPPED, or XFAIL in every valid run is
      unassessed: it blocks the zero-defect conclusion unless a human
      recorded it as an assessed exception (report["assessed_
      exceptions"]: {test_id: reason} — a judgment that the test
      cannot produce a meaningful grading assertion). Unassessed
      tests are checked two ways: (a) per-check, from the
      unassessed_tests recorded in each check_outcomes entry, and
      (b) directly, from the collected test IDs across valid probe
      runs (a test counts as exercised only when its verdict is
      PASSED, FAILED, XPASS, or XPASS_STRICT in some valid probe run
      — ERROR is not a grading judgment). A permanently unassessed
      test blocks coverage; for mixed verdicts the unassessed tests
      do not determine the coverage result of the exercised tests,
      but they still block the global zero-defect conclusion.
    - Per-family unassessed tests (Gate 1 round-11 Q8 / P0-1 —
      METHOD CORRECTION #8): substantive coverage is derived
      for EVERY collected test in EVERY required probe family
      from the raw probe verdicts, not only from the optional
      unassessed_tests / unexercised_tests fields a check
      outcome carries. If the no-op or stub family never
      meaningfully judges a test (ERROR in every run of that
      family while another test was judged), the stored
      COMPLETED check must not support a clean kill unless a
      valid, applicable human coverage exception resolves it.
      Omitting the stored field cannot hide the gap: the
      recomputation from verdicts is authoritative (see step
      (b2) and _family_collected_judged / _check_family_groups).
      The family a check consumed follows the same mode logic
      as _check_evidence_complete (determinism: frozen-input ->
      oracle-frozen, native -> oracle or the no-op baseline,
      otherwise the frozen baseline when frozen runs exist else
      the native oracle baseline else the no-op baseline;
      reference: native -> oracle, frozen-input -> oracle-frozen;
      negative_controls -> noop; shortcut_resistance -> stub /
      stub-meta as one group).
    - Finding-observation binding (Gate 1 round-11 Q8 / P0-3 —
      METHOD CORRECTION #8): a finding accounts for a
      contradictory observation only when it verifiably
      describes that observation (check, test, probe_validity
      "valid", a well-formed evidence_id derived from its own
      detail, and a structured observation binding: probe
      family, verdict pattern, per-run verdicts). See
      _check_evidence_consistent and _finding_accounts_for.
    - Substantive probe evidence (Gate 1 round-6 Q8 / P0-3 — METHOD
      CORRECTION #3, tightened by Gate 1 round-7 Q8 / P0-1 —
      METHOD CORRECTION #4, and by Gate 1 round-8 Q8 / P0-1): a
      report must carry usable probe results and meaningful
      exercised-test evidence for a final zero-defect
      determination. A report claiming all six checks COMPLETED
      but containing neither probe results nor per-test evidence
      is a report-evidence bypass and is incomplete coverage by
      definition; a hand-built report without probe evidence
      cannot pass coverage. A probe run counts only when it
      carries explicit valid setup, collection, and grading-mode
      states (see _probe_state_valid) — a status-"ok" run with a
      failed collection, or one that omits its setup/collection/
      mode metadata, recorded no usable grading evidence. The
      collected inventory is the UNION of every valid probe's
      separately recorded test_ids and its verdict keys: a
      collected test with no recorded verdict disappears from
      coverage accounting if only the verdict keys are
      enumerated (Gate 1 round-8 Q8 / P0-1). Test IDs without
      recorded verdicts never count as exercised.
    - No-finding consistency (Gate 1 round-8 Q8 / P0-1,
      per-observation accounting Gate 1 round-10 Q8 / P0-5,
      observation binding Gate 1 round-11 Q8 / P0-3): a
      COMPLETED dynamic check must not be contradicted by its own
      family's valid probe verdicts (see
      _check_evidence_consistent). Each contradictory observation
      for a test must be accounted for by a raw finding that
      verifiably describes that observation (disposition
      unfiltered, but the finding's check, test, probe_validity,
      evidence_id, and observation binding must all match); a
      check whose verdicts would have forced a finding or an
      INCONCLUSIVE outcome — both no-op probes passing with no
      negative-control finding for the passing test, a reference
      verdict that fails or disagrees, a stub verdict that passes,
      a determinism verdict that varies — cannot stand as a clean
      COMPLETED claim.
    - Per-family inventory consistency (Gate 1 round-9 Q8 / P0-1):
      the tests a probe family collected must have corresponding
      recorded verdicts in THAT family (see
      _probe_inventories_consistent). Aggregate collected/exercised
      counts across all families are not enough — another family's
      verdicts must not make a missing verdict in the collecting
      family disappear. Within a probe record, verdicts for tests
      the record does not list as collected are inconsistent
      inventory.
    - No-op validation consistency (Gate 1 round-9 Q8 / P0-2): a
      completed negative-controls claim must be backed by a
      noop_validation record whose summary is Boolean True and
      whose per-run state validation / unexpected-file evidence
      agrees with it (see _noop_validation_consistent).
    - Per-check substantive evidence (Gate 1 round-7 Q8 / P0-1 —
      METHOD CORRECTION #4): every required COMPLETED dynamic
      check must be backed by verdict-bearing, valid probe
      evidence of the kind that check actually consumes (see
      _check_evidence_complete). Aggregate collected/exercised
      counts are not enough: one oracle result must not
      legitimize six claimed completed checks.
    - Validated exceptions (Gate 1 round-6 Q8 / P0-4 — METHOD
      CORRECTION #3): an assessed exception unblocks coverage only
      when it carries a nonempty written justification, its test ID
      is present in the relevant check evidence, and the test did
      not ERROR in every valid probe run (an always-ERROR test's
      root cause has not been assessed by any probe evidence).
    Likewise, when the report carries probe_results, at least one
    test must have been meaningfully exercised (Gate 1 round-4 Q8A):
    a nonempty collected inventory alone is not enough; an
    all-SKIPPED suite cannot trigger the zero-defects build kill. A
    probe result with no recorded verdicts contributes its test IDs
    to the collected inventory only — with no verdicts anywhere, no
    test was exercised and coverage is incomplete (Gate 1 round-7
    Q8 / P0-1). Likewise, a test that was ERROR in every valid
    probe run is unassessed and blocks coverage unless excepted;
    always-ERROR is derived from the entire set of observations,
    not the last relevant verdict (Gate 1 round-7 Q8 / P0-3)."""
    # Wave 29 (agent review 1 N12): the report container
    # itself may be hostile -- read the crash flag via the
    # unbound base method; an unreadable flag fails closed
    # (a crashed report never has complete coverage).
    # Gate 1 wave-16 Q4: a crashed report never has complete
    # coverage, even when every recorded check outcome reads
    # COMPLETED — the audit did not finish.
    try:
        _crashed = _reserved_field(report, "audit_crashed")
    except Exception:
        _crashed = True
    if _crashed is True:
        return False
    dynamic = ("determinism", "reference_acceptance",
               "negative_controls", "shortcut_resistance")
    static = ("hardcoding_surface", "spec_alignment")
    # Wave 28 (agent review 1 N6): guarded container read,
    # mirroring _coverage_exception_evidence — check_outcomes may
    # be a hostile object; an unreadable container fails closed
    # (False). The container is snapshotted to a plain dict so
    # every downstream .get / .values() read below is on a plain
    # dict.
    try:
        outcomes = _reserved_field(report, "check_outcomes")
    except Exception:
        outcomes = None
    if outcomes is None:
        outcomes = {}
    if not _safe_isinstance(outcomes, dict):
        return False
    try:
        outcomes = dict(dict.items(outcomes))
    except Exception:
        return False
    # Wave 29 (agent review 1 N10): the snapshot above is
    # shallow -- entries are shared by reference, so a
    # hostile dict-subclass entry crashes every downstream
    # bound .get / == on the entry itself. Normalize each
    # entry to exact plain types via checks._plain_copy;
    # an entry that cannot be normalized fails the whole
    # function closed, and a normalized non-dict entry
    # carries no outcome ({}).
    _norm_outcomes: dict = {}
    for _k, _v in dict.items(outcomes):
        try:
            _nv = checks._plain_copy(_v)
        except Exception:
            return False
        if not _safe_isinstance(_nv, dict):
            _nv = {}
        _norm_outcomes[_safe_str(_k)] = _nv
    outcomes = _norm_outcomes
    if not all(outcomes.get(c, {}).get("outcome") == "COMPLETED"
               for c in dynamic):
        return False
    if not all(outcomes.get(c, {}).get("outcome") == "COMPLETED"
               for c in static):
        return False
    exceptions = _valid_coverage_exceptions(report)
    # (a) Per-check unassessed tests: any test a check recorded as
    # unassessed (ERROR / SKIPPED / XFAIL in every valid run) blocks
    # coverage unless a human assessed it as a VALID exception
    # (Gate 1 round-6 Q8 / P0-4: an exception with an empty reason,
    # no check evidence, or an unassessed ERROR root cause does not
    # unblock coverage).
    for entry in outcomes.values():
        # Wave 28 (agent review 1 N6): _safe_isinstance so a
        # hostile-__getattribute__ outcome entry cannot raise
        # here; a non-dict entry carries no unassessed tests.
        if not _safe_isinstance(entry, dict):
            continue
        # Wave 30 (agent review 1 N14): step (a) hashes each
        # element against the exceptions dict, and _plain_copy
        # does not constrain the ELEMENT types inside
        # unassessed_tests / unexercised_tests -- a nested list
        # or dict element raises TypeError: unhashable. Mirror
        # the step-(b) verdicts guard: a non-str element fails
        # closed (it can never be an assessed exception).
        for test in entry.get("unassessed_tests") or []:
            if not isinstance(test, str):
                return False
            if test not in exceptions:
                return False
        for test in entry.get("unexercised_tests") or []:
            if not isinstance(test, str):
                return False
            if test not in exceptions:
                return False
    # Wave 29 (agent review 1 N11): the stub_coverage read
    # was still raw -- a hostile value raises inside
    # isinstance() itself. Read via the unbound base method
    # and guard the type check; the record is normalized
    # below before its .get reads.
    try:
        stub_cov = _reserved_field(report, "stub_coverage")
    except Exception:
        stub_cov = None
    if not _safe_isinstance(stub_cov, dict):
        # Gate 1 round-10 Q8 / P0-2: a missing (or malformed)
        # stub_coverage record fails closed. The real audit path
        # always writes report["stub_coverage"] (ggate.py ~640),
        # and all four dynamic checks are COMPLETED by this point,
        # so there is no legacy report shape to exempt.
        return False
    # Wave 29 (agent review 1 N11): normalize the record
    # so the .get reads below run on an exact plain dict --
    # a hostile dict subclass would crash them the same way
    # a hostile check_outcomes entry did.
    try:
        stub_cov = checks._plain_copy(stub_cov)
    except Exception:
        return False
    content_cov = stub_cov.get("content_mutation_coverage")
    metadata_cov = stub_cov.get("metadata_mutation_coverage")
    if "partial" in (content_cov, metadata_cov):
        return False
    if content_cov != "full" and metadata_cov != "full":
        return False
    # A "full" label must be corroborated by the actual stub
    # mutation markers in the probe records (Gate 1 round-8 Q8
    # / P0-1): a stub that reports zero changed files cannot
    # claim full mutation, however the stored label reads.
    if content_cov == "full" and not _stub_content_mutated(report):
        return False
    if metadata_cov == "full" and not _stub_metadata_mutated(report):
        return False
    # Wave 28 (agent review 1 N6): guarded container read,
    # mirroring _coverage_exception_evidence — probe_results may
    # be a hostile dict subclass; an unreadable container carries
    # no evidence (fail closed, False).
    try:
        probe_results = _reserved_field(report, "probe_results")
    except Exception:
        probe_results = None
    if probe_results is None:
        probe_results = {}
    if not _safe_isinstance(probe_results, dict):
        return False
    try:
        _probe_runs = list(dict.values(probe_results))
    except Exception:
        return False
    try:
        _probe_keys = list(dict.keys(probe_results))
    except Exception:
        return False
    if not _probe_runs:
        # Gate 1 round-6 Q8 / P0-3: substantive probe evidence is
        # REQUIRED for a final zero-defect determination. A report
        # claiming all six checks COMPLETED but containing neither
        # probe results nor per-test evidence is a report-evidence
        # bypass: it must not pass coverage and must not produce
        # build_kill=True. (b) Direct probe computation below only
        # runs on reports that carry probe results; a report without
        # them is incomplete coverage by definition.
        return False
    # (b) Direct probe computation: the collected test IDs across
    # valid probe runs, minus the exercised ones (PASSED, FAILED,
    # XPASS, XPASS_STRICT — ERROR is not a grading judgment, Gate
    # 1 round-5 Q2/Q3/Q7). Any unassessed test not recorded as a
    # VALID assessed exception blocks coverage. A suite with no
    # meaningfully exercised tests cannot qualify for a
    # zero-defect conclusion at all. A probe run counts here only
    # when it carries explicit valid setup, collection, and
    # grading-mode states (Gate 1 round-8 Q8 / P0-1): a status-"ok"
    # run whose collection failed, or one that omits its metadata,
    # recorded no usable grading evidence. The collected inventory
    # is the UNION of every valid probe's separately recorded
    # test_ids AND its verdict keys (Gate 1 round-8 Q8 / P0-1):
    # when a probe has any verdicts dictionary, enumerating only
    # the verdict keys drops a collected test with no recorded
    # verdict from coverage accounting. Test IDs without recorded
    # verdicts contribute to the collected inventory but NEVER to
    # the exercised set — an unrecorded verdict was not exercised.
    collected: set[str] = set()
    exercised: set[str] = set()
    any_verdicts = False
    any_valid = False
    for _key, r in zip(_probe_keys, _probe_runs):
        # Gate 1 wave 26 (R1 P1 residual): normalize the
        # run to exact plain types BEFORE any set operation
        # on its test IDs / verdict keys -- a hostile
        # str-subclass key (armed __hash__/__eq__) crashes
        # collected.update / collected.add below. A run that
        # cannot be normalized is not valid evidence (fail
        # closed).
        try:
            r = checks._plain_copy(r)
        except Exception:
            continue
        if not _probe_state_valid(r):
            continue
        # Wave 29 (agent review 2 section 7 item 3,
        # defense-in-depth): a family-keyed run whose
        # effective grading mode disagrees with its
        # probe-key family is not evidence for step (b) --
        # it counts for neither family, mirroring
        # _runs_in_families. Family-less runs keep current
        # behavior (there is no family to mismatch). Per
        # the R2 review section 4 this cannot flip a ladder
        # on its own: (b2)/(c)/(d)/(e) already exclude
        # such runs.
        _fam = _probe_family(_key)
        if _fam in ("oracle", "noop", "stub", "stub-meta",
                    "oracle-frozen"):
            _expected = {"oracle": "native", "noop": "native",
                         "stub": "native", "stub-meta": "native",
                         "oracle-frozen": "frozen"}[_fam]
            if r.get("grading_mode", r.get("mode")) != _expected:
                continue
        any_valid = True
        ids = r.get("test_ids") or []
        if isinstance(ids, list):
            collected.update(ids)
        verdicts = r.get("verdicts")
        if isinstance(verdicts, dict):
            any_verdicts = True
            for test, verdict in verdicts.items():
                # Gate 1 wave 22: same non-string skip as
                # _family_collected_judged (`verdict in (...)`
                # raises TypeError on an unhashable value; a
                # non-string test ID would break sorted()).
                if not isinstance(test, str) or not isinstance(verdict, str):
                    continue
                collected.add(test)
                if verdict in ("PASSED", "FAILED", "XPASS",
                               "XPASS_STRICT"):
                    exercised.add(test)
    # No valid probe run at all: nothing was exercised, so the
    # suite cannot qualify for a zero-defect conclusion (Gate 1
    # round-4 Q8A: a setup_failed probe_results with empty
    # test_ids is incomplete coverage).
    if not any_valid:
        return False
    if not collected:
        # Probe results are present but carry no test inventory at
        # all — no usable evidence that any test was collected.
        return False
    if any_verdicts and not exercised:
        return False
    if any_verdicts:
        for test in sorted(collected - exercised):
            if test not in exceptions:
                return False
    elif collected and not exercised:
        return False
    # (b2) Per-family unassessed tests (Gate 1 round-11 Q8 / P0-1
    # — METHOD CORRECTION #8): substantive coverage is derived
    # for EVERY collected test in EVERY required probe family
    # from the raw probe verdicts — NOT from the optional
    # unassessed_tests / unexercised_tests fields a check
    # outcome carries. Step (a) trusts those fields when
    # present; this step recomputes them, so omitting the field
    # cannot hide the gap. If the no-op or stub family never
    # meaningfully judges a test (ERROR in every run of that
    # family while another test was judged), the stored COMPLETED
    # check must not support a clean kill unless a valid,
    # applicable human coverage exception resolves it. A family
    # group with no state-valid runs is skipped here — its
    # absence is judged by the substantive-evidence step (c).
    for check, families in _check_family_groups(report).items():
        fam_collected, fam_judged = _family_collected_judged(
            report, families)
        if not fam_collected and not fam_judged:
            continue
        for test in sorted(fam_collected - fam_judged):
            if test not in exceptions:
                return False
    # (c) Per-check substantive evidence (Gate 1 round-7 Q8 / P0-1
    # — METHOD CORRECTION #4): every required COMPLETED dynamic
    # check must be backed by verdict-bearing, valid probe evidence
    # of the kind that check actually consumes. Aggregate
    # collected/exercised counts are not enough — a single oracle
    # result must not legitimize six claimed completed checks.
    if not _check_evidence_complete(report):
        return False
    # (d) No-finding consistency (Gate 1 round-8 Q8 / P0-1): a
    # COMPLETED check that recorded no findings must not be
    # contradicted by its own family's valid probe verdicts.
    if not _check_evidence_consistent(report):
        return False
    # (e) Per-family inventory consistency (Gate 1 round-9 Q8 /
    # P0-1): the tests a probe family collected must have
    # corresponding recorded verdicts in THAT family. Aggregate
    # collected/exercised counts across all families are not
    # enough — another family's verdicts must not make a missing
    # verdict in the family that collected the test disappear.
    # Within a probe record, verdicts for tests the record does
    # not list as collected are inconsistent inventory.
    if not _probe_inventories_consistent(report):
        return False
    # (f) No-op validation consistency (Gate 1 round-9 Q8 / P0-2):
    # a completed negative-controls claim must be backed by a
    # noop_validation record whose summary is Boolean True and
    # whose per-run evidence agrees with it.
    if not _noop_validation_consistent(report):
        return False
    return True
    # No valid probe run at all: nothing was exercised, so the
    # suite cannot qualify for a zero-defect conclusion (Gate 1
    # round-4 Q8A: a setup_failed probe_results with empty
    # test_ids is incomplete coverage).
    if not any_valid:
        return False
    if not collected:
        # Probe results are present but carry no test inventory at
        # all — no usable evidence that any test was collected.
        return False
    if any_verdicts and not exercised:
        return False
    if any_verdicts:
        for test in sorted(collected - exercised):
            if test not in exceptions:
                return False
    elif collected and not exercised:
        return False
    return True


def _false_positive_rates(findings: list[dict]) -> dict:
    """False-positive rates over adjudicated flags, split by
    evidence kind (Gate 1 re-run Q8 diagnostics). The COMBINED rate
    is the kill input (>50%); the dynamic/static splits are
    diagnostics only, so a large number of heuristic (static) flags
    cannot obscure the precision of the executable (dynamic) checks.
    probe_validity "static" = static flaggers; anything else
    (valid/invalid) = dynamic probe evidence. Pending findings are
    excluded from every rate.
    Wave 30 (agent review 1 N18): this helper used to read its
    findings raw (bound f.get / f[...] in _rate and in the
    dynamic/static splits), so a hostile dict-subclass finding
    crashed it whenever it was called directly -- and its second
    caller, evaluate_batch, never normalizes. Guard the helper
    itself: snapshot the container, read every field via the
    unbound base method, and reject a non-dict finding or a
    finding without a str review_disposition with ValueError
    (the corrupt-input policy)."""
    try:
        _items = list(findings)
    except Exception:
        raise ValueError("findings must be a readable list")

    def _disp(f):
        if not _safe_isinstance(f, dict):
            raise ValueError("findings must be dicts")
        try:
            disp = dict.get(f, "review_disposition")
        except Exception:
            raise ValueError("finding is not readable")
        if not _safe_isinstance(disp, str):
            raise ValueError(
                "each finding must carry a str review_disposition")
        return _safe_str(disp)

    def _validity(f):
        if not _safe_isinstance(f, dict):
            raise ValueError("findings must be dicts")
        try:
            return dict.get(f, "probe_validity")
        except Exception:
            raise ValueError("finding is not readable")

    def _rate(group: list[dict]) -> float | None:
        adjudicated = [f for f in group
                       if _disp(f) != "pending"]
        if not adjudicated:
            return None
        rejected = [f for f in adjudicated
                    if _disp(f) == "non_issue"]
        return len(rejected) / len(adjudicated)
    return {
        "combined": _rate(_items),
        "dynamic": _rate([f for f in _items
                          if _safe_str(_validity(f)) != "static"]),
        "static": _rate([f for f in _items
                         if _safe_str(_validity(f)) == "static"]),
    }


# Wave 39 (worker A, R1-F2 / R2-F1 / R8-F1 nested-value
# mutation): the sentinel for a top-level value whose
# canonical digest cannot be rendered (cyclic, unorderable
# keys, a raising __repr__, a RecursionError on a deep
# value). A value unrenderable at BOTH entry and check is
# treated as unchanged -- rendering failure is a property
# of the value, not evidence it changed (wave 38 treated
# any digest failure as "changed", which caused one
# spurious re-run on a cyclic stub_coverage: the function's
# own echo-back replaced the value object, the digests
# both failed, and the detector re-ran for nothing).
# Renderability changing one way (renderable at entry,
# unrenderable at check, or vice versa) IS a change: the
# content moved across the renderability boundary. The
# digests are taken of the _json_safe_echo form, so the
# function's own echo-back write (which stores exactly
# that form) is digest-equal at entry and at check -- a
# cyclic stub_coverage echoes to the same bounded string
# on both sides instead of failing both digests and
# forcing a spurious re-run, which is what wave 38's
# raw-value digests did.
_W39_DIGEST_UNRENDERABLE = object()


def _w39_canonical_digest(value):
    """Canonical JSON digest of ``value`` (sorted keys,
    hostile values repr'd -- the same digest wave 38 used
    for replaced values), or _W39_DIGEST_UNRENDERABLE when
    it cannot be rendered. Never raises, never consults a
    top-level key's __eq__ or __hash__: the digest is taken
    of ``_json_safe_echo(value)``, not the raw value, and
    the echo's guarded reads never consult a hostile
    __eq__ (its _plain_copy path bypasses hostile
    __len__/__iter__/items). Echoing first is load-bearing
    twice over: (1) boundedness -- a shared-DAG / too-deep /
    circular value becomes a fixed placeholder or bounded
    string without expanding, so digesting can neither hang
    nor blow up on a hostile value (a raw json.dumps would
    expand a doubling DAG); (2) the echo is exactly the
    form the function's own stub_coverage write-back
    stores, so that write-back no longer looks like a
    change -- a cyclic stub_coverage echoes to the same
    bounded string at entry and at check (R4 B3). Exact-
    plain values pass the echo through identical, so
    their digest is the plain content digest.
    Wave 40 (worker C, defect 3): this function's contract
    is unchanged -- it still returns
    _W39_DIGEST_UNRENDERABLE when the echo cannot be dumped
    (panel scripts pin that return) -- but the detector no
    longer treats sentinel==sentinel, or two equal fixed-
    placeholder digests, as unchanged: adjudicate_report
    pairs each primary digest with a _w40_canonical_digest
    taken at the same moment, and _w38_report_items_unchanged
    decides blind cases on the second digest."""
    try:
        return json.dumps(_json_safe_echo(value), sort_keys=True,
                          default=repr)
    except BaseException:
        return _W39_DIGEST_UNRENDERABLE


def _w38_probe_items_snapshot(report):
    """Top-level (key, value) pairs of ``report`` via unbound
    dict.items, or None when the container is unreadable
    (Gate 1 wave 39, worker B, R1-F1 transient
    plant-and-revert): the before/after snapshot for one
    hostile __eq__ probe. Never calls __eq__ or __hash__."""
    try:
        return list(dict.items(report))
    except BaseException:
        return None


def _w38_probe_items_changed(before, report) -> bool:
    """True when the live report's top-level items differ from
    the ``before`` snapshot taken around one __eq__ probe
    (Gate 1 wave 39, worker B, R1-F1): same length, same key
    objects in the same order, same value objects. Identity
    only, never __eq__ and never a digest -- a probe that
    plants a top-level key and a later probe that deletes it
    is caught here even though the net end-state change is
    zero, which is exactly the shape the end-state detector
    cannot see. A nested in-place mutation of a value object
    keeps both identities and is NOT caught here; that is the
    nested-value shape (worker A's defect, entry digests)."""
    if before is None:
        return False
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    if len(_now) != len(before):
        return True
    for (_bk, _bv), (_nk, _nv) in zip(before, _now):
        if _bk is not _nk or _bv is not _nv:
            return True
    return False


# Wave 39 (worker B, R1-F1 transient plant-and-revert):
# count of top-level report mutations observed DURING a
# hostile __eq__ probe inside _reserved_field. A probe that
# plants audit_crashed and a later probe that deletes it
# leaves the end state identical to the entry state, so the
# wave-38 end-state comparison never fires -- but the plant
# was present at the crash read in between, so the record
# is a computation over a moving target. Each probe is
# bracketed by identity snapshots; any change bumps this
# clock, and adjudicate_report re-runs when the clock moved
# during its attempt. Monotonic, never reset: each attempt
# records the clock at entry and compares at its detector,
# so increments from earlier attempts or from direct
# _reserved_field calls outside adjudication can never
# cause a spurious re-run.
_w38_probe_mutation_clock = 0


# Wave 41 (worker B, defect 2 -- placeholder-blind bracket
# digests): the bracket / echo-guard digest _w40_value_digest
# below is json.dumps of the echo, so for any top-level value
# whose echo is the fixed too-big / unrenderable placeholder
# it is content-independent at both ends, while the never-blind
# _w40_canonical_digest is consulted only at the entry check,
# which a transient (or a pair-stage) mutation never reaches
# in a changed state. The placeholder cases now digest via
# _w41_placeholder_digest: the never-blind content hash,
# cached per object behind a cheap fingerprint so the brackets
# (which run per probe) do not pay a full content-hash walk
# on every probe. A naive pairing would make a 1M-node
# adjudication cost ~4 s per bracket instead of ~9 s total
# (wave-40 panel R1 digest-timing); the fingerprint keeps it
# bounded: it is a bounded walk (8192 nodes) that covers
# small subtrees in full and renders flat scalar sequences /
# scalar maps exactly through the C encoder, so the only
# shapes it cannot see are mutations past the budget deep
# inside a huge container-of-containers -- and a persistent
# one of those is still caught by the entry check's full
# canonical digest. The cache holds at most 8 entries and
# verifies (identity, fingerprint) on every hit, so a freed
# object's id can never serve a stale digest.
_W41_PLACEHOLDER_CACHE_MAX = 8
_W41_FINGERPRINT_MAX_NODES = 8192
_w41_placeholder_cache = {}


def _w41_flat_scalar_items(items):
    """True when every item of ``items`` (a plain list) is an
    exact plain scalar (exact str / int / float / bool, or
    None). Exact types only: a str subclass could carry a
    hostile __str__ / __hash__, and this check must never
    consult one."""
    for _x in items:
        if _x is None:
            continue
        if type(_x) not in (str, int, float, bool):
            return False
    return True


def _w41_placeholder_fingerprint(value: object):
    """Cheap content fingerprint of a value whose echo is a
    fixed placeholder (wave 41, defect 2): a bounded sha256
    walk of the ORIGINAL value. Same discipline as
    _w40_content_hash -- distinct nodes fed once and
    referenced after (a doubling DAG costs linear time),
    depth capped at 50, unbound C accessors only, never a
    hostile __eq__ / __hash__ / __len__ / __iter__. Two
    exact fast paths keep huge flat shapes fully covered
    instead of budget-truncated: a long list / tuple / set
    of exact plain scalars renders through the C encoder,
    and a large dict of exact plain scalar keys and values
    renders as type-tagged triples sorted by (type, repr).
    Returns the hex digest, or None on any failure (the
    caller then digests without caching)."""
    _h = hashlib.sha256()
    _active: dict = {}
    _seen: dict = {}
    _count = {"n": 0}

    def _feed(v: object, depth: int) -> None:
        _count["n"] += 1
        if _count["n"] > _W41_FINGERPRINT_MAX_NODES:
            _h.update(b"\x00nodes")
            return
        if depth > _W40_DIGEST_MAX_DEPTH:
            _h.update(b"\x00depth")
            return
        if v is None:
            _h.update(b"\x00none")
            return
        if type(v) is bool:
            _h.update(b"\x00bool1" if v else b"\x00bool0")
            return
        if type(v) is int:
            try:
                _h.update(b"\x00int" + repr(v).encode("utf-8"))
            except BaseException:
                _h.update(b"\x00int?")
            return
        if type(v) is float:
            try:
                _h.update(b"\x00float" + repr(v).encode("utf-8"))
            except BaseException:
                _h.update(b"\x00float?")
            return
        if _safe_isinstance(v, str):
            try:
                _s = str.__str__(v)
            except BaseException:
                _h.update(b"\x00str?")
                return
            _h.update(b"\x00str" + str(len(_s)).encode("utf-8") + b":")
            for _i in range(0, len(_s), 65536):
                _count["n"] += 1
                if _count["n"] > _W41_FINGERPRINT_MAX_NODES:
                    _h.update(b"\x00nodes")
                    return
                try:
                    _h.update(_s[_i:_i + 65536].encode(
                        "utf-8", "surrogatepass"))
                except BaseException:
                    _h.update(_s[_i:_i + 65536].encode(
                        "utf-8", "replace"))
            return
        if _safe_isinstance(v, (dict, list, tuple, set, frozenset)):
            _i = id(v)
            if _i in _active:
                _h.update(b"\x00cycle" +
                          str(_active[_i]).encode("utf-8"))
                return
            if _i in _seen:
                _h.update(b"\x00ref" + str(_seen[_i]).encode("utf-8"))
                return
            _idx = len(_seen)
            _seen[_i] = _idx
            _active[_i] = _idx
            try:
                if _safe_isinstance(v, dict):
                    try:
                        _n = dict.__len__(v)
                    except BaseException:
                        _n = -1
                    _h.update(b"\x00dict" + str(_n).encode("utf-8"))
                    try:
                        _items = list(dict.items(v))
                    except BaseException:
                        _h.update(b"\x00unreadable")
                        return
                    _flat = True
                    for _k, _val in _items:
                        if not ((_k is None or type(_k) is str or
                                 type(_k) is int or type(_k) is float or
                                 type(_k) is bool) and
                                (_val is None or type(_val) is str or
                                 type(_val) is int or
                                 type(_val) is float or
                                 type(_val) is bool)):
                            _flat = False
                            break
                    if _n > 64 and _flat:
                        try:
                            try:
                                # Dict keys are pairwise unequal,
                                # so tuple comparison decides on the
                                # key alone (C-level for exact str /
                                # int keys) and never compares values.
                                _ordered = sorted(_items)
                            except BaseException:
                                # Mixed-type keys: sort type-tagged
                                # triples instead (slower, exact).
                                _ordered = [[type(_k).__name__, _k, _val]
                                            for _k, _val in _items]
                                _ordered.sort(
                                    key=lambda _t: (_t[0], repr(_t[1])))
                            _h.update(json.dumps(_ordered).encode(
                                "utf-8"))
                        except BaseException:
                            _h.update(b"\x00flat?")
                        return
                    _items.sort(
                        key=lambda _kv: _w40_key_sort_token(_kv[0]))
                    for _k, _val in _items:
                        _h.update(b"\x00key")
                        _feed(_k, depth + 1)
                        _feed(_val, depth + 1)
                elif _safe_isinstance(v, (list, tuple)):
                    _tag = b"\x00tuple" if _safe_isinstance(v, tuple) \
                        else b"\x00list"
                    try:
                        if _safe_isinstance(v, tuple):
                            _n = tuple.__len__(v)
                        else:
                            _n = list.__len__(v)
                    except BaseException:
                        _n = -1
                    _h.update(_tag + str(_n).encode("utf-8"))
                    try:
                        # One fused pass: materialize through the
                        # unbound accessor AND verify every element
                        # is an exact plain scalar. A separate
                        # materialize-then-scan pass costs the same
                        # loop twice (~20 ms at 100k elements).
                        _plain = []
                        _flat = True
                        if _safe_isinstance(v, tuple):
                            for _j in range(_n):
                                _x = tuple.__getitem__(v, _j)
                                if not (_x is None or type(_x) is str or
                                        type(_x) is int or
                                        type(_x) is float or
                                        type(_x) is bool):
                                    _flat = False
                                    break
                                _plain.append(_x)
                        else:
                            for _j in range(_n):
                                _x = list.__getitem__(v, _j)
                                if not (_x is None or type(_x) is str or
                                        type(_x) is int or
                                        type(_x) is float or
                                        type(_x) is bool):
                                    _flat = False
                                    break
                                _plain.append(_x)
                    except BaseException:
                        try:
                            _plain = list(v)
                            _flat = _w41_flat_scalar_items(_plain)
                        except BaseException:
                            _h.update(b"\x00unreadable")
                            return
                    if not _flat:
                        # The fused pass stopped at the first
                        # non-scalar element, so _plain is only a
                        # prefix: rematerialize the whole sequence
                        # before the budgeted walk below.
                        try:
                            if _safe_isinstance(v, tuple):
                                _plain = [tuple.__getitem__(v, _j)
                                          for _j in range(_n)]
                            else:
                                _plain = [list.__getitem__(v, _j)
                                          for _j in range(_n)]
                        except BaseException:
                            try:
                                _plain = list(v)
                            except BaseException:
                                _h.update(b"\x00unreadable")
                                return
                    if _n > 64 and _flat:
                        try:
                            _h.update(json.dumps(_plain).encode(
                                "utf-8"))
                        except BaseException:
                            _h.update(b"\x00flat?")
                        return
                    for _x in _plain:
                        _feed(_x, depth + 1)
                else:  # set / frozenset
                    _tag = b"\x00frozenset" if \
                        _safe_isinstance(v, frozenset) else b"\x00set"
                    try:
                        if type(v) is set:
                            _plain = list(set.__iter__(v))
                        elif type(v) is frozenset:
                            _plain = list(frozenset.__iter__(v))
                        else:
                            _plain = list(v)
                    except BaseException:
                        _h.update(b"\x00unreadable")
                        return
                    _h.update(_tag + str(len(_plain)).encode("utf-8"))
                    if len(_plain) > 64 and \
                            _w41_flat_scalar_items(_plain):
                        try:
                            _plain.sort(
                                key=lambda _x: (type(_x).__name__,
                                                repr(_x)))
                            _h.update(json.dumps(_plain).encode(
                                "utf-8"))
                        except BaseException:
                            _h.update(b"\x00flat?")
                        return
                    _plain.sort(key=_w40_key_sort_token)
                    for _x in _plain:
                        _feed(_x, depth + 1)
            finally:
                del _active[_i]
            return
        try:
            _r = _w40_bounded_repr(v)
        except BaseException:
            _r = ""
        _h.update(b"\x00obj" + type(v).__name__.encode(
            "utf-8", "replace") + b":" + _r.encode("utf-8", "replace"))

    try:
        _feed(value, 0)
        return _h.hexdigest()
    except BaseException:
        return None


def _w41_placeholder_digest(value: object) -> str:
    """Never-blind digest of a value whose echo is a fixed
    placeholder (wave 41, defect 2): the _w40_canonical_digest
    content hash, cached per object behind the cheap
    fingerprint above. A cache hit requires the same object
    (identity) and the same fingerprint; any fingerprint
    change recomputes the full content hash. Total: never
    raises (falls back to the tolerant dumps on any failure
    of the canonical digest itself)."""
    _fp = None
    try:
        _fp = _w41_placeholder_fingerprint(value)
    except BaseException:
        _fp = None
    if _fp is not None:
        try:
            _entry = _w41_placeholder_cache.get(id(value))
        except BaseException:
            _entry = None
        if _entry is not None:
            _cached_value, _cached_fp, _cached_digest = _entry
            if _cached_value is value and _cached_fp == _fp:
                return _cached_digest
    try:
        _digest = _w40_canonical_digest(value)
    except BaseException:
        try:
            _digest = _W40_CANON_DIGEST_PREFIX + \
                _w40_tolerant_dumps(value)
        except BaseException:
            _digest = _W40_CANON_DIGEST_PREFIX + '"<w41-error>"'
    if _fp is not None:
        try:
            if len(_w41_placeholder_cache) >= \
                    _W41_PLACEHOLDER_CACHE_MAX:
                _w41_placeholder_cache.clear()
            _w41_placeholder_cache[id(value)] = (value, _fp, _digest)
        except BaseException:
            pass
    return _digest


def _w40_value_digest(value):
    """Mixed-key-safe canonical digest of ``value`` (Gate 1
    wave 40, worker A, nested transient plant-and-revert):
    the same echo-first digest as _w39_canonical_digest, so
    it never raises, never consults a hostile ``__eq__`` or
    ``__hash__``, and never expands a shared-DAG / too-deep /
    circular value past the echo's bounded placeholder --
    plus a fallback for values the sorted dump cannot render.
    ``json.dumps(sort_keys=True)`` raises TypeError on mixed
    int/str dict keys, which is exactly the hole that made
    _w39_canonical_digest return _W39_DIGEST_UNRENDERABLE
    for such values (wave-39 R1-F1); the fallback dump
    without sort_keys renders them in insertion order, which
    is deterministic for the SAME object compared before and
    after one probe (or across one echo phase) and still
    changes on any content mutation -- a delete-and-reinsert
    changes insertion order too, so it is caught as well.
    Any value neither dump can render returns the same
    _W39_DIGEST_UNRENDERABLE sentinel (unrenderable at both
    ends counts as unchanged, as in
    _w38_report_items_unchanged).
    Wave 41 (worker B, defect 2 -- placeholder-blind bracket
    digests): when the echo IS a fixed placeholder string
    (too-big / unrenderable), the JSON of that constant is
    identical for every value of the shape, so the old code
    was blind to any nested mutation inside such a value at
    the probe brackets and the echo guard. Those cases now
    digest via _w41_placeholder_digest, the never-blind
    content hash (cached per object behind a cheap
    fingerprint); every other value keeps exactly the old
    rendering, so non-placeholder behavior is unchanged."""
    try:
        _echoed = _json_safe_echo(value)
    except BaseException:
        return _W39_DIGEST_UNRENDERABLE
    if _echoed is _JSON_SAFE_TOO_BIG_PLACEHOLDER or \
            _echoed is _JSON_SAFE_UNRENDERABLE_PLACEHOLDER:
        return _w41_placeholder_digest(value)
    try:
        return json.dumps(_echoed, sort_keys=True, default=repr)
    except BaseException:
        pass
    try:
        return json.dumps(_echoed, default=repr)
    except BaseException:
        return _W39_DIGEST_UNRENDERABLE


def _w40_report_value_digests(report):
    """Snapshot [(key object, nested digest)] of every
    top-level value of ``report`` (Gate 1 wave 40, worker A):
    the before/after snapshot for one hostile ``__eq__``
    probe (in _w38_probe_checked) and for one echo phase
    (in adjudicate_report). Taken via unbound dict.items:
    no key is ever re-hashed and no ``__eq__`` is ever
    consulted. None when the container is unreadable."""
    try:
        _items = list(dict.items(report))
    except BaseException:
        return None
    try:
        return [(_k, _w40_value_digest(_v)) for _k, _v in _items]
    except BaseException:
        return None


def _w40_report_values_changed(before, report) -> bool:
    """True when any top-level value's nested content differs
    from the ``before`` snapshot taken around one ``__eq__``
    probe or one echo phase (Gate 1 wave 40, worker A):
    same length, same key objects in the same order, same
    nested digest per value. A nested in-place mutation (a
    verdict flipped inside probe_results, a disposition
    flipped inside findings, a run deleted from
    probe_results) changes the digest even though the value
    object identity is unchanged -- the exact shape the
    wave-39 top-level identity snapshot cannot see. A value
    unrenderable at both ends counts as unchanged;
    renderability changing one way is a change (same rule
    as _w38_report_items_unchanged). ``before`` None (entry
    snapshot unreadable) is unchanged."""
    if before is None:
        return False
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    if len(_now) != len(before):
        return True
    for (_bk, _bd), (_nk, _nv) in zip(before, _now):
        if _bk is not _nk:
            return True
        _nd = _w40_value_digest(_nv)
        if _bd is _W39_DIGEST_UNRENDERABLE or \
                _nd is _W39_DIGEST_UNRENDERABLE:
            if _bd is _nd:
                continue
            return True
        if _bd != _nd:
            return True
    return False


def _w38_probe_checked(key, name, report):
    """One hostile ``key == name`` probe with a mutation watch
    (Gate 1 wave 39, worker B, R1-F1): snapshot the report's
    top-level items, run the probe exactly once, snapshot
    again, and bump _w38_probe_mutation_clock when the probe
    changed the items. The probe's answer and any raise pass
    through unchanged -- this wrapper adds no __eq__ call of
    its own, so the pinned probe counts (D3b 28, D3-a 3,
    D3-c 27, cap 104) do not move.
    Wave 40 (worker A, nested transient plant-and-revert):
    the bracket also digests every top-level value's NESTED
    content before and after the probe
    (_w40_report_value_digests /
    _w40_report_values_changed). The wave-39 identity-only
    bracket was blind to a probe that flips a nested verdict
    and a later probe that flips it back: entry digests see
    entry == check and the clock sees no top-level change,
    yet a consequence read between the two probes computed
    over the planted value. A nested change during ANY probe
    bumps the same clock, so the attempt's detector discards
    the record and re-runs on the settled report -- the
    mutating calls are spent by then, so the re-run agrees
    with adj2. The digests never consult a hostile __eq__,
    so the pinned counts still do not move; a pure-counting
    key changes no digest and never bumps the clock."""
    global _w38_probe_mutation_clock
    _before = _w38_probe_items_snapshot(report)
    _w40_before = _w40_report_value_digests(report)
    _hit = (key == name)
    if _w38_probe_items_changed(_before, report) or \
            _w40_report_values_changed(_w40_before, report):
        _w38_probe_mutation_clock += 1
    return _hit


def _w40_store_items_changed(before, report, key, value) -> bool:
    """True when a plain-key store changed the report's top-level
    items beyond the store's own intended effect (Gate 1 wave
    40, worker B, R2-F3 plain-key store consults): the
    store-consult twin of _w38_probe_items_changed. A dict
    store with a plain str key consults a hostile STORED key's
    __eq__ on hash collision, exactly as a probe does -- and
    the wave-39 clock brackets only probes, so a plant/revert
    pair delivered through stores evaded it entirely. The
    intended effect is exactly one of: the value at the
    already-present key replaced by ``value`` (the stored key
    object is kept by the dict, so the key object is unchanged
    and only that position's value may differ), or the key
    absent and ``(key, value)`` appended at the end. Anything
    else -- another key added, removed, or reordered, another
    value replaced, the intended position's value replaced by
    anything but ``value`` -- is a hostile side effect. Identity
    only, never __eq__ or __hash__, so a hostile key cannot lie
    to it or advance its counter; a counting __eq__ that only
    counts leaves every identity in place and never fires."""
    if before is None:
        return False
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    if len(_now) == len(before):
        _diffs = 0
        for (_bk, _bv), (_nk, _nv) in zip(before, _now):
            if _bk is not _nk:
                return True
            if _bv is not _nv:
                _diffs += 1
                if _diffs > 1 or _nv is not value:
                    return True
        return False
    if len(_now) == len(before) + 1:
        for (_bk, _bv), (_nk, _nv) in zip(before, _now):
            if _bk is not _nk or _bv is not _nv:
                return True
        _lk, _lv = _now[-1]
        return not (_lk is key and _lv is value)
    return True


def _w40_store_values_changed(before, report, value, value_digest) -> bool:
    """True when a plain-key store changed any top-level value's
    NESTED content beyond the store's own intended effect (Gate 1
    wave 41, worker A, R1-F4 / R2-F1 store-delivered nested
    transient): the nested-digest twin of
    _w40_store_items_changed. ``before`` is the
    _w40_report_value_digests snapshot taken before the store
    and ``value_digest`` the _w40_value_digest of the value being
    stored, taken before the store (the store consults a hostile
    stored key's __eq__, which may mutate the stored value itself
    as well as any other value). The intended effect is exactly
    one position's value replaced by ``value`` (its digest must
    equal ``value_digest`` -- the stored value was not itself
    mutated during the store), or the key absent and ``(key,
    value)`` appended at the end; every other position must keep
    its key object and its nested digest. The intended position
    is found by value identity (``is value``), never by __eq__:
    the store keeps the stored key object, so a hostile stored
    key is never the position's key object. Digest comparison
    uses the same sentinel rule as _w40_report_values_changed
    (unrenderable at one end only is a change). Identity only,
    never __eq__ or __hash__. It shares the probe brackets'
    digest family, so a nested mutation inside a value whose
    echo is the fixed too-big placeholder stays invisible here
    exactly as there (wave-40 R1-F1/F5, a separate defect)."""
    if before is None:
        return False
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    if len(_now) < len(before) or len(_now) > len(before) + 1:
        return True

    def _same(_a, _b):
        if _a is _b:
            return True
        if _a is _W39_DIGEST_UNRENDERABLE or \
                _b is _W39_DIGEST_UNRENDERABLE:
            return False
        return _a == _b

    for (_bk, _bd), (_nk, _nv) in zip(before, _now):
        if _bk is not _nk:
            return True
        _nd = _w40_value_digest(_nv)
        if _nv is value:
            # Intended store position (or an alias of the stored
            # value): its content must be exactly what was about
            # to be stored.
            if not _same(value_digest, _nd):
                return True
        elif not _same(_bd, _nd):
            return True
    if len(_now) == len(before) + 1:
        _lk, _lv = _now[-1]
        if _lv is not value:
            return True
        if not _same(value_digest, _w40_value_digest(_lv)):
            return True
    return False


def _w40_store_checked(report, key, value):
    """One plain-key store with a mutation watch (Gate 1 wave
    40, worker B, R2-F3): snapshot the report's top-level
    items, run the single store exactly as written, snapshot
    again, and bump _w38_probe_mutation_clock when the store
    changed anything beyond its own intended effect. The
    store's exception (if any) propagates unchanged after the
    comparison, so every call site's handling is preserved; a
    mutation observed before the raise still bumps the clock.
    This wrapper adds no __eq__ call of its own, so the pinned
    probe counts (D3b 28, D3-a 3, D3-c 27, cap 104) do not move.
    Wave 41 (worker A, R1-F4 / R2-F1): the watch also digests
    every top-level value's NESTED content before and after
    the store (_w40_report_value_digests /
    _w40_store_values_changed), not just top-level identities
    -- a nested in-place mutation of a value object during the
    store (same top-level identities) now bumps the same clock,
    so the attempt's detector discards the record and re-runs
    on the settled report, exactly as for a probe-delivered
    transient. The store's own intended replacement is
    allowed: only the stored position may change digest, and
    only to the digest of the value as it was before the
    store."""
    global _w38_probe_mutation_clock
    _before = _w38_probe_items_snapshot(report)
    _w40_before = _w40_report_value_digests(report)
    try:
        _w40_value_digest_before = _w40_value_digest(value)
    except BaseException:
        _w40_value_digest_before = _W39_DIGEST_UNRENDERABLE
    try:
        report[key] = value
    finally:
        if _w40_store_items_changed(_before, report, key, value) or \
                _w40_store_values_changed(_w40_before, report, value,
                                          _w40_value_digest_before):
            _w38_probe_mutation_clock += 1


def _w40_promotion_checked(items, base, candidate, record,
                           decisions, live_report):
    """One _promotion_preserves_adjudication call with a
    live-report mutation watch (Gate 1 wave 40, worker B,
    R2-F3 echo phase): snapshot the LIVE report's top-level
    items, run the consequence check, snapshot again, and bump
    _w38_probe_mutation_clock when the check changed them. The
    check's nested adjudication operates on a hypothetical
    built from the echo's snapshot items, but the hostile keys
    it consults are the live report's own key objects, so a
    plant/revert fired inside the check mutates the LIVE report
    while the nested call's own probe brackets watch only the
    hypothetical -- the clock never moves, the detector has
    already passed, and the record stored before the echo
    disagrees with what re-adjudication sees. The check's
    answer and raises pass through unchanged. Legitimate nested
    work never touches the live report's top level (it writes
    the hypothetical and, through shared finding dicts, nested
    content only), so this never fires spuriously. The bump
    feeds the post-echo check at the end of adjudicate_report,
    which re-runs on the settled report."""
    global _w38_probe_mutation_clock
    _before = _w38_probe_items_snapshot(live_report)
    try:
        return _promotion_preserves_adjudication(
            items, base, candidate, record, decisions)
    finally:
        if _w38_probe_items_changed(_before, live_report):
            _w38_probe_mutation_clock += 1


def _w38_report_items_unchanged(before, report) -> bool:
    """True when the live report's top-level items are observably
    the same as the entry snapshot ``before`` (Gate 1 wave 38,
    worker B, R1-F1 D3-mutating-b; fixed Gate 1 wave 39,
    worker A, R1-F2 / R2-F1 / R8-F1 nested-value mutation):
    the mutation detector for adjudicate_report. ``before``
    is a list of (key, entry-digest) pairs taken at entry,
    before any read consults a hostile __eq__. Comparison
    is by key identity per position (same key objects, same
    order) plus a FRESH canonical digest of each live value
    against its ENTRY digest -- it never calls __eq__ or
    __hash__, so a hostile key cannot lie to it or advance
    its counter. Wave 38 compared by value identity first
    and only digested when the object differed, so an
    in-place NESTED mutation (same value object, changed
    nested content -- a verdict flipped inside
    probe_results, a disposition flipped inside findings,
    an entry appended to the findings list, a stub_coverage
    field flipped) left ``_bv is _nv`` and both digests
    were taken of the same already-mutated object: the
    detector returned True for any nested in-place
    mutation. Entry digests close that: the digest is
    frozen before the mutation can land. This function's
    own writes (findings normalization, assessed_exceptions
    store, stub_coverage echo-back) replace a value with a
    content-equal one, so their digests still match and
    only a hostile mutation changes the digest. EXCEPTION,
    by design: the decisions loop (pass 2) writes
    dispositions into the findings dicts in place, so an
    adjudication that applies a decision changes the
    findings digest and re-runs once, settling on attempt
    2 (the re-application is idempotent -- it writes the
    same dispositions again). A key object that differs is
    always a change: nothing in adjudicate_report replaces
    a top-level key before the record is built. Wave 40
    (worker C, defect 3): a value unrenderable at both
    entry and check, or digesting to the same fixed
    placeholder string at both ends, NO LONGER counts as
    unchanged by itself -- the wave-39 carve-out made a
    nested mutation inside such a value invisible. Those
    cases are decided on the never-blind content digests
    stored alongside the primaries in ``before`` (a
    (key, primary, content) triple; a legacy (key, primary)
    pair keeps the old unchanged verdict). Renderability
    changing one way is a change. The one remaining
    carve-out is the function's own stub_coverage echo-back:
    it stores the placeholder constant itself before this
    check, so a live value that IS that constant under the
    exact plain "stub_coverage" key counts as unchanged (a
    hostile equal-content copy is a different object and is
    still caught, as is a placeholder planted under any
    other key). ``before`` None (entry snapshot unreadable)
    is unchanged -- the findings read below raises before
    the comparison is ever reached."""
    if before is None:
        return True
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    if len(_now) != len(before):
        return False
    for _entry, (_nk, _nv) in zip(before, _now):
        if len(_entry) == 3:
            _bk, _bd, _bd40 = _entry
        else:  # legacy (key, digest) pair: no content digest
            _bk, _bd = _entry
            _bd40 = None
        if _bk is not _nk:
            return False
        _nd = _w39_canonical_digest(_nv)
        if _bd is _W39_DIGEST_UNRENDERABLE or \
                _nd is _W39_DIGEST_UNRENDERABLE:
            if _bd is _nd:
                # Both ends unrenderable: decide on the
                # never-blind content digests (entry vs
                # fresh); a legacy pair with no content
                # digest keeps the old unchanged verdict.
                if _bd40 is None:
                    continue
                if _bd40 == _w40_canonical_digest(_nv):
                    continue
                return False
            return False
        if _bd != _nd:
            return False
        if _bd in _W40_PLACEHOLDER_DIGESTS:
            # Both digests are the JSON of one fixed
            # placeholder string, so they agree for every
            # value of the shape: decide on the content
            # digests instead.
            if _bd40 is None:
                continue
            if (_nv is _JSON_SAFE_TOO_BIG_PLACEHOLDER or
                    _nv is _JSON_SAFE_UNRENDERABLE_PLACEHOLDER) and \
                    type(_bk) is str and _bk == "stub_coverage":
                continue
            if _bd40 == _w40_canonical_digest(_nv):
                continue
            return False
    return True


def _w40_restore_dispositions(snapshot, missing) -> None:
    """Restore each finding's five pass-2 fields to the values in
    ``snapshot`` (Gate 1 wave 40, worker E, R3-F4 detector-cap
    leak): the same loop adjudicate_report's pass-2 guard runs in
    its except, factored out so the cap path can reuse it. Best
    effort per field, never raises: a finding that refuses a
    write is left as-is rather than masking the ValueError that
    is already propagating."""
    for _w40_f, _w40_saved in snapshot:
        for _w40_key, _w40_val in _w40_saved.items():
            try:
                if _w40_val is missing:
                    del _w40_f[_w40_key]
                else:
                    _w40_f[_w40_key] = _w40_val
            except Exception:
                pass


def _w40_restore_top_level(report, entry_items) -> None:
    """Restore the report's top-level keys/values to the entry
    snapshot ``entry_items`` (Gate 1 wave 40, worker E, R3-F4
    detector-cap leak): drop every key that was not present at
    entry (a hostile ``__eq__`` plants one on every read, e.g.
    the cap shape's ``planted_N`` keys), re-add every entry key
    that went missing, and restore any entry value the attempt
    replaced (``assessed_exceptions`` store, ``stub_coverage``
    echo-back, ``findings`` normalization). Comparison is by
    key identity only, and every read/write goes through the
    unbound base methods, so no hostile ``__eq__`` is ever
    consulted and the pinned probe counts (cap 104) do not
    move. Best effort per key, never raises: a key whose
    ``__hash__`` refuses a second call is left as-is rather
    than masking the ValueError that is already propagating.
    ``entry_items`` None (entry snapshot unreadable) restores
    nothing -- the findings read below raises before the cap
    check is ever reached, so this path is unreachable in
    practice."""
    if not entry_items:
        return
    try:
        _w40_current = list(dict.keys(report))
    except BaseException:
        return
    for _w40_key in _w40_current:
        _w40_found = False
        for _w40_ek, _w40_ev in entry_items:
            if _w40_key is _w40_ek:
                _w40_found = True
                break
        if not _w40_found:
            try:
                dict.__delitem__(report, _w40_key)
            except BaseException:
                pass
    try:
        _w40_now = list(dict.keys(report))
    except BaseException:
        return
    for _w40_ek, _w40_ev in entry_items:
        _w40_present = False
        _w40_cur = None
        for _w40_key in _w40_now:
            if _w40_key is _w40_ek:
                _w40_present = True
                try:
                    _w40_cur = dict.__getitem__(report, _w40_key)
                except BaseException:
                    _w40_cur = None
                break
        if not _w40_present:
            try:
                dict.__setitem__(report, _w40_ek, _w40_ev)
            except BaseException:
                pass
        elif _w40_cur is not _w40_ev:
            try:
                dict.__setitem__(report, _w40_ek, _w40_ev)
            except BaseException:
                pass


def _w41_plain_deepcopy(value: object) -> object:
    """Plain deep copy of ``value`` (Gate 1 wave 41, worker C,
    defect 3): checks._plain_copy, or None when the value is
    unrepresentable / circular / over budget -- the restore then
    keeps the old top-level-only behavior for that value. Never
    raises, and consults no hostile __eq__ (plain copy reads via
    guarded accessors only)."""
    try:
        return checks._plain_copy(value)
    except BaseException:
        return None


_W41_MISSING = object()


def _w41_seq_get(seq: object, index: int) -> object:
    """One sequence element via the unbound base getter when the
    sequence is an exact list/tuple, else a guarded plain read."""
    if type(seq) is list:
        return list.__getitem__(seq, index)
    if type(seq) is tuple:
        return tuple.__getitem__(seq, index)
    return seq[index]


def _w41_restore_value_in_place(live: object, snap: object) -> bool:
    """Restore ``live``'s nested content to ``snap`` (a plain deep
    copy taken at attempt entry) IN PLACE, preserving object
    identity -- the wave-40 cap tests pin identity for the
    restored top-level values, so the restore must never swap in
    the copy itself. Returns True when the restore landed in
    place (or the two are already the same object); False when
    the shapes do not line up and the caller must install the
    snapshot value itself. Never raises, never consults a
    hostile __eq__: dict keys match by their plain form
    (checks._plain_key) and every read/write goes through the
    unbound base methods."""
    try:
        if live is snap:
            return True
        if type(snap) is dict and _safe_isinstance(live, dict):
            _w41_restore_dict(live, snap)
            return True
        if _safe_isinstance(snap, (list, tuple)) and \
                _safe_isinstance(live, (list, tuple)):
            _w41_restore_sequence(live, snap)
            return True
        return False
    except BaseException:
        return False


def _w41_restore_dict(live: dict, snap: dict) -> None:
    """Restore ``live`` dict's nested content to ``snap`` in
    place: drop keys planted mid-attempt (no snapshot entry under
    their plain form, or a plain-form duplicate of an earlier
    live key), then restore every snapshot entry -- recursing
    into matching containers, installing the snapshot value
    where the shapes do not line up. Never raises; live keys
    are matched by plain form only, so a hostile key's __eq__
    is never consulted."""
    try:
        _live_items = list(dict.items(live))
    except BaseException:
        return
    _index: dict = {}
    for _lk, _lv in _live_items:
        try:
            _pk = checks._plain_key(_lk)
        except BaseException:
            _pk = _W41_MISSING
        if _pk is _W41_MISSING or _pk in _index or \
                dict.get(snap, _pk, _W41_MISSING) is _W41_MISSING:
            try:
                dict.__delitem__(live, _lk)
            except BaseException:
                pass
        else:
            _index[_pk] = (_lk, _lv)
    for _sk, _sv in list(dict.items(snap)):
        try:
            _hit = _index.get(_sk)
        except BaseException:
            _hit = None
        if _hit is None:
            try:
                dict.__setitem__(live, _sk, _sv)
            except BaseException:
                pass
        else:
            try:
                if not _w41_restore_value_in_place(_hit[1], _sv):
                    dict.__setitem__(live, _hit[0], _sv)
            except BaseException:
                pass


def _w41_restore_sequence(live, snap) -> None:
    """Restore ``live`` list/tuple's nested content to ``snap``
    in place: a list is truncated / extended to the snapshot
    length (popped elements come back as snapshot copies, extra
    elements go), then each overlapping element is restored in
    place; a tuple's elements are restored in place where they
    line up (a tuple cannot gain or lose elements). Never
    raises."""
    try:
        _n_live = len(live)
        _n_snap = len(snap)
    except BaseException:
        return
    if type(live) is list:
        try:
            if _n_live > _n_snap:
                list.__delitem__(live, slice(_n_snap, _n_live))
            elif _n_live < _n_snap:
                for _i in range(_n_live, _n_snap):
                    list.append(live, _w41_seq_get(snap, _i))
        except BaseException:
            pass
        try:
            _n_live = len(live)
        except BaseException:
            return
    for _i in range(min(_n_live, _n_snap)):
        try:
            _lv = _w41_seq_get(live, _i)
            _sv = _w41_seq_get(snap, _i)
        except BaseException:
            continue
        try:
            if not _w41_restore_value_in_place(_lv, _sv):
                if type(live) is list:
                    list.__setitem__(live, _i, _sv)
        except BaseException:
            pass


def _w41_restore_nested(report, deep) -> None:
    """Restore every entry value's nested content from ``deep``
    (the per-value plain deep copies frozen at attempt entry) in
    place, after the disposition and top-level arms have run:
    the top-level arm re-installs any entry value object the
    attempt replaced, so the live value under each entry key is
    the entry object again, and this arm repairs what the
    attempt mutated INSIDE it -- findings-list membership and
    finding fields, stub_coverage and assessed_exceptions
    content, probe verdicts. A value with no snapshot (None:
    unrepresentable / circular / over the 100k-node budget at
    entry) keeps the old behavior. Never raises."""
    if not deep:
        return
    try:
        _live_items = list(dict.items(report))
    except BaseException:
        return
    for _dk, _dsnap in deep:
        if _dsnap is None:
            continue
        _live = _W41_MISSING
        for _lk, _lv in _live_items:
            if _lk is _dk:
                _live = _lv
                break
        if _live is _W41_MISSING:
            continue
        if _live is _dsnap:
            continue
        try:
            if not _w41_restore_value_in_place(_live, _dsnap):
                dict.__setitem__(report, _dk, _dsnap)
        except BaseException:
            pass


def _w40_restore_attempt(report, entry_items, snapshot, missing,
                         deep=None) -> None:
    """Restore one adjudicate_report attempt's entry state
    (Gate 1 wave 40, worker E, R3-F4 detector-cap leak):
    finding dispositions first, then the top-level key set
    and values. Never raises: both arms are best effort, so a
    restore failure degrades to a partial restore instead of
    masking the rejection that is already propagating.
    Wave 41 (worker C, defect 3): a third arm restores nested
    content in place from ``deep`` -- the plain deep copies
    frozen at attempt entry -- so an in-place nested mutation
    (a popped finding, a rewritten stub label / exception
    reason / evidence_id / check) does not survive the cap
    raise the way the top-level identity arm let it. ``deep``
    None (an older caller) restores exactly as wave 40 did."""
    try:
        _w40_restore_dispositions(snapshot, missing)
    except BaseException:
        pass
    try:
        _w40_restore_top_level(report, entry_items)
    except BaseException:
        pass
    try:
        _w41_restore_nested(report, deep)
    except BaseException:
        pass


# Wave 41 (worker E, R3-F6 detector retry laundering): the
# consequence fields whose nested content a retry must never
# accept rewritten. probe_results carries the probe verdicts
# themselves (the evidence); assessed_exceptions carries the
# coverage exceptions the verdict is computed over. The
# function never writes probe_results before the detector,
# and writes assessed_exceptions only through the caller's
# own coverage_exceptions store (which records an override
# digest, see below) -- so any other change to either field
# between the outermost entry and a retry is a hostile
# rewrite, not this function's own work. Deliberately NOT
# in this set: stub_coverage (the function itself rewrites
# it through the echo-back, and the label flip there is the
# panel-acknowledged fixture-dependent leg with a working
# corroboration backstop -- F6 rests on the verdict leg)
# and findings (pass 2 legitimately writes the five
# disposition fields into the finding dicts in place, and
# normalization rewrites them content-equally; a findings
# evidence_id/check rewrite on the retry path is the F5
# family, owned on the cap path by worker C).
_W41_FAIL_CLOSED_FIELDS = frozenset({
    "probe_results", "assessed_exceptions",
})


def _w41_orig_consequence(entry_digests):
    """Freeze the outermost attempt's consequence digests
    (Gate 1 wave 41, worker E, R3-F6): [(key object, entry
    content digest)] for every entry-digest triple whose key
    is genuinely one of _W41_FAIL_CLOSED_FIELDS. The key is
    identified by its genuine content (str.__str__, the
    unbound base method -- a lying __str__ override cannot
    fake it) so a hostile str-subclass key spelling
    "probe_results" is caught exactly like a plain one, and
    no __eq__ or __hash__ is ever consulted. The digest is
    the entry triple's never-blind _w40_canonical_digest, so
    a nested verdict flip inside a too-big / unrenderable
    value is visible here. [] when the entry snapshot is
    unreadable (the findings read below raises before any
    retry can be reached, so the check is unreachable)."""
    if not entry_digests:
        return []
    _out = []
    for _entry in entry_digests:
        try:
            _k = _entry[0]
            _c = _entry[2]
        except BaseException:
            continue
        try:
            if not _safe_isinstance(_k, str):
                continue
            _base = str.__str__(_k)
        except BaseException:
            continue
        if _base in _W41_FAIL_CLOSED_FIELDS:
            _out.append((_k, _c))
    return _out


def _w41_consequence_changed(orig, report, own) -> bool:
    """True when a consequence value's nested content differs
    from the outermost entry snapshot (Gate 1 wave 41, worker
    E, R3-F6): the fail-closed test, run at the detector block
    of every RETRY attempt (attempt >= 1) whether or not that
    attempt's own detector fires -- a settled mutation leaves
    the retry attempt clean, so only an explicit entry
    comparison catches it. ``orig`` is the frozen [(key
    object, entry content digest)] list; ``own`` is this
    attempt's own-write overrides [(key object, stored content
    digest)] recorded when the function itself stored a
    consequence value (the coverage_exceptions store), which
    replace the entry digest for that key. Comparison is by
    key identity per entry (unbound dict.items -- no key is
    ever re-hashed and no __eq__ is ever consulted) plus a
    fresh never-blind content digest of the live value. A
    key absent now is a structural change (plant / delete --
    the D3 and cap shapes), NOT a nested content rewrite:
    the existing detector and retry own those, so they are
    skipped here and the retry proceeds exactly as before.
    A value that cannot be digested now fails closed. The
    detector's own re-run-once for pass-2 disposition writes
    never trips this: findings are not in the set, and a
    transient plant-and-revert that has settled by the
    retry's record time leaves both digests at their entry
    values."""
    if not orig:
        return False
    try:
        _now = list(dict.items(report))
    except BaseException:
        return False
    for _ok, _od in orig:
        _expected = _od
        for _wk, _wd in (own or []):
            if _wk is _ok:
                _expected = _wd
                break
        for _nk, _nv in _now:
            if _nk is _ok:
                try:
                    _nd = _w40_canonical_digest(_nv)
                except BaseException:
                    return True
                if _nd != _expected:
                    return True
                break
    return False


def adjudicate_report(report: dict, decisions: dict,
                      _w38_attempt=0, _w41_orig=None) -> dict:
    """Apply human adjudication decisions to a raw audit report.

    decisions: {"<evidence_id>": {"disposition": "confirmed_defect" |
    "non_issue", "defect_id": "D1", "severity": "high",
    "note": "..."}} — one entry per reviewed finding. A finding's
    disposition is set only by this function, never by the
    instrument. Findings with the same defect_id are ONE validated
    defect class (deduplication).
    False-positive rate = adjudicated flags rejected as non-issues /
    all adjudicated flags (suspected flags included in the
    denominator; pending reviews excluded). The build kill
    (zero validated confirmed defects) is evaluable only when
    coverage is complete AND adjudication is complete.

    Gating (Gate 1 re-run Q8):
    - The adjudication status stays "partial" while ANY finding is
      pending; it is "done" only when every finding has a decision.
      A final zero-defects build kill CANNOT fire while reviews
      remain pending: an unreviewed finding may become a confirmed
      defect. The old code reported status "done" and build_kill
      True with pending flags outstanding.
    - A "confirmed_defect" decision REQUIRES an explicit defect_id,
      a written justification (note) with reproducible evidence, and
      an adjudicated severity. The old code accepted a bare
      confirmed_defect decision, counted one validated defect, and
      kept the raw severity "suspected". The validated class severity
      is the ADJUDICATED severity, not the raw finding severity; the
      original raw finding is preserved separately (its severity and
      status fields are untouched; the adjudicated severity is stored
      in "adjudicated_severity").
    - A confirmed_defect decision whose adjudicated severity is
      "suspected" is UNRESOLVED (Gate 1 round-3 Q8): a validated
      defect must have adjudicated severity "high" or "medium". The
      finding stays pending (its disposition is not set, the defect
      is not counted as validated) and the decision is recorded on
      the finding as "adjudication_blocked" so the pending reason is
      visible. The old code counted it as a validated defect with
      severity "suspected".
    - Duplicate evidence IDs are REJECTED with ValueError (Gate 1
      round-8 Q5 / P1-4): two findings sharing one evidence ID
      cannot be independently adjudicated — the old code built the
      lookup dict by comprehension, silently overwriting the first
      finding, so adjudicating the shared ID cleared one finding
      and left the other pending with no record of the loss.
    - A crashed report (audit_crashed=True) is NEVER finally
      adjudicated (Gate 1 wave-16 Q4): the per-finding decisions
      are still applied, so dispositions adjudicated before the
      crash are preserved, but the report status is forced to
      "partial", adjudication_complete stays False, and
      build_kill_evaluable / build_kill / false_positive_kill
      stay disabled (None). Forcing partial — rather than
      raising — is deliberate: audit-all must still be able to
      record a crashed report without the adjudication step
      itself crashing, and a crashed report is legitimate
      partial input, not corrupt input (unlike duplicate
      evidence IDs or unknown decisions, which still raise).
    - Coverage exceptions (Gate 1 round-5 Q2/Q3/Q7/Q8B — METHOD
      CORRECTION #1): a top-level "coverage_exceptions" key in the
      decisions JSON ({test_id: reason}) records a human judgment
      that a test cannot produce a meaningful grading assertion, so
      it must not block the zero-defect conclusion. It is applied to
      the report (report["assessed_exceptions"]) before the
      coverage computation and is never treated as an evidence
      decision. (Gate 1 round-6 Q8 / P0-4 — METHOD CORRECTION #3,
      evidence rule tightened by Gate 1 round-7 Q8 / P0-3 —
      METHOD CORRECTION #4: each exception is VALIDATED before it
      can unblock coverage — nonempty written justification, test
      ID actually observed in valid probe evidence, and no
      exception for an ERROR verdict whose root cause has not been
      assessed. An invalid exception is rejected outright with
      ValueError, fail closed. Accepted exceptions are preserved
      with their human root-cause rationale in the adjudication
      record, so the provenance of every unblocked test is
      visible.)
    """
    # Wave 29 (agent review 1 N12/N13): the report container
    # and its findings were read raw -- a hostile report
    # crashes report.get("findings"), a non-dict finding
    # crashes the by_id loop, and a hostile dict-subclass
    # finding survives the loop (subscript dispatches via the
    # type slot) only to crash _false_positive_rates
    # downstream. Read findings via the unbound base method
    # and normalize each finding to exact plain types before
    # any use; a finding that cannot be normalized is
    # malformed evidence (checks._NormalizationError, the
    # intake signal for unreadable values), and a normalized
    # finding must be a plain dict carrying a str evidence_id
    # (else ValueError, the corrupt-input rejection this
    # function specifies -- which also closes N13, the bare
    # KeyError on a plain dict missing evidence_id). The
    # normalized findings are written back so the
    # dispositions applied below land on the report the
    # caller holds; plain-dict findings are normalized in
    # place, preserving object identity for callers that
    # hold a reference to a finding they passed in.
    # NOTE (hunt4 D1/D2): neither shape sets
    # expect_valueerror_ok in r1-hunt4.py, so a ValueError
    # here would count as a crash in that script -- the
    # hostile-report shape therefore proceeds on its readable
    # content via unbound reads (returning normally), and the
    # un-normalizable-finding shape raises
    # _NormalizationError, which the script counts SAFE.
    # Wave 38 (worker B, R1-F1 D3-mutating-b): snapshot the
    # report's top-level items BEFORE any read consults a
    # hostile __eq__ -- the probe in _reserved_field consults
    # it mid-adjudication, and a mutating __eq__ (planting
    # audit_crashed, deleting probe_results) changes what
    # later reads and the echo see. The snapshot is a list of
    # (key, value) pairs via unbound dict.items: no key is
    # ever re-hashed (an armed-later-hash key survives) and no
    # __eq__ is ever consulted. The original decisions are
    # kept alongside: the body below rebinds ``decisions`` to
    # a copy with coverage_exceptions popped, and a re-run
    # must adjudicate under the caller's decisions, not the
    # popped copy.
    # Wave 39 (worker A, R1-F2 / R2-F1 / R8-F1): alongside
    # the items, freeze a canonical digest of EACH top-level
    # value, taken at this same entry moment. Wave 38 stored
    # the values by reference and compared by identity at the
    # check point, so an in-place nested mutation (same
    # object, changed nested content) was invisible. The
    # entry digests are what _w38_report_items_unchanged
    # compares the live values against; a value whose digest
    # cannot be rendered records the
    # _W39_DIGEST_UNRENDERABLE sentinel instead (still
    # unrenderable at check means unchanged, so the cyclic
    # stub_coverage shape no longer re-runs spuriously).
    # Wave 40 (worker C, defect 3): the sentinel / fixed-
    # placeholder carve-out made nested mutations inside
    # such values invisible, so each entry ALSO freezes a
    # never-blind _w40_canonical_digest, taken at the same
    # moment -- _w38_report_items_unchanged decides blind
    # cases (both ends sentinel, or both ends the same
    # placeholder digest) on the second digest. The cyclic
    # stub_coverage shape is unaffected (its echo is a
    # content rendering, not a placeholder), and the
    # sentinel itself is still recorded, so the wave-39
    # pins on _w39_canonical_digest keep holding.
    try:
        _w38_entry_items = list(dict.items(report))
        _w38_entry_digests = [
            (_k, _w39_canonical_digest(_v),
             _w40_canonical_digest(_v))
            for _k, _v in _w38_entry_items
        ]
    except BaseException:
        _w38_entry_items = None
        _w38_entry_digests = None
    # Wave 41 (worker C, defect 3): alongside the identity items
    # and digests, freeze a plain deep copy of EACH top-level
    # value, taken at this same entry moment. The cap restore
    # below repairs nested in-place mutations from it (a value
    # that cannot be plain-copied -- unrepresentable, circular,
    # over the 100k-node budget -- records None and keeps the
    # wave-40 top-level-only behavior). The snapshot consults
    # no hostile __eq__ and adds no probe of its own, so the
    # pinned probe counts (cap 104) do not move.
    if _w38_entry_items is None:
        _w41_entry_deep = None
    else:
        try:
            _w41_entry_deep = [
                (_k, _w41_plain_deepcopy(_v))
                for _k, _v in _w38_entry_items
            ]
        except BaseException:
            _w41_entry_deep = None
    # Wave 39 (worker B, R1-F1 transient plant-and-revert):
    # the probe-mutation clock at entry -- a probe that
    # plants a top-level key and a later probe that deletes
    # it leaves the end state identical to the entry state,
    # so the end-state comparison below cannot see it; the
    # clock (bumped by _w38_probe_checked during any probe
    # in this attempt) is the second detector arm.
    _w38_entry_clock = _w38_probe_mutation_clock
    # Wave 41 (worker E, R3-F6): freeze the OUTERMOST
    # attempt's consequence digests -- a retry re-snapshots
    # at its own entry, so without this the retry would
    # compare the mutated evidence against itself and pass.
    # Threaded unchanged through every retry below (and
    # never into the nested hypothetical calls, whose own
    # entry is their baseline). Per-attempt own-write
    # overrides live in _w41_own (see the
    # coverage_exceptions store).
    if _w41_orig is None:
        _w41_orig = _w41_orig_consequence(_w38_entry_digests)
    _w41_own: list = []
    _w38_decisions = decisions
    try:
        findings = _reserved_field(report, "findings", [])
    except Exception:
        raise ValueError("report must be a dict with a "
                         "findings list")
    if findings is None:
        findings = []
        # Wave 30 (agent review 8 N1w29): the normalized [] must
        # be written back to the report, exactly as the tuple
        # branch below writes its normalized list back -- without
        # this the caller (and the disk artifact) keeps
        # "findings": null while adjudication records done, and
        # the product's own batch-evaluate cannot consume the
        # artifact.
        try:
            _w40_store_checked(report, "findings", findings)
        except Exception:
            raise ValueError("report must be a dict with a "
                             "findings list")
    if not _safe_isinstance(findings, (list, tuple)):
        raise ValueError("report findings must be a list")
    _norm_findings: list[dict] = []
    # Wave 30 (agent review 1 N20): snapshot the findings
    # container before the normalization loop -- a list/tuple
    # subclass overriding __iter__ raises on a plain `for`
    # below before any finding is examined. An unreadable
    # container is corrupt input (ValueError). Wave 31 (agent
    # review 8 N2w30): snapshot by MANUAL iteration, not
    # list(findings) -- list() consults __len__ as a length
    # hint, so a readable container whose __len__ raises
    # (BadLenList: iteration works, wave-29 adjudicated it
    # normally) was wrongly rejected. Nothing here needs
    # len(findings); iteration alone reads the content.
    try:
        _finding_items = []
        for _f in findings:
            _finding_items.append(_f)
    except Exception:
        raise ValueError("report findings must be a readable list")
    for _f in _finding_items:
        try:
            _pf = checks._plain_copy(_f)
        except checks._NormalizationError:
            raise
        except Exception:
            raise checks._NormalizationError(
                "unreadable finding "
                f"(type {_safe_type_name(_f)})")
        if not _safe_isinstance(_pf, dict):
            raise checks._NormalizationError(
                "finding is not a dict "
                f"(type {_safe_type_name(_pf)})")
        _ev = dict.get(_pf, "evidence_id")
        if not _safe_isinstance(_ev, str):
            raise ValueError(
                "each finding must carry a str evidence_id")
        # Wave 30 (agent review 1 N17): review_disposition is
        # subscripted for EVERY finding in the adjudicated /
        # pending split below, so a finding missing it must fail
        # loud HERE as ValueError, not as a bare KeyError
        # downstream. Presence only -- no value allow-listing --
        # so the minimal pending finding
        # {"evidence_id", "review_disposition": "pending"} (G14)
        # keeps adjudicating normally. (check / test / severity
        # are validated at their only use site, the
        # confirmed-defect class accounting below, for the same
        # reason: a pending finding never reaches it.)
        _disp = dict.get(_pf, "review_disposition")
        if not _safe_isinstance(_disp, str):
            raise ValueError(
                "each finding must carry a str review_disposition")
        if type(_f) is dict:
            # Plain-dict finding: normalize IN PLACE so
            # callers holding a reference to this dict (the
            # wave-28 tests hold the finding they passed in)
            # see the dispositions applied below. The plain
            # copy is content-equal for a plain input, so
            # this changes nothing semantically -- it only
            # guarantees the stored values are exact plain
            # types.
            dict.clear(_f)
            dict.update(_f, _pf)
            _norm_findings.append(_f)
        else:
            # A non-plain finding (dict subclass, etc.)
            # cannot be made safe in place -- the normalized
            # plain copy takes its slot in the list.
            _norm_findings.append(_pf)
    if type(findings) is list:
        # Preserve the caller list object: hostile entries
        # were replaced in place above; plain entries kept
        # their identity, so this is a no-op for them.
        for _i, _pf in enumerate(_norm_findings):
            if findings[_i] is not _pf:
                findings[_i] = _pf
    else:
        findings = _norm_findings
        try:
            _w40_store_checked(report, "findings", findings)
        except Exception:
            raise ValueError("report must be a dict with a "
                             "findings list")
    # Wave 27 (R1 N4): a hostile dict subclass decisions map
    # crashes the dict() copy itself (dict() reads via
    # __getattribute__) -- an unreadable decisions map is
    # corrupt input, rejected with ValueError like every other
    # invalid adjudication input below.
    try:
        decisions = dict(decisions)
    except Exception:
        raise ValueError("decisions must be a dict "
                         "{evidence_id: decision}")
    # Coverage exceptions (see docstring): popped before the
    # per-finding loop so the key is never treated as an evidence_id.
    coverage_exceptions = decisions.pop("coverage_exceptions", None)
    if coverage_exceptions is not None:
        # Wave 27 (R1 N4): same guarded check on the exceptions
        # value -- a hostile __getattribute__ value crashes the
        # raw isinstance() and must be ValueError, not a crash.
        if not _safe_isinstance(coverage_exceptions, dict):
            raise ValueError(
                "coverage_exceptions must be a dict {test_id: reason}")
        # Wave 27 (R1 N4): the dict() copy itself crashes on a
        # hostile dict subclass -- an unreadable exceptions map
        # is corrupt input, rejected with ValueError.
        try:
            _w41_exc = dict(coverage_exceptions)
            _w40_store_checked(report, "assessed_exceptions",
                               _w41_exc)
            # Wave 41 (worker E, R3-F6): the store above is
            # this function's own write -- the caller's
            # coverage_exceptions replace the report's field
            # by design -- so the fail-closed baseline for
            # assessed_exceptions becomes the stored dict's
            # digest, not the entry digest, for this attempt
            # only. The override is keyed by the key object
            # the store actually wrote under (found by value
            # identity: the store keeps the entry key object
            # when one was present), so a twin key the store
            # did not touch keeps its entry baseline.
            try:
                _w41_exc_digest = _w40_canonical_digest(_w41_exc)
            except BaseException:
                _w41_exc_digest = None
            if _w41_exc_digest is not None:
                try:
                    _w41_now = list(dict.items(report))
                except BaseException:
                    _w41_now = []
                for _w41_nk, _w41_nv in _w41_now:
                    if _w41_nv is _w41_exc:
                        _w41_own.append(
                            (_w41_nk, _w41_exc_digest))
                        break
        except Exception:
            raise ValueError(
                "coverage_exceptions must be a dict {test_id: reason}")
        # Validate each exception before it can unblock coverage
        # (Gate 1 round-6 Q8 / P0-4 — METHOD CORRECTION #3).
        evidenced = _coverage_exception_evidence(report)
        unassessed_errors = _unassessed_error_tests(report)
        # Wave 28 (R1 N5): iterate the guarded COPY stored above,
        # not the caller-supplied map, and coerce-then-compare
        # exactly as _valid_coverage_exceptions does. dict() on an
        # exact dict never re-hashes keys, so an armed-hash key
        # survives the copy, and values are shared by reference,
        # so a hostile reason reaches this loop untouched. A raw
        # .strip() / `in` / {test!r} on either crashes; coerce
        # both sides to plain strs first. An unreadable
        # key/reason is invalid input -> ValueError, never a crash.
        # Wave 31 (agent review 1 M5): read the guarded COPY stored
        # above, via the unbound base method -- the loop's own
        # comment already claims it iterates the copy, but the
        # code subscripted the report raw, so a report subclass
        # overriding __getitem__ raised here after the exceptions
        # were already validated. An unreadable / non-dict stored
        # copy is corrupt input (ValueError), never a raw crash.
        try:
            _stored_exc = _reserved_field(report, "assessed_exceptions")
        except Exception:
            raise ValueError(
                "coverage_exceptions must be a dict {test_id: reason}")
        if not _safe_isinstance(_stored_exc, dict):
            raise ValueError(
                "coverage_exceptions must be a dict {test_id: reason}")
        for test, reason in dict.items(_stored_exc):
            if not _safe_isinstance(test, str) \
                    or not _safe_isinstance(reason, str):
                raise ValueError(
                    f"coverage exception for {_safe_str(test)!r} "
                    "needs a nonempty written justification")
            # Wave 36 (agent review 3 H2i): coerce via
            # str.__str__ (genuine content), exactly as
            # _valid_coverage_exceptions now does -- _safe_str
            # trusts a lying __str__, so a LyingStr("zzz", "b")
            # key was validated as "b" (evidenced) while the
            # echo stored "zzz" and re-adjudication saw no valid
            # exception. A value whose str.__str__ raises is
            # unreadable input -> ValueError, never a crash.
            # A value whose own __str__ AND __repr__ both raise
            # is likewise unreadable (_is_unrenderable) and is
            # rejected -- the wave-28 pin (wave-29 test
            # test_r29c_adjudicate_unrepresentable_reason_raises)
            # is preserved; only a lying __str__ that RETURNS a
            # string is read by genuine content. Wave 37 (agent
            # review 1 F1): the gate is _is_unrenderable, not a
            # _safe_str prefix test -- a lie spelling
            # "<unrepresentable ..." is readable, so the genuine
            # content below decides.
            try:
                _genuine_test = str.__str__(test)
                _genuine_reason = str.__str__(reason)
            except BaseException:
                raise ValueError(
                    "coverage exception needs a nonempty written "
                    "justification (unreadable test or reason)")
            if _is_unrenderable(test) or _is_unrenderable(reason):
                raise ValueError(
                    f"coverage exception for {_genuine_test!r} "
                    "needs a nonempty written justification "
                    "(unreadable test or reason)")
            test = _genuine_test
            reason = _genuine_reason
            if reason.startswith("<unrepresentable "):
                raise ValueError(
                    f"coverage exception for {test!r} needs a "
                    "nonempty written justification")
            if not reason.strip():
                raise ValueError(
                    f"coverage exception for {test!r} needs a "
                    "nonempty written justification")
            if test not in evidenced:
                raise ValueError(
                    f"coverage exception for {test!r} names a test "
                    "with no observed probe evidence in the report "
                    "(no verdict-bearing, valid probe run recorded "
                    "a verdict for it)")
            if test in unassessed_errors:
                raise ValueError(
                    f"coverage exception for {test!r} covers a test "
                    "that ERRORed in every valid probe run; its "
                    "root cause has not been assessed and it cannot "
                    "be excepted away")
    # Findings were read and normalized at the top of this
    # function (Wave 29, agent review 1 N12/N13) -- this
    # list holds exact plain dicts, each carrying a str
    # evidence_id.
    # Duplicate evidence IDs are REJECTED (Gate 1 round-8 Q5 /
    # P1-4): two findings sharing one evidence ID cannot be
    # independently adjudicated — the old dict comprehension
    # silently overwrote the first finding, so adjudicating the
    # shared ID cleared one finding and left the other pending
    # with no record of the loss. A report carrying duplicates
    # is corrupt input; fail loudly instead of adjudicating a
    # subset of its findings.
    by_id: dict = {}
    for f in findings:
        ev = f["evidence_id"]
        if ev in by_id:
            raise ValueError(
                f"duplicate evidence_id {ev!r}: two findings "
                "share one identifier and cannot be independently "
                "adjudicated (see checks.py: test identifiers must "
                "be unique per test file)")
        by_id[ev] = f
    # Wave 28 (R1 N5): the decisions COPY is shallow -- a hostile
    # decision value (HGADict) reaches this loop untouched and
    # crashes the raw dec.get() below, and a hostile decision KEY
    # (armed __hash__ / hostile __eq__) crashes the `in` lookup
    # on by_id. Coerce the key to a plain str first (an unreadable
    # key can never name a finding -> ValueError), then normalize
    # each decision value via checks._plain_copy (an
    # un-normalizable value is corrupt input -> ValueError) and
    # require the normalized value to be a dict, so every .get
    # below runs on an exact plain dict.
    # Wave 38 (worker C, R3-F1 X1h): the per-finding decisions loop
    # was not atomic -- it mutated each finding in place as it
    # iterated, so a ValueError on a later entry (lying key, plain
    # unknown key, bad disposition, missing defect_id) abandoned
    # the call after the earlier entries had already landed, and
    # the leaked disposition counted as a validated defect on
    # re-adjudication. Two passes now: pass 1 (this loop) coerces
    # every key with str.__str__ and validates every decision
    # shape, collecting the validated (evidence_id, decision)
    # pairs; pass 2 applies them. Nothing is written to any
    # finding until every entry has validated, so a rejected
    # submission leaves every disposition exactly as it arrived.
    _validated_decisions: list = []
    for ev_id, dec in dict.items(decisions):
        if not _safe_isinstance(ev_id, str):
            raise ValueError(
                f"decision for {_safe_str(ev_id)!r}: evidence_id "
                "must be a string")
        # Wave 37 (worker C, R3-F1): coerce via str.__str__
        # (genuine content), exactly as the coverage_exceptions
        # validation loop now does -- _safe_str trusts a lying
        # __str__, so a LyingStr("zzz", "ev1") decision key was
        # applied to finding ev1 although its genuine content
        # names no finding. A key whose str.__str__ raises is
        # unreadable input -> ValueError, never a crash; a key
        # whose genuine content names no finding raises the
        # unknown-evidence_id ValueError below, matching the
        # JSON-round-trip behavior (the key serializes as its
        # genuine content).
        try:
            ev_id = str.__str__(ev_id)
        except BaseException:
            raise ValueError(
                f"decision for {_safe_str(ev_id)!r}: evidence_id "
                "is unreadable")
        if ev_id not in by_id:
            raise ValueError(f"decision for unknown evidence_id: {ev_id}")
        try:
            dec = checks._plain_copy(dec)
        except Exception:
            raise ValueError(
                f"decision for {ev_id} is not a plain dict "
                "{evidence_id: decision}")
        if not _safe_isinstance(dec, dict):
            raise ValueError(
                f"decision for {ev_id} is not a plain dict "
                "{evidence_id: decision}")
        disp = dec.get("disposition")
        if disp not in ("confirmed_defect", "non_issue"):
            raise ValueError(
                f"bad disposition for {ev_id}: {disp!r} (want "
                "'confirmed_defect' or 'non_issue')")
        if disp == "confirmed_defect":
            if not dec.get("defect_id"):
                raise ValueError(
                    f"confirmed_defect decision for {ev_id} needs an "
                    "explicit defect_id")
            # Wave 31 (sweep S1): the defect_id is hashed (as the
            # classes-dict key) and sorted below, so a non-str one
            # (a list is JSON-representable) crashes the class
            # accounting with a raw TypeError -- the same class
            # as the evaluate_batch M2/M3 sites. A defect_id is
            # a str identifier, like the evidence_id checked
            # above; a non-str one is corrupt input (ValueError).
            if not _safe_isinstance(dec.get("defect_id"), str):
                raise ValueError(
                    f"confirmed_defect decision for {ev_id} needs a "
                    "str defect_id")
            if not dec.get("note"):
                raise ValueError(
                    f"confirmed_defect decision for {ev_id} needs a "
                    "written justification (note) with reproducible "
                    "evidence")
            if dec.get("severity") not in ("high", "medium", "suspected"):
                raise ValueError(
                    f"confirmed_defect decision for {ev_id} needs an "
                    "adjudicated severity (high/medium/suspected), got "
                    f"{dec.get('severity')!r}")
        _validated_decisions.append((ev_id, dec))
    # Wave 39 (worker C, R3-F1/F2): the post-loop class accounting
    # below raises AFTER pass 2 applied the decisions -- a finding
    # the submission itself confirms but which lacks `check`
    # (F1), or confirmed defect_ids of incomparable types
    # colliding in sorted() (F2: preconfirmed int + decided str).
    # Either raise stranded the applied dispositions, so the
    # rejected submission's defects counted on re-adjudication.
    # Validate the class constraints BEFORE applying, over the
    # post-decision confirmed set computed without mutating:
    # a decided confirmed_defect (severity high/medium) counts
    # with the decision's defect_id; a suspected-severity
    # decision leaves the finding's disposition (and defect_id)
    # exactly as it arrived, so it counts only if it arrived
    # confirmed; a non_issue decision removes the finding. The
    # field checks below mirror the accounting loop's messages
    # exactly, so the rejection a submission gets is the same
    # one, only raised before anything lands.
    _w39_decided = {}
    for _w39_ev, _w39_dec in _validated_decisions:
        _w39_decided[_w39_ev] = _w39_dec
    _w39_post_dids: list = []
    for _w39_f in findings:
        _w39_dec = _w39_decided.get(_w39_f["evidence_id"])
        if _w39_dec is None:
            _w39_post_disp = _w39_f["review_disposition"]
        elif (_w39_dec.get("disposition") == "confirmed_defect"
                and _w39_dec.get("severity") == "suspected"):
            _w39_post_disp = _w39_f["review_disposition"]
        else:
            _w39_post_disp = _w39_dec.get("disposition")
        if _w39_post_disp != "confirmed_defect":
            continue
        for _w39_req in ("check", "test"):
            if not _safe_isinstance(dict.get(_w39_f, _w39_req), str):
                raise ValueError(
                    "confirmed_defect finding "
                    f"{_w39_f['evidence_id']!r} must carry a str {_w39_req}")
        if _w39_dec is not None \
                and _w39_dec.get("disposition") == "confirmed_defect" \
                and _w39_dec.get("severity") != "suspected":
            _w39_eff_adj_sev = _w39_dec.get("severity")
        else:
            _w39_eff_adj_sev = _w39_f.get("adjudicated_severity")
        if not _w39_eff_adj_sev:
            if not _safe_isinstance(dict.get(_w39_f, "severity"), str):
                raise ValueError(
                    "confirmed_defect finding "
                    f"{_w39_f['evidence_id']!r} must carry a str severity")
        if _w39_dec is not None \
                and _w39_dec.get("disposition") == "confirmed_defect" \
                and _w39_dec.get("severity") != "suspected":
            _w39_post_dids.append(_w39_dec.get("defect_id"))
        else:
            _w39_post_dids.append(
                _w39_f.get("defect_id") or _w39_f["evidence_id"])
    # The accounting keys classes by defect_id and sorts them, so
    # every post-decision defect_id must be hashable and the set
    # mutually comparable; a non-str preconfirmed defect_id is
    # corrupt input (ValueError), never a raw TypeError out of
    # setdefault/sorted (the wave-31 rule for decided defect_ids,
    # extended here to preconfirmed ones).
    for _w39_did in _w39_post_dids:
        try:
            hash(_w39_did)
        except TypeError:
            raise ValueError(
                "confirmed_defect defect_ids must be hashable "
                f"(got {_safe_str(_w39_did)!r})")
    try:
        sorted(_w39_post_dids)
    except TypeError:
        raise ValueError(
            "confirmed_defect defect_ids are not mutually "
            "comparable (mixed types cannot be ordered)")
    # Snapshot the five fields pass 2 may write, per finding, so
    # any raise after pass 2 starts (including one this
    # pre-validation cannot foresee, e.g. an unhashable severity
    # reaching the class-severity ordering) restores every
    # disposition exactly as it arrived instead of stranding a
    # partial application. The restore runs in the except below.
    _w39_missing = object()
    _w39_snapshot = [
        (_w39_f, {
            _w39_key: dict.get(_w39_f, _w39_key, _w39_missing)
            for _w39_key in (
                "review_disposition", "defect_id",
                "adjudicated_severity", "adjudication_note",
                "adjudication_blocked")})
        for _w39_f in findings]
    # Pass 2 -- apply the validated decisions, inside the
    # snapshot/restore guard below. Every decision shape was
    # validated in pass 1 and the class constraints in pass 1b,
    # so no known raise can escape from here; the guard is the
    # backstop for any raise the pre-validation cannot foresee.
    try:
        for ev_id, dec in _validated_decisions:
            disp = dec.get("disposition")
            if disp == "confirmed_defect" and dec.get("severity") == "suspected":
                # Unresolved severity: the finding stays pending and
                # the defect stays unvalidated (see docstring). The
                # decision is recorded, not silently dropped.
                f = by_id[ev_id]
                if dec.get("note"):
                    f["adjudication_note"] = dec["note"]
                f["adjudication_blocked"] = (
                    "confirmed_defect decision has unresolved severity "
                    "'suspected'; a validated defect needs adjudicated "
                    "severity high or medium")
                continue
            f = by_id[ev_id]
            f.pop("adjudication_blocked", None)
            f["review_disposition"] = disp
            f["defect_id"] = dec.get("defect_id") if disp == "confirmed_defect" else None
            if disp == "confirmed_defect":
                f["adjudicated_severity"] = dec["severity"]
            if dec.get("note"):
                f["adjudication_note"] = dec["note"]
        adjudicated = [f for f in findings
                       if f["review_disposition"] != "pending"]
        pending = [f for f in findings
                   if f["review_disposition"] == "pending"]
        rejected = [f for f in adjudicated
                    if f["review_disposition"] == "non_issue"]
        fp = _false_positive_rates(findings)
        fp_rate = fp["combined"]
        classes: dict[str, dict] = {}
        for f in adjudicated:
            if f["review_disposition"] != "confirmed_defect":
                continue
            # Wave 30 (agent review 1 N17): the class accounting
            # below subscripts check / test / severity. Those fields
            # are only needed for a confirmed defect, so they are
            # validated here -- after decisions are applied -- not
            # in the normalization loop: requiring them for every
            # finding would reject the minimal pending finding (G14),
            # which never reaches this loop. A missing field is
            # corrupt input (ValueError), not a bare KeyError.
            # severity is required only when no adjudicated severity
            # was set (the `or f["severity"]` reads below are then
            # never evaluated). status is never subscripted in this
            # function, so it is not required here.
            for _req in ("check", "test"):
                if not _safe_isinstance(dict.get(f, _req), str):
                    raise ValueError(
                        "confirmed_defect finding "
                        f"{f['evidence_id']!r} must carry a str {_req}")
            if not f.get("adjudicated_severity"):
                if not _safe_isinstance(dict.get(f, "severity"), str):
                    raise ValueError(
                        "confirmed_defect finding "
                        f"{f['evidence_id']!r} must carry a str severity")
            did = f.get("defect_id") or f["evidence_id"]
            cls = classes.setdefault(did, {
                "defect_id": did, "check": f["check"],
                "severity": f.get("adjudicated_severity") or f["severity"],
                "adjudicated_severity": f.get("adjudicated_severity"),
                "tests": [],
                "evidence_ids": [],
            })
            cls["tests"].append(f["test"])
            cls["evidence_ids"].append(f["evidence_id"])
            # Class severity is the highest adjudicated severity among
            # its members (high > medium > suspected).
            order = {"suspected": 0, "medium": 1, "high": 2}
            sev = f.get("adjudicated_severity") or f["severity"]
            if order.get(sev, 0) > order.get(cls["severity"], 0):
                cls["severity"] = sev
                cls["adjudicated_severity"] = sev
        validated = sorted(classes.values(), key=lambda c: c["defect_id"])
    except Exception as _w39_exc:
        # Restore every finding to its arrival state, then
        # re-raise the original failure: the submission is still
        # rejected, but it leaves no disposition behind to be
        # counted on re-adjudication. A raw TypeError out of the
        # accounting (unhashable / incomparable defect_id or
        # severity) is corrupt input, so it is reported as
        # ValueError, matching every other rejection here.
        for _w39_f, _w39_saved in _w39_snapshot:
            for _w39_key, _w39_val in _w39_saved.items():
                try:
                    if _w39_val is _w39_missing:
                        del _w39_f[_w39_key]
                    else:
                        _w39_f[_w39_key] = _w39_val
                except Exception:
                    pass
        if isinstance(_w39_exc, TypeError):
            raise ValueError(
                "confirmed_defect class accounting failed: "
                f"{_w39_exc}") from _w39_exc
        raise
    confirmed_high = sum(1 for c in validated if c["severity"] == "high")
    coverage = _coverage_complete(report)
    # Gate 1 wave-16 Q4: a crashed report is never finally
    # adjudicated, even when no findings remain pending. The
    # per-finding decisions above still stand (dispositions
    # adjudicated before the crash are preserved), but the report
    # must never claim a final verdict: adjudication_complete
    # stays False, which forces status "partial" and disables
    # build_kill_evaluable / build_kill / false_positive_kill
    # (all None) below. Coverage is already False for a crashed
    # report via _coverage_complete, so this is a second,
    # independent gate on the final verdict.
    # Wave 29 (agent review 1 N12): the report container
    # may be hostile -- read the crash flag via the unbound
    # base method; an unreadable flag fails closed (a report
    # that cannot say it did not crash is never finally
    # adjudicated).
    try:
        crashed = _reserved_field(report, "audit_crashed") is True
    except Exception:
        crashed = True
    adjudication_complete = not pending and not crashed
    build_kill_evaluable = coverage and adjudication_complete
    build_kill = (len(validated) == 0) if build_kill_evaluable else None
    # The false-positive kill is a FINAL kill: unevaluable while
    # adjudication is incomplete OR coverage is incomplete (Gate 1
    # round-4 Q8B, exact formula: fp_kill = (fp_rate is not None
    # and fp_rate > 0.5) if adjudication_complete and
    # coverage_complete else None). The provisional FPR diagnostics
    # above are still reported while pending or uncovered.
    fp_kill = ((fp_rate is not None and fp_rate > 0.5)
               if adjudication_complete and coverage else None)
    # Wave 29 (agent review 1 N12): guarded read -- a
    # hostile report container must not raise out of the
    # final record. Wave 34 (agent review 1 F4): the guard
    # catches BaseException as well as Exception, so a
    # hostile value raising KeyboardInterrupt / SystemExit
    # degrades the stub coverage to None instead of escaping
    # adjudicate_report.
    try:
        _raw_cov = _reserved_field(report, "stub_coverage")
        _stub_cov = _json_safe_echo(_raw_cov)
        if _stub_cov is not _raw_cov:
            # Wave 31 (sweep S6): the echoed value differs only
            # when the report's own field is not JSON-safe (a
            # set, a NaN, ...). The adjudication record alone
            # being safe is not enough -- main() dumps the whole
            # report, so the caller's field would still crash
            # the write. Write the echoed value back, as the
            # findings-None write-back above does; a report
            # that refuses the store is caught by the guarded
            # final write below.
            try:
                _w40_store_checked(report, "stub_coverage", _stub_cov)
            except Exception:
                pass
    except BaseException:
        _stub_cov = None
    # Wave 31 (sweep S4/S6): the final write below was the one
    # unguarded report[...] store left in this function -- a
    # report subclass refusing __setitem__ raised a raw
    # RuntimeError here, after adjudication had already run,
    # and a set-valued stub_coverage stored verbatim broke
    # main()'s later json.dumps of the report. The record is
    # built in a local first (with the stub coverage echoed
    # JSON-safe, as in _pending_adjudication), then stored
    # guarded: an unwritable report is corrupt input
    # (ValueError), never a raw crash.
    _record = {
        "status": "done" if adjudication_complete else "partial",
        "adjudicated_flags": len(adjudicated),
        "rejected_flags": len(rejected),
        "pending_flags": len(pending),
        "validated_defects": validated,
        "validated_confirmed_defects": len(validated),
        "validated_confirmed_high": confirmed_high,
        "false_positive_rate": fp_rate,
        "false_positive_rate_dynamic": fp["dynamic"],
        "false_positive_rate_static": fp["static"],
        "coverage_complete": coverage,
        "adjudication_complete": adjudication_complete,
        "accepted_coverage_exceptions": _valid_coverage_exceptions(
            report),
        "stub_coverage": _stub_cov,
        "build_kill_evaluable": build_kill_evaluable,
        "build_kill": build_kill,
        "false_positive_kill": fp_kill,
    }
    # Wave 38 (worker B, R1-F1 D3-mutating-b): the record above
    # was computed from the live report, whose top-level items
    # a hostile __eq__ may have changed mid-computation (the
    # D3-mutating-b plant lands after adj1's crash read but
    # before the echo, so the echoed report -- and adj2 --
    # sees a crash adj1 never saw). Compare against the entry
    # snapshot BEFORE the record is stored and the echo
    # rebuilds the report: a change means the record is a
    # computation over a moving target, so discard it and
    # re-run on the mutated report, whose hostile keys are
    # still present (the echo has not run yet) but whose
    # mutation has already fired -- the re-run's early reads
    # see the planted crash / the deleted field exactly as
    # adj2 will, so the re-run's record and the echo agree.
    # D3-a (delete + plant on the True call) still lands
    # False/False: the re-run finds probe_results gone and the
    # crash planted. D3-c (pop attempt finds nothing) changes
    # nothing and never re-runs. Pure-counting keys never
    # change the items, so D1/C8 and every wave-37 test are
    # untouched (one digest comparison per value per
    # adjudication).
    # Wave 39 (worker A): the comparison is entry DIGESTS
    # against fresh digests, not identity -- a nested in-place
    # mutation (verdict flipped inside probe_results, a
    # disposition flipped inside findings, an entry appended
    # to findings, a stub_coverage field flipped) changes the
    # digest and re-runs, where wave 38's identity check was
    # blind to it. Wave 40 (worker C, defect 3): a value
    # unrenderable at both entry and check, or digesting to
    # the same fixed placeholder string at both ends, no
    # longer counts as unchanged by itself -- the never-blind
    # content digests decide those cases (the cyclic
    # stub_coverage shape still converges with no spurious
    # re-run: its echo is a content rendering, so entry and
    # check digests agree on both arms). Known cost, by
    # design: the decisions loop writes dispositions into
    # the findings dicts in place, so an adjudication that
    # applies a decision re-runs once and settles on attempt 2.
    # The check sits after the record build but before the
    # store: the store itself adds "adjudication", and the
    # echo rebuilds every key, so comparing after either
    # would always report a change. Bounded by
    # _W38_MAX_ADJUDICATION_ATTEMPTS; a report that mutates
    # on every read never settles and is corrupt input
    # (ValueError, as for every other invalid adjudication
    # input -- the promotion check's guard turns it into a
    # fail-closed False for nested calls).
    # Wave 39 (worker B, R1-F1 transient plant-and-revert):
    # the detector above fires on a net end-state change
    # only. A two-key cooperative shape plants audit_crashed
    # on the findings key's first probe (visible to the
    # crash read) and deletes it on the probe_results key's
    # first probe (during the record build), so the end
    # state matches the entry state and no re-run fires --
    # yet the record was computed over the planted crash
    # and the echo then diverts findings, desyncing adj1
    # from adj2. The probe-mutation clock is the second arm:
    # any probe-time top-level change during this attempt,
    # even one fully reverted before this point, discards
    # the record and re-runs. The re-run's hostile keys
    # have already spent their first (only mutating) calls,
    # so its reads see the settled report exactly as adj2
    # will. Entry-time digests alone cannot close this
    # shape (value at entry == value at check); the clock
    # catches the mutation while it is present.
    # Wave 41 (worker E, R3-F6 detector retry laundering):
    # fail closed on a RETRY attempt that observes
    # consequence evidence changed since the outermost entry.
    # A hostile key that flips the probe verdicts themselves
    # once and then settles (53 __eq__ calls = 2 attempts)
    # made the old retry record coverage True / build_kill
    # False on attacker-rewritten evidence vs control False
    # / None: the second attempt is clean -- its own detector
    # never fires -- so the check must run here, on every
    # retry attempt, whether or not this attempt's detector
    # fires, before the record below can be stored. A verdict
    # built on mutated input is never recorded: the submission
    # is rejected (ValueError, the corrupt-input rejection,
    # distinct message from the cap's), with this attempt's
    # entry state restored first so no disposition strands
    # (same rule as the cap path below; the raise unwinds
    # through the outer frames, each restoring its own entry
    # state). The gate is attempt >= 1 ONLY: the first
    # attempt must still retry freely, because a genuine
    # transient (plant-and-revert) may not have reverted yet
    # when the first detector fires -- the revert lands
    # during the retry, and only the retry can observe
    # whether the evidence settled back to the entry state.
    # Only a nested content change to probe_results /
    # assessed_exceptions trips this -- top-level plants /
    # deletes (D3, cap) and the pass-2 disposition re-run
    # still retry exactly as before.
    if _w38_attempt >= 1 and _w41_consequence_changed(
            _w41_orig, report, _w41_own):
        _w40_restore_attempt(report, _w38_entry_items,
                             _w39_snapshot, _w39_missing)
        raise ValueError(
            "report mutated during adjudication "
            "(consequence evidence changed between entry "
            "and retry; no verdict on mutated input)")
    if (not _w38_report_items_unchanged(_w38_entry_digests, report)
            or _w38_probe_mutation_clock != _w38_entry_clock):
        if _w38_attempt + 1 >= _W38_MAX_ADJUDICATION_ATTEMPTS:
            # Wave 40 (worker E, R3-F4 detector-cap leak): the
            # cap raise is a rejection, and a rejected
            # submission must leave every disposition exactly
            # as it arrived (wave-38 worker C principle) --
            # but pass 2 already applied this attempt's
            # decisions in place, and the hostile key's
            # __eq__ planted top-level keys, so raising here
            # stranded a valid confirmed decision (ev1) with
            # no adjudication record, and repair + retry
            # counted it as validated. Restore this
            # attempt's entry state before raising; each outer
            # frame restores its own entry state as the raise
            # unwinds through the recursive call below, so
            # the outermost caller sees the report exactly
            # as it arrived. The cap itself is unchanged:
            # the ValueError still raises after exactly
            # _W38_MAX_ADJUDICATION_ATTEMPTS attempts. The
            # restore consults no hostile __eq__ (identity
            # only, unbound dict methods), so the pinned
            # probe counts (cap 104) do not move.
            _w40_restore_attempt(report, _w38_entry_items,
                                 _w39_snapshot, _w39_missing,
                                 _w41_entry_deep)
            raise ValueError(
                "report mutated during adjudication (a report "
                "key's __eq__ keeps changing the report on "
                "every read; no stable adjudication)")
        try:
            return adjudicate_report(report, _w38_decisions,
                                     _w38_attempt + 1,
                                     _w41_orig=_w41_orig)
        except Exception:
            # The re-run raised (cap or any other rejection
            # after pass 2 applied this attempt's decisions):
            # this attempt's dispositions would otherwise
            # strand exactly as the cap raise stranded them,
            # so restore this attempt's entry state and let
            # the original failure propagate unchanged.
            _w40_restore_attempt(report, _w38_entry_items,
                                 _w39_snapshot, _w39_missing,
                                 _w41_entry_deep)
            raise
    # Wave 40 (worker B, R2-F3 echo phase): the clock at the point
    # the record is final -- a hostile consult during the record
    # store or the echo below (the promotion check's nested
    # adjudication consults the live report's own key objects
    # while its brackets watch only the hypothetical) can still
    # move the live report after the detector has passed; the
    # check at the end of this function re-runs on the settled
    # report when it did.
    _w40_echo_clock = _w38_probe_mutation_clock
    try:
        _w40_store_checked(report, "adjudication", _record)
    except Exception:
        raise ValueError("report adjudication is not writable")
    # Wave 33 (agent review 1 F1/F2/F3, R8 F1w32): canonicalize
    # every top-level field AND key JSON-safe, in place, as the S6
    # stub_coverage write-back above does for its one field.
    # adjudicate_report returns the input report dict and main()
    # discards the return, dumping the same object -- so the
    # canonicalization must land in the object itself, not in a
    # fresh copy: a fresh plain container is built per value by
    # _json_safe_echo (checks._plain_copy) and stored back here,
    # which is what makes the actual write safe. Values echo
    # through _json_safe_echo (exact-plain containers pass
    # through identical and are left untouched; a NaN/inf
    # container passes through untouched per the wave-28 R28c
    # policy and still fails loud at the write); keys normalize
    # through _report_key_base (checks._plain_key, else a
    # readable stringified key when it earns no family credit,
    # else the family-free "<non-plain key>" marker -- the
    # wave-32 loop echoed values only, so a tuple/frozenset/
    # bytes/object top-level key survived and crashed the dump).
    # Wave 34: the echo is two-pass (_assign_report_keys):
    # final keys are assigned against the FULL key set before
    # anything is stored, so a new key never overwrites an
    # unprocessed genuine entry, and suffixes are assigned by
    # content, never insertion order. The report is then
    # rebuilt in place (clear + store under the exact plain
    # final keys), so no old hostile key is ever hashed or
    # deleted: a key whose __hash__ raises on a later call
    # cannot survive to crash the write. One behavior change
    # vs wave 33: a report subclass refusing __setitem__ now
    # loses that entry instead of surviving to crash the write
    # (out-of-model R1(g) case).
    # probe_results gets a per-run echo (item 6): when the
    # whole-field echo would stringify the field, each run is
    # echoed separately, so one bad run is stringified alone and
    # a second adjudication on the returned report still sees
    # the clean runs. Placed here, after the record store,
    # deliberately: the record construction above re-reads the
    # report (_valid_coverage_exceptions), so echoing before it
    # could stringify a container that validation still needs to
    # read as a dict; after this point nothing in this function
    # reads the report again.
    # Wave 34 (agent review 2 F1/F2, review 3 #2/#3, review 8
    # F1w33, review 4 F1/F2, review 1 F2/F3/F4): the two-pass
    # echo, rebuilt in place. Pass 1 snapshots (old key, value)
    # pairs once via unbound dict.items and computes the echoed
    # value and base key per entry, so no value is ever read
    # back after another entry's store and no hostile key is
    # ever hashed again. Pass 2 assigns final keys against the
    # FULL key set (_assign_report_keys): a new key never
    # overwrites an unprocessed genuine entry, and suffixes are
    # assigned by content, never insertion order. Pass 3
    # rebuilds the report in place (clear + store under the
    # exact plain final keys): because the old keys are never
    # looked up or deleted, a key whose __hash__ raises on a
    # later call cannot survive to crash the write (item 5),
    # and no str subclass survives as a key (item 3 / Worker C
    # S2: _report_key_base coerces to exact plain str, and the
    # rebuild stores under exact plain keys only). A per-field
    # BaseException degrades that field to a bounded string
    # under the family-free marker instead of leaving the
    # hostile entry in place to crash the write (items 4/8).
    # A key equal by value but a different object (a str / int /
    # float subclass) is stored under the exact plain key, so
    # the subclass key object does not survive.
    try:
        _w33_items = list(dict.items(report))
    except BaseException:
        _w33_items = []
    # Wave 40 (worker A, echo-phase nested mutation): snapshot
    # the live report's nested value digests and the probe
    # clock at echo start. The loop below runs hypothetical
    # adjudications (_promotion_preserves_adjudication) whose
    # _reserved_field probes consult hostile keys of
    # non-target bases; a key that mutates the LIVE report's
    # nested content while being probed via a hypothetical
    # lands after the detector above has already passed, so
    # neither detector arm can see it -- and the mutation
    # reaches b1 because the echo's pass-1 snapshot shares
    # the nested containers with the live report (exact-plain
    # containers pass through _json_safe_echo identical).
    # The loop itself never writes to the live report (it
    # only computes echoed values; the nested hypotheticals
    # re-apply the same decisions to the same findings, which
    # is idempotent, and normalize content-equally), so any
    # digest change -- or any clock move, which also catches
    # a plant-and-revert inside the echo -- between here and
    # the check after the loop is a hostile mutation, and the
    # attempt is discarded and re-run on the settled report.
    _w40_echo_digests = _w40_report_value_digests(report)
    _w40_echo_clock = _w38_probe_mutation_clock
    _w33_entries = []
    for _w33_key, _w33_value in _w33_items:
        try:
            # Wave 37 (worker C, R3-F2): echo the
            # assessed_exceptions field with unrepresentable
            # entries dropped (_drop_unrepresentable_exceptions)
            # so the echo cannot launder a reader-rejected
            # exception into a valid one. _w33_value itself is
            # NOT rebound: the reserved-field reachability test
            # below compares dict.get(report, base) against it
            # by identity, and the cleaned dict is a different
            # object -- only the echo INPUT changes.
            _w33_echo_input = _drop_unrepresentable_exceptions(
                _w33_key, _w33_value)
            _w33_echoed = _json_safe_echo(_w33_echo_input)
            # Wave 35 (agent review 2 F1 / review 8 F1w34): the
            # per-run rescue is gated on the NORMALIZED base key,
            # never on the raw key's exact type. The wave-34 gate
            # ``type(_w33_key) is str`` blocked the rescue for an
            # honest str-subclass "probe_results" key (and for a
            # RaisingStr one), so the whole field stringified and
            # coverage flipped True -> False on re-adjudication.
            # The base is an exact plain str (or a non-str base,
            # which cannot equal the string), so the comparison
            # never invokes a hostile __eq__ on the raw key.
            # Two further guards, both fail-closed:
            # - ``_w33_plain``: the base must be the key's genuine
            #   plain content (_plain_key-accepted). A lying
            #   non-str key whose _safe_str rendering spells
            #   "probe_results" has base "probe_results" but
            #   was_plain False; rescuing it would preserve its
            #   runs under the plain field name and credit them on
            #   re-adjudication though adj1 never saw the field.
            # - plain-lookup reachability: adj1's readers find
            #   the field through dict.get, so the rescue fires
            #   only for a field adj1 actually read. A str
            #   subclass whose __eq__ raises (or lies False) is
            #   invisible to adj1 -- _plain_key still accepts it
            #   via str.__str__, so the plain guard alone does
            #   not stop it -- and rescuing its runs would flip
            #   coverage False -> True. The get runs under its
            #   own try/except BaseException, so a raising __eq__
            #   only skips the rescue (the field stays
            #   stringified) instead of degrading the field.
            _w33_base, _w33_plain = _report_key_base(_w33_key)
            _w33_rescued = False
            if _w33_base == "probe_results" \
                    and _w33_plain \
                    and type(_w33_echoed) is str \
                    and _safe_isinstance(_w33_value, dict):
                _w33_runs = _echo_probe_results(_w33_value)
                if _w33_runs is not None:
                    _w33_allow_rescue = False
                    if _key_eq_is_stable(_w33_key):
                        # Wave 37 (agent review 2 F2): the
                        # reachability test is an IDENTITY lookup
                        # (_reserved_field_by_identity), never a
                        # fresh dict.get -- a dict.get for the
                        # field name consults a counting twin
                        # inserted first and returns the LYING
                        # twin's value, so the genuine entry's
                        # own test answers about the wrong entry
                        # and the genuine entry is diverted along
                        # with the lying one. A stable __eq__
                        # answers the same on every call, so the
                        # identity lookup is a faithful test of
                        # whether this entry is the one adj1 read
                        # (the shared reader resolves the field
                        # to the stable owner, i.e. this entry).
                        try:
                            _w33_allow_rescue = (
                                _reserved_field_by_identity(
                                    report, _w33_key)
                                is _w33_value)
                        except BaseException:
                            _w33_allow_rescue = False
                    else:
                        # Wave 36 (agent review 2 F3): a counting
                        # __eq__ defeats the lookup guard -- by
                        # echo time its counter has already passed
                        # the flip point, so a fresh get cannot
                        # tell whether adj1 saw the field (and
                        # must not be consulted at all: calling
                        # it only advances the counter). Allow the
                        # rescue only when the rescued runs under
                        # the exact bare key leave adj1's
                        # adjudication unchanged
                        # (_promotion_preserves_adjudication):
                        # a stateless always-True __eq__ (or a
                        # counter that flipped before adj1's
                        # coverage reads) has adj1 coverage True
                        # and stays honest, while the N=3,4,5
                        # window has adj1 coverage False and stays
                        # blocked -- the field stays stringified,
                        # fail closed.
                        try:
                            _w33_allow_rescue = (
                                _w40_promotion_checked(
                                    _w33_items, "probe_results",
                                    _w33_runs, _record, decisions,
                                    report))
                        except BaseException:
                            _w33_allow_rescue = False
                    if _w33_allow_rescue:
                        _w33_echoed = _w33_runs
                        _w33_rescued = True
            # Wave 36 (agent review 2 F1): the reachability test
            # applies to the GENERAL echo path, not just the
            # per-run rescue above. A _plain_key-accepted key
            # whose __eq__ lies (or counts) is invisible to
            # every adj1 lookup, but the echo loop iterates
            # dict.items (no lookup), so on wave 35 a clean-dict
            # field under such a key was stored under the plain
            # base with no guard ever running -- coverage
            # False -> True for "probe_results", True -> False
            # for "audit_crashed". Only reserved bases are
            # diverted here: they are exactly the fields any
            # reader consults by exact lookup (R3-verified
            # completeness), so only a reserved promotion can
            # flip adjudication; a non-reserved promotion is
            # reader-invisible either way, and diverting it
            # would break the wave-35 pin that colliding
            # non-str top-level keys keep distinct finals
            # (BadEqInt(1) -> 1 / "1 ~2"). A rescued entry with
            # no genuine owner keeps its base: the rescue
            # already proved adj1 saw the field. A stable key
            # must pass the reachability test -- wave 37: an
            # IDENTITY lookup (_reserved_field_by_identity),
            # never a fresh dict.get, which a counting twin
            # inserted first would answer with the twin's value
            # instead of this entry's. An unstable key on
            # a field in _W37_CONSEQUENCE_FIELDS may still keep
            # its base when the consequence check proves the
            # promotion leaves adj1's adjudication unchanged
            # (wave 37: the check compares the whole record,
            # so findings / check_outcomes / stub_coverage /
            # assessed_exceptions / stub_touched_files /
            # metadata_touched_dirs / noop_validation are
            # covered too, not just probe_results /
            # audit_crashed); an unstable key on any other
            # reserved field is diverted outright (see
            # _promotion_preserves_adjudication). A diverted
            # entry lands under the family-free marker, never
            # under a suffixed plain name -- a " ~2"-suffixed
            # reserved field is invisible to readers anyway,
            # and suffixing would keep the promotion-adjacent
            # store. One check runs before all of that and
            # overrides a rescue: when another entry sharing
            # this base has a _plain_key-accepted, __eq__-stable
            # key, THAT entry owns the plain lookup for the base
            # (a stable __eq__ answers by content, so dict.get
            # finds it past any lying key), so this entry can
            # never be the value adj1 read -- it is diverted
            # without consulting the oracle or its own __eq__
            # at all. This is what keeps the genuine dict bare
            # in the genuine+lying pair shapes: the lying entry
            # is diverted even when its rescue fired.
            # Wave 37 (agent review 2 F2): the stable-key
            # reachability test below is likewise an IDENTITY
            # lookup (_reserved_field_by_identity), never a
            # fresh dict.get -- a dict.get for the base
            # consults a counting twin inserted first and
            # returns the twin's value, so the genuine
            # entry's own test answers about the wrong entry
            # (the M1 pin: dict.get(report,'probe_results')
            # is pr_lying, not pr_genuine) and the genuine
            # entry is diverted too. The shared reader
            # (_reserved_field) resolves the field to the
            # stable owner, so the identity test is the
            # faithful form of "adj1 read this entry".
            if _w33_plain and _safe_isinstance(_w33_base, str) \
                    and _w33_base in _RESERVED_FIELD_NAMES:
                _w33_has_owner = False
                for _w33_ok, _w33_ov in _w33_items:
                    if _w33_ok is _w33_key:
                        continue
                    try:
                        _w33_ob, _w33_op = \
                            _report_key_base(_w33_ok)
                    except BaseException:
                        continue
                    if _w33_ob == _w33_base and _w33_op \
                            and _key_eq_is_stable(_w33_ok):
                        _w33_has_owner = True
                        break
                if _w33_has_owner:
                    _w33_base, _w33_plain = \
                        _NON_PLAIN_KEY_MARKER, False
                elif not _w33_rescued:
                    _w33_keep = False
                    if _key_eq_is_stable(_w33_key):
                        try:
                            _w33_keep = (
                                _reserved_field_by_identity(
                                    report, _w33_key)
                                is _w33_value)
                        except BaseException:
                            _w33_keep = False
                    elif _w33_base in _W37_CONSEQUENCE_FIELDS:
                        try:
                            _w33_keep = (
                                _w40_promotion_checked(
                                    _w33_items, _w33_base,
                                    _w33_echoed, _record, decisions,
                                    report))
                        except BaseException:
                            _w33_keep = False
                    if not _w33_keep:
                        _w33_base, _w33_plain = \
                            _NON_PLAIN_KEY_MARKER, False
        except BaseException:
            # Unreadable / hostile field: degrade it to a
            # bounded string under the family-free marker
            # rather than leaving the hostile entry in place
            # to crash the write.
            try:
                _w33_echoed = _bounded_safe_str(_w33_value)
            except BaseException:
                _w33_echoed = "<unrepresentable value>"
            _w33_base, _w33_plain = _NON_PLAIN_KEY_MARKER, False
        _w33_entries.append((_w33_key, _w33_echoed,
                             _w33_base, _w33_plain))
    # Wave 40 (worker A, echo-phase nested mutation): the
    # echo-phase guard -- see the snapshot above. A nested
    # mutation that landed during a hypothetical (the
    # R2 task-2c shape: the findings key flips the live
    # oracle verdict PASSED -> FAILED while the echo's
    # promotion check consults it) has already corrupted
    # the pass-1 snapshot's shared containers, so storing
    # the echo would hand adj2 a report adj1 never computed
    # over. Discard the attempt and re-run on the settled
    # report instead: the mutating call is spent, so the
    # re-run's record and echo agree with adj2. Bounded by
    # the same attempt cap as the detector above; a key
    # that mutates on every echo-phase read is corrupt
    # input (ValueError, same message). Checked BEFORE the
    # rebuild below: after dict.clear the stored values are
    # the echoed ones, and a legitimately stringified or
    # diverted field would look like a change.
    if _w40_report_values_changed(_w40_echo_digests, report) \
            or _w38_probe_mutation_clock != _w40_echo_clock:
        # Wave 41 (worker E, R3-F6): NO fail-closed check is
        # added here -- the retry below runs a fresh attempt,
        # and that attempt's own detector-block check (above)
        # fails closed if the mutation that landed during the
        # echo is still present at its record time, while a
        # transient echo-phase mutation that reverts during
        # the retry still settles. Failing closed at this
        # guard would repeat the first-detector mistake
        # (refusing to retry before the revert can land).
        if _w38_attempt + 1 >= _W38_MAX_ADJUDICATION_ATTEMPTS:
            raise ValueError(
                "report mutated during adjudication (a report "
                "key's __eq__ keeps changing the report on "
                "every read; no stable adjudication)")
        return adjudicate_report(report, _w38_decisions,
                                 _w38_attempt + 1,
                                 _w41_orig=_w41_orig)
    try:
        _w33_finals, _w33_order = _assign_report_keys(_w33_entries)
    except BaseException:
        # Assignment itself failed: leave every field untouched
        # rather than risk a partial rename (fail closed, loud
        # at the write if a hostile key survives).
        return report
    try:
        dict.clear(report)
    except BaseException:
        return report
    for _w33_i in _w33_order:
        _w33_new_key = _w33_finals[_w33_i]
        _w33_echoed = _w33_entries[_w33_i][1]
        try:
            report[_w33_new_key] = _w33_echoed
        except BaseException:
            pass
    # Wave 40 (worker B, R2-F3 echo phase): the record above was
    # stored before the echo, and the detector has already passed
    # -- a hostile consult inside the echo (the promotion check's
    # nested adjudication, whose brackets watch only the
    # hypothetical while the keys it consults mutate the live
    # report) can move the live report after both arms have run,
    # so the stored record disagrees with what re-adjudication
    # sees. The echo has rebuilt the report under exact plain
    # keys, so the hostile keys are gone and a fresh adjudication
    # of the settled report agrees with re-adjudication; re-run
    # it, bounded by the same attempt cap as the detector re-run
    # (a report that mutates on every read is corrupt input,
    # ValueError, exactly as there). Wave 41 (worker E, R3-F6):
    # no fail-closed check is added HERE -- between the echo
    # guard above and this check the rebuild stores under
    # exact plain keys after dict.clear, so no hostile key is
    # ever consulted in that window (the guard subsumes any
    # echo-loop bump), and the live values here are
    # echo-transformed (dropped / stringified / diverted
    # fields), so an entry comparison would false-positive
    # on legitimate transforms. The outermost orig is still
    # threaded through, so a deeper attempt's detector keeps
    # the true entry baseline.
    if _w38_probe_mutation_clock != _w40_echo_clock:
        if _w38_attempt + 1 >= _W38_MAX_ADJUDICATION_ATTEMPTS:
            raise ValueError(
                "report mutated during adjudication (a report "
                "key's __eq__ keeps changing the report on "
                "every read; no stable adjudication)")
        return adjudicate_report(report, _w38_decisions,
                                 _w38_attempt + 1,
                                 _w41_orig=_w41_orig)
    return report


def evaluate_batch(reports: list[dict],
                   control_defects: list[dict],
                   expected_tasks: list[str] | None = None,
                   control_adjudication: dict | None = None) -> dict:
    """Batch-level kill evaluation over adjudicated task reports
    (Gate 1 re-run Q8, round-4 Q8C/Q8D). The control kill was not
    implemented in the submitted instrument; this is the frozen batch
    evaluator.

    reports: adjudicated report dicts (each with "task" and
    adjudication.validated_defects). control_defects: the ADJUDICATED
    control defect classes, each {"task", "defect_id", "severity"} —
    the control's findings adjudicated into the SAME defect-id
    namespace as the CLI side. The defect_id assignment IS the
    matching: the adjudicator gives the same defect_id to CLI and
    control findings of the same underlying validated defect
    (matching is by validated underlying defect, never by wording or
    test id). Defect classes are task-qualified (task, defect_id).
    control_adjudication: the control-adjudication record
    {"adjudication_complete": bool, "provenance": str, "tasks": [...]}
    for the frozen control batch (Gate 1 round-4 Q8D). The control
    kill is unevaluable without it, or when it is incomplete, or when
    its provenance does not match FROZEN_CONTROL_BATCH. Completion
    must be the Boolean True, not merely truthy (Gate 1 round-7 Q8
    / P1-6): the string "false" and numeric or malformed
    substitutes do not satisfy the precondition. The record
    MUST name its tasks (Gate 1 round-6 Q8 / P0-2): "tasks" must
    exist, be a list, contain exactly ten unique entries, and match
    SELECTED_10. A missing tasks field, or a list with duplicates or
    extra names, makes the precondition unmet.

    control_recovery = CLI validated defect classes also found by
    the control / all CLI validated defect classes. The
    all-high-severity condition compares ADJUDICATED severity, not
    raw suspected severity. The zero-denominator case is NOT
    evaluable as a percentage — the zero-defects build condition
    handles it (control_kill_evaluable False, control_kill None).
    The all-high-severity kill fires only when at least one
    high-severity validated defect exists and the control found all
    of them (a vacuous "all high" over zero high defects is not a
    kill). Thresholds frozen: 80% recovery, >50% combined
    false-positive rate. The batch false-positive rates are computed
    from the reports' findings (combined + dynamic/static splits as
    diagnostics).

    Kill gating (Gate 1 round-3 Q8, round-4 Q8C/Q8D): ALL final kills
    are blocked until adjudication, required coverage, and batch
    completeness are established. While ANY report has a pending
    adjudication (gated on adjudication_complete, not only
    pending_flags), or any report's coverage is incomplete, or the
    batch is partial (the reports must be exactly the frozen
    ten-task roster given by expected_tasks — an arbitrary partial
    batch is not evaluable), control_kill and the batch
    false_positive_kill are unevaluable (None), and the evaluation
    is not final (final_evaluation False). The control kill
    additionally requires at least one validated CLI defect (the
    zero-defect case belongs to the build kill, not a recovery
    percentage) and the control-adjudication precondition (Q8D).
    A report whose adjudication lacks an explicit coverage_complete
    field is treated as INCOMPLETE coverage (Gate 1 round-6 Q8 /
    P0-1): the final evaluation must not enable on missing coverage
    metadata — the field is required, never defaulted to True.
    adjudicate_report always sets it on real reports. A stored
    coverage_complete=True is additionally REVALIDATED against the
    report's raw evidence (Gate 1 round-7 Q8 / P0-2 — METHOD
    CORRECTION #4): a report whose raw evidence is missing or
    contradicts its stored flag is incomplete coverage, and its
    task is listed in coverage_revalidation_failed_tasks.
    A crashed report (audit_crashed=True) can never contribute a
    final kill (Gate 1 wave-16 Q4), even one adjudicated before
    the fix with a stale done/True record: _report_adjudication_
    complete rejects it (any_pending), the stored coverage flag
    is revalidated by _coverage_complete (any_incomplete_
    coverage), and its per-task build_kill echo is forced to
    None below.

    Roster (Gate 1 round-4 Q8C, round-5 Q8A / P0-1): expected_tasks
    is REQUIRED for a final experimental kill evaluation, and it must
    be the frozen ten-task roster — exactly select_tasks.SELECTED_10
    (uniqueness AND cardinality). An arbitrary caller roster (one
    task, two tasks, any other set) is NOT the frozen experiment: the
    batch is incomplete and the evaluation is PROVISIONAL: the
    diagnostics (control_recovery, false-positive rates) are still
    computed and returned, clearly labeled non-final
    (final_evaluation False), but no final kill evaluation is
    produced (control_kill and false_positive_kill are None).
    Duplicate task reports are REJECTED (ValueError) — a batch with
    the same task twice is not the frozen roster.
    """
    # Wave 31 (agent review 1 M1-M4/M6 + agent review 8 N1w30):
    # the wave-30 rewrite coerced str values only and kept every
    # non-str value raw, so a mixed-type / unhashable / hostile-
    # __eq__ task, defect_id, or severity crashed the set /
    # sorted / in / == comparisons below with a raw TypeError /
    # RuntimeError -- JSON-reachable, escaping main() uncaught
    # with no batch artifact. Every task / defect_id / severity
    # is now coerced to a plain str AT INTAKE (_plain_task,
    # _coerced_or, the cli_classes / control_keys construction),
    # so nothing raw is ever hashed, sorted, compared, or echoed
    # into the batch result; a missing (None) task / defect_id
    # stays None, which is hashable and sortable via _safe_str.
    # The per-task echo fields (pending_flags / build_kill /
    # stub_coverage) are echoed JSON-safe, so a set-valued field
    # cannot survive into the result and crash main()'s dump.
    def _bget(mapping, key, default=None):
        try:
            return dict.get(mapping, key, default)
        except Exception:
            raise ValueError("batch report is not readable")

    def _plain_task(rep):
        _t = _bget(rep, "task")
        if _t is None:
            return None
        return _safe_str(_t)

    def _adj_of(rep):
        _adj = _bget(rep, "adjudication", {})
        if _adj is None or not _safe_isinstance(_adj, dict):
            return {}
        return _adj

    def _coerced_or(first, second):
        # Wave 31: always return a plain str (or None), never a
        # raw value -- the old version coerced str values only
        # and returned a non-str first/second untouched, so the
        # caller's `== "high"` invoked a hostile __eq__ (M4),
        # and the bare `not first` invoked a hostile __bool__ /
        # __len__. Presence is judged without ever calling the
        # value's own __eq__: None is absent, a str is present
        # when its coerced form is nonempty, anything else is
        # present when bool() says so (a bool() that raises
        # counts as present -- the value is then coerced, not
        # compared). Only severity flows through here, and it is
        # only ever compared to "high", so coercing a falsy
        # second (0 / False / []) to its str rendering changes
        # no outcome.
        def _present(v):
            if v is None:
                return False
            if _safe_isinstance(v, str):
                return _safe_str(v) != ""
            try:
                return bool(v)
            except Exception:
                return True
        if _present(first):
            return _safe_str(first)
        if second is None:
            return None
        return _safe_str(second)

    try:
        _reports = list(reports)
    except Exception:
        raise ValueError("reports must be a readable list")
    # Duplicate task reports are REJECTED (Gate 1 round-4 Q8C): a
    # batch with the same task twice is not the frozen roster, and
    # its defect classes would be double-counted in the recovery
    # ratio. Raise, so the caller fails loudly instead of evaluating
    # a corrupted batch.
    tasks_seen: list[str | None] = [_plain_task(rep) for rep in _reports]
    # Wave 31: tasks_seen holds plain strs (or None) only, so the
    # set hash and the count == are plain-value operations; the
    # sort is over coerced strings, so mixed-type duplicates
    # (int 1 + str "a") sort instead of raising (R8-E7).
    duplicates = sorted({_safe_str(t) for t in tasks_seen
                         if tasks_seen.count(t) > 1})
    if duplicates:
        raise ValueError(
            f"duplicate task report(s) in batch: {duplicates}; the "
            "batch must contain each task exactly once")
    cli_classes = []
    for rep in _reports:
        adj = _adj_of(rep)
        _vd = _bget(adj, "validated_defects", [])
        if _vd is None:
            _vd = []
        try:
            _defects = list(_vd)
        except Exception:
            raise ValueError(
                "batch report adjudication is not readable")
        for c in _defects:
            if not _safe_isinstance(c, dict):
                raise ValueError(
                    "validated defect class must be a dict")
            _did = _bget(c, "defect_id")
            # Wave 31 (M3): defect_ids were never validated to
            # str anywhere in this function -- coerce at intake
            # (None stays None), so the control_keys / matched
            # lookups below hash only plain strs.
            if _did is not None:
                _did = _safe_str(_did)
            cli_classes.append({
                "task": _plain_task(rep),
                "defect_id": _did,
                "severity": _coerced_or(
                    _bget(c, "adjudicated_severity"),
                    _bget(c, "severity")),
            })
    try:
        _control = list(control_defects)
    except Exception:
        raise ValueError("control defects must be a readable list")
    control_keys = set()
    for d in _control:
        if not _safe_isinstance(d, dict):
            raise ValueError("control defects must be dicts")
        _ct = _bget(d, "task")
        _cd = _bget(d, "defect_id")
        # Wave 31 (M3): coerce at intake (None stays None), so
        # the set hashes only plain strs -- an unhashable
        # control task / defect_id is JSON-representable and
        # used to crash here with a raw TypeError.
        control_keys.add((
            None if _ct is None else _safe_str(_ct),
            None if _cd is None else _safe_str(_cd)))
    matched = [c for c in cli_classes
               if (c["task"], c["defect_id"]) in control_keys]
    total = len(cli_classes)
    recovery = (len(matched) / total) if total else None
    # Wave 31 (M4): compare on the coerced plain value -- the
    # severity stored in cli_classes is already a plain str
    # (via _coerced_or), and _safe_str here is the belt to
    # that intake brace, mirroring the :4036-4037 verdict
    # coercion.
    high = [c for c in cli_classes
            if _safe_str(c["severity"]) == "high"]
    high_matched = [c for c in high
                    if (c["task"], c["defect_id"]) in control_keys]
    all_high_recovered = (len(high_matched) == len(high)) if high else False
    any_pending = any(
        not _report_adjudication_complete(rep) for rep in _reports
    )
    any_incomplete_coverage = any(
        # Gate 1 round-6 Q8 / P0-1: coverage_complete is REQUIRED
        # and explicit — a report whose adjudication omits the field
        # (or carries anything but True) is incomplete coverage.
        # The old code defaulted a missing field to True, so a
        # canonical batch with no coverage metadata at all enabled
        # final evaluation and fired the control kill.
        _bget(_adj_of(rep), "coverage_complete") is not True
        for rep in _reports
    )
    # Revalidate stored coverage against the raw evidence (Gate 1
    # round-7 Q8 / P0-2 — METHOD CORRECTION #4): a stored
    # coverage_complete=True is NOT sufficient when the report's raw
    # evidence is missing or contradicts it. Recompute coverage
    # from the report's own probe results and check outcomes and
    # reject inconsistent reports before any final kill is enabled.
    # A report adjudicated by adjudicate_report recomputes to the
    # same value unless it was mutated afterwards, so the recompute
    # is stable on unmutated reports and only catches stale or
    # hand-built flags.
    coverage_revalidation_failed = [
        _plain_task(rep) for rep in _reports
        if _bget(_adj_of(rep), "coverage_complete") is True
        and not _coverage_complete(rep)
    ]
    if coverage_revalidation_failed:
        any_incomplete_coverage = True
    # Batch completeness (Gate 1 round-4 Q8C, round-5 Q8A / P0-1):
    # the expected task roster is REQUIRED for a final evaluation,
    # and it must be the frozen ten-task roster
    # (select_tasks.SELECTED_10: uniqueness AND cardinality). An
    # arbitrary caller roster is diagnostic only. When the roster is
    # canonical, the reports must be exactly that set. Without a
    # canonical roster the batch is incomplete and the evaluation is
    # provisional (diagnostics only, no final kills).
    if expected_tasks is None:
        batch_complete = False
        batch_reason = ("no expected-task roster supplied; the "
                        "evaluation is provisional, not final")
    elif not _roster_is_canonical(expected_tasks):
        batch_complete = False
        batch_reason = (
            "expected-task roster "
            f"{sorted(_safe_str(t) for t in expected_tasks)} "
            "is not the frozen ten-task "
            f"roster {sorted(SELECTED_10)}; the evaluation is "
            "provisional, not final")
    else:
        present = {_plain_task(rep) for rep in _reports}
        # Wave 34 (sweep item 9, Worker C S1): compare on coerced
        # plain strs -- set(expected_tasks) hashes the
        # caller-supplied entries raw, so a roster entry whose
        # __hash__ raises (a str subclass with genuine
        # SELECTED_10 content, which _roster_is_canonical just
        # admitted via _safe_str, or a non-str object whose
        # __str__ is a roster name) crashes evaluate_batch with
        # a raw RuntimeError and no batch artifact. _plain_task
        # already returns plain strs (or None) for reports;
        # coerce the roster the same way (None stays None,
        # anything else via _safe_str, which cannot raise), so
        # nothing raw is ever hashed here. For plain-str
        # rosters the coerced set is identical to
        # set(expected_tasks), so no previously non-raising
        # answer changes; a changing-hash entry now compares by
        # its genuine content instead of failing closed.
        _expected_plain = {None if t is None else _safe_str(t)
                           for t in expected_tasks}
        batch_complete = present == _expected_plain
        batch_reason = (
            f"expected batch "
            f"{sorted(_safe_str(t) for t in expected_tasks)}, present "
            f"{sorted(_safe_str(t) for t in present)}")
    # Control-adjudication precondition (Gate 1 round-4 Q8D, round-5
    # Q8A / P0-1, round-6 Q8 / P0-2): the control kill requires an
    # explicit control-adjudication record (completion flag +
    # provenance identifier matching the frozen control batch). Without
    # it, or when it is incomplete or its provenance does not match,
    # the control kill is unevaluable. The record MUST name its
    # tasks: exactly the frozen ten-task roster (SELECTED_10) — ten
    # unique entries, no duplicates, no extras, no omissions. A
    # missing tasks field is an unmet precondition, not a pass.
    control_precondition = {"met": False, "reason": ""}
    if control_adjudication is None:
        control_precondition["reason"] = (
            "no control-adjudication record supplied")
    elif _bget(control_adjudication,
               "adjudication_complete") is not True:
        # Gate 1 round-7 Q8 / P1-6: strict Boolean — the string
        # "false" and numeric or otherwise malformed substitutes
        # must not satisfy final control preconditions. Truthiness
        # is not completion.
        control_precondition["reason"] = (
            "control adjudication is not complete")
    elif _safe_str(_bget(control_adjudication, "provenance")) \
            != FROZEN_CONTROL_BATCH:
        # Wave 31 (sweep S2): the raw != above invoked a hostile
        # __ne__ on a caller-supplied provenance value; compare
        # the coerced plain string instead (a non-str provenance
        # simply does not match the frozen batch).
        control_precondition["reason"] = (
            "control provenance "
            f"{_safe_str(_bget(control_adjudication, 'provenance'))!r} "
            "does not match "
            f"the frozen control batch {FROZEN_CONTROL_BATCH!r}")
    elif not _safe_isinstance(_bget(control_adjudication, "tasks"),
                              list):
        # Wave 31 (sweep S3): the plain isinstance() above looked
        # up __class__ on the caller-supplied tasks value, so a
        # hostile __getattribute__ raised inside the check itself.
        control_precondition["reason"] = (
            "control-adjudication record does not name its tasks; "
            "the control batch must cover exactly the frozen "
            f"ten-task roster {sorted(SELECTED_10)}")
    else:
        _ca_tasks = _bget(control_adjudication, "tasks")
        if (len(_ca_tasks) != len(SELECTED_10)
                or len(set(_ca_tasks)) != len(_ca_tasks)
                or set(_ca_tasks) != set(SELECTED_10)):
            control_precondition["reason"] = (
                "control-adjudication tasks "
                f"{sorted(_safe_str(t) for t in _ca_tasks)} do not cover "
                "exactly the frozen ten-task roster "
                f"{sorted(SELECTED_10)} (ten unique entries required)")
        else:
            control_precondition = {
                "met": True,
                "reason": (f"control adjudication complete, provenance "
                           f"{FROZEN_CONTROL_BATCH}"),
            }
    # Kill gating (Gate 1 round-3 Q8, round-4 Q8C/Q8D): every final
    # kill is blocked until adjudication, required coverage, and batch
    # completeness are established. The control kill additionally
    # requires at least one validated CLI defect and the
    # control-adjudication precondition.
    control_blocked = []
    if total == 0:
        control_blocked.append("no validated CLI defects")
    if any_pending:
        control_blocked.append("adjudications pending")
    if any_incomplete_coverage:
        control_blocked.append("incomplete coverage on some task(s)")
    if not batch_complete:
        control_blocked.append(f"partial batch ({batch_reason})")
    if not control_precondition["met"]:
        control_blocked.append(
            "control precondition unmet: "
            f"{control_precondition['reason']}")
    control_kill_evaluable = not control_blocked
    if not control_kill_evaluable:
        control_kill = None
        control_kill_reason = (
            "control kill unevaluable: " + "; ".join(control_blocked)
            + (". The zero-defects build condition handles the "
               "no-validated-defects case, not a control-recovery "
               "percentage." if total == 0 else ""))
    else:
        control_kill = bool(
            (recovery is not None and recovery >= 0.8)
            or all_high_recovered)
        control_kill_reason = (
            f"control recovery {recovery:.2f} "
            f"({len(matched)}/{total}); high-severity validated "
            f"defects {len(high)}, control found {len(high_matched)}")
    all_findings: list = []
    for rep in _reports:
        _rf = _bget(rep, "findings", [])
        if _rf is None:
            _rf = []
        try:
            all_findings.extend(list(_rf))
        except Exception:
            raise ValueError(
                "batch report findings must be a readable list")
    fp = _false_positive_rates(all_findings)
    # The batch false-positive kill is a FINAL kill: unevaluable
    # while any adjudication is pending, any coverage is incomplete,
    # or the batch is partial (Gate 1 round-3 Q8, round-4 Q8C). The
    # provisional batch FPR diagnostics are still reported. The
    # control-adjudication precondition does NOT gate the FP kill
    # (it concerns the control universe, not the CLI's flags), and
    # the zero-validated-defects case does not block it either.
    fp_blocked = [b for b in control_blocked
                  if b != "no validated CLI defects"
                  and not b.startswith("control precondition unmet")]
    fp_kill = ((fp["combined"] is not None and fp["combined"] > 0.5)
               if not fp_blocked else None)
    # A final evaluation is one whose roster was supplied and matched
    # exactly AND whose adjudications are all complete AND whose
    # coverage is complete on every task (Gate 1 round-4 Q8C,
    # round-6 Q8 / P0-1): a canonical batch with missing coverage
    # metadata or pending adjudications is not final — its kills are
    # unevaluable, so calling it final would mislabel provisional
    # diagnostics. The control-adjudication precondition does NOT
    # gate finality (it blocks only the control kill; the batch
    # false-positive kill can still be final without it).
    final_evaluation = (batch_complete and not any_pending
                        and not any_incomplete_coverage)
    # Per-task echo, built with the same unbound reads as above
    # (the comprehension below used to read rep/adj/c bound, so
    # a hostile report crashed the batch output after the kills
    # were already computed).
    _per_task = []
    for rep in _reports:
        _adj = _adj_of(rep)
        _vd = _bget(_adj, "validated_defects", [])
        if _vd is None:
            _vd = []
        try:
            _tdefects = list(_vd)
        except Exception:
            raise ValueError(
                "batch report adjudication is not readable")
        _thigh = 0
        for c in _tdefects:
            if not _safe_isinstance(c, dict):
                raise ValueError(
                    "validated defect class must be a dict")
            # Wave 31 (M4, second site): compare on the coerced
            # plain value -- _coerced_or already returns a plain
            # str (or None), and _safe_str here is the belt to
            # that intake brace.
            if _safe_str(_coerced_or(_bget(c, "adjudicated_severity"),
                                     _bget(c, "severity"))) == "high":
                _thigh += 1
        _per_task.append({
            "task": _plain_task(rep),
            "validated_defects": len(_tdefects),
            "validated_high": _thigh,
            # Wave 31 (M6): echo these executor-supplied fields
            # JSON-safe -- a set-valued pending_flags /
            # build_kill / stub_coverage stored verbatim survived
            # evaluate_batch and then crashed main()'s dump of
            # the batch result.
            "pending_flags": _json_safe_echo(
                _bget(_adj, "pending_flags", 0)),
            # Gate 1 wave-16 Q4: a crashed report contributes no
            # final build_kill to the batch output, even when a
            # stale pre-fix adjudication record on it claims
            # build_kill=True. The final kills are already
            # blocked above (any_pending via
            # _report_adjudication_complete, any_incomplete_
            # coverage via the stored flag plus the
            # _coverage_complete revalidation); this keeps the
            # per-task echo from surfacing the stale True.
            "build_kill": (None if _bget(rep, "audit_crashed") is True
                           else _json_safe_echo(
                               _bget(_adj, "build_kill"))),
            "stub_coverage": _json_safe_echo(
                _bget(rep, "stub_coverage")),
        })
    return {
        "tasks_evaluated": len(_reports),
        "final_evaluation": final_evaluation,
        "provisional": not final_evaluation,
        "batch_reason": batch_reason,
        "control_precondition": control_precondition,
        "cli_validated_defects": total,
        "cli_validated_high": len(high),
        "control_matched_defects": len(matched),
        "control_recovery": recovery,
        "control_all_high_recovered": all_high_recovered,
        "control_kill_evaluable": control_kill_evaluable,
        "control_kill": control_kill,
        "control_kill_reason": control_kill_reason,
        "false_positive_rate": fp["combined"],
        "false_positive_rate_dynamic": fp["dynamic"],
        "false_positive_rate_static": fp["static"],
        "false_positive_kill": fp_kill,
        "any_pending_adjudications": any_pending,
        "any_incomplete_coverage": any_incomplete_coverage,
        "coverage_revalidation_failed_tasks":
            coverage_revalidation_failed,
        "batch_complete": batch_complete,
        "per_task": _per_task,
    }


def _write_minimal_crash_report(task_out: str, report: dict) -> None:
    """Minimal valid crash report (Gate 1 wave 24, agent review 1
    Observation 2): used ONLY when the full crash report could
    not be written — the report still holds an unserializable
    value despite validation, or the disk failed. Built from
    plain strings and counts only, never from the report's
    executor-supplied values, so it cannot fail the same way
    the full dump did. Written atomically via _write_report.
    Gate 1 wave 25 (agent review 8 F3): the counts stay the
    zero dict that matches the empty findings list — the
    wave-24 code overwrote them with the real counts from
    the original findings, so a counts-trusting reader saw
    confirmed defects with no evidence attached. A crashed
    audit emits no findings (F2), so the minimal report's
    counts are zero by construction. check_outcomes carries
    all six checks as INCONCLUSIVE rather than {} so a
    reader cannot mistake "no outcomes recorded" for
    "no checks ran"."""
    crash = report.get("crash")
    if not isinstance(crash, dict):
        crash = {}
    minimal: dict = {
        "task": _safe_str(report.get("task", "")),
        "audit_crashed": True,
        "crash": {"error": _safe_str(crash.get("error", "")),
                  "phase": _safe_str(crash.get("phase", ""))},
        "counts": {"raw_findings": 0, "confirmed": 0, "suspected": 0,
                   "confirmed_high": 0},
        "findings": [],
        "check_outcomes": {
            name: {"outcome": "INCONCLUSIVE",
                   "reason": "audit crashed; the full report "
                             "could not be written"}
            for name in _ALL_CHECKS},
        "notes": ["audit crashed; the full report could not be "
                  "written (see crash record)"],
    }
    # Gate 1 wave 25 / Fix 7 (R8 F4): carry a double-fault record
    # through to the minimal report -- without these fields the
    # write failure is invisible in the phase label.
    if crash.get("write_failed") is True:
        minimal["crash"]["write_failed"] = True
        minimal["crash"]["write_error"] = _safe_str(
            crash.get("write_error", ""))
        minimal["crash"]["original_phase"] = _safe_str(
            crash.get("original_phase", ""))
        minimal["crash"]["original_error"] = _safe_str(
            crash.get("original_error", ""))
        minimal["notes"].append(
            "the crash report itself could not be written "
            "(see crash.write_error); this minimal report was "
            "written instead")
    # Gate 1 wave 25 (agent review 8 F3): do NOT copy the real
    # counts here — the minimal report writes findings [], so
    # its counts must be the zero dict above, never the real
    # counts beside an empty findings list.
    _write_report(task_out, minimal)
    # Fix round 4 (R6): a (minimal) report exists now — see
    # _finish_report.
    _remove_heartbeat(task_out)


def _write_json_atomic(path: str, payload: dict,
                       tmp_prefix: str = ".report-") -> None:
    """Atomic JSON write (Gate 1 wave 26, R8 F1/O3): json.dump
    into a temp file in the same directory, then os.replace
    -- the exact _write_report behavior, shared so the batch
    summary write (main audit-all) gets the same guarantee. A
    failed write leaves either the previous valid file or none
    at all -- never a truncated partial.
    Gate 1 wave 27 (agent review 1 Finding N2): allow_nan=False,
    so a non-finite float that reaches this boundary anyway
    raises ValueError instead of shipping invalid JSON with bare
    NaN / Infinity tokens -- the intake (_plain_copy /
    _non_json_serializable_paths) is the real guard; this is
    defense in depth at the write boundary."""
    task_out = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(dir=task_out, prefix=tmp_prefix,
                                    suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, allow_nan=False)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _write_report(task_out: str, report: dict) -> None:
    """Atomic report write (Gate 1 wave 24, agent review 1
    Observation 2): json.dump into a temp file in the same
    directory, then os.replace. A failing dump used to leave a
    truncated partial report.json on disk — json.dump opens the
    file and fails mid-write, and the crash handler's fallback
    re-attempted the same dump and failed identically. Now a
    failed write leaves either the previous valid report.json or
    none at all — never a truncated partial."""
    _write_json_atomic(os.path.join(task_out, "report.json"), report,
                       tmp_prefix=".report-")


def _validate_task_dir(task_dir: str) -> str | None:
    """Up-front task-directory validation (fix round 2026-11-22,
    R6 F1). Returns an error message, or None when the directory is
    auditable: it must exist, be a directory, and contain
    tests/*.py. Without this a missing task dir silently "audited"
    to a zero-count success report (exit 0, "done: 0 confirmed")."""
    if not os.path.exists(task_dir):
        return f"task directory not found: {task_dir}"
    if not os.path.isdir(task_dir):
        return f"task directory is not a directory: {task_dir}"
    if not _test_files(task_dir):
        return (f"task directory has no tests/*.py: {task_dir}; "
                "nothing audited")
    return None


def _clean_error(message: str) -> int:
    """Print a clean CLI error (no traceback) and return exit 2."""
    _progress_print(f"averth grade: error: {message}", file=sys.stderr)
    return 2


class _CleanCliError(Exception):
    """A file/dir error that must surface as a clean
    `averth grade: error:` line with exit 2, never a traceback
    (fix round 2026-11-22, R6 F3; prefix unified to
    \"averth grade: error:\" in fix round 3, R6 R2, so custom
    errors name the same program as argparse's)."""


def _read_json_file(path: str, what: str):
    """Read and parse a JSON file, raising _CleanCliError on any
    open/parse failure."""
    try:
        with open(path) as f:
            return json.load(f)
    except OSError as exc:
        raise _CleanCliError(f"{what} not found: {path} ({exc})") from exc
    except ValueError as exc:
        raise _CleanCliError(
            f"{what} is not valid JSON: {path} ({exc})") from exc


def main(argv: list[str] | None = None) -> int:
    # Fix round 2026-11-22 (R6 F4): prog is "averth grade" so usage
    # and error lines name what the user typed (there is no ggate
    # binary in this install); subparsers inherit "averth grade
    # audit", etc.
    ap = argparse.ArgumentParser(prog="averth grade", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_audit = sub.add_parser("audit", help="audit one task directory")
    p_audit.add_argument(
        "task_dir",
        help="task directory to audit (must exist and contain "
             "tests/*.py)")
    p_audit.add_argument(
        "--out", required=True,
        help="directory for the audit output; the report lands at "
             "<out>/<task>/report.json")
    p_audit.add_argument(
        "--timeout", type=int, default=600,
        help="per-step timeout in seconds (default 600)")
    p_audit.add_argument(
        "--oracle-runs", type=int, default=3,
        help="how many times the reference solution is run "
             "(default 3; at least 2 — fewer cannot confirm findings)")
    p_audit.add_argument("--backend", choices=["docker", "chroot"],
                         default="chroot",
                         help="execution backend (default chroot; "
                         "docker is untested on this VM)")
    p_audit.add_argument(
        "--variants", action="store_true",
        help="also run the variant pass: deterministic close "
             "variants of the gutted submission (whitespace, "
             "comment-only, bare pass/None, empty JSON, CRLF/BOM, "
             "renamed path) are graded as extra probes and "
             "reported as the variant_resistance check")

    p_all = sub.add_parser("audit-all", help="audit several tasks")
    p_all.add_argument(
        "tasks_root",
        help="directory holding one subdirectory per task")
    p_all.add_argument("--tasks", required=True,
                       help="comma-separated task names under "
                       "<tasks-root>")
    p_all.add_argument(
        "--out", required=True,
        help="directory for the audit output; each report lands at "
             "<out>/<task>/report.json, plus summary.json")
    p_all.add_argument(
        "--timeout", type=int, default=600,
        help="per-step timeout in seconds (default 600)")
    p_all.add_argument(
        "--oracle-runs", type=int, default=3,
        help="how many times the reference solution is run "
             "(default 3; at least 2 — fewer cannot confirm findings)")
    p_all.add_argument("--backend", choices=["docker", "chroot"],
                       default="chroot",
                       help="execution backend (default chroot; "
                       "docker is untested on this VM)")
    p_all.add_argument(
        "--variants", action="store_true",
        help="also run the variant pass on every task (see "
             "audit --variants)")

    p_cmp = sub.add_parser(
        "compare",
        help="compare two versions of a task set: audit both "
             "(base probes plus the variant pass) and diff the "
             "per-test probe verdicts into release buckets "
             "(CLEAR / SEND BACK / NEEDS JUDGMENT)")
    p_cmp.add_argument(
        "before",
        help="the earlier version: a task directory, or a root "
             "whose subdirectories are tasks")
    p_cmp.add_argument(
        "after",
        help="the revised version, same shape as BEFORE")
    p_cmp.add_argument(
        "--out", required=True,
        help="directory for the comparison output: the two audit "
             "trees under <out>/before and <out>/after, plus "
             "compare.json and compare.md")
    p_cmp.add_argument(
        "--timeout", type=int, default=600,
        help="per-step timeout in seconds (default 600)")
    p_cmp.add_argument(
        "--oracle-runs", type=int, default=3,
        help="how many times the reference solution is run "
             "(default 3; at least 2, as for audit)")
    p_cmp.add_argument("--backend", choices=["docker", "chroot"],
                       default="chroot",
                       help="execution backend (default chroot; "
                       "docker is untested on this VM)")

    p_adj = sub.add_parser("adjudicate",
                           help="apply human adjudication to a report.json")
    p_adj.add_argument("report")
    p_adj.add_argument("--decisions", required=True,
                       help="JSON file: {evidence_id: {disposition, "
                       "defect_id, severity, note}}; optional top-level "
                       "coverage_exceptions {test_id: reason} records "
                       "human-assessed unassessable tests")
    p_adj.add_argument("--out", required=True)

    p_batch = sub.add_parser(
        "batch-evaluate",
        help="batch-level kill evaluation over adjudicated reports "
             "(control kill + batch false-positive rates)")
    p_batch.add_argument("--reports", required=True,
                         help="directory holding one report.json per "
                         "task (in <task>/report.json subdirectories)")
    p_batch.add_argument("--control", required=True,
                         help="JSON file with the adjudicated control "
                         "defect classes: a list of "
                         "{task, defect_id, severity}, or "
                         "{\"control_defects\": [...]}")
    p_batch.add_argument("--expected-tasks", default=None,
                         help="comma-separated task names the batch must "
                         "contain exactly (the frozen ten-task roster, "
                         "select_tasks.SELECTED_10); any other roster is "
                         "diagnostic only, not a final evaluation")
    p_batch.add_argument("--control-adjudication", default=None,
                         help="JSON file with the control-adjudication "
                         "record {adjudication_complete, provenance, "
                         "tasks} for the frozen control batch; without "
                         "it the control kill is unevaluable "
                         "(Gate 1 round-4 Q8D)")
    p_batch.add_argument("--out", required=True)

    sub.add_parser("selftest",
                   help="run the bundled tests (Linux; see docs/grader-gate.md)")
    p_selftest = sub.choices["selftest"]

    # Fix round 3 2026-11-22 (R6 R3/R4): name the offending flag
    # instead of argparse's misleading stock text. A leading flag
    # (e.g. `averth grade --bogus`, `--timeout 5`) used to report
    # "the following arguments are required: cmd" / "invalid
    # choice: '5'"; an unknown flag after a subcommand (e.g.
    # `audit --badflag` with no task_dir) used to report the
    # missing task_dir instead of the flag. Both are stock
    # argparse behavior with required subparsers: the
    # required-argument check fires before the unknown-argument
    # check, so parse_known_args alone does not fix it either.
    # Intercept before parsing instead: a leading option-like
    # token errors naming it, and any option-like token after a
    # named subcommand that is not one of that subparser's flags
    # (allowing argparse's unambiguous long-option abbreviations)
    # errors naming it. -h/--help still reach argparse's help;
    # "--" is left alone so argparse handles it. Values of
    # value-taking options are skipped, so `--out --weird` still
    # gets argparse's own "expected one argument" error.
    _argv = list(sys.argv[1:]) if argv is None else list(argv)
    _parsers = {"audit": p_audit, "audit-all": p_all,
                "compare": p_cmp,
                "adjudicate": p_adj, "batch-evaluate": p_batch,
                "selftest": p_selftest}
    if _argv and _argv[0].startswith("-") and _argv[0] not in (
            "-h", "--help", "--"):
        ap.error(f"unrecognized arguments: {_argv[0]}")
    if _argv and _argv[0] in _parsers:
        _sub = _parsers[_argv[0]]
        _known = set()
        _takes_value = set()
        for _action in _sub._actions:
            for _opt in _action.option_strings:
                _known.add(_opt)
                if _action.nargs != 0:
                    _takes_value.add(_opt)

        def _is_known(_name):
            if _name in _known:
                return True
            if _name.startswith("--"):
                return sum(1 for _o in _known
                           if _o.startswith(_name)) == 1
            return False

        _expect_value = False
        for _tok in _argv[1:]:
            if _expect_value:
                _expect_value = False
                continue
            if _tok == "--":
                break
            if _tok.startswith("-") and _tok != "-":
                _name = _tok.split("=", 1)[0]
                if _is_known(_name):
                    if "=" not in _tok and _name in _takes_value:
                        _expect_value = True
                else:
                    _sub.error(
                        f"unrecognized arguments: {_tok}")
    args = ap.parse_args(_argv)
    if args.cmd == "selftest":
        from importlib.metadata import PackageNotFoundError, version
        try:
            pytest_version = version("pytest")
        except PackageNotFoundError:
            pytest_version = None
        if pytest_version != "8.4.1":
            _progress_print(
                "averth grade: error: selftest requires pytest==8.4.1 "
                f"(found {pytest_version or 'none'}). Install it with "
                f"{sys.executable} -m pip install pytest==8.4.1",
                file=sys.stderr)
            return 2
        import unittest
        import glob
        tests_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "tests")
        loader = unittest.TestLoader()
        # Fix round 2026-11-22 (R8 F5 / R3 O1): the discover pattern
        # used to be "test_ggate.py" only, silently dropping the 36
        # round-12 tests in test_ggate_round12_*.py. Widen to
        # test*.py so selftest covers the whole suite.
        suite = loader.discover(tests_dir, pattern="test*.py")
        # Selftest meta-check (R8 F5): a future split file must not
        # silently drop out again — the whole-suite count must equal
        # the sum of the per-file counts.
        total = suite.countTestCases()
        per_file = 0
        for path in sorted(glob.glob(
                os.path.join(tests_dir, "test_*.py"))):
            per_file += loader.discover(
                tests_dir, pattern=os.path.basename(path)).countTestCases()
        if per_file != total:
            _progress_print(
                "averth grade: error: selftest discovery mismatch: "
                f"test*.py found {total} tests but the test files "
                f"hold {per_file}; a test file is dropping out of "
                "selftest",
                file=sys.stderr)
            return 1
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    if args.cmd == "adjudicate":
        # Reads are clean errors (R6 F3: missing file -> exit 2, no
        # traceback). A ValueError from the write (non-finite float in
        # malformed evidence) propagates: Wave-28 requires the caller
        # to see it, and _write_json_atomic already leaves a seeded
        # --out untouched on failure.
        try:
            report = _read_json_file(args.report, "report")
            decisions = _read_json_file(args.decisions, "decisions")
        except _CleanCliError as exc:
            return _clean_error(str(exc))
        adjudicate_report(report, decisions)
        try:
            _write_json_atomic(args.out, report)
        except OSError as exc:
            return _clean_error(f"adjudicate failed: {exc}")
        adj = report["adjudication"]
        _progress_print(json.dumps(adj, indent=2))
        return 0

    if args.cmd == "batch-evaluate":
        try:
            reports = []
            try:
                entries = sorted(os.listdir(args.reports))
            except OSError as exc:
                raise _CleanCliError(
                    f"reports directory not found: {args.reports} "
                    f"({exc})") from exc
            for entry in entries:
                path = os.path.join(args.reports, entry, "report.json")
                if os.path.isfile(path):
                    reports.append(_read_json_file(
                        path, f"report {entry}/report.json"))
            if not reports:
                _progress_print(f"ERROR: no report.json files under {args.reports}",
                                file=sys.stderr)
                return 2
            control_data = _read_json_file(args.control, "control file")
            if isinstance(control_data, dict):
                control_defects = control_data.get("control_defects", [])
            else:
                control_defects = control_data
            expected = ([n.strip() for n in args.expected_tasks.split(",")
                         if n.strip()]
                        if args.expected_tasks else None)
            control_adj = None
            if args.control_adjudication:
                control_adj = _read_json_file(
                    args.control_adjudication,
                    "control-adjudication file")
            try:
                result = evaluate_batch(reports, control_defects,
                                        expected_tasks=expected,
                                        control_adjudication=control_adj)
            except ValueError as exc:
                _progress_print(f"ERROR: {exc}", file=sys.stderr)
                return 2
        except _CleanCliError as exc:
            return _clean_error(str(exc))
        # Write-time ValueError (non-finite float in malformed
        # evidence) propagates, as Wave-28 requires; only a write
        # OSError is a clean CLI error.
        try:
            _write_json_atomic(args.out, result)
        except OSError as exc:
            return _clean_error(f"batch-evaluate failed: {exc}")
        _progress_print(json.dumps(result, indent=2))
        return 0

    global EXECUTOR
    # A confirmed/high rejection needs at least two completed,
    # consistent oracle runs (Gate 1 round-4 Q2A); the CLI rejects
    # --oracle-runs below 2 for assessments that issue confirmed
    # findings, rather than producing a report that looks complete
    # but cannot confirm anything. Argument validation runs before
    # the backend check, so the rejection is environment-independent.
    if args.cmd in ("audit", "audit-all", "compare") \
            and args.oracle_runs < 2:
        _progress_print(f"ERROR: --oracle-runs={args.oracle_runs} < 2; an audit "
                        "needs at least two oracle runs to issue confirmed "
                        "findings (Gate 1 round-4 Q2A).",
                        file=sys.stderr)
        return 2
    EXECUTOR = chroot_runner if args.backend == "chroot" else runner
    if args.backend == "chroot":
        # Fix round 2026-11-22 (R8 F6): require root up front, with
        # the explicit error, instead of dying midway on a mount /
        # chroot failure. getattr: tests rebind ggate.chroot_runner
        # to stub executors that have no require_root; the real
        # module always does.
        _require_root = getattr(chroot_runner, "require_root", None)
        if callable(_require_root):
            try:
                _require_root()
            except Exception as exc:
                return _clean_error(str(exc))
    if not EXECUTOR.available():
        _progress_print(f"ERROR: backend {args.backend} is not available on this VM.",
                        file=sys.stderr)
        return 2

    # Fix round 2026-11-22 (R8 F1): one-line trust warning at the
    # start of every chroot audit / audit-all run.
    if args.backend == "chroot":
        _progress_print(
            "WARNING: audit only tasks you have reviewed — task code "
            "runs as host root and can escape the chroot; a malicious "
            "task compromises the host.",
            file=sys.stderr)

    # Fix round 2026-11-22 (R6 F3): a bad --out fails fast with a
    # clean error, before any audit starts, instead of a traceback
    # from makedirs inside audit_task.
    if os.path.exists(args.out) and not os.path.isdir(args.out):
        return _clean_error(f"--out is not a directory: {args.out}")
    try:
        os.makedirs(args.out, exist_ok=True)
    except OSError as exc:
        return _clean_error(
            f"cannot create --out directory {args.out}: {exc}")

    if args.cmd == "audit":
        # Fix round 2026-11-22 (R6 F1): validate the task dir up
        # front — a missing / non-directory / test-less task dir
        # exits 2 with a clean error, writes no done: line and no
        # zero-count success report.
        _task_error = _validate_task_dir(args.task_dir)
        if _task_error is not None:
            return _clean_error(_task_error)
        # Fix round 4 2026-11-22 (R6): surface a previous
        # silent death before starting — a heartbeat with no
        # report means the last audit of this task died
        # mid-flight (SIGKILL / OOM / group kill / VM loss).
        # The guard below still cannot catch that death while
        # it happens; the heartbeat + this warning make sure no
        # death stays silent past the next run.
        _stale_note = _stale_heartbeat_note(args.out, args.task_dir)
        if _stale_note is not None:
            _progress_print(f"averth grade: warning: {_stale_note}",
                            file=sys.stderr, flush=True)
        # Wave 15 / Fix 2: a crashed audit writes a partial
        # report.json but must exit 1 — automation must not
        # mistake an incomplete audit for success (mirrors the
        # audit-all rule below).
        # Fix round 3 2026-11-22 (R6 R5): audit_task catches
        # Exception only, so a BaseException (SystemExit /
        # KeyboardInterrupt) inside the audit used to bypass the
        # crash handler and die silently — exit 1, no report, no
        # message (seen once, R6 run 1, never reproduced). Print
        # the cause to stderr, then re-raise so the exit code is
        # unchanged. This cannot catch a SIGKILL/OOM kill: no
        # Python handler runs then, and the death stays silent.
        try:
            if args.variants:
                rep = audit_task(args.task_dir, args.out, args.timeout,
                                 args.oracle_runs, variant_pass=True)
            else:
                rep = audit_task(args.task_dir, args.out, args.timeout,
                                 args.oracle_runs)
        except OSError as exc:
            return _clean_error(f"audit failed: {exc}")
        except BaseException as exc:
            _progress_print(
                "averth grade: error: audit died: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr)
            raise
        return 1 if rep.get("audit_crashed") else 0

    if args.cmd == "compare":
        # Version comparison (2026-12-05): audit both sides with
        # the variant pass on, then diff the reports. A side may be
        # a single task directory or a root of task directories.
        # A task missing on one side is not an error: its missing
        # report lands it in NEEDS JUDGMENT. A crashed audit still
        # yields its partial report (audit_task guarantees one)
        # but fails the command, as for audit / audit-all.
        from averth.grader import compare as _compare_mod
        for _side in ("before", "after"):
            _path = getattr(args, _side)
            if not os.path.isdir(_path):
                return _clean_error(
                    f"compare {_side} is not a directory: {_path}")
        _task_maps = {
            "before": dict(_compare_mod.resolve_tasks(args.before)),
            "after": dict(_compare_mod.resolve_tasks(args.after)),
        }
        if not _task_maps["before"] and not _task_maps["after"]:
            return _clean_error(
                "compare found no tasks (a task directory, or a "
                "root whose subdirectories are tasks, with "
                f"tests/*.py) on either side: {args.before}, "
                f"{args.after}")
        _names = sorted(set(_task_maps["before"])
                        | set(_task_maps["after"]))
        _reports: dict = {"before": {}, "after": {}}
        _failed = False
        for _name in _names:
            for _side in ("before", "after"):
                _task_dir = _task_maps[_side].get(_name)
                if _task_dir is None:
                    _reports[_side][_name] = None
                    continue
                try:
                    _rep = audit_task(
                        _task_dir, os.path.join(args.out, _side),
                        args.timeout, args.oracle_runs,
                        variant_pass=True)
                except OSError as exc:
                    return _clean_error(f"compare failed: {exc}")
                except BaseException as exc:
                    _progress_print(
                        "averth grade: error: compare died: "
                        f"{type(exc).__name__}: {exc}",
                        file=sys.stderr)
                    raise
                _reports[_side][_name] = _rep
                if _rep.get("audit_crashed"):
                    _failed = True
        _diff = _compare_mod.diff_reports(
            _reports["before"], _reports["after"],
            before_label=os.path.abspath(args.before),
            after_label=os.path.abspath(args.after))
        try:
            _write_json_atomic(
                os.path.join(args.out, "compare.json"), _diff,
                tmp_prefix=".compare-")
            with open(os.path.join(args.out, "compare.md"), "w",
                      encoding="utf-8") as _fh:
                _fh.write(_compare_mod.render_markdown(_diff))
        except OSError as exc:
            return _clean_error(f"compare failed: {exc}")
        _progress_print(_compare_mod.render_markdown(_diff))
        return 1 if _failed else 0

    names = [n.strip() for n in args.tasks.split(",") if n.strip()]
    summary = {}
    failed = []
    for name in names:
        task_dir = os.path.join(args.tasks_root, name)
        _task_error = _validate_task_dir(task_dir)
        if _task_error is not None:
            # A missing / test-less task in a batch is a per-task
            # failure, not a batch abort (R6 F1).
            _progress_print(f"[{name}] ERROR: {_task_error}",
                            file=sys.stderr, flush=True)
            summary[name] = {"error": _task_error}
            failed.append(name)
            continue
        # Fix round 4 (R6): same stale-death warning as the
        # single-audit branch above.
        _stale_note = _stale_heartbeat_note(args.out, task_dir)
        if _stale_note is not None:
            _progress_print(f"averth grade: warning: {_stale_note}",
                            file=sys.stderr, flush=True)
        try:
            if args.variants:
                rep = audit_task(task_dir, args.out, args.timeout,
                                 args.oracle_runs, variant_pass=True)
            else:
                rep = audit_task(task_dir, args.out, args.timeout,
                                 args.oracle_runs)
            summary[name] = rep["counts"]
            if rep.get("audit_crashed"):
                # A crashed task writes a partial report.json (so
                # its counts are recorded) but still counts as a
                # failed task for the batch exit code. The summary
                # entry keeps the Gate 1 re-run Q6-F "error" key
                # (a task that cannot even build must be visible
                # as a failure) alongside the partial counts.
                _progress_print(f"[{name}] ERROR: audit crashed during "
                      f"{(rep.get('crash') or {}).get('phase')}",
                      file=sys.stderr, flush=True)
                summary[name] = {
                    "error": str(
                        (rep.get("crash") or {}).get(
                            "error", "audit crashed"))[:500],
                    "counts": rep["counts"],
                }
                failed.append(name)
        except Exception as exc:  # noqa: BLE001 - record and continue
            _progress_print(f"[{name}] ERROR: {exc}", file=sys.stderr, flush=True)
            summary[name] = {"error": str(exc)[:500]}
            failed.append(name)
        except BaseException as exc:
            # Fix round 4 2026-11-22 (R8 V3-F1): this guard MUST
            # come after `except Exception` — Python matches
            # handlers in order and BaseException matches every
            # Exception, so when this guard was first (fix round
            # 3) the record-and-continue branch above was dead
            # code and one task's plain ValueError aborted the
            # whole batch with no summary.json. Same silent-death
            # guard as the single-audit branch above — a
            # BaseException inside the audit must name itself on
            # stderr before propagating, instead of dying with no
            # message and no summary. The batch aborts; the exit
            # code is unchanged by the re-raise.
            _progress_print(
                f"averth grade: error: audit died: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr)
            raise
    try:
        _write_json_atomic(os.path.join(args.out, "summary.json"),
                           summary, tmp_prefix=".summary-")
    except Exception as exc:  # noqa: BLE001 - best effort; keep exit code
        _progress_print(f"[{args.out}] summary write failed: {exc}",
                        file=sys.stderr)
    _progress_print(json.dumps(summary, indent=2))
    # A nonzero exit when any requested task failed to audit
    # (Gate 1 re-run Q6-F): automation must not mistake an incomplete
    # batch for a successful completion.
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
