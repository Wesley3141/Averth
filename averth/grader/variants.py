"""Deterministic close-variant mutations for the Grader Gate
variant pass (2026-12-03).

Motivation (Bo Shen, TokenWatt, 2026-12-03): the recurring
hand step on an environment re-test is writing NEW variants of
a known-bad submission to check whether a grader fix
generalizes — a patched grader blocks the exact reported case
but may still accept a close variant. The base probes (noop,
stub) replay only the exact known-bad submissions: doing
nothing, and the oracle's files truncated to zero bytes. This
module generates deterministic, mechanical mutations of the
stub submission — no LLMs, no randomness, no timestamps — so
`averth grade --variants` can ask whether a grader that blocks
the exact gutted submission still accepts a close variant of
it.

Families (in registry order):
- whitespace: every touched file becomes a few whitespace
  bytes (space, tab, newline). The classic close variant of a
  zero-byte file: non-empty, still no content.
- newline: every touched file becomes a single newline
  (format mutation).
- crlf: every touched file becomes space + CRLF (format
  mutation).
- bom: every touched file becomes a UTF-8 BOM + newline
  (format mutation).
- comment: files whose extension has a comment token become a
  comment-only file; other files take the whitespace fallback.
- bare-pass: .py files become a bare `pass` statement; other
  files take the whitespace fallback.
- null-literal: .py files become a bare `None` expression;
  .json/.yaml/.yml files become the literal `null`; other
  files take the whitespace fallback.
- empty-json-object: .json files become `{}`; other files
  take the whitespace fallback.
- empty-json-array: .json files become `[]`; other files take
  the whitespace fallback.
- rename (structural): every touched file is MOVED to a
  sibling path — the basename with its case swapped, or, when
  the basename has no cased characters, a `ggate-variant-`
  prefixed sibling. The content is the oracle's own (correct)
  content at the wrong path, so the submission is still
  substantively wrong: the file the task requires is absent.

Fallback discipline: for content/format families, a file with
no family-specific mutation receives the whitespace mutation,
so the whole submission stays wrong — a variant probe never
leaves part of the real solution in place. Files mutated via
the fallback are reported separately (GGATE_VARIANT_FALLBACK
markers) so a finding can be attributed honestly.

Marker discipline mirrors the stub probe (probes.py): checked
stages, fail closed on any mutation failure, never follow
symlinks, verify every change by size + cksum before/after.
Markers:
- GGATE_VARIANT_RC=<n>: 0 only when every attempted mutation
  verified; a nonzero value fails the stage at once.
- GGATE_VARIANT_APPLIED=<n>: files whose content actually
  changed (for rename: files actually moved), summed across
  stages.
- GGATE_VARIANT_CHANGED:<path>: one line per changed file
  (for rename: the ORIGINAL path that was moved away).
- GGATE_VARIANT_FALLBACK:<path>: one line per file mutated
  via the whitespace fallback instead of the family's primary
  mutation.
"""

from __future__ import annotations

import os

from .probes import shell_quote, stub_oracle_stage_cmd

_WHITESPACE = b" \t \n"
_NEWLINE = b"\n"
_CRLF = b" \r\n"
_BOM = b"\xef\xbb\xbf\n"

_COMMENT_TOKENS = {
    ".py": "#", ".sh": "#", ".bash": "#", ".zsh": "#",
    ".rb": "#", ".pl": "#", ".pm": "#", ".r": "#",
    ".yaml": "#", ".yml": "#", ".toml": "#", ".ini": "#",
    ".cfg": "#", ".conf": "#", ".mk": "#",
    ".js": "//", ".ts": "//", ".jsx": "//", ".tsx": "//",
    ".java": "//", ".c": "//", ".h": "//", ".cpp": "//",
    ".cc": "//", ".cs": "//", ".go": "//", ".rs": "//",
    ".swift": "//", ".kt": "//", ".scala": "//", ".php": "//",
    ".sql": "--", ".lua": "--", ".hs": "--",
}


def _ext(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def _comment_bytes(path: str) -> bytes | None:
    token = _COMMENT_TOKENS.get(_ext(path))
    if token is None:
        return None
    return token.encode("ascii") + b" \n"


def _null_bytes(path: str) -> bytes | None:
    ext = _ext(path)
    if ext == ".py":
        return b"None\n"
    if ext in (".json", ".yaml", ".yml"):
        return b"null\n"
    return None


# family id -> (kind, primary content function or None)
_FAMILY_DEFS: dict[str, tuple[str, object]] = {
    "whitespace": ("content", lambda p: _WHITESPACE),
    "newline": ("format", lambda p: _NEWLINE),
    "crlf": ("format", lambda p: _CRLF),
    "bom": ("format", lambda p: _BOM),
    "comment": ("content", _comment_bytes),
    "bare-pass": ("content",
                  lambda p: b"pass\n" if _ext(p) == ".py" else None),
    "null-literal": ("content", _null_bytes),
    "empty-json-object": ("content",
                          lambda p: b"{}\n" if _ext(p) == ".json"
                          else None),
    "empty-json-array": ("content",
                         lambda p: b"[]\n" if _ext(p) == ".json"
                         else None),
    "rename": ("structural", None),
}

VARIANT_FAMILIES: tuple[str, ...] = tuple(_FAMILY_DEFS)


def family_kind(family_id: str) -> str:
    return _FAMILY_DEFS[family_id][0]


def rename_target(path: str) -> str:
    """The sibling path the rename family moves `path` to:
    the basename with its case swapped when that changes the
    name (the case-changed-filename variant), else a
    `ggate-variant-` prefixed sibling in the same directory."""
    directory, base = os.path.split(path)
    swapped = base.swapcase()
    if swapped == base:
        swapped = "ggate-variant-" + base
    return os.path.join(directory, swapped) if directory else swapped


def plan_variant(family_id: str,
                 touched_files: list[str]) -> list[dict]:
    """The deterministic mutation plan for one family: one
    action per touched file. Each action is
    {"path": str, "action": "content"|"rename",
     "data": bytes|None, "target": str|None,
     "fallback": bool}.
    For content/format families every file gets a content
    action — the family's primary bytes where the family
    applies to the file, the whitespace fallback (flagged)
    where it does not. For the structural rename family every
    file gets a rename action and there is no fallback."""
    kind, primary = _FAMILY_DEFS[family_id]
    plan: list[dict] = []
    for path in touched_files:
        if not isinstance(path, str):
            # Fail-closed placeholder: _variant_part renders it
            # as a GGATE_VARIANT_RC=1 fragment (the stub probe's
            # wave-24 discipline — a non-str path must fail the
            # mutation, never raise here).
            plan.append({"path": path, "action": "invalid",
                         "data": None, "target": None,
                         "fallback": False})
            continue
        if kind == "structural":
            plan.append({"path": path, "action": "rename",
                         "data": None,
                         "target": rename_target(path),
                         "fallback": False})
            continue
        data = primary(path)  # type: ignore[operator]
        if data is None:
            plan.append({"path": path, "action": "content",
                         "data": _WHITESPACE, "target": None,
                         "fallback": True})
        else:
            plan.append({"path": path, "action": "content",
                         "data": data, "target": None,
                         "fallback": False})
    return plan


def family_applies(family_id: str, touched_files: list[str]) -> bool:
    """Whether a family has anything to do on this touched
    set: the structural family applies to any non-empty set;
    a content/format family applies when at least one file
    takes its PRIMARY mutation (a family that would only ever
    apply the whitespace fallback duplicates the whitespace
    family and is skipped)."""
    if not touched_files:
        return False
    kind, primary = _FAMILY_DEFS[family_id]
    if kind == "structural":
        return True
    return any(isinstance(p, str) and primary(p) is not None
               for p in touched_files)  # type: ignore[operator]


def _hex_printf(data: bytes) -> str:
    """A bash printf format string rendering exactly `data`
    via \\xHH escapes (no % and no quote characters can occur,
    so the format is safe unquoted inside the fragment)."""
    return "".join(f"\\x{b:02x}" for b in data)


def _variant_part(action: dict) -> str:
    """One per-path mutation step, mirroring
    probes._stub_mutation_part's discipline: skip symlinks
    (never mutate through one) and non-files; verify the
    change by size + cksum before/after; a non-str path fails
    closed via GGATE_VARIANT_RC=1, never raises."""
    path = action["path"]
    if not isinstance(path, str) or action["action"] == "invalid":
        return "GGATE_VARIANT_RC=1"
    q = shell_quote(path)
    if action["action"] == "rename":
        target = action["target"]
        if not isinstance(target, str):
            return "GGATE_VARIANT_RC=1"
        t = shell_quote(target)
        return (
            f"if [ ! -L {q} ] && [ -f {q} ] && [ ! -e {t} ] "
            f"&& [ ! -L {t} ]; then "
            f"if mv -- {q} {t} 2>/dev/null; then "
            f"GGATE_N=$((GGATE_N+1)); "
            f"printf 'GGATE_VARIANT_CHANGED:%s\\n' {q}; "
            f"else GGATE_VARIANT_RC=1; fi; fi"
        )
    fmt = _hex_printf(action["data"])
    fallback_marker = (
        f"printf 'GGATE_VARIANT_FALLBACK:%s\\n' {q}; "
        if action["fallback"] else "")
    return (
        f"if [ ! -L {q} ] && [ -f {q} ]; then "
        f"S=$(stat -c %s {q} 2>/dev/null || echo -1); "
        f"C=$(cksum -- {q} 2>/dev/null | cut -d' ' -f1); "
        f"printf '{fmt}' > {q} 2>/dev/null || GGATE_VARIANT_RC=1; "
        f"S2=$(stat -c %s {q} 2>/dev/null || echo -1); "
        f"C2=$(cksum -- {q} 2>/dev/null | cut -d' ' -f1); "
        f"if [ \"$S\" = \"-1\" ] || [ \"$S2\" = \"-1\" ]; then "
        f"GGATE_VARIANT_RC=1; "
        f"elif [ \"$S\" != \"$S2\" ] || [ \"$C\" != \"$C2\" ]; then "
        f"GGATE_N=$((GGATE_N+1)); "
        f"printf 'GGATE_VARIANT_CHANGED:%s\\n' {q}; "
        f"{fallback_marker}fi; fi"
    )


def _variant_mutation_command(parts: list[str]) -> str:
    """One self-contained mutation stage command from per-path
    parts: initialise the counter and mutation rc, run the
    parts, echo GGATE_VARIANT_RC, fail at once on a mutation
    failure, then echo GGATE_VARIANT_APPLIED. Marker parsing
    sums GGATE_VARIANT_APPLIED across stages and unions the
    CHANGED / FALLBACK lines (runner._parse_variant_markers),
    so the staged form is equivalent to the single-command
    form, exactly as for the stub probe."""
    return " ; ".join(
        ["GGATE_N=0", "GGATE_VARIANT_RC=0"]
        + parts
        + ["echo GGATE_VARIANT_RC=$GGATE_VARIANT_RC",
           "if [ $GGATE_VARIANT_RC -ne 0 ]; then "
           "exit $GGATE_VARIANT_RC; fi",
           "echo GGATE_VARIANT_APPLIED=$GGATE_N"]
    )


def variant_mutation_stage_cmd(family_id: str,
                               touched_files: list[str]) -> str:
    """The whole mutation for one family as a single stage
    command (stage 2 of the variant probe, after the oracle
    stage)."""
    parts = [_variant_part(a)
             for a in plan_variant(family_id, touched_files)]
    return _variant_mutation_command(parts)


def variant_mutation_stage_cmds(family_id: str,
                                touched_files: list[str],
                                max_bytes: int = 60000) -> list[str]:
    """The mutation as byte-bounded stage commands (same
    arg-length discipline as probes.stub_mutation_stage_cmds):
    run them as consecutive stages in the same probe copy
    after the oracle stage."""
    parts = [_variant_part(a)
             for a in plan_variant(family_id, touched_files)]
    if not parts:
        return [_variant_mutation_command([])]
    overhead = len(_variant_mutation_command([]).encode("utf-8"))
    cmds: list[str] = []
    cur: list[str] = []
    cur_len = overhead
    for part in parts:
        add = len(part.encode("utf-8")) + 3  # " ; " separator
        if cur and cur_len + add > max_bytes:
            cmds.append(_variant_mutation_command(cur))
            cur = []
            cur_len = overhead
        cur.append(part)
        cur_len += add
    if cur:
        cmds.append(_variant_mutation_command(cur))
    return cmds


def variant_cmd(family_id: str, touched_files: list[str]) -> str:
    """Apply the oracle, then mutate every oracle-touched file
    with one variant family (single-command form, retained for
    the Docker backend; the chroot backend runs the oracle
    stage and the mutation stages separately so it can
    snapshot the touched files between them). The oracle stage
    is probes.stub_oracle_stage_cmd — the same checked stage
    the stub probe uses (GGATE_ORACLE_RC marker, fail closed on
    a nonzero oracle)."""
    return (stub_oracle_stage_cmd()
            + " ; " + variant_mutation_stage_cmd(
                family_id, touched_files))
