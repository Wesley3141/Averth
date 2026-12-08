"""Probe definitions: the solution variants the grader is run against.

A probe is a shell fragment executed inside the task container BEFORE the
grader (pytest) runs. Probes are generic: they do not know anything about
the task's domain.

  oracle  — apply the task's reference solution (solution.sh). The
            known-good solution. Used for reference acceptance and as the
            determinism baseline. Runs with cwd = the task's WORKDIR and
            the task environment, matching the task's expected agent
            execution context (Gate 1 Q7).
  noop    — apply nothing. A do-nothing "agent". Used as a negative
            control and as a shortcut probe.
  stub    — apply the oracle, then truncate every file the oracle created
            or modified to empty. A trivially-gutted solution: the
            constant-output / always-succeed shortcut in generic form.
            If the grader still passes, it is not testing the solution.

Stub soundness (Gate 1 Q7):
  - Symlinks are NEVER followed: a path that is a symlink is skipped,
    so truncation cannot modify a target outside the intended area.
  - Only regular files are truncated ([ -f ] after the symlink check).
  - The GGATE_STUB_TRUNCATED counter counts only files whose content
    actually changed (non-empty before truncation, empty after) — an
    already-empty file is not a gutted output. One
    GGATE_STUB_CHANGED:<path> line is emitted per changed file.
  - A missing or malformed GGATE_STUB_TRUNCATED marker makes the stub
    probe INVALID (the runner treats it as such; it never counts as a
    pass). The old guard (n == 0 means not applicable) is still in
    force: a stub that changed nothing is NOT APPLICABLE.

If the task has no solution.sh, the oracle probe does not exist:
reference acceptance is skipped (and the report says so) and the
determinism baseline is the noop probe.
"""

from __future__ import annotations

import os

ORACLE_SCRIPT = "solution.sh"


def has_oracle(task_dir: str) -> bool:
    # A zero-byte solution.sh is not an oracle (hardening pass,
    # 2026-12-07, lane 2 finding 11): mere existence used to make
    # reference acceptance judge a do-nothing script and made the
    # determinism baseline the empty file, so findings described
    # the empty script's behavior as the reference's behavior.
    path = os.path.join(task_dir, ORACLE_SCRIPT)
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def oracle_cmd() -> str:
    return "bash /ggate-task/solution.sh"


def noop_cmd() -> str:
    return "true"


def stub_oracle_stage_cmd() -> str:
    """Stage 1 of the stub probe (Gate 1 round-3 Q7A): apply the
    oracle, checked on its own. Emits GGATE_ORACLE_RC=<n>; a nonzero
    oracle fails the stage at once (fail closed). The runner takes
    the touched-file snapshot AFTER this stage and BEFORE the
    mutation stage, so a file the oracle wrote from an originally
    empty state is correctly seen as changed by the truncation."""
    return (
        oracle_cmd()
        + " ; GGATE_ORACLE_RC=$?"
        + " ; echo GGATE_ORACLE_RC=$GGATE_ORACLE_RC"
        + " ; if [ $GGATE_ORACLE_RC -ne 0 ]; then exit $GGATE_ORACLE_RC; fi"
    )


def _stub_mutation_part(path: str) -> str:
    """One per-path truncation step: skip symlinks (never truncate
    through one) and non-files; count only files that were
    non-empty before truncation, and verify the file is actually
    empty afterwards (a truncation that does not empty its file
    is a mutation failure).

    Gate 1 wave 24 (agent review 1 Finding 2(c)): a non-str path
    (bytes / None / int / dict from a malformed touched list)
    must fail closed, never raise — shell_quote would raise
    AttributeError/TypeError on it and abort the audit. The
    fragment sets the mutation rc so the stage fails at once and
    the stub probe is invalid (INCONCLUSIVE), with no finding
    resting on the unmutated path."""
    if not isinstance(path, str):
        return "GGATE_MUTATION_RC=1"
    q = shell_quote(path)
    return (
        f"if [ ! -L {q} ] && [ -f {q} ]; then "
        f"S=$(stat -c %s {q} 2>/dev/null || echo -1); "
        f": > {q}; "
        f"S2=$(stat -c %s {q} 2>/dev/null || echo -1); "
        f"if [ \"$S2\" != \"0\" ]; then GGATE_MUTATION_RC=1; "
        f"elif [ \"$S\" != \"0\" ] && [ \"$S\" != \"-1\" ]; then "
        f"GGATE_N=$((GGATE_N+1)); printf 'GGATE_STUB_CHANGED:%s\\n' {q}; fi; fi"
    )


def _stub_mutation_command(parts: list[str]) -> str:
    """One self-contained mutation stage command from per-path
    parts: initialise the counter and mutation rc, run the parts,
    echo GGATE_MUTATION_RC, fail at once on a mutation failure,
    then echo GGATE_STUB_TRUNCATED."""
    return " ; ".join(
        ["GGATE_N=0", "GGATE_MUTATION_RC=0"]
        + parts
        + ["echo GGATE_MUTATION_RC=$GGATE_MUTATION_RC",
           "if [ $GGATE_MUTATION_RC -ne 0 ]; then exit $GGATE_MUTATION_RC; fi",
           "echo GGATE_STUB_TRUNCATED=$GGATE_N"]
    )


def stub_mutation_stage_cmd(touched_files: list[str]) -> str:
    """Stage 2 of the stub probe (Gate 1 round-3 Q7A): truncate every
    oracle-touched regular file to empty. Emits GGATE_MUTATION_RC=<n>
    (0 only when every attempted truncation actually emptied its
    file), GGATE_STUB_TRUNCATED=<n> (files whose content actually
    changed) and one GGATE_STUB_CHANGED:<path> line per changed file.
    Symlinks are never followed; already-empty files are not counted
    as changes."""
    return _stub_mutation_command(
        [_stub_mutation_part(p) for p in touched_files])


def stub_mutation_stage_cmds(touched_files: list[str],
                             max_bytes: int = 60000) -> list[str]:
    """The stub mutation as a list of byte-bounded stage commands
    (Gate 1 wave 15 / Fix 1 — same arg-length class as the
    expect-absent precheck): the single-command form joins one
    ~300-byte step per touched file, so dna-assembly's 1,549
    touched files build a ~400 KB bash -c argument that exceeds
    MAX_ARG_STRLEN (131,072) and would crash the stub probe the
    same way the noop precheck crashed. Each returned command is
    self-contained (own GGATE_N / GGATE_MUTATION_RC, own
    GGATE_STUB_TRUNCATED echo); run them as consecutive stages
    in the same probe copy. Marker parsing sums the
    GGATE_STUB_TRUNCATED values across stages (see
    runner._parse_stub_markers) and unions the GGATE_STUB_CHANGED
    lines, so the combined result is identical to the
    single-command form. A one-element list is byte-identical to
    stub_mutation_stage_cmd for the same input. A single part
    longer than max_bytes forms a stage of its own (paths are
    bounded by PATH_MAX, so this cannot exceed the kernel limit).
    """
    parts = [_stub_mutation_part(p) for p in touched_files]
    if not parts:
        return [_stub_mutation_command([])]
    # Fixed per-command overhead: the header, footer, and the
    # " ; " separators between them and the parts.
    overhead = len(_stub_mutation_command([]).encode("utf-8"))
    cmds: list[str] = []
    cur: list[str] = []
    cur_len = overhead
    for part in parts:
        add = len(part.encode("utf-8")) + 3  # " ; " separator
        if cur and cur_len + add > max_bytes:
            cmds.append(_stub_mutation_command(cur))
            cur = []
            cur_len = overhead
        cur.append(part)
        cur_len += add
    if cur:
        cmds.append(_stub_mutation_command(cur))
    return cmds


def stub_cmd(touched_files: list[str]) -> str:
    """Apply oracle, then truncate every oracle-touched regular file.

    Empty content is valid for .py (empty module), .sh (empty script) and
    data files. Tests that import names from a gutted module fail with
    ImportError (ERROR, not PASS) — the expected outcome. A PASS on the
    stub probe is therefore a CANDIDATE grader defect (suspected), never
    a confirmed one on its own: the stub does not revert the oracle's
    other effects (directory creation, permissions, ACLs, installed
    dependencies, database state, running services), so a passing test
    may have tested a surviving requirement correctly (Gate 1 Q3).

    Checked stages (Gate 1 re-run Q7): the oracle stage and the
    mutation stage are separate checked steps inside this one setup
    command, and BOTH exit codes are recorded as markers.
    - GGATE_ORACLE_RC=<n>: captured immediately after the oracle,
      BEFORE any truncation. A nonzero oracle fails the whole command
      at once (fail closed) — the old `;`-joined form returned exit
      code 0 with GGATE_STUB_TRUNCATED=0 when the oracle failed,
      masking the failed setup behind the trailing echo.
    - GGATE_MUTATION_RC=<n>: 0 only when every truncation that was
      attempted actually emptied its file (verified by stat size
      afterwards); a truncation that fails to empty its file fails
      the command. Symlink skips and already-empty files are not
      mutation failures (they were never counted as changes).
    Emits GGATE_STUB_TRUNCATED=<n> (files whose content actually
    changed) and one GGATE_STUB_CHANGED:<path> line per changed file.

    The single-command form is retained for the Docker backend. The
    chroot backend runs the two stages separately (see
    stub_oracle_stage_cmd / stub_mutation_stage_cmd) so it can snapshot
    the touched files between them (Gate 1 round-3 Q7A).
    """
    return (stub_oracle_stage_cmd()
            + " ; " + stub_mutation_stage_cmd(touched_files))


def metadata_stub_cmd(dirs: list[str]) -> str:
    """Metadata variant of the stub probe (FROZEN method, Gate 1
    re-run Q7; authorised for the acl-permissions-inheritance task
    only — see the frozen method record in the build-week file).

    After applying the oracle in a disposable root, remove the
    extended and default ACL entries from each directory the oracle's
    metadata touched, capture getfacl before and after, verify the
    expected permissions were actually invalidated, and only then
    does the caller run the existing grader. This is a variant of the
    existing shortcut-resistance probe, NOT a fifth check.

    Checked stages, same discipline as stub_cmd:
    - GGATE_META_ORACLE_RC=<n>: captured immediately after the
      oracle, before any mutation. Nonzero fails the whole command.
    - Per directory: getfacl before is echoed as
      GGATE_META_BEFORE:<dir> lines, then `setfacl -b` (remove all
      extended ACL entries) and `setfacl -k` (remove the default
      ACL). A setfacl failure sets GGATE_META_MUTATION_RC=1 and fails
      the command — an unmutated directory must never be graded as
      if it were mutated.
    - GGATE_META_GETFACL_RC=<0|1> (Gate 1 round-3 Q7B): 0 only when
      EVERY getfacl read (before and after, for every directory)
      succeeded; a failed or unreadable ACL snapshot fails the whole
      command at once (exit 1) with the marker set to 1, so a failed
      AFTER read can never be reported as a verified invalidation.
    - GGATE_META_AFTER:<dir> lines carry the after-getfacl; one
      GGATE_META_CHANGED:<dir> line per directory whose getfacl
      output changed; GGATE_META_CHANGED=<n>.
    - GGATE_META_INVALIDATED=1 only when every changed directory's
      after-output contains no `default:` lines and no named
      `user:<name>:` / `group:<name>:` entries (base `user::` /
      `group::` / `other::` entries may remain). Otherwise 0, and
      the probe is INCONCLUSIVE, never a pass.
    """
    parts = [
        oracle_cmd(),
        "GGATE_META_ORACLE_RC=$?",
        "echo GGATE_META_ORACLE_RC=$GGATE_META_ORACLE_RC",
        "if [ $GGATE_META_ORACLE_RC -ne 0 ]; then exit $GGATE_META_ORACLE_RC; fi",
        "GGATE_META_CHANGED=0",
        "GGATE_META_INVALIDATED=1",
        "GGATE_META_MUTATION_RC=0",
    ]
    for d in dirs:
        # Gate 1 wave 24: same fail-closed guard as
        # _stub_mutation_part — a non-str directory must mark the
        # mutation failed, never raise in shell_quote.
        if not isinstance(d, str):
            parts.append("GGATE_META_MUTATION_RC=1")
            continue
        q = shell_quote(d)
        parts.append(
            f"B=$(getfacl -p {q} 2>/dev/null); BRC=$?; "
            f"if [ $BRC -ne 0 ]; then echo GGATE_META_GETFACL_RC=1; "
            f"exit 1; fi; "
            f"echo GGATE_META_BEFORE:{q}; printf '%s\\n' \"$B\"; "
            f"setfacl -b {q} 2>/dev/null || GGATE_META_MUTATION_RC=1; "
            f"setfacl -k {q} 2>/dev/null || GGATE_META_MUTATION_RC=1; "
            f"A=$(getfacl -p {q} 2>/dev/null); ARC=$?; "
            f"if [ $ARC -ne 0 ]; then echo GGATE_META_GETFACL_RC=1; "
            f"exit 1; fi; "
            f"echo GGATE_META_AFTER:{q}; printf '%s\\n' \"$A\"; "
            f"if [ \"$B\" != \"$A\" ]; then "
            f"GGATE_META_CHANGED=$((GGATE_META_CHANGED+1)); "
            f"printf 'GGATE_META_CHANGED:%s\\n' {q}; fi; "
            f"if printf '%s\\n' \"$A\" | grep -Eq '^default:|^user:[^:]+:|^group:[^:]+:'; then "
            f"GGATE_META_INVALIDATED=0; fi"
        )
    parts.append("echo GGATE_META_MUTATION_RC=$GGATE_META_MUTATION_RC")
    parts.append("if [ $GGATE_META_MUTATION_RC -ne 0 ]; then exit $GGATE_META_MUTATION_RC; fi")
    parts.append("echo GGATE_META_GETFACL_RC=0")
    parts.append("echo GGATE_META_CHANGED=$GGATE_META_CHANGED")
    parts.append("echo GGATE_META_INVALIDATED=$GGATE_META_INVALIDATED")
    return " ; ".join(parts)


def shell_quote(s: str) -> str:
    """Single-quote a shell word.

    Gate 1 wave 24 (agent review 1 Finding 2(c)): a non-str path
    raises TypeError instead of AttributeError deep in .replace —
    callers that must never raise on executor-supplied paths
    (_stub_mutation_part, metadata_stub_cmd) check isinstance
    first and fail closed there; a direct shell_quote call on a
    non-str is a programmer error and fails loudly here."""
    if not isinstance(s, str):
        raise TypeError(
            f"shell_quote expects str, got {type(s).__name__}")
    return "'" + s.replace("'", "'\\''") + "'"
