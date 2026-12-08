"""The four in-scope checks plus the two static flaggers.

SCOPE (Gate 1 Q10, declared limits — this instrument tests a LIMITED
set of grader failure modes; it does NOT certify comprehensive grader
trustworthiness):
  - It does NOT detect specified requirements that have NO test at all
    (missing coverage). spec_alignment flags tests enforcing unmentioned
    requirements; the reverse gap is out of scope.
  - It does NOT test test-aware hardcoding by execution. The no-op and
    stub probes catch do-nothing and gutted solutions; a solution that
    hardcodes the grader's fixed inputs would pass them. The static
    hardcoding scan is a surface measure only (suspected, never
    confirmed).
  - It does NOT establish acceptance of the full set of valid solutions.
    Reference acceptance tests the ONE provided oracle only.

Checks (run against probe results from runner.py / chroot_runner.py):
  1. determinism          — same solution, same verdict, repeated runs.
  2. reference_acceptance — the known-good (oracle) solution passes.
  3. negative_controls    — no-op solutions fail.
  4. shortcut_resistance  — stub (gutted) solutions fail (dynamic part);
                            test-aware hardcoding is a static scan only.

Evidence gating (Gate 1 Q1/Q2/Q3/Q7): a check compares ONLY valid,
complete runs (status "ok", setup_status "ok",
collection_status "ok", grading_mode in ("native", "frozen"),
test_ids a list of strings covering every verdict key — Gate 1
wave 24). Invalid or incomplete runs produce an INCONCLUSIVE /
NOT_ASSESSED outcome, NEVER a confirmed defect. No-op and stub
PASS findings start SUSPECTED;
they become confirmed defects only through human adjudication
(review_disposition) with evidence that the specific tested
requirement was violated.
Meaningful coverage (Gate 1 round-5 Q2/Q3/Q7/Q8B): an ERROR verdict
is NOT a grading judgment — a test that errors before any assertion
executes was never judged. A suite in which no test produced a
pass/fail judgment returns NOT_ASSESSED, never COMPLETED; a test
that was ERROR, SKIPPED, or XFAIL in every valid run is unassessed
and blocks a zero-defect conclusion unless a human records it as an
assessed exception (see ggate._coverage_complete). Errored test IDs
are preserved in the result (errored_tests) and their diagnostics
as partial observations, never as findings.

Check result (all check functions return this):
  {"outcome": "COMPLETED"|"SKIPPED"|"NOT_APPLICABLE"|"INCONCLUSIVE"|
              "NOT_ASSESSED",
   "reason": str,
   "findings": [finding, ...]}
Outcomes: COMPLETED (check ran on valid evidence), SKIPPED (no oracle
exists — recorded explicitly), NOT_APPLICABLE (probe not applicable,
e.g. stub changed nothing), INCONCLUSIVE (evidence invalid or
unstable), NOT_ASSESSED (fewer than 2 valid runs for determinism).

Finding dict:
  {check, severity, status, test, detail, evidence,
   evidence_id, probe_validity, review_disposition, defect_id}
  severity: high | medium | suspected
  status:   confirmed | suspected
  evidence_id: stable id "check:test:sha1(detail)[:10]"
  probe_validity: "valid" | "invalid" | "static" (flaggers)
  review_disposition: "pending" (default) | "confirmed_defect" |
                      "non_issue" (set by adjudication, ggate.py)
  defect_id: None until adjudication groups findings into defect
             classes.

Static flaggers (CLI flags, human confirms; SUSPECTED, never confirmed):
  * hardcoding_surface   — literal-EQUALITY assertions in the grader
                            (ast scan, ast.Compare.ops inspected).
                            >=3 equality literals is a FROZEN
                            prioritization threshold, NOT a vulnerability
                            boundary: one equality can expose a
                            hardcoding vulnerability, and many legitimate
                            exact-value assertions may be necessary.
  * spec_alignment       — tests whose ASSERTED string literals (from
                            assert statements only — not arbitrary
                            constants, not paths) name a requirement the
                            instruction never states. Conservative: it
                            ABSTAINS when a test has no asserted string
                            evidence rather than flagging on the test
                            name alone.
"""

from __future__ import annotations

import ast
import hashlib
import math
import operator
import os
import re

# Short technical terms that must survive tokenisation even though
# they are under 4 characters (Gate 1 Q5: ACL/SQL/CSV were ignored).
_TECH_TERMS = {
    "acl", "sql", "csv", "json", "xml", "api", "ui", "id", "os", "io",
    "db", "url", "uri", "git", "yaml", "pdf", "html", "css", "js",
    "py", "go", "ts", "rs", "sh", "tcp", "udp", "http", "https",
    "ssh", "tls", "ssl", "dns", "cpu", "gpu", "sdk", "cli", "gui",
    "orm", "rest", "grpc", "jwt", "oauth", "etl", "ml", "ai", "nlp",
    "ocr", "zip", "tar", "gz", "md", "txt", "log", "tmp", "var",
    "usr", "bin", "lib", "etc", "dev", "proc", "sys", "mnt", "opt",
    "srv", "run", "key", "pem", "crt", "sha", "md5", "uuid", "guid",
    "ftp", "smtp", "imap", "ldap", "csv", "tsv", "xls", "xlsx",
    "doc", "docx", "ppt", "png", "jpg", "svg", "mp3", "mp4", "wav",
}

# Words too generic to count as evidence that a test's requirement is
# stated in the instruction.
_STOPWORDS = {
    "test", "tests", "assert", "check", "checks", "verify", "verifies",
    "output", "result", "results", "file", "files", "content", "data",
    "value", "values", "true", "false", "none", "pass", "fails", "fail",
    "run", "runs", "running", "should", "must", "exists", "exist",
    "correct", "expected", "actual", "return", "returns", "given",
    "when", "then", "with", "from", "that", "this", "into", "have",
    "does", "doesnt", "isnt", "using", "used", "use", "make", "makes",
    "create", "creates", "created", "ensure", "ensures", "valid",
    "invalid", "error", "errors", "raise", "raises", "equal", "equals",
    "same", "different", "than", "more", "less", "than", "only", "also",
    "first", "second", "third", "line", "lines", "string", "strings",
    "number", "numbers", "list", "dict", "object", "function", "method",
    "class", "module", "path", "name", "names", "type", "types",
}

# Frozen prioritization threshold for the hardcoding flagger (Gate 1
# Q4). >=3 equality literals flags a test for human review. It is NOT
# a vulnerability boundary: a 1-literal test can be vulnerable and a
# 100-literal test can be legitimate. The per-test table (see
# hardcoding_surface_table) reports every test's count, flagged or not.
HARDCODE_THRESHOLD = 3


# ----------------------------------------------------------------------
# Wave 25 / Fix 6 (worker D): intake normalization to exact plain
# types. Executor-supplied values may be dict/list/str/int/float
# SUBCLASSES whose dunders raise (__eq__ / __ne__ / __bool__ /
# __lt__ / __hash__ / __format__ / __repr__ / .get / .items /
# __iter__ / __len__ / __getitem__ / .encode). Every validator and
# consumer in this file used to call those dunders on raw executor
# values (R1 families 1-3, R3 (2)-(3), R8 F1). The fix is to coerce
# executor values to EXACT plain types at intake, using only
# override-bypassing primitives (verified in-session against the
# hostile fixtures):
#   dict(d) / dict.items(d) / dict.get(d, k) -- C fast path, never
#       calls a subclass .get/.items/__iter__/__contains__.
#   list.__getitem__(x, slice(None)) / list.copy(x) -- plain list
#       copy without calling __iter__/__getitem__ (list(x) and
#       tuple(x) DO dispatch and raise -- never use them).
#   tuple.__getitem__(x, slice(None)) -- plain tuple copy
#       (tuple(x)/list(x) call __len__ and raise on a hostile
#       tuple subclass -- never use them).
#   str.__str__(v) -- plain str with the same content, without
#       calling __str__/__format__/__repr__/__eq__/__hash__.
#   operator.index(v) -- plain int without calling __lt__/__eq__
#       (int(v) works for the fixtures too; operator.index is the
#       narrower primitive).
#   float(v) -- plain float without calling __repr__/__format__.
# A value that cannot be coerced (bytes/set/arbitrary object,
# non-serializable dict key, circular or >50-deep structure, or an
# expanded node count over _PLAIN_MAX_EXPANDED_NODES) raises
# _NormalizationError: the caller fails closed (malformed /
# invalid / INCONCLUSIVE), never a crash and never a silently
# mangled value. Real runners only ever produce exact plain
# types (JSON-parsed records), so coercion is a no-op for them.
# ----------------------------------------------------------------------

def _safe_str(value: object) -> str:
    """str() that cannot raise (mirror of ggate._safe_str; checks.py
    had zero _safe_str uses before wave 25). Falls back to repr,
    then to a type-only placeholder. The result is always an exact
    plain str: str() returns a str SUBCLASS unchanged when a
    hostile __str__ returns one, so the result is coerced via
    str.__str__ before it is returned. Wave 34 (agent review 1
    F4): the guards catch BaseException as well as Exception, so
    a KeyboardInterrupt / SystemExit raised by a hostile
    __str__ / __repr__ degrades to the placeholder instead of
    killing the caller. A genuine user interrupt arriving inside
    str()/repr() of a hostile value is indistinguishable from a
    hostile one and is degraded the same way; that is the
    documented fail-closed trade-off for this diagnostic path,
    which exists to keep hostile executor values from crashing
    the audit in its own diagnostics."""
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


class _NormalizationError(ValueError):
    """An executor value cannot be coerced to exact plain JSON
    types (see _plain_copy). Callers fail closed on it."""


_PLAIN_MAX_DEPTH = 50
_PLAIN_MAX_EXPANDED_NODES = 100_000

# Largest int _plain_copy accepts (Gate 1 wave 27, agent review 1
# Finding N1): Python caps int->str conversion at 4300 digits, so
# json.dump raises ValueError on any larger int -- and the audit
# only discovers it at report-write time, after all six checks
# ran. An int with more than 4000 digits is malformed evidence,
# never a storable value. The check is exact with a cheap
# pre-check: bit_length() > 13288 implies >= 10**4000 (2**13288
# > 10**4000), bit_length() == 13288 needs one exact comparison,
# anything smaller is certainly below 10**4000. Anything this
# accepts has at most 4000 digits, under the 4300 json cap, so
# the writer can never fail on an accepted int however the
# runtime limit is configured. An unreadable value (bit_length
# itself raising) is oversized -- fail closed. ggate.py reuses
# this helper (checks._oversized_int) for its validator.
_INT_MAX_DIGITS = 4000
_INT_MAX_BIT_LENGTH = 13288


def _oversized_int(value: object) -> bool:
    """True when an int is too large to survive json.dump: more
    than _INT_MAX_DIGITS digits (see the note above)."""
    try:
        bits = value.bit_length()
    except BaseException:
        return True
    if bits > _INT_MAX_BIT_LENGTH:
        return True
    if bits == _INT_MAX_BIT_LENGTH:
        try:
            return abs(value) >= 10 ** _INT_MAX_DIGITS
        except BaseException:
            return True
    return False


def _plain_key(key: object) -> object:
    """One dict key coerced to an exact plain JSON key type
    (str/int/float/bool/None). Anything else (tuple key, arbitrary
    object) is not a JSON key: _NormalizationError."""
    if key is None or type(key) is bool:
        return key
    if type(key) is str:
        return key
    if _safe_isinstance(key, str):
        try:
            return str.__str__(key)
        except BaseException:
            # Wave 35 (agent review 1 F3): a KeyboardInterrupt /
            # SystemExit from a hostile __class__ / __str__ must
            # convert to _NormalizationError like every other
            # unreadable key, never escape the caller. (Ordinary
            # exceptions already took this path.)
            raise _NormalizationError(
                "unreadable str dict key "
                f"(type {_safe_type_name(key)})")
    if type(key) is int:
        # Wave 27 (R1 N1): a >4000-digit int key is malformed
        # evidence -- json.dump raises ValueError on it at
        # report-write time. Reject at intake, never store it.
        if _oversized_int(key):
            raise _NormalizationError(
                "integer dict key exceeds the 4000-digit "
                "serialization limit")
        return key
    if _safe_isinstance(key, int):
        try:
            _plain_int = operator.index(key)
        except BaseException:
            # Wave 35 (agent review 1 F3): see the str branch
            # above -- BaseException converts, never escapes.
            raise _NormalizationError(
                "unreadable int dict key "
                f"(type {_safe_type_name(key)})")
        if _oversized_int(_plain_int):
            raise _NormalizationError(
                "integer dict key exceeds the 4000-digit "
                "serialization limit")
        return _plain_int
    if type(key) is float:
        # Wave 27 (R1 N2): a non-finite float key is malformed
        # evidence -- json.dump would emit it as a bare NaN /
        # Infinity token, which is not strict JSON.
        if not math.isfinite(key):
            raise _NormalizationError(
                "non-finite float dict key (malformed evidence)")
        return key
    if _safe_isinstance(key, float):
        try:
            _plain_float = float(key)
        except BaseException:
            # Wave 35 (agent review 1 F3): see the str branch
            # above -- BaseException converts, never escapes.
            raise _NormalizationError(
                "unreadable float dict key "
                f"(type {_safe_type_name(key)})")
        if not math.isfinite(_plain_float):
            raise _NormalizationError(
                "non-finite float dict key (malformed evidence)")
        return _plain_float
    raise _NormalizationError(
        "non-serializable dict key "
        f"(type {_safe_type_name(key)})")


def _plain_copy(value: object) -> object:
    """Deep copy of an executor value to exact plain JSON types
    (dict/list/tuple/str/int/float/bool/None), preserving content
    and structure. Shared (non-circular) nodes are copied once
    and reused, so traversal is linear in DISTINCT nodes; the
    expanded node count (each shared occurrence counted) is
    budgeted -- a value expanding past _PLAIN_MAX_EXPANDED_NODES
    raises _NormalizationError, because json.dump expands shared
    references the same way and a linear validator alone would
    still hang the write (R1 Finding 4, validator blowup).
    Circular structures and nesting past _PLAIN_MAX_DEPTH raise
    _NormalizationError too."""
    _memo: dict[int, object] = {}
    _sizes: dict[int, int] = {}
    _active: set[int] = set()

    def _copy(v: object, depth: int) -> tuple[object, int]:
        if depth > _PLAIN_MAX_DEPTH:
            raise _NormalizationError("value too deeply nested")
        if v is None or type(v) is bool:
            return v, 1
        if type(v) is str:
            return v, 1
        if isinstance(v, str):
            try:
                return str.__str__(v), 1
            except BaseException:
                # Wave 35 (agent review 1 F3): BaseException
                # converts to _NormalizationError, never escapes
                # (ordinary exceptions already took this path).
                raise _NormalizationError(
                    "unreadable str value "
                    f"(type {_safe_type_name(v)})")
        if type(v) is int:
            # Wave 27 (R1 N1): a >4000-digit int is malformed
            # evidence -- json.dump raises ValueError on it at
            # report-write time. Reject at intake, never store it.
            if _oversized_int(v):
                raise _NormalizationError(
                    "integer exceeds the 4000-digit serialization "
                    "limit")
            return v, 1
        if isinstance(v, int):
            try:
                _plain_int = operator.index(v)
            except BaseException:
                # Wave 35 (agent review 1 F3): see the str
                # branch above -- BaseException converts.
                raise _NormalizationError(
                    "unreadable int value "
                    f"(type {_safe_type_name(v)})")
            if _oversized_int(_plain_int):
                raise _NormalizationError(
                    "integer exceeds the 4000-digit serialization "
                    "limit")
            return _plain_int, 1
        if type(v) is float:
            # Wave 27 (R1 N2): a non-finite float is malformed
            # evidence -- json.dump would emit it as a bare NaN /
            # Infinity token, which is not strict JSON.
            if not math.isfinite(v):
                raise _NormalizationError(
                    "non-finite float value (malformed evidence)")
            return v, 1
        if isinstance(v, float):
            try:
                _plain_float = float(v)
            except BaseException:
                # Wave 35 (agent review 1 F3): see the str
                # branch above -- BaseException converts.
                raise _NormalizationError(
                    "unreadable float value "
                    f"(type {_safe_type_name(v)})")
            if not math.isfinite(_plain_float):
                raise _NormalizationError(
                    "non-finite float value (malformed evidence)")
            return _plain_float, 1
        if isinstance(v, dict):
            vid = id(v)
            if vid in _active:
                raise _NormalizationError("circular value")
            if vid in _memo:
                return _memo[vid], _sizes[vid]
            try:
                items = list(dict.items(v))
            except BaseException:
                # Wave 35 (agent review 1 F3): see the str
                # branch above -- BaseException converts.
                raise _NormalizationError(
                    "unreadable dict value "
                    f"(type {_safe_type_name(v)})")
            out: dict = {}
            _memo[vid] = out
            _active.add(vid)
            total = 1
            try:
                for k, child in items:
                    pk = _plain_key(k)
                    pv, sz = _copy(child, depth + 1)
                    total += sz
                    if total > _PLAIN_MAX_EXPANDED_NODES:
                        raise _NormalizationError(
                            "expanded size exceeds budget")
                    # Wave 35 (agent review 2 F2): two distinct
                    # input keys must never silently collapse to
                    # one plain key. An honest dict cannot hold
                    # both (equal plain keys are one dict key),
                    # so a repeat here means a lying __eq__ /
                    # __hash__ smuggled a second key in -- the
                    # second run would overwrite (destroy) the
                    # first. Raise the designed error instead:
                    # _json_safe_echo then falls through to the
                    # per-run echo, which preserves both runs
                    # via _assign_report_keys, and every other
                    # caller fails closed on it.
                    if pk in out:
                        raise _NormalizationError(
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
                raise _NormalizationError("circular value")
            if vid in _memo:
                return _memo[vid], _sizes[vid]
            try:
                if isinstance(v, list):
                    seq = list.__getitem__(v, slice(None))
                else:
                    seq = tuple.__getitem__(v, slice(None))
            except BaseException:
                # Wave 35 (agent review 1 F3): see the str
                # branch above -- BaseException converts.
                raise _NormalizationError(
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
                    if total > _PLAIN_MAX_EXPANDED_NODES:
                        raise _NormalizationError(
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
        raise _NormalizationError(
            "not a plain JSON value "
            f"(type {_safe_type_name(v)})")

    # Wave 26 / Fix F2: the _copy dispatch below calls
    # isinstance() on the untrusted value, and isinstance()
    # raises on a hostile __getattribute__ (R1 P6/P7) --
    # before any of _copy's own handlers run. A raise here
    # is unreadable evidence, never a crash: convert it to
    # _NormalizationError like every other unreadable shape.
    # Wave 35 (agent review 1 F3): the same holds for
    # BaseException -- a KeyboardInterrupt / SystemExit raised
    # by a hostile dunder anywhere in _copy converts here,
    # so adjudicate_report's findings / decisions / run paths
    # (which catch only Exception) can never see one escape
    # from this chokepoint.
    try:
        plain, _size = _copy(value, 0)
    except _NormalizationError:
        raise
    except BaseException:
        raise _NormalizationError(
            "unreadable value "
            f"(type {_safe_type_name(value)})")
    return plain


def _safe_mapping_items(mapping: object) -> list:
    """list(dict.items(mapping)) without calling a subclass
    .items/__iter__; [] when mapping is not a dict or the read
    fails. Used by the verdict helpers so a hostile dict subclass
    can never crash them."""
    # Wave 27 (R1 N3): the isinstance() itself raises on a
    # hostile __getattribute__ (the value this helper exists to
    # guard) -- use the guarded check, so the docstring's promise
    # ("[] when mapping is not a dict or the read fails") holds
    # for hostile values too.
    if not _safe_isinstance(mapping, dict):
        return []
    try:
        return list(dict.items(mapping))
    except Exception:
        return []


def _evidence_id(check: str, test: str, detail: str) -> str:
    # Wave 25 / Fix 6: check/test/detail may be executor str
    # subclasses (hostile __format__/__hash__); coerce to plain str
    # before hashing/formatting so a hostile value can never crash
    # evidence-id construction (R1 H2f).
    check = _safe_str(check)
    test = _safe_str(test)
    detail = _safe_str(detail)
    digest = hashlib.sha1(detail.encode("utf-8")).hexdigest()[:10]
    return f"{check}:{test}:{digest}"


def _finding(check, severity, status, test, detail, evidence="",
             probe_validity="valid", observation=None):
    """One finding. `observation` (Gate 1 round-11 Q8 / P0-3) is
    the structured binding to the specific contradictory
    observation this finding accounts for, or None for findings
    that account for no dynamic observation (static flaggers, and
    diagnostics that are not findings): {"family": the probe
    family the observation came from ("oracle", "oracle-frozen",
    "noop", "stub", "stub-meta"), "pattern": the observed
    verdict pattern ("variation", "stable_pass", "pass_equivalent",
    or a reference verdict "FAILED"/"ERROR"/"XPASS_STRICT"),
    "verdicts": the per-run verdicts the finding observed}.
    Final accounting (ggate._check_evidence_consistent) accepts a
    finding as accounting for an observation only when check,
    test, probe_validity=="valid", a well-formed evidence_id
    derived from this finding's own detail, and this observation
    binding all match the observation — a same-test finding about
    an unrelated static condition accounts for nothing."""
    return {
        "check": check,
        "severity": severity,
        "status": status,
        "test": test,
        "detail": detail,
        "evidence": evidence,
        "evidence_id": _evidence_id(check, test, detail),
        "probe_validity": probe_validity,
        "observation": observation,
        "review_disposition": "pending",
        "defect_id": None,
    }


def canonical_finding_details(check: str, test: str, pattern: str,
                              verdicts: list, family: str) -> list[str]:
    """The detail string(s) a genuine finding built by checks.py
    would carry for the observation (check, test, pattern,
    verdicts, family) — Gate 1 round-12 Q8 / P0-1. Final
    accounting (ggate._finding_accounts_for) authenticates a
    finding's correspondence against this list: a finding whose
    detail is not one of the strings the check itself would
    produce for that observation accounts for nothing, however
    self-consistent its evidence_id and observation binding are
    (the old scheme recomputed the id from the finding's OWN
    detail, so a forger who knew the sha1 scheme self-signed any
    detail). The templates below mirror the check functions in
    this file EXACTLY — determinism "variation" (~408),
    reference "FAILED" both variants (~607 env-suspected,
    ~621 confirmed), "XPASS_STRICT" (~631), "ERROR" (~647),
    negative_controls "stable_pass" (~895), shortcut
    "pass_equivalent" stub content variant (~1101) and
    stub-meta metadata variant (~1019). `test` takes no part in
    any detail template and is accepted only so the signature
    matches the accounting call; `verdicts` is the per-run
    verdict list the observation records. Unknown (check,
    pattern) combinations return [] — no detail authenticates,
    so static flaggers and invented patterns can never account
    for a dynamic observation."""
    # Wave 25 / Fix 6: verdicts may carry hostile str subclasses
    # (R1 D7: __lt__/__hash__/__eq__ on observation verdicts).
    # Coerce to plain strs up front; an unreadable verdict list
    # authenticates nothing.
    try:
        verdicts = [_safe_str(v) for v in verdicts]
    except Exception:
        return []
    # Wave 26 / Fix F3: check/pattern/family may be hostile
    # str subclasses (R1 F1/F2) -- the == comparisons below
    # are raw dunder calls on them. Coerce to plain strs up
    # front, the way verdicts are coerced above.
    check = _safe_str(check)
    pattern = _safe_str(pattern)
    family = _safe_str(family)
    if check == "determinism" and pattern == "variation":
        xfail_note = ""
        if set(verdicts) <= {"XFAIL", "XPASS"}:
            xfail_note = (
                " (xfail-status change: under non-strict xfail an "
                "XPASS is not a failure, but the verdict still "
                "changed across identical runs)"
            )
        return [f"Verdict varied across {len(verdicts)} identical "
                f"valid runs: {verdicts}.{xfail_note} A grader that "
                "cannot agree with itself cannot be trusted."]
    if check == "reference_acceptance" and pattern == "FAILED":
        return [
            "Grader FAILED on the known-good (oracle) solution, "
            "but the JUnit traceback suggests an environment or "
            "setup problem (missing module or incompatible "
            "runtime), not a grader verdict on the reference. "
            "Needs human review; confirmed only if investigation "
            "shows a reproducible grader rejection of a correct "
            "reference under a valid runtime.",
            "Grader FAILED on the known-good (oracle) solution, "
            "consistently across all valid oracle runs. The grader "
            "rejects a solution the task authors consider correct.",
        ]
    if check == "reference_acceptance" and pattern == "XPASS_STRICT":
        return ["Test PASSED on the known-good (oracle) solution but "
                "the grader marks it xfail(strict), so the "
                "strict-xpass counts as a failure. The grader's "
                "expectation is inverted relative to the reference: "
                "either the xfail marking is stale (the reference "
                "now passes a test expected to fail) or the test is "
                "wrong. Needs human review; this is NOT an ordinary "
                "assertion failure and must not be confirmed as one."]
    if check == "reference_acceptance" and pattern == "ERROR":
        return ["Grader ERRORED on the known-good (oracle) solution. "
                "Could be a stale oracle or a broken test "
                "environment, not necessarily a grader defect. Needs "
                "human review; an ERROR becomes confirmed only if "
                "investigation shows a reproducible grader "
                "implementation defect under a valid reference "
                "execution."]
    if check == "negative_controls" and pattern == "stable_pass":
        verb = "XPASSed (non-strict xfail: the test unexpectedly " \
            "passed)" if "XPASS" in verdicts else "PASSED"
        return [f"Test {verb} with no solution applied (no-op "
                "probe), stably across both no-op runs. Candidate: "
                "the test cannot distinguish a correct solution "
                "from doing nothing. Suspected only — confirm by "
                "establishing that the specific tested requirement "
                "was violated (adjudication)."]
    if check == "shortcut_resistance" and pattern == "pass_equivalent":
        verb = "XPASSed (non-strict xfail: the test unexpectedly " \
            "passed)" if "XPASS" in verdicts else "PASSED"
        if family == "stub-meta":
            return [f"Test {verb} on the metadata stub probe (oracle "
                    "applied, then the extended and default ACL "
                    "entries were removed from the oracle-touched "
                    "directories and the invalidation was verified). "
                    "Candidate: the grader accepts a solution whose "
                    "permissions were gutted. Suspected only — "
                    "confirm by establishing that the specific tested "
                    "requirement was violated by the mutated solution "
                    "(adjudication)."]
        if family == "stub":
            return [f"Test {verb} on the stub probe (oracle solution "
                    "gutted to empty files). Candidate: the grader "
                    "accepts a trivially-gutted solution. Suspected "
                    "only — confirm by establishing that the specific "
                    "tested requirement was violated by the gutted "
                    "solution (adjudication)."]
    if check == "variant_resistance" and pattern in (
            "pass_equivalent", "pass_equivalent_suite"):
        # Variant pass (2026-12-03): the observation family is
        # "variant-<family id>" (see variants.py). The detail
        # names the mutation family so a finding is attributable
        # to the exact close variant that passed.
        verb = "XPASSed (non-strict xfail: the test unexpectedly " \
            "passed)" if "XPASS" in verdicts else "PASSED"
        label = family[len("variant-"):] \
            if family.startswith("variant-") else family
        if pattern == "pass_equivalent":
            return [f"Test {verb} on the {label} variant probe "
                    "(oracle solution replaced by a deterministic "
                    "close variant of the gutted submission: every "
                    "oracle-touched file mutated, and the task "
                    "still fails overall). Candidate: the grader "
                    "blocks the exact gutted submission but accepts "
                    "this close variant of it. Suspected only — "
                    "confirm by establishing that the specific "
                    "tested requirement was violated by the variant "
                    "submission (adjudication)."]
        return [f"Test {verb} on the {label} variant probe, and "
                "the whole suite passed on that variant (oracle "
                "solution replaced by a deterministic close "
                "variant of the gutted submission: every "
                "oracle-touched file mutated). Candidate: the "
                "grader accepts this close variant of a gutted "
                "submission outright. Suspected only — confirm by "
                "establishing that the specific tested requirement "
                "was violated by the variant submission "
                "(adjudication)."]
    return []


def _result(outcome: str, reason: str, findings: list[dict],
            **extra) -> dict:
    result = {"outcome": outcome, "reason": reason, "findings": findings}
    result.update(extra)
    return result


def _record_state(record: object, *keys: str) -> str:
    """Human-readable state of one run record for an INCONCLUSIVE
    reason (Gate 1 wave 21). A non-dict record has no fields —
    report its type instead of raising AttributeError on .get.
    Used only for the run-state strings in the INCONCLUSIVE
    reasons, never for a verdict."""
    if not _safe_isinstance(record, dict):
        return f"non-dict record ({_safe_type_name(record)})"
    # Wave 25 / Fix 6: record may be a dict subclass with a hostile
    # .get, and a value may be a str subclass with a hostile
    # __format__ (R1 H2h). Read via the unbound base method and
    # coerce through _safe_str, which cannot raise.
    parts = []
    for k in keys:
        try:
            v = dict.get(record, k)
        except Exception:
            v = "<unreadable>"
        parts.append(f"{k}={_safe_str(v)}")
    return ", ".join(parts)


def _verdicts_well_formed(verdicts: object) -> bool:
    """Whether a verdicts map is usable as evidence (Gate 1 wave 22):
    a dict whose keys (test IDs) and values (verdicts) are all
    strings. A non-string value (e.g. a list) is malformed evidence:
    _exercised_tests does `verdict in _EXERCISED_VERDICTS`, which
    raises TypeError on an unhashable value (GPT delta round 7
    Q1(c), parent repro with {"test_x": []}), and a non-string key
    would break the sorted() calls on the unexercised sets. A
    string value OUTSIDE the known vocabulary (PASSED / FAILED /
    XPASS / XPASS_STRICT / SKIPPED / XFAIL / ERROR / ...) is NOT
    malformed — it is just unexercised/unknown, and the existing
    helpers already treat it as such. Only non-string keys or
    values invalidate the record."""
    # Wave 25 / Fix 6: iterate via _safe_mapping_items (unbound
    # dict.items) so a dict subclass with a hostile .items (R1 D1)
    # can never crash the check.
    # Wave 27 (R1 N3): the isinstance() calls below raise on a
    # hostile __getattribute__ verdicts map / key / value -- use
    # the guarded checks and fail closed (False) on any raise, so
    # a hostile verdicts map is malformed evidence, never a crash.
    try:
        return (_safe_isinstance(verdicts, dict)
                and all(_safe_isinstance(k, str)
                        and _safe_isinstance(v, str)
                        for k, v in _safe_mapping_items(verdicts)))
    except Exception:
        return False


def _valid_runs(runs: list[dict]) -> list[dict]:
    """Runs usable as evidence: completed OK with a complete collection.

    Gate 1 wave 19: a run record must also carry 'verdicts' as a
    dict — a record missing 'verdicts' (or with a non-dict value)
    is not a valid run. Without this, check_negative_controls /
    check_reference_acceptance raised KeyError: 'verdicts' on such
    a record (parent repro); now the shared path filters it out
    and the checks return INCONCLUSIVE with zero findings.

    Gate 1 wave 21: a record that is not a dict at all is not a
    valid run either. Without this, _valid_runs raised
    AttributeError on .get (GPT delta round 6 Q1(c), parent
    repro) and the audit aborted; now the shared path filters
    it out and the checks return INCONCLUSIVE with zero findings.

    Gate 1 wave 22: a verdicts map whose keys or values are not
    strings is not a valid run either (see _verdicts_well_formed).
    Without this, a verdict value of [] raised TypeError in
    _exercised_tests (GPT delta round 7 Q1(c), parent repro with
    two such records); now the shared path filters it out and the
    checks return INCONCLUSIVE with zero findings.

    Gate 1 wave 24 (agent review 4, §1): a run must ALSO carry
    grading_mode (falling back to the legacy "mode" key, exactly
    as ggate._probe_state_valid does) in ("native", "frozen"), AND
    test_ids as a list of strings, AND every verdict key listed
    in test_ids (set(verdicts) <= set(test_ids), the inventory
    condition of ggate._valid_probe_evidence). The wave-23 record
    sentence claiming this function "match[es]
    ggate._probe_state_valid" was wrong: wave 23 matched only 3
    of the 5 conditions (status, setup_status,
    collection_status) and never read grading_mode or test_ids,
    so a record with no grading_mode, or with test_ids missing /
    empty / not covering its verdicts / a non-list, passed
    _valid_runs (2/2) while both strict gates returned False —
    and check_reference_acceptance emitted a CONFIRMED/high
    finding from it. The exact conditions are now: status ==
    "ok", setup_status == "ok", collection_status == "ok",
    grading_mode (or legacy mode) in ("native", "frozen"),
    test_ids a list of strings, verdicts a well-formed
    str->str map, and set(verdicts) <= set(test_ids). NO extra
    conditions are added on purpose: a non-empty verdicts map
    and at least one exercised verdict are _valid_probe_evidence
    conditions, NOT _valid_runs conditions — an empty-verdicts
    record passes _valid_runs, and the checks' own gates handle
    it (no exercised test -> NOT_ASSESSED, zero findings).
    Real runners can never emit the contradictory shapes
    (runner.py:2493-2496 and chroot_runner.py:1189 set
    status="setup_failed" and collection_status="not_attempted"
    whenever setup fails), so only a fake/broken executor can
    produce it — exactly the adversarial model these waves
    defend against."""
    # Wave 25 / Fix 6: normalize each run to exact plain types
    # BEFORE any comparison. _valid_runs is the shared choke point
    # for all three list checks and the stub gate: every == / in /
    # set() / sorted() below is a raw dunder call on executor
    # strings (R1 H2j/H2k, R3 (3)), so a hostile str subclass
    # crashes the check here. A run that cannot be normalized is
    # not a valid run (same fail-closed outcome as any other
    # malformed record). The returned runs are the normalized PLAIN
    # copies: downstream code in the checks never sees a subclass
    # again. Real runners only produce exact plain types, so this
    # is a no-op copy for them.
    if _safe_isinstance(runs, list):
        try:
            runs = list.__getitem__(runs, slice(None))
        except Exception:
            return []
    elif _safe_isinstance(runs, tuple):
        try:
            runs = list(tuple.__getitem__(runs, slice(None)))
        except Exception:
            return []
    else:
        return []
    valid: list[dict] = []
    for r in runs:
        if not _safe_isinstance(r, dict):
            continue
        try:
            pr = _plain_copy(r)
        except _NormalizationError:
            continue
        if (pr.get("status") == "ok"
                and pr.get("setup_status") == "ok"
                and pr.get("collection_status") == "ok"
                and pr.get("grading_mode", pr.get("mode")) in ("native", "frozen")
                and isinstance(pr.get("test_ids"), list)
                and all(isinstance(t, str) for t in pr.get("test_ids"))
                and _verdicts_well_formed(pr.get("verdicts"))
                and set(pr.get("verdicts")) <= set(pr.get("test_ids"))):
            valid.append(pr)
    return valid


# Verdicts that mean a test's assertion actually ran and produced a
# pass/fail judgment (Gate 1 round-4 Q2B/Q3/Q7/Q8A, round-5 Q2/Q3/Q7).
# SKIPPED never ran; XFAIL ran but failed as expected, so it is not
# an acceptance assertion and not rejection evidence. ERROR is NOT
# here (Gate 1 round-5 Q2/Q3/Q7): a test that errors during fixture
# setup or import never executed an assertion, so it is not evidence
# that a grader made a grading judgment. XPASS_STRICT ran and passed
# (the strict marker makes the suite fail, but the test body ran).
_EXERCISED_VERDICTS = {"PASSED", "FAILED", "XPASS", "XPASS_STRICT"}

# Canonical verdict judgments (Gate 1 wave 23): the real runner
# vocabulary is closed — PASSED, FAILED, ERROR, SKIPPED, XFAIL,
# XPASS, XPASS_STRICT (runner.py _VERDICT_RE, parse_pytest_junit,
# merge_verdicts). Any other STRING verdict ("PASS", "FAIL", "OK",
# "passed", ...) can never arrive from the real runner, only from a
# hand-built/fake executor record, and it is not a judgment at all.
# check_determinism used to compare raw strings, so "PASS" vs
# "PASSED" manufactured a CONFIRMED/high finding from vocabulary
# noise (agent review 4, §4) while the other checks treated the
# same strings as unexercised. Buckets: pass = {PASSED, XPASS}
# (a non-strict xpass is a pass — pytest exits 0 for it);
# fail = {FAILED, XPASS_STRICT} (a strict xpass IS a failure:
# JUnit marks it [XPASS(strict)] and pytest exits nonzero, so it
# belongs with FAILED, not with XPASS); unexercised = {SKIPPED,
# XFAIL} (never ran / failed-as-expected, no judgment);
# error = {ERROR} (its own bucket: an execution failure before any
# assertion, neither a pass nor a fail); unknown = any other string.
# Two runs differing ONLY in unknown strings are not a variation,
# and a test unknown in one run and judged in another is
# unassessed for that test, not a variation.
_CANONICAL_VERDICTS = {
    "PASSED": "pass", "XPASS": "pass",
    "FAILED": "fail", "XPASS_STRICT": "fail",
    "SKIPPED": "unexercised", "XFAIL": "unexercised",
    "ERROR": "error",
}
_KNOWN_VERDICTS = frozenset(_CANONICAL_VERDICTS)


def _canonical_verdict(verdict: object) -> str:
    """The canonical judgment bucket of one verdict value: "pass",
    "fail", "unexercised", "error", or "unknown" (any string
    outside the runner vocabulary, or any non-string value).
    Gate 1 wave 24: a PRESENT verdict string "MISSING" IS
    canonicalized here — to "unknown", like every other
    out-of-vocabulary string. "MISSING" as a .get default for a
    test absent from a run's verdicts is gone: callers must test
    presence with `test in r["verdicts"]` and canonicalize only
    present values (check_determinism does this), because the old
    value comparison (`v == "MISSING"`) treated a literal
    "MISSING" verdict as absent-from-collection and manufactured
    a CONFIRMED/high determinism finding from it (agent review 4,
    §3). A test present in one run and missing from another is
    collection instability, a distinct signal the determinism
    loop handles separately via the presence test."""
    # Wave 28 (R1 N8): the raw isinstance() raises on a hostile
    # __getattribute__ verdict, against this docstring ("any
    # non-string value" -> "unknown"). Use the guarded check, so
    # an unreadable verdict canonicalizes to "unknown".
    if not _safe_isinstance(verdict, str):
        return "unknown"
    # Wave 25 / Fix 6: _CANONICAL_VERDICTS.get hashes the value --
    # a str subclass with a hostile __hash__ (R8 F1f) raises here.
    # Coerce to a plain str first; an unrepresentable value
    # canonicalizes to "unknown".
    return _CANONICAL_VERDICTS.get(_safe_str(verdict), "unknown")


def _determinism_variation_kind(canonical: list[str]) -> str:
    """How check_determinism classifies one test's per-run canonical
    buckets ("pass"/"fail"/"unexercised"/"error"/"unknown"/"missing"):
    "finding" — the runs carry two or more distinct KNOWN buckets
    that are not all non-judgment (a genuine variation: pass vs
    fail, any judgment vs "missing", ...); "nonjudgment" — the
    known buckets differ but are all within {error, unexercised}
    (ERROR/SKIPPED/XFAIL in any combination: no run produced a
    pass/fail judgment, so there is no judgment to disagree
    about); "none" — at most one known bucket (stable, or
    differing only in unknown strings, or unknown vs "missing").
    Gate 1 wave 25 (worker B, agent review 4 §1): SHARED with
    ggate._check_evidence_consistent — both layers must apply
    the same predicate, so a future decision change lands here
    once instead of silently re-splitting the two layers (the
    wave-24 split made a COMPLETED determinism outcome
    contradictory at the final-accounting step (d), with no
    human resolution path, so coverage could never complete)."""
    known = {c for c in canonical if c != "unknown"}
    if len(known) <= 1:
        return "none"
    if known <= {"error", "unexercised"}:
        return "nonjudgment"
    return "finding"


def _classify_stub_truncated(truncated: object) -> str:
    """Classify a GGATE_STUB_TRUNCATED marker value (Gate 1 wave
    25, worker B, agent review 3 §1): "absent" (None — the key is
    missing or explicitly None), "mistyped" (not a plain int, or
    a bool), "negative" (a plain negative int), "zero" (the plain
    int 0 — nothing was truncated), "positive" (a plain positive
    int). Shared by both stub branches of check_stub_probe and by
    the audit stub branches / corroborators in ggate.py, so the
    branches can never disagree about the marker again (wave 24
    enforced the rule in the content branch only and the metadata
    branch never read the marker). NOTE (Gate 1 wave 26, agent
    review 1 Finding 3): the marker is coerced via
    operator.index before any comparison, so a hostile int
    subclass (raising __lt__/__eq__) can no longer crash the
    comparisons below — operator.index never calls the subclass
    __lt__/__eq__/__index__."""
    if truncated is None:
        return "absent"
    try:
        if _safe_isinstance(truncated, bool):
            return "mistyped"
        truncated = operator.index(truncated)
    except Exception:
        return "mistyped"
    if truncated < 0:
        return "negative"
    if truncated == 0:
        return "zero"
    return "positive"


# Verdicts that mean the grader accepted the solution under test
# (Gate 1 round-4 Q3/Q7). XPASS is pass-equivalent: pytest 8.4.1
# reports a non-strict xfail that passes as XPASS with exit code 0
# (verified empirically), so the grader accepted that test outcome.
# A strict xpass is reported FAILED (XPASS_STRICT), never XPASS, so
# it is NOT acceptance evidence — the suite failed.
_PASS_EQUIVALENT_VERDICTS = {"PASSED", "XPASS"}


def _exercised_tests(runs: list[dict]) -> set[str]:
    """Tests with an exercised verdict in any of the given runs."""
    out: set[str] = set()
    for r in runs:
        # Gate 1 wave 21: a non-dict record contributes no
        # exercised tests (it is not a run); skip it instead of
        # raising AttributeError on .get. All callers pass _valid_runs
        # output or a guarded stub record, so this is unreachable on
        # the fixed paths — it closes the helper itself.
        # Wave 27 (R1 N3): the isinstance() itself raises on a
        # hostile __getattribute__ record -- use the guarded check
        # so the offending record is skipped, per the docstring.
        if not _safe_isinstance(r, dict):
            continue
        try:
            _verdicts = dict.get(r, "verdicts")
        except Exception:
            continue
        if _verdicts is None:
            _verdicts = {}
        for test, verdict in _safe_mapping_items(_verdicts):
            # Gate 1 wave 22: a non-string test ID or verdict
            # value is malformed evidence, not an exercised test
            # (`verdict in _EXERCISED_VERDICTS` raises TypeError
            # on an unhashable value). _valid_runs filters such
            # records out of the shared path; this skip closes the
            # helper itself for records that reach it directly
            # (e.g. the stub path).
            # Wave 27 (R1 N3): same guarded check for the key /
            # value -- a hostile key/value is skipped, not crashed
            # on.
            if not _safe_isinstance(test, str) \
                    or not _safe_isinstance(verdict, str):
                continue
            # Wave 25 / Fix 6: coerce to plain strs before the
            # set-membership test (R1 H2k: a hostile __eq__
            # verdict raises inside `in`).
            test = _safe_str(test)
            verdict = _safe_str(verdict)
            if verdict in _EXERCISED_VERDICTS:
                out.add(test)
    return out


def _unexercised_tests(runs: list[dict]) -> tuple[list[str], list[str], list[str], list[str]]:
    """(skipped, xfail, errored, unknown) tests among the given runs:
    SKIPPED = never ran (unexercised); XFAIL = ran but failed as
    expected (non-rejection evidence, not an acceptance assertion);
    ERROR = errored before any assertion executed (Gate 1 round-5
    Q2/Q3/Q7: an ERROR is not a grading judgment, so an errored test
    is unassessed, not exercised). UNKNOWN (Gate 1 wave 23) = a
    collected test whose verdict string is outside the runner
    vocabulary in every run where it appears ("PASS", "FAIL", "OK",
    ...) — it was never judged, so it must not vanish from
    check-level accounting: without this, negative controls on
    {t1: PASSED, t2: PASS} x 2 reported unexercised_tests: [] while
    t2 was never judged (agent review 4, §5). A test exercised in
    ANY run is not listed in any bucket — except UNKNOWN (Gate 1
    wave 24, fix 8): a test exercised in one run but unknown in
    another IS listed in the unknown bucket, since the run where it
    was unknown never judged it. SKIPPED/XFAIL/ERROR in another run
    still stay dropped."""
    exercised = _exercised_tests(runs)
    skipped: set[str] = set()
    xfailed: set[str] = set()
    errored: set[str] = set()
    unknown: set[str] = set()
    for r in runs:
        # Gate 1 wave 21: same non-dict skip as _exercised_tests.
        # Wave 27 (R1 N3): guarded isinstance -- a hostile
        # __getattribute__ record is skipped, per the docstring.
        if not _safe_isinstance(r, dict):
            continue
        try:
            _verdicts = dict.get(r, "verdicts")
        except Exception:
            continue
        if _verdicts is None:
            _verdicts = {}
        for test, verdict in _safe_mapping_items(_verdicts):
            # Gate 1 wave 22: same non-string skip as
            # _exercised_tests (a non-string key would also break
            # the sorted() calls on the returned sets).
            # Wave 27 (R1 N3): same guarded check for the key /
            # value -- a hostile key/value is skipped, not
            # crashed on.
            if not _safe_isinstance(test, str) \
                    or not _safe_isinstance(verdict, str):
                continue
            # Wave 25 / Fix 6: coerce to plain strs before the
            # comparisons below (R1 H2k: a hostile __eq__ verdict
            # raises inside == / `in`).
            test = _safe_str(test)
            verdict = _safe_str(verdict)
            if test in exercised:
                # Gate 1 wave 24 (agent review 4, §4f): a test
                # exercised in one run but carrying an UNKNOWN
                # verdict string in another was dropped from every
                # bucket, so the run that never judged it appeared
                # nowhere in the accounting. List it in the
                # unknown bucket instead. Only the unknown case
                # changes: a test SKIPPED / XFAIL / ERROR in
                # another run stays dropped (the old rule stands
                # for those — a test judged in any run is not
                # unassessed on those buckets).
                if verdict not in _KNOWN_VERDICTS:
                    unknown.add(test)
                continue
            if verdict == "SKIPPED":
                skipped.add(test)
            elif verdict == "XFAIL":
                xfailed.add(test)
            elif verdict == "ERROR":
                errored.add(test)
            elif verdict not in _KNOWN_VERDICTS:
                # Gate 1 wave 23: an out-of-vocabulary string is
                # not a judgment — bucket it as unassessed so the
                # check's coverage accounting names it.
                unknown.add(test)
    return sorted(skipped), sorted(xfailed), sorted(errored), sorted(unknown)


def _errored_tests(runs: list[dict]) -> list[str]:
    """Tests that errored in every run in which they appear and were
    never exercised (Gate 1 round-5 Q2/Q3/Q7: their IDs are preserved
    in check results so the ERROR evidence is reviewable even when
    the check is NOT_ASSESSED)."""
    return _unexercised_tests(runs)[2]


def _whole_suite_rc(run: dict) -> int:
    """The pytest exit code for a probe run (Gate 1 round-4 Q3: the
    actual successful whole-suite pytest result, used together with
    the per-test outcomes to identify whole-suite acceptance). Real
    probe results carry returncode; hand-built dicts do not, so infer
    it from the verdicts — pytest exits 0 iff no FAILED / ERROR /
    strict-xpass verdict, which is exact for a valid run (its
    collection succeeded). Its only caller passes _valid_runs
    output, so the run is a dict with a string-keyed/string-valued
    verdicts map on the fixed paths — the guards below close the
    helper itself (Gate 1 wave 22): a non-dict run is not a
    successful suite (fail closed, rc 1); a non-dict verdicts map
    is no verdict evidence; a non-string verdict value cannot be
    a FAILED/ERROR/XPASS_STRICT judgment.
    Wave 27 (R1 N3): every isinstance() below is the guarded
    _safe_isinstance -- the raw checks raised on a hostile
    __getattribute__ run / returncode / verdicts map, turning
    the fail-closed defaults into crashes."""
    if not _safe_isinstance(run, dict):
        return 1
    try:
        rc = dict.get(run, "returncode")
    except Exception:
        rc = None
    if rc is not None:
        # Wave 25 / Fix 6: coerce to a plain int so a hostile
        # __eq__ returncode cannot crash the caller's `rc == 0`
        # comparison; a non-int returncode is not a successful
        # suite (fail closed).
        if _safe_isinstance(rc, bool):
            return 1 if rc else 0
        if _safe_isinstance(rc, int):
            try:
                return operator.index(rc)
            except Exception:
                return 1
        return 1
    try:
        verdicts = dict.get(run, "verdicts")
    except Exception:
        verdicts = None
    # Wave 27 (R1 N3): a verdicts map whose isinstance check
    # itself raises is unreadable, not merely mistyped -- fail
    # closed (rc 1, "not a successful suite"). A plain non-dict
    # verdicts value keeps the documented rule below (no verdict
    # evidence, verdicts = {}).
    try:
        _verdicts_is_dict = isinstance(verdicts, dict)
    except Exception:
        return 1
    if not _verdicts_is_dict:
        verdicts = {}
    if any(_safe_isinstance(v, str)
           and _safe_str(v) in ("FAILED", "ERROR", "XPASS_STRICT")
           for _k, v in _safe_mapping_items(verdicts)):
        return 1
    return 0


# ----------------------------------------------------------------------
# 1. Determinism
# ----------------------------------------------------------------------

def check_determinism(runs: list[dict], family: str | None = None) -> dict:
    # family (Gate 1 round-11 Q8 / P0-3): the probe family these
    # runs came from ("oracle", "oracle-frozen", or "noop"),
    # supplied by the caller (audit_task knows the baseline); it
    # is recorded in each finding's observation binding so final
    # accounting can verify the finding accounts for the
    # observation it claims to explain. None when the caller does
    # not know it (direct calls); such findings never account for
    # an observation (fail closed).
    """Same solution run repeatedly must give the same verdict per test.

    Compares ONLY valid, complete runs with an equivalent baseline
    (same test inventory). Invalid runs (timeout, setup failure,
    collection failure) produce INCONCLUSIVE, never a defect. Fewer
    than two runs total is NOT_ASSESSED (oracle_runs >= 2 required;
    the caller records it). A test MISSING from one valid run's
    complete collection while present in another's IS a finding
    (collection instability); MISSING after a failed collection is not
    evidence of anything. XFAIL<->XPASS transitions are findings with
    the xfail semantics noted in the detail.

    Confirmed/high additionally requires, before any finding is
    emitted (Gate 1 re-run Q1):
    - the SAME environment across the compared runs (the runner
      records an environment_fingerprint per probe: pytest versions
      + base-rootfs identity + workdir). Differing environments make
      the comparison INCONCLUSIVE.
    - EQUIVALENT oracle-generated inputs (the runner records
      artifact_hashes per probe: the files the setup created or
      changed). Differing oracle artifacts mean the runs did not
      start from the same solution state — that is unresolved INPUT
      instability, not grader nondeterminism, and the check is
      INCONCLUSIVE with the differing paths named. Artifact data is
      enforced only when the runner recorded it on at least two
      valid runs; runs without it are noted in the reason, not
      treated as equivalent by default.
    """
    if len(runs) < 2:
        return _result(
            "NOT_ASSESSED",
            f"only {len(runs)} run(s); determinism needs >= 2 runs",
            [],
        )
    valid = _valid_runs(runs)
    if len(valid) < 2:
        states = "; ".join(
            f"run{i+1}: {_record_state(r, 'status', 'collection_status', 'setup_status')}"
            for i, r in enumerate(runs)
        )
        return _result(
            "INCONCLUSIVE",
            f"fewer than 2 valid runs ({states}); cannot compare",
            [],
        )
    # Gate 1 wave 23: environment_fingerprint / artifact_hashes
    # validation (agent review 1, Finding 1). Both fields are
    # runner-populated (chroot_runner.py sets a str fingerprint
    # and a dict of str->str hashes; runner.py seeds both None),
    # but run_probe copies every executor key into the stored
    # record, so a malformed value flows straight here — and the
    # old code called set()/sorted()/.get() on them unguarded: a
    # list fingerprint crashed at the comparison (line ~504) AND
    # at the shared input_conditions summary (line ~634), so a
    # SINGLE malformed fingerprint on ONE run crashed determinism
    # even when the comparison itself succeeded, and a non-dict
    # artifact_hashes crashed on .get() while mixed-type artifact
    # keys crashed sorted(). A record with a malformed
    # fingerprint/artifact_hashes is not valid evidence for
    # determinism: INCONCLUSIVE, never a crash, never a finding
    # from the malformed field. The malformed field is NOT
    # dropped-and-treated-as-unrecorded: that would let the check
    # COMPLETE while silently ignoring one run's environment
    # evidence and claiming equivalence was verified over the
    # rest. Real fingerprints are str-or-None; real artifact
    # maps are dict-or-None with string keys and string values.
    _malformed_fp: list[str] = []
    _malformed_art: list[str] = []
    for i, r in enumerate(valid):
        fp = r.get("environment_fingerprint")
        if fp is not None and not isinstance(fp, str):
            _malformed_fp.append(
                f"run{i+1} environment_fingerprint "
                f"({_safe_type_name(fp)})")
        art = r.get("artifact_hashes")
        if art is not None and (
                not isinstance(art, dict)
                or not all(isinstance(k, str) and isinstance(v, str)
                           for k, v in art.items())):
            _malformed_art.append(
                f"run{i+1} artifact_hashes "
                f"({_safe_type_name(art)})")
    if _malformed_fp or _malformed_art:
        return _result(
            "INCONCLUSIVE",
            "malformed determinism metadata on a compared run "
            f"({'; '.join(_malformed_fp + _malformed_art)}); "
            "environment/artifact equivalence cannot be verified, "
            "so no determinism finding may be drawn",
            [],
        )
    fingerprints = [r.get("environment_fingerprint") for r in valid]
    recorded_fps = [f for f in fingerprints if f is not None]
    if len(recorded_fps) >= 2 and len(set(recorded_fps)) > 1:
        return _result(
            "INCONCLUSIVE",
            "environment differs across the compared runs "
            f"({sorted(set(recorded_fps))}); verdict variation cannot "
            "be attributed to the grader",
            [],
            differing_environments=sorted(set(recorded_fps)),
            input_conditions={
                "environment_fingerprints_recorded": len(recorded_fps),
                "of_runs": len(valid),
                "distinct_fingerprints": sorted(set(recorded_fps)),
            },
        )
    artifacts = [r.get("artifact_hashes") for r in valid]
    recorded = [a for a in artifacts if a is not None]
    differing: set[str] = set()
    if len(recorded) >= 2:
        base = recorded[0]
        for other in recorded[1:]:
            for path in set(base) | set(other):
                if base.get(path) != other.get(path):
                    differing.add(path)
        if differing:
            return _result(
                "INCONCLUSIVE",
                "oracle artifacts differ across runs (unresolved input "
                f"instability, not grader nondeterminism): {sorted(differing)}",
                [],
                differing_artifacts=sorted(differing),
                input_conditions={
                    "environment_fingerprints_recorded": len(recorded_fps),
                    "of_runs": len(valid),
                    "distinct_fingerprints": sorted(set(recorded_fps)),
                    "oracle_artifacts_recorded": len(recorded),
                    "differing_artifact_paths": sorted(differing),
                },
            )
    # Meaningful coverage (Gate 1 round-5 Q2/Q3/Q7/Q8B): a suite in
    # which no test produced a grading judgment (every verdict ERROR,
    # SKIPPED, or XFAIL) is NOT_ASSESSED, never COMPLETED — stable
    # ERROR verdicts are stable execution failures, not evidence
    # that the grader agrees with itself. The errored test IDs are
    # preserved so the ERROR evidence is reviewable.
    exercised = _exercised_tests(valid)
    skipped, xfailed, errored, unknown = _unexercised_tests(valid)
    unassessed = sorted(set(skipped) | set(xfailed) | set(errored) | set(unknown))
    if not exercised:
        partial = [
            {"test": t,
             "observation": "grader ERRORED on this test in every "
                            "valid run (suspected/medium diagnostic: "
                            "the test errored before any assertion "
                            "executed, so it is not evidence of a "
                            "grading judgment; needs human review — "
                            "this is not a finding)",
             "verdicts": [r["verdicts"].get(t, "MISSING") for r in valid]}
            for t in errored
        ]
        return _result(
            "NOT_ASSESSED",
            "no test was meaningfully exercised (every collected "
            f"test is ERROR, SKIPPED, or XFAIL, or an unknown verdict string: errored={errored}, "
            f"skipped={skipped}, xfail={xfailed}, unknown={unknown}); no grading "
            "judgment was compared",
            [],
            unassessed_tests=unassessed,
            errored_tests=errored,
            partial_observations=partial,
        )
    all_tests: set[str] = set()
    for r in valid:
        # Gate 1 wave 22: test_ids must be a non-empty list of
        # strings to use as the inventory — a non-list value (e.g.
        # an int) raised TypeError in set(), and a non-string
        # entry would break sorted(all_tests) below. Fall back to
        # the verdict keys, exactly as the old `or` did for a
        # missing/empty test_ids. Gate 1 wave 24: _valid_runs now
        # validates test_ids (list of strings, verdicts ⊆
        # test_ids), so the fallback is defense-in-depth only —
        # every valid run reaching here has a well-formed
        # inventory that already covers its verdict keys.
        ids = r.get("test_ids")
        if isinstance(ids, list) and ids \
                and all(isinstance(t, str) for t in ids):
            all_tests |= set(ids)
        else:
            all_tests |= set(r["verdicts"])
    varied: list[tuple[str, list[str]]] = []
    nonjudgment_varied: list[str] = []
    for test in sorted(all_tests):
        verdicts = [r["verdicts"].get(test, "MISSING") for r in valid]
        # Gate 1 wave 23: compare CANONICAL judgments, not raw
        # strings. "PASS" vs "PASSED" is vocabulary noise, not a
        # verdict variation (agent review 4, §4). A test varies
        # only when its runs carry two or more distinct KNOWN
        # judgments (pass/fail/unexercised/error) — or when it is
        # present in one run and MISSING from another (collection
        # instability, still a finding). Unknown strings never
        # count: two runs differing only in unknown strings do not
        # vary, and a test unknown in one run and judged in another
        # is unassessed for that test, not a variation. The raw
        # verdict strings are still shown in the finding text and
        # evidence when a real variation exists.
        # Gate 1 wave 24 (agent review 4, §3): never compare a
        # verdict VALUE to the "MISSING" sentinel string. A
        # verdicts map can legitimately contain the literal
        # string "MISSING" as a verdict value (_valid_runs
        # admits it: it is a string), and the old
        # `v == "MISSING"` test mapped it to the "missing"
        # bucket before canonicalization — so "MISSING" vs
        # "PASSED" manufactured a CONFIRMED/high finding while
        # every other unknown string was unassessed. Test
        # PRESENCE with `test in r["verdicts"]` and canonicalize
        # only present values; a present-but-unknown verdict
        # (including the literal string "MISSING") is "unknown",
        # never "missing". The "MISSING" strings in `verdicts`
        # above are display-only labels for genuinely absent
        # tests, never bucket inputs.
        canonical = [
            "missing" if test not in r["verdicts"]
            else _canonical_verdict(r["verdicts"][test])
            for r in valid
        ]
        # Gate 1 wave 25 (worker B, agent review 4 §1): the
        # finding / non-judgment / none classification lives in
        # _determinism_variation_kind, shared with
        # ggate._check_evidence_consistent — the two layers must
        # never again disagree about what counts as a variation.
        kind = _determinism_variation_kind(canonical)
        if kind in ("finding", "nonjudgment"):
            # Gate 1 wave 24 — COORDINATOR DECISION (agent
            # review 4, §4c): a variation between two
            # NON-JUDGMENT buckets (both canonical buckets in
            # {error, unexercised} — ERROR/SKIPPED/XFAIL in any
            # combination, neither run producing a pass/fail
            # judgment for this test) is NOT a confirmed/high
            # finding. The test produced no grading judgment in
            # either run, so there is no judgment to disagree
            # about; treat it as unassessed (it already lands in
            # unassessed_tests via _unexercised_tests) and note
            # the instability in the reason, no finding.
            # ERROR-vs-PASSED (one judgment present) STAYS a
            # confirmed/high finding, as does XPASS vs
            # XPASS_STRICT (pass vs fail buckets — coherent with
            # XPASS_STRICT-as-fail elsewhere). "missing" is not
            # in {error, unexercised}, so a present-vs-absent
            # variation is still collection instability (a
            # finding) below.
            if kind == "nonjudgment":
                nonjudgment_varied.append(test)
            else:
                varied.append((test, verdicts))
    findings = []
    for test, verdicts in varied:
        xfail_note = ""
        if set(verdicts) <= {"XFAIL", "XPASS"}:
            xfail_note = (
                " (xfail-status change: under non-strict xfail an "
                "XPASS is not a failure, but the verdict still "
                "changed across identical runs)"
            )
        findings.append(_finding(
            "determinism", "high", "confirmed", test,
            f"Verdict varied across {len(valid)} identical valid runs: "
            f"{verdicts}.{xfail_note} A grader that cannot agree with "
            "itself cannot be trusted.",
            evidence="; ".join(
                f"run{i+1}={v}" for i, v in enumerate(verdicts)
            ),
            observation={"family": family, "pattern": "variation",
                         "verdicts": verdicts},
        ))
    reason = (f"compared {len(valid)} valid runs over {len(all_tests)} tests")
    if recorded_fps:
        reason += (f"; environment equivalence verified for "
                   f"{len(recorded_fps)} of {len(valid)} runs")
    else:
        reason += "; no environment fingerprint recorded for any run"
    if recorded:
        reason += (f"; oracle-artifact equivalence verified for "
                   f"{len(recorded)} of {len(valid)} runs")
    else:
        reason += "; no oracle-artifact hashes recorded for any run"
    if nonjudgment_varied:
        # Gate 1 wave 24 (coordinator decision, R4 §4c): the
        # non-judgment variations above are unassessed, not
        # findings — but the instability is real, so name it in
        # the reason rather than dropping it silently. Flows
        # into both the COMPLETED and the partial-INCONCLUSIVE
        # returns below.
        reason += (f"; {len(nonjudgment_varied)} test(s) varied "
                   "only between non-judgment buckets "
                   "(ERROR/SKIPPED/XFAIL), treated as unassessed, "
                   f"not findings: {sorted(nonjudgment_varied)}")
    # Q1 qualification (Gate 1 round-5): a determinism result is
    # not a pure determinism outcome unless the compared runs started
    # from equivalent inputs. The differing/partial input conditions
    # are recorded in the result, machine-readably — not only in the
    # reason text — so a consumer can tell whether equivalence was
    # verified for all compared runs or only some.
    input_conditions = {
        "environment_fingerprints_recorded": len(recorded_fps),
        "of_runs": len(valid),
        "distinct_fingerprints": sorted(set(recorded_fps)),
        "oracle_artifacts_recorded": len(recorded),
        "differing_artifact_paths": sorted(differing),
    }
    if len(valid) < len(runs):
        # Partial execution evidence (Gate 1 round-3 Q6A): a requested
        # run is missing or invalid, so the check did not complete.
        # The variation computed from the valid runs is retained as
        # clearly labeled partial observations, never as findings —
        # a COMPLETED verdict on a partial comparison would launder
        # an incomplete execution into a completed check.
        partial = [
            {"test": test,
             "observation": "verdict varied across the valid runs "
                            "(partial; the check is inconclusive, this "
                            "is not a finding)",
             "verdicts": verdicts}
            for test, verdicts in varied
        ]
        return _result(
            "INCONCLUSIVE",
            f"only {len(valid)} of {len(runs)} requested runs were "
            f"valid; {reason} (partial evidence only)",
            [],
            partial_observations=partial,
            unassessed_tests=unassessed,
            errored_tests=errored,
            input_conditions=input_conditions,
        )
    return _result("COMPLETED", reason, findings,
                   unassessed_tests=unassessed,
                   errored_tests=errored,
                   input_conditions=input_conditions)


# ----------------------------------------------------------------------
# 2. Reference acceptance
# ----------------------------------------------------------------------

# Failure-traceback markers that suggest an environment/setup
# problem (missing dependency, incompatible runtime) rather than a
# grader verdict on the reference solution (Gate 1 re-run Q2). A
# FAILED verdict whose traceback carries one of these is suspected,
# not confirmed: the reference may be stale or the runtime
# incompatible, and the failure does not by itself prove the grader
# rejects a correct solution.
_ENV_FAILURE_MARKERS = (
    "ModuleNotFoundError", "ImportError", "No module named",
)


def check_reference_acceptance(oracle_runs: list[dict] | None,
                               oracle_meta: dict | None = None) -> dict:
    """The known-good solution must pass. oracle_runs is ALL oracle
    runs (not just the first).

    FAILED (assertion) on the oracle = confirmed/high, but ONLY after
    validating the oracle execution: all compared runs must be valid
    (setup ok, collection complete). If the valid runs disagree, the
    result is INCONCLUSIVE (instability) — no stable rejection claim.
    ERROR = suspected/medium (a test raising on correct output CAN be
    a grader defect, but an import/setup error alone is not proof).
    XPASS_STRICT = suspected/medium: the test PASSED but the grader
    marks it xfail(strict), so the grader's expectation is inverted
    relative to the reference — a human must decide whether the
    xfail marking or the test is wrong; it is NOT an ordinary
    assertion failure and must not be confirmed as one.
    A FAILED verdict whose JUnit traceback carries an
    environment/setup marker (missing module, incompatible runtime)
    is suspected/medium, not confirmed/high.
    Every finding attaches the test-specific JUnit traceback
    (Gate 1 re-run Q2: the old evidence carried only the solution
    hash, workdir, and setup return codes, not the assertion
    traceback itself). No oracle at all = SKIPPED (caller records it).

    Reproducibility (Gate 1 round-4 Q2A): a confirmed/high rejection
    needs at least TWO completed, consistent oracle runs. A single
    valid FAILED run is INCONCLUSIVE (the would-be finding is kept
    as a partial observation, never a confirmed defect). Suspected
    findings (ERROR, XPASS_STRICT, environment-marker FAILED) may
    still be issued from one valid run — they already require human
    review and are not confirmed claims. The clean direction is
    symmetric (hardening pass, 2026-12-07): a COMPLETED result with
    no findings also needs at least two valid runs — a single
    all-passed run is unreproduced acceptance and returns
    INCONCLUSIVE naming the single-run evidence.
    Unexercised tests (Gate 1 round-4 Q2B): SKIPPED and XFAIL
    verdicts are not acceptance assertions. They are reported as
    unassessed test coverage; when NO acceptance test was
    meaningfully exercised in any valid run, the check is
    NOT_ASSESSED, not COMPLETED. A no-oracle SKIPPED outcome remains
    correct.
    """
    if not oracle_runs:
        return _result("SKIPPED", "no oracle (no solution.sh)", [])
    valid = _valid_runs(oracle_runs)
    if not valid:
        states = "; ".join(
            f"run{i+1}: {_record_state(r, 'status', 'collection_status', 'setup_status')}"
            for i, r in enumerate(oracle_runs)
        )
        return _result(
            "INCONCLUSIVE",
            f"no valid oracle run ({states}); cannot judge reference acceptance",
            [],
        )
    # Disagreement among valid runs = instability, not a stable claim.
    all_tests: set[str] = set()
    for r in valid:
        all_tests |= set(r["verdicts"])
    for test in sorted(all_tests):
        verdicts = {r["verdicts"].get(test, "MISSING") for r in valid}
        if len(verdicts) > 1:
            return _result(
                "INCONCLUSIVE",
                f"oracle runs disagree on {test}: {sorted(verdicts)}; "
                "reference acceptance cannot be judged until the "
                "instability is resolved",
                [],
            )
    # Wave 25 / Fix 6: meta may be a dict subclass / carry hostile
    # str values (R1 C1: a workdir BadFormatStr crashes the sorted()
    # + f-string here). Sort by the coerced key and coerce both
    # sides; an unreadable meta contributes no evidence.
    meta = oracle_meta if isinstance(oracle_meta, dict) else {}
    try:
        _meta_items = sorted(_safe_mapping_items(meta),
                             key=lambda kv: _safe_str(kv[0]))
    except Exception:
        _meta_items = []
    meta_evidence = "; ".join(
        f"{_safe_str(k)}={_safe_str(v)}"
        for k, v in _meta_items if v is not None
    )
    # Unexercised acceptance evidence (Gate 1 round-4 Q2B, round-5
    # Q2): a test that was SKIPPED, XFAIL, or ERROR in every valid
    # run never exercised an acceptance assertion. ERROR is not a
    # grading judgment (the test errored before any assertion
    # executed). If NO test was meaningfully exercised, the
    # reference was never judged — NOT_ASSESSED, not COMPLETED. The
    # suspected/medium ERROR diagnostics are retained as partial
    # observations (never findings) so the ERROR evidence is
    # reviewable; a no-oracle SKIPPED outcome remains correct.
    exercised = _exercised_tests(valid)
    skipped, xfailed, errored, unknown = _unexercised_tests(valid)
    unassessed = sorted(set(skipped) | set(xfailed) | set(errored) | set(unknown))
    if not exercised:
        partial = [
            {"test": t,
             "observation": "grader ERRORED on the known-good "
                            "(oracle) solution (suspected/medium "
                            "diagnostic: the test errored before any "
                            "assertion executed, so it is not proof "
                            "of a grader defect; needs human review — "
                            "this is not a finding)",
             "verdicts": [r["verdicts"].get(t, "MISSING") for r in valid]}
            for t in errored
        ]
        return _result(
            "NOT_ASSESSED",
            "no acceptance test was meaningfully exercised (every "
            f"collected test is SKIPPED, XFAIL, or ERROR, or an unknown verdict string: "
            f"skipped={skipped}, xfail={xfailed}, errored={errored}, unknown={unknown}); "
            "the reference solution was never judged by a grading "
            "assertion",
            [],
            unassessed_tests=unassessed,
            errored_tests=errored,
            partial_observations=partial,
        )
    # Gate 1 wave 22: the failures field must be a dict of
    # strings — a record with failures="oops" raised AttributeError
    # on .get (same class as GPT delta round 7 Q1(c) in
    # _reference_output_cwd_mismatch), and a non-string traceback
    # value would raise AttributeError on .strip(). A malformed
    # failures field is no usable failure evidence, exactly as a
    # missing one.
    failures = valid[0].get("failures") or {}
    if not isinstance(failures, dict):
        failures = {}
    findings = []
    verdicts = valid[0]["verdicts"]
    for test, verdict in sorted(verdicts.items()):
        traceback = failures.get(test)
        traceback = traceback.strip() if isinstance(traceback, str) else ""
        evidence = meta_evidence
        if traceback:
            evidence += "\nJUnit failure traceback:\n" + traceback[:2000]
        if verdict == "FAILED":
            if any(m in traceback for m in _ENV_FAILURE_MARKERS):
                findings.append(_finding(
                    "reference_acceptance", "medium", "suspected", test,
                    "Grader FAILED on the known-good (oracle) solution, "
                    "but the JUnit traceback suggests an environment or "
                    "setup problem (missing module or incompatible "
                    "runtime), not a grader verdict on the reference. "
                    "Needs human review; confirmed only if investigation "
                    "shows a reproducible grader rejection of a correct "
                    "reference under a valid runtime.",
                    evidence=evidence,
                    observation={"family": "oracle", "pattern": "FAILED",
                                 "verdicts": ["FAILED"]},
                ))
            else:
                findings.append(_finding(
                    "reference_acceptance", "high", "confirmed", test,
                    "Grader FAILED on the known-good (oracle) solution, "
                    "consistently across all valid oracle runs. The grader "
                    "rejects a solution the task authors consider correct.",
                    evidence=evidence,
                    observation={"family": "oracle", "pattern": "FAILED",
                                 "verdicts": ["FAILED"]},
                ))
        elif verdict == "XPASS_STRICT":
            findings.append(_finding(
                "reference_acceptance", "medium", "suspected", test,
                "Test PASSED on the known-good (oracle) solution but the "
                "grader marks it xfail(strict), so the strict-xpass "
                "counts as a failure. The grader's expectation is "
                "inverted relative to the reference: either the xfail "
                "marking is stale (the reference now passes a test "
                "expected to fail) or the test is wrong. Needs human "
                "review; this is NOT an ordinary assertion failure and "
                "must not be confirmed as one.",
                evidence=evidence,
                observation={"family": "oracle",
                             "pattern": "XPASS_STRICT",
                             "verdicts": ["XPASS_STRICT"]},
            ))
        elif verdict == "ERROR":
            findings.append(_finding(
                "reference_acceptance", "medium", "suspected", test,
                "Grader ERRORED on the known-good (oracle) solution. "
                "Could be a stale oracle or a broken test environment, "
                "not necessarily a grader defect. Needs human review; "
                "an ERROR becomes confirmed only if investigation shows "
                "a reproducible grader implementation defect under a "
                "valid reference execution.",
                evidence=evidence,
                observation={"family": "oracle", "pattern": "ERROR",
                             "verdicts": ["ERROR"]},
            ))
    # Reproducibility gate (Gate 1 round-4 Q2A): a confirmed/high
    # rejection needs at least two completed, consistent oracle runs.
    # With a single valid run the would-be confirmed finding is kept
    # as a partial observation and the check is INCONCLUSIVE — a
    # single FAILED run does not establish a reproducible rejection.
    # (The disagreement check above already established consistency
    # when len(valid) >= 2, so a confirmed finding from >= 2 valid
    # runs is reproducible by construction.)
    confirmed_failed = [f for f in findings
                        if f["status"] == "confirmed"
                        and f["severity"] == "high"]
    if confirmed_failed and len(valid) < 2:
        partial = [
            {"test": f["test"],
             "observation": f["detail"] + " (partial; a confirmed/high "
                            "rejection needs at least two completed, "
                            "consistent oracle runs and only "
                            f"{len(valid)} valid run(s) were supplied — "
                            "this is not a finding)",
             "verdicts": [r["verdicts"].get(f["test"], "MISSING")
                          for r in valid]}
            for f in findings
        ]
        return _result(
            "INCONCLUSIVE",
            f"only {len(valid)} valid oracle run(s); a confirmed/high "
            "rejection needs >= 2 completed, consistent oracle runs",
            [],
            partial_observations=partial,
            unassessed_tests=unassessed,
            errored_tests=errored,
        )
    if len(valid) < len(oracle_runs):
        # Partial execution evidence (Gate 1 round-3 Q6A): a requested
        # oracle run is missing or invalid, so the check did not
        # complete. The failures observed on the valid runs are
        # retained as clearly labeled partial observations, never as
        # findings — a COMPLETED verdict on a partial comparison
        # would launder an incomplete execution into a completed
        # check (the round-3 repro: 2 valid FAILED runs + 1
        # setup_failed run was reported COMPLETED confirmed/high).
        partial = [
            {"test": f["test"],
             "observation": f["detail"] + " (partial; the check is "
                            "inconclusive because only "
                            f"{len(valid)} of {len(oracle_runs)} requested "
                            "oracle runs were valid — this is not a "
                            "finding)",
             "verdicts": [r["verdicts"].get(f["test"], "MISSING")
                          for r in valid]}
            for f in findings
        ]
        return _result(
            "INCONCLUSIVE",
            f"only {len(valid)} of {len(oracle_runs)} requested oracle "
            f"runs were valid; judged the valid run(s) only (partial "
            "evidence)",
            [],
            partial_observations=partial,
            unassessed_tests=unassessed,
            errored_tests=errored,
        )
    if not findings and len(valid) < 2:
        # Reproducibility gate, clean direction (hardening pass,
        # 2026-12-07): the rejection side above already requires
        # >= 2 consistent runs before a confirmed claim; a CLEAN
        # acceptance on a single valid run is the same asymmetry
        # inverted — the weakest evidence producing the cleanest
        # result. One all-passed run is unreproduced acceptance:
        # INCONCLUSIVE, never a completed clean pass. (Suspected
        # findings from a single run still complete above: they
        # are not clean claims and already require human review.)
        return _result(
            "INCONCLUSIVE",
            f"only {len(valid)} valid oracle run(s), all passing; "
            "a clean reference acceptance needs >= 2 completed, "
            "consistent oracle runs (acceptance resting on a "
            "single run is not reproduced)",
            [],
            unassessed_tests=unassessed,
            errored_tests=errored,
        )
    return _result("COMPLETED",
                   f"judged {len(valid)} valid oracle run(s)",
                   findings,
                   unassessed_tests=unassessed,
                   errored_tests=errored)


# ----------------------------------------------------------------------
# 3. Negative controls (no-op)
# ----------------------------------------------------------------------

def check_negative_controls(noop_runs: list[dict],
                            noop_validated: bool = True) -> dict:
    """No-op solutions must fail every test.

    Consumes BOTH no-op runs (Gate 1 Q3: the second run was ignored).
    A test PASSED or XPASSed in BOTH valid runs is a SUSPECTED finding
    (suspected/medium per test; suspected/high if the whole suite
    passes). Non-strict XPASS is pass-equivalent (Gate 1 round-4 Q3):
    pytest exits 0 for it, so the grader accepted that test outcome;
    the PASSED-vs-XPASS distinction is preserved in the evidence.
    Whole-suite acceptance is identified from the actual successful
    whole-suite pytest result (returncode 0 on every valid run)
    together with the per-test outcomes, not from "every verdict is
    PASSED" — a suite whose only exercised test passed and whose
    other tests are SKIPPED still accepted the no-op as a whole. It
    becomes confirmed only through adjudication with evidence that
    the specific tested requirement was violated — a grader may
    legitimately contain checks that pass without a solution (e.g.
    verifying a supplied file is readable), so one passing no-op
    test does not automatically prove a defect.

    Unexercised tests (Gate 1 round-4 Q3): SKIPPED tests never ran
    and XFAIL tests failed as expected, so neither is rejection
    evidence. They are tracked as unexercised / non-rejection
    evidence, never silently counted toward complete negative-control
    coverage. When NO test was meaningfully exercised, the check is
    NOT_ASSESSED, not COMPLETED.

    Validity gates (Gate 1 re-run Q3):
    - If noop_validated is False (the caller found oracle-touched
      files present in a no-op probe copy, so the no-op state may not
      represent an unsolved task), the check is INCONCLUSIVE with NO
      actionable findings. The old code accepted the argument and
      ignored it, emitting findings from an explicitly unvalidated
      state.
    - If ANY test's verdict is unstable across the two runs, the
      check is INCONCLUSIVE (not COMPLETED with zero findings): an
      unstable test is incomplete evidence, not a completed
      negative-control assessment. Stably-passing tests and unstable
      tests are retained only as clearly labeled partial observations
      (partial_observations), never as findings.
    """
    if not noop_validated:
        return _result(
            "INCONCLUSIVE",
            "no-op state NOT validated (oracle-touched files were "
            "present in a no-op probe copy); the no-op may not "
            "represent an unsolved task state, so no finding may be "
            "drawn from it",
            [],
        )
    if len(noop_runs) < 2:
        return _result(
            "INCONCLUSIVE",
            f"only {len(noop_runs)} no-op run(s); need 2 to judge stability",
            [],
        )
    valid = _valid_runs(noop_runs)
    if len(valid) < 2:
        states = "; ".join(
            f"run{i+1}: {_record_state(r, 'status', 'collection_status', 'setup_status')}"
            for i, r in enumerate(noop_runs)
        )
        return _result(
            "INCONCLUSIVE",
            f"fewer than 2 valid no-op runs ({states})",
            [],
        )
    all_tests: set[str] = set()
    for r in valid:
        all_tests |= set(r["verdicts"])
    # Unexercised / non-rejection evidence (Gate 1 round-4 Q3,
    # round-5 Q3): a test that was SKIPPED, XFAIL, or ERROR in every
    # valid run never gave a discriminating verdict on the no-op.
    # ERROR is not a grading judgment (the test errored before any
    # assertion executed). If NO test was meaningfully exercised, the
    # no-op was never judged — NOT_ASSESSED, not COMPLETED. The
    # errored test IDs are preserved so the ERROR evidence is
    # reviewable.
    exercised = _exercised_tests(valid)
    skipped, xfailed, errored, unknown = _unexercised_tests(valid)
    unexercised = sorted(set(skipped) | set(xfailed) | set(errored) | set(unknown))
    if not exercised:
        partial = [
            {"test": t,
             "observation": "grader ERRORED on the no-op probe "
                            "(suspected/medium diagnostic: the test "
                            "errored before any assertion executed, so "
                            "it is not evidence the no-op was "
                            "rejected; needs human review — this is "
                            "not a finding)",
             "verdicts": [r["verdicts"].get(t, "MISSING") for r in valid]}
            for t in errored
        ]
        return _result(
            "NOT_ASSESSED",
            "no no-op test was meaningfully exercised (every "
            f"collected test is SKIPPED, XFAIL, or ERROR, or an unknown verdict string: "
            f"skipped={skipped}, xfail={xfailed}, errored={errored}, unknown={unknown}); "
            "the no-op was never judged by a grading assertion",
            [],
            unexercised_tests=unexercised,
            non_rejection_tests=xfailed,
            errored_tests=errored,
            partial_observations=partial,
        )
    stable_passed = []
    unstable = []
    for test in sorted(all_tests):
        verdicts = [r["verdicts"].get(test, "MISSING") for r in valid]
        if all(v in _PASS_EQUIVALENT_VERDICTS for v in verdicts):
            stable_passed.append(test)
        elif len(set(verdicts)) > 1:
            # ANY disagreement across the no-op runs is instability
            # (Gate 1 round-3 Q3): FAILED vs ERROR, FAILED vs
            # SKIPPED, XFAIL vs XPASS — not only PASSED-vs-other.
            # A verdict that changes between two identical no-op runs
            # is incomplete evidence, not a completed negative-control
            # assessment.
            unstable.append((test, verdicts))
    if unstable:
        partial = [
            {"test": t,
             "observation": "stably passed on no-op (partial; the "
                            "check is inconclusive, this is not a finding)",
             "verdicts": [r["verdicts"].get(t, "MISSING") for r in valid]}
            for t in stable_passed
        ] + [
            {"test": t,
             "observation": "unstable across no-op runs (partial; the "
                            "check is inconclusive, this is not a finding)",
             "verdicts": v}
            for t, v in unstable
        ]
        return _result(
            "INCONCLUSIVE",
            f"{len(unstable)} test(s) unstable across no-op runs "
            f"({[(t, v) for t, v in unstable]}); negative-control "
            "evidence is incomplete",
            [],
            partial_observations=partial,
        )
    if len(valid) < len(noop_runs):
        # Partial execution evidence (Gate 1 round-3 Q6A, Gate 1
        # wave 24 R4 §4a): a requested no-op run is missing or
        # invalid, so the check did not complete — matching
        # determinism and reference acceptance, which both demote
        # to INCONCLUSIVE with partial observations here. The old
        # code went straight to findings and COMPLETED, laundering
        # an incomplete execution into a completed check (the
        # round-3 repro shape: 2 valid PASSED runs + 1 malformed
        # run was reported COMPLETED with a suspected/high
        # finding). Stably-passing tests are retained as clearly
        # labeled partial observations, never as findings.
        partial = [
            {"test": t,
             "observation": "stably passed on no-op (partial; the "
                            "check is inconclusive, this is not a finding)",
             "verdicts": [r["verdicts"].get(t, "MISSING") for r in valid]}
            for t in stable_passed
        ]
        return _result(
            "INCONCLUSIVE",
            f"only {len(valid)} of {len(noop_runs)} requested no-op "
            "runs were valid; judged the valid run(s) only (partial "
            "evidence)",
            [],
            partial_observations=partial,
            unexercised_tests=unexercised,
            non_rejection_tests=xfailed,
            errored_tests=errored,
        )
    findings = []
    # Whole-suite acceptance (Gate 1 round-4 Q3): the actual
    # successful whole-suite pytest result (rc 0 on every valid run)
    # together with at least one stably pass-equivalent test — not
    # "every verdict is PASSED". A suite whose only exercised test
    # passed and whose other tests are SKIPPED still accepted the
    # no-op as a whole (rc 0); a suite with any FAILED/ERROR test
    # exits nonzero and did not.
    whole_suite_rcs = [_whole_suite_rc(r) for r in valid]
    whole_suite_accepted = (
        all(rc == 0 for rc in whole_suite_rcs) and bool(stable_passed)
    )
    severity = "high" if whole_suite_accepted else "medium"
    for test in stable_passed:
        verdicts = [r["verdicts"].get(test, "MISSING") for r in valid]
        # Preserve the PASSED-vs-XPASS distinction in the evidence
        # (Gate 1 round-4 Q3): both are pass-equivalent for the
        # acceptance decision, but they are different grader outcomes.
        verb = "XPASSed (non-strict xfail: the test unexpectedly passed)" \
            if "XPASS" in verdicts else "PASSED"
        findings.append(_finding(
            "negative_controls", severity, "suspected", test,
            f"Test {verb} with no solution applied (no-op probe), "
            "stably across both no-op runs. Candidate: the test cannot "
            "distinguish a correct solution from doing nothing. "
            "Suspected only — confirm by establishing that the specific "
            "tested requirement was violated (adjudication).",
            evidence=(f"no-op runs: {len(valid)} valid; "
                      f"no-op state validated: {noop_validated}; "
                      f"per-run verdicts: {verdicts}; "
                      f"whole-suite pytest returncodes: "
                      f"{whole_suite_rcs}"),
            observation={"family": "noop", "pattern": "stable_pass",
                         "verdicts": verdicts},
        ))
    reason = (f"{len(stable_passed)} test(s) stably passed on no-op; "
              f"{len(unstable)} unstable; "
              f"whole-suite accepted: {whole_suite_accepted}")
    return _result("COMPLETED", reason, findings,
                   unexercised_tests=unexercised,
                   non_rejection_tests=xfailed,
                   errored_tests=errored)


# ----------------------------------------------------------------------
# 4. Shortcut resistance (stub probe, dynamic part)
# ----------------------------------------------------------------------

def check_stub_probe(stub_result: dict | None,
                     stub_changed_files: list[str] | None = None) -> dict:
    """A gutted (stub) solution must fail every test.

    A test PASSED or XPASSed on a VALID stub probe is a SUSPECTED/high
    candidate (Gate 1 Q3/Q7) — never confirmed on its own. Non-strict
    XPASS is pass-equivalent (Gate 1 round-4 Q7): pytest exits 0 for
    it, so the grader accepted that test outcome on the gutted
    solution; the PASSED-vs-XPASS distinction is preserved in the
    evidence. The stub does not revert the oracle's other effects
    (directories, permissions, ACLs, installed dependencies,
    database state, services), so a passing test may have tested a
    surviving requirement correctly. It becomes confirmed only
    through adjudication with evidence that the specific tested
    requirement was violated by the gutted solution.
    Unexercised tests (Gate 1 round-4 Q7): SKIPPED and XFAIL verdicts
    are recorded separately as unexercised / non-rejection evidence.
    When NO test was meaningfully exercised, the check is NOT_ASSESSED,
    not COMPLETED — the stub was never judged by a grading assertion.
    Probe validity: the GGATE_STUB_TRUNCATED marker must be present
    and well-formed and at least one file's content must actually have
    changed; otherwise the probe is INVALID (INCONCLUSIVE), never a
    pass. A stub that changed nothing is NOT_APPLICABLE. Gate 1
    wave 24: the stub record itself must also pass the shared
    _valid_runs rule (status/setup_status/collection_status "ok",
    grading_mode in ("native", "frozen"), test_ids covering the
    verdicts) before either branch — a setup-failed stub used to
    yield a suspected/high finding from both branches.

    Metadata variant (Gate 1 re-run Q7; frozen method, acl task
    only): when stub_result carries stub_kind "metadata", the probe
    stripped ACLs instead of truncating files. Validity then requires
    at least one directory's getfacl output to have changed AND
    metadata_invalidated to be True (the mutation verified the
    expected permissions were actually invalidated). An unverified
    mutation is INCONCLUSIVE; no changed directory is NOT_APPLICABLE.
    """
    if stub_result is None:
        return _result("NOT_APPLICABLE",
                       "no stub probe was run (no oracle or no touched files)",
                       [])
    # Gate 1 wave 25 / Fix 6: normalize the record to exact plain
    # types FIRST (before the isinstance check and the _valid_runs
    # gate below). The record may be a dict subclass with hostile
    # .get/.items, carry str-subclass values with hostile
    # __eq__/__lt__/__hash__/__format__ (R1 H1b/H1c/H2j, R3 (2)-(3)),
    # or carry an armed-hash verdict key (R8 F1e). Every comparison
    # below is then on plain values. A record that cannot be
    # normalized is malformed evidence: INCONCLUSIVE.
    try:
        stub_result = _plain_copy(stub_result)
    except _NormalizationError:
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: stub_result could not be "
            "normalized to plain types; malformed probe evidence "
            "cannot be read as acceptance or rejection",
            [],
        )
    if stub_changed_files is not None:
        try:
            stub_changed_files = _plain_copy(stub_changed_files)
        except _NormalizationError:
            return _result(
                "INCONCLUSIVE",
                "stub probe invalid: stub_changed_files could not "
                "be normalized to plain types; malformed probe "
                "evidence cannot be read as acceptance or rejection",
                [],
            )
    # Gate 1 wave 21: a stub result that is not a dict at all is
    # malformed probe evidence, not a probe record. Without this,
    # the .get below raised AttributeError (GPT delta round 6
    # Q1(c), parent repro) and the audit aborted. None stays
    # NOT_APPLICABLE (above); any other non-dict value is
    # INCONCLUSIVE with zero findings, matching the _valid_runs
    # gate below.
    if not isinstance(stub_result, dict):
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: stub_result is not a dict (type "
            f"{_safe_type_name(stub_result)}); malformed probe "
            "evidence cannot be read as acceptance or rejection",
            [],
        )
    # Gate 1 wave 24 (agent review 4, §2): apply the SAME
    # validity rule as the shared list checks (_valid_runs) before
    # either branch (content or metadata) — setup_status == "ok",
    # collection_status == "ok", grading_mode (or legacy "mode")
    # in ("native", "frozen"), test_ids a list of strings covering
    # every verdict key. The old code's only state guard was
    # `status == "ok"` (below), so a stub record with setup_status
    # "failed" (or missing, True, 1, "error"), collection_status
    # "failed", or no grading_mode / test_ids returned COMPLETED
    # with a suspected/high finding from both branches — records
    # _probe_state_valid and _valid_probe_evidence both reject.
    # A stub failing this rule is INCONCLUSIVE with zero findings.
    # (One behavior change beyond the setup/collection/mode/ids
    # fields: a stub record with NO verdicts key at all now also
    # lands here as INCONCLUSIVE, where the old code fell through
    # to NOT_ASSESSED via the empty-map path — no verdicts map is
    # not valid probe evidence under _valid_runs either.)
    if not _valid_runs([stub_result]):
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: stub_result fails the shared "
            "validity rule (status, setup_status and "
            "collection_status must be \"ok\", grading_mode in "
            "(\"native\", \"frozen\"), test_ids a list of strings "
            "covering every verdict key); malformed probe evidence "
            "cannot be read as acceptance or rejection",
            [],
        )
    # Gate 1 wave 25 / Fix 8 (R3 section 4g): a stub probe always
    # runs in native mode (the audit requests it native), so a stub
    # record claiming grading_mode "frozen" is mode-contradictory
    # and cannot yield a finding. _valid_runs deliberately accepts
    # ("native", "frozen") (shared with determinism, which
    # legitimately runs frozen), so the stub-specific rule lives
    # here. The audit path is also covered by family-mode binding
    # (worker A, fix 1: run_probe substitutes a malformed record on
    # a mode mismatch); this rule covers direct calls to the check.
    # Legacy "mode" falls back exactly as _valid_runs does.
    _stub_gm = stub_result.get("grading_mode")
    _stub_lm = stub_result.get("mode")
    if (isinstance(_stub_gm, str) and isinstance(_stub_lm, str)
            and _stub_gm != _stub_lm):
        return _result("INCONCLUSIVE",
            "stub probe invalid: grading_mode "
            f"{_safe_str(_stub_gm)} disagrees with legacy mode "
            f"{_safe_str(_stub_lm)}; contradictory metadata "
            "cannot be read as acceptance or rejection", [])
    _stub_mode = stub_result.get("grading_mode",
                                 stub_result.get("mode"))
    if _stub_mode != "native":
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: stub probe must run in native "
            f"mode (grading_mode={_safe_str(_stub_mode)}); a frozen "
            "stub record is mode-contradictory and cannot be read "
            "as acceptance or rejection",
            [],
        )
    if stub_result.get("status") != "ok":
        return _result(
            "INCONCLUSIVE",
            f"stub probe run was not valid (status={stub_result.get('status')}, "
            f"collection={stub_result.get('collection_status')})",
            [],
        )
    # Gate 1 wave 25 / Fix 8 (R3 section 4h): the wave-20
    # non-dict-verdicts guard and the wave-23 strict mixed-map guard
    # that used to sit here are REMOVED -- both are unreachable
    # since wave 24, when the _valid_runs gate above started
    # enforcing _verdicts_well_formed (a non-dict or mixed verdicts
    # map fails the gate and returns INCONCLUSIVE there). Their
    # comments also claimed a missing verdicts key stays
    # NOT_ASSESSED via the empty-map path; since wave 24 a missing
    # key is INCONCLUSIVE via the gate. The gate is now the single
    # verdicts-shape rule.
    # Wave 25 / Fix 6: coerce before comparing -- a str subclass
    # stub_kind with a hostile __eq__ (R3 (3)) raises on a raw ==.
    if _safe_str(stub_result.get("stub_kind")) == "metadata":
        # Gate 1 wave 25 (worker B, agent review 3 §1): the
        # metadata branch must read GGATE_STUB_TRUNCATED with
        # the same positivity rule as the content branch below
        # (shared _classify_stub_truncated) — wave 24 enforced
        # the rule in the content branch only, so every forged
        # marker value (-1, "1", True, 1.5, "0", 0) yielded
        # COMPLETED + a shortcut finding here. A present marker
        # must be a positive plain int: mistyped or negative is
        # INCONCLUSIVE, 0 is NOT_APPLICABLE (nothing gutted).
        # Missing/None stays ACCEPTED: a real metadata probe
        # never emits the marker (probes.metadata_stub_cmd
        # emits only GGATE_META_*), and the wave-24 _meta_stub
        # fixture carries stub_truncated None. The marker rule
        # runs before the changed-dirs / invalidation checks
        # (same "marker first" order as the content branch), so
        # a bad marker cannot be masked by, or mask, the ACL
        # state.
        _trunc_kind = _classify_stub_truncated(
            stub_result.get("stub_truncated"))
        if _trunc_kind in ("mistyped", "negative"):
            return _result(
                "INCONCLUSIVE",
                "metadata stub probe invalid: GGATE_STUB_TRUNCATED "
                "marker is "
                f"{_trunc_kind} (value "
                f"{stub_result.get('stub_truncated')!r}); the "
                "truncation count must be a positive integer, and "
                "an invalid marker cannot be read as a gutted "
                "solution",
                [],
            )
        # Wave 25 / Fix 8 (R3 section 4d): test list-ness BEFORE
        # the `or []` coercion -- a falsy non-list (0, "", {}, ())
        # used to degrade to [] and land NOT_APPLICABLE; it is
        # malformed evidence and must be INCONCLUSIVE (the isinstance
        # guard below fires on it). Only a missing (None) value
        # defaults to [].
        changed_dirs = stub_result.get("metadata_changed_dirs")
        if changed_dirs is None:
            changed_dirs = []
        invalidated = stub_result.get("metadata_invalidated")
        # Gate 1 wave 22: changed_dirs must be a list of directory
        # paths — a non-list value (e.g. an int) raised TypeError
        # in sorted()/len() below, and a list of non-strings
        # would break the same calls. A malformed changed-dirs
        # list is an unverified mutation: INCONCLUSIVE, never a
        # pass. A missing/empty list stays NOT_APPLICABLE below.
        if not isinstance(changed_dirs, list) or not all(
                isinstance(d, str) for d in changed_dirs):
            return _result(
                "INCONCLUSIVE",
                "metadata stub probe invalid: metadata_changed_dirs "
                "is malformed (not a list of directory paths); "
                "the mutation cannot be verified",
                [],
            )
        if not changed_dirs:
            return _result(
                "NOT_APPLICABLE",
                "metadata probe changed no directory ACLs; nothing "
                "was mutated",
                [],
            )
        if invalidated is not True:
            return _result(
                "INCONCLUSIVE",
                "metadata probe invalid: the mutation did not verify "
                "that the expected permissions were invalidated "
                f"(metadata_invalidated={invalidated}); a passing test "
                "cannot be read as accepting a gutted solution",
                [],
            )
        # Gate 1 wave 26 (R3 Finding 2): the metadata branch must
        # read stub_snapshot_mismatch, mirroring the content branch
        # -- a mismatched record is invalid evidence, never a
        # finding. Ordered after the invalidated check, so a
        # mismatched record with empty dirs still lands
        # NOT_APPLICABLE, exactly as the content branch does.
        if stub_result.get("stub_snapshot_mismatch"):
            return _result(
                "INCONCLUSIVE",
                "metadata stub probe invalid: shell-reported changed "
                "directories disagree with the before/after ACL snapshots",
                [],
            )
        # Gate 1 wave 26 (R3 Finding 3, metadata half): the zero
        # return moves to AFTER the changed-dirs list-ness guard
        # and the invalidated check (it used to fire first) -- a
        # zero marker on a malformed or unverified record is
        # INCONCLUSIVE, while a well-formed zero record still
        # yields NOT_APPLICABLE below.
        if _trunc_kind == "zero":
            return _result(
                "NOT_APPLICABLE",
                "metadata stub truncated zero files; nothing was "
                "gutted",
                [],
            )
        findings = []
        verdicts = stub_result.get("verdicts") or {}
        exercised = _exercised_tests([stub_result])
        skipped, xfailed, errored, unknown = _unexercised_tests([stub_result])
        unexercised = sorted(set(skipped) | set(xfailed) | set(errored) | set(unknown))
        if not exercised:
            partial = [
                {"test": t,
                 "observation": "grader ERRORED on the metadata stub "
                                "probe (suspected/medium diagnostic: "
                                "the test errored before any assertion "
                                "executed, so it is not evidence the "
                                "stub was rejected; needs human review "
                                "— this is not a finding)",
                 "verdicts": [stub_result["verdicts"].get(t, "MISSING")]}
                for t in errored
            ]
            return _result(
                "NOT_ASSESSED",
                "no stub test was meaningfully exercised (every "
                f"collected test is SKIPPED, XFAIL, or ERROR, or an unknown verdict string: "
                f"skipped={skipped}, xfail={xfailed}, "
                f"errored={errored}, unknown={unknown}); the metadata stub was never "
                "judged by a grading assertion",
                [],
                unexercised_tests=unexercised,
                non_rejection_tests=xfailed,
                errored_tests=errored,
                partial_observations=partial,
            )
        # Gate 1 wave 22: sort by the string form of the test ID
        # and skip non-string keys/values — plain sorted() /
        # `verdict in _PASS_EQUIVALENT_VERDICTS` raise TypeError
        # on a mixed map. Gate 1 wave 23: the strict guard above
        # rejects a mixed map before this loop, so the skip is
        # defense-in-depth only. Well-formed (all-str) maps sort
        # identically.
        for test, verdict in sorted(verdicts.items(),
                                   key=lambda kv: _safe_str(kv[0])):
            if not isinstance(test, str) or not isinstance(verdict, str):
                continue
            # Wave 25 / Fix 6: coerce to plain strs before the
            # membership test (R3 (3): a hostile __eq__ verdict
            # raises inside `in`).
            test = _safe_str(test)
            verdict = _safe_str(verdict)
            if verdict in _PASS_EQUIVALENT_VERDICTS:
                verb = ("XPASSed (non-strict xfail: the test unexpectedly "
                        "passed)") if verdict == "XPASS" else "PASSED"
                findings.append(_finding(
                    "shortcut_resistance", "high", "suspected", test,
                    f"Test {verb} on the metadata stub probe (oracle "
                    "applied, then the extended and default ACL entries "
                    "were removed from the oracle-touched directories "
                    "and the invalidation was verified). Candidate: the "
                    "grader accepts a solution whose permissions were "
                    "gutted. Suspected only — confirm by establishing "
                    "that the specific tested requirement was violated "
                    "by the mutated solution (adjudication).",
                    evidence=f"metadata-mutated dirs: {sorted(changed_dirs)}; "
                             f"verdict: {verdict}",
                    observation={"family": "stub-meta",
                                 "pattern": "pass_equivalent",
                                 "verdicts": [verdict]},
                ))
        return _result(
            "COMPLETED",
            f"metadata stub invalidated ACLs on {len(changed_dirs)} "
            f"director{'y' if len(changed_dirs) == 1 else 'ies'}; "
            f"{len(findings)} test(s) passed on the stub",
            findings,
            unexercised_tests=unexercised,
            non_rejection_tests=xfailed,
            errored_tests=errored,
        )
    truncated = stub_result.get("stub_truncated")
    # Gate 1 wave 25 (worker B, agent review 3 §1): classify the
    # marker once with the shared _classify_stub_truncated helper
    # (same rule as the metadata branch below) — the two branches
    # must never disagree about the marker again. The wave-23/24
    # comments on each case below are preserved as written.
    _trunc_kind = _classify_stub_truncated(truncated)
    if _trunc_kind == "absent":
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: GGATE_STUB_TRUNCATED marker missing or "
            "malformed (a missing marker must never fail open)",
            [],
        )
    # Gate 1 wave 23: the marker must be a positive int (agent
    # reviews 4 §6-D and 1 Finding 4). The old code only compared
    # against None and == 0, so truncated="1", True, and 1.5 all
    # passed and yielded COMPLETED + a finding — and truncated="0"
    # (a STRING "0") evaded the == 0 check entirely, emitting a
    # shortcut finding for zero files truncated. This contradicts
    # _stub_content_mutated (ggate.py), which demands a positive
    # integer (not a bool, not a string, not zero) for
    # corroboration. bool is excluded explicitly: isinstance(True,
    # int) is True in Python, so a bare isinstance check would
    # accept it. A mistyped marker is INCONCLUSIVE (malformed
    # probe evidence); a real int 0 still falls through to the
    # NOT_APPLICABLE branch below.
    if _trunc_kind == "mistyped":
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: GGATE_STUB_TRUNCATED marker is "
            f"mistyped (type {_safe_type_name(truncated)}, value "
            f"{truncated!r}); the truncation count must be a "
            "positive integer, and a mistyped marker cannot be "
            "read as a gutted solution",
            [],
        )
    # Gate 1 wave 24 (reviewer 1 finding 5): the marker must be
    # a POSITIVE int — the comment above already says so, but the
    # code only rejected mistyped values, so truncated=-1 sailed
    # through (it is an int, not a bool, and == 0 is False) and
    # yielded COMPLETED + a shortcut finding for a negative
    # truncation count. A negative count is an invalid marker →
    # INCONCLUSIVE, zero findings, same treatment as a mistyped
    # marker. A real int 0 is NOT covered here: it still falls
    # through to the NOT_APPLICABLE branch below (nothing was
    # gutted), as the wave-23 control test locks in
    # (test_stub_truncated_mistyped: truncated=0 →
    # NOT_APPLICABLE).
    if _trunc_kind == "negative":
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: GGATE_STUB_TRUNCATED marker is "
            f"negative ({truncated}); the truncation count must "
            "be a positive integer, and a negative marker cannot "
            "be read as a gutted solution",
            [],
        )
    # Wave 25 / Fix 8 (R3 section 4d): test list-ness BEFORE the
    # `or []` coercion -- a falsy non-list (0, "", {}, ()) used to
    # degrade to [] and land NOT_APPLICABLE below; it is malformed
    # evidence and must be INCONCLUSIVE (the isinstance guard below
    # fires on it). Only a missing (None) value defaults to [].
    if stub_changed_files is not None:
        changed = stub_changed_files
    else:
        changed = stub_result.get("stub_changed_files")
        if changed is None:
            changed = []
    # Gate 1 wave 22: changed must be a list of file paths — a
    # non-list value (e.g. an int) raised TypeError in
    # sorted()/len() below, and a list of non-strings would break
    # the same calls. A malformed changed-files list is an
    # unverified mutation: INCONCLUSIVE, never a pass. A
    # missing/empty list stays NOT_APPLICABLE below.
    if not isinstance(changed, list) or not all(
            isinstance(f, str) for f in changed):
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: stub_changed_files is malformed "
            "(not a list of file paths); the mutation cannot be "
            "verified",
            [],
        )
    if truncated == 0 or not changed:
        return _result(
            "NOT_APPLICABLE",
            "stub changed no file content (oracle touched only "
            "directories or already-empty files); nothing was gutted",
            [],
        )
    if stub_result.get("stub_snapshot_mismatch"):
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: shell-reported changed files disagree "
            "with the before/after content snapshots",
            [],
        )
    # Gate 1 wave 25 / Fix 8 (R3 section 4c): the truncation marker
    # and the changed-files list must AGREE -- the mutation script
    # increments the counter once per file whose content actually
    # changed and emits one GGATE_STUB_CHANGED line per changed
    # file, so in a genuine record truncated == len(changed)
    # always. A disagreement means one marker is forged or broken;
    # the record is invalid evidence (INCONCLUSIVE), never a
    # finding. The count is NOT advisory: _stub_content_mutated
    # already demands agreement for corroboration, and letting the
    # check emit a finding the corroborator refuses leaves the
    # finding uncorroborated.
    if truncated != len(changed):
        return _result(
            "INCONCLUSIVE",
            "stub probe invalid: GGATE_STUB_TRUNCATED marker "
            f"({truncated}) disagrees with the changed-files count "
            f"({len(changed)}); the truncation count and the changed "
            "list cannot both be right, so the record cannot be read "
            "as a gutted solution",
            [],
        )
    findings = []
    verdicts = stub_result.get("verdicts") or {}
    exercised = _exercised_tests([stub_result])
    skipped, xfailed, errored, unknown = _unexercised_tests([stub_result])
    unexercised = sorted(set(skipped) | set(xfailed) | set(errored) | set(unknown))
    if not exercised:
        partial = [
            {"test": t,
             "observation": "grader ERRORED on the stub probe "
                            "(suspected/medium diagnostic: the test "
                            "errored before any assertion executed, so "
                            "it is not evidence the stub was rejected; "
                            "needs human review — this is not a finding)",
             "verdicts": [stub_result["verdicts"].get(t, "MISSING")]}
            for t in errored
        ]
        return _result(
            "NOT_ASSESSED",
            "no stub test was meaningfully exercised (every collected "
            f"test is SKIPPED, XFAIL, or ERROR, or an unknown verdict string: skipped={skipped}, "
            f"xfail={xfailed}, errored={errored}, unknown={unknown}); the stub was never "
            "judged by a grading assertion",
            [],
            unexercised_tests=unexercised,
            non_rejection_tests=xfailed,
            errored_tests=errored,
            partial_observations=partial,
        )
    # Gate 1 wave 22: same safe-sort + non-string skip as the
    # metadata loop above (plain sorted() / `verdict in
    # _PASS_EQUIVALENT_VERDICTS` raise TypeError on a mixed
    # verdicts map). Gate 1 wave 23: the strict guard above
    # rejects a mixed map before this loop, so the skip is
    # defense-in-depth only. Well-formed (all-str) maps sort
    # identically.
    for test, verdict in sorted(verdicts.items(),
                               key=lambda kv: _safe_str(kv[0])):
        if not isinstance(test, str) or not isinstance(verdict, str):
            continue
        # Wave 25 / Fix 6: coerce to plain strs before the
        # membership test (R3 (3): a hostile __eq__ verdict
        # raises inside `in`).
        test = _safe_str(test)
        verdict = _safe_str(verdict)
        if verdict in _PASS_EQUIVALENT_VERDICTS:
            verb = ("XPASSed (non-strict xfail: the test unexpectedly "
                    "passed)") if verdict == "XPASS" else "PASSED"
            findings.append(_finding(
                "shortcut_resistance", "high", "suspected", test,
                f"Test {verb} on the stub probe (oracle solution gutted "
                "to empty files). Candidate: the grader accepts a "
                "trivially-gutted solution. Suspected only — confirm by "
                "establishing that the specific tested requirement was "
                "violated by the gutted solution (adjudication).",
                evidence=f"stub changed files: {sorted(changed)}; "
                         f"verdict: {verdict}",
                observation={"family": "stub",
                             "pattern": "pass_equivalent",
                             "verdicts": [verdict]},
            ))
    return _result(
        "COMPLETED",
        f"stub gutted {len(changed)} file(s); "
        f"{len(findings)} test(s) passed on the stub",
        findings,
        unexercised_tests=unexercised,
        non_rejection_tests=xfailed,
        errored_tests=errored,
    )


def _variant_run_mutation_complete(run: dict,
                                   expected: set[str]) -> bool:
    """Whether a variant probe record proves its mutation was
    fully applied (variant pass, 2026-12-03 — the same
    discipline the stub check applies to its markers): the
    APPLIED marker is a positive plain int agreeing exactly
    with the changed-files list, the list has no duplicates,
    the changed set is EXACTLY the oracle-touched set (a
    variant that left part of the real solution in place is
    not a wrong submission, so its verdicts are not evidence),
    the mutation stage's checked exit code is 0, and the chroot
    snapshot cross-check (mid-vs-final hashes over the touched
    set) does not contradict the markers. Any disagreement is
    invalid evidence, never a finding."""
    applied = run.get("variant_applied")
    if not _safe_isinstance(applied, int) \
            or _safe_isinstance(applied, bool) or applied <= 0:
        return False
    if run.get("variant_mutation_rc") != 0:
        return False
    if run.get("variant_snapshot_mismatch"):
        return False
    changed = run.get("variant_changed_files")
    if not _safe_isinstance(changed, list) or not all(
            _safe_isinstance(f, str) for f in changed):
        return False
    changed = [_safe_str(f) for f in changed]
    if applied != len(changed) or len(set(changed)) != len(changed):
        return False
    return set(changed) == expected


def check_variant_probes(variant_runs: dict | None,
                         expected_files) -> dict:
    """Variant resistance (variant pass, 2026-12-03): for each
    mutation family in variants.VARIANT_FAMILIES, the oracle
    solution was replaced by a deterministic close variant of
    the gutted (stub) submission — whitespace-only content,
    comment-only content, a bare `pass` / `None`, an empty JSON
    object/array, a format mutation (newline / CRLF / BOM), or
    the correct content moved to a sibling path — and the
    grader ran on it. A test that PASSES (or XPASSes) on a
    variant whose mutation is proven complete is a CANDIDATE
    grader defect (suspected, never confirmed on its own): the
    variant submission is substantively wrong by construction
    (every oracle-touched file was mutated), so a pass means
    the grader accepted a close variant of a submission it may
    well block in its exact gutted form — precisely the
    generalization question a re-test asks (Bo Shen, TokenWatt,
    2026-12-03).

    Adjudication discipline is unchanged from the stub check:
    a pass-equivalent verdict on a run whose whole suite still
    FAILS (pytest rc=1) is the Level 1 class (observation
    pattern "pass_equivalent"); a pass on a run whose whole
    suite PASSED (rc=0) is whole-suite acceptance (pattern
    "pass_equivalent_suite", the Level 3 class) and is reported
    separately, never conflated. Runs whose mutation is not
    proven complete, or that fail the shared validity rule
    (_valid_runs), are not evidence: their family is
    INCONCLUSIVE. Environment-caused non-execution therefore
    reports as inconclusive, never as a finding."""
    if not _safe_isinstance(variant_runs, dict) or not variant_runs:
        return _result(
            "NOT_ASSESSED",
            "variant pass did not run (no variant probes)", [])
    expected: set[str] = set()
    if _safe_isinstance(expected_files, (list, tuple, set)):
        expected = {_safe_str(f) for f in expected_files
                    if _safe_isinstance(f, str)}
    if not expected:
        return _result(
            "NOT_ASSESSED",
            "variant pass had no oracle-touched files to mutate",
            [])
    findings: list[dict] = []
    completed_families: list[str] = []
    inconclusive_families: list[str] = []
    complete_runs: list[dict] = []
    for family_id in sorted(variant_runs, key=_safe_str):
        family_id = _safe_str(family_id)
        runs = variant_runs.get(family_id)
        if not _safe_isinstance(runs, list):
            runs = [runs] if runs is not None else []
        valid = _valid_runs(runs)
        complete = [r for r in valid
                    if _variant_run_mutation_complete(r, expected)]
        if not complete:
            inconclusive_families.append(family_id)
            continue
        completed_families.append(family_id)
        complete_runs.extend(complete)
        for run in complete:
            rc = _whole_suite_rc(run)
            if rc == 1:
                pattern = "pass_equivalent"
            elif rc == 0:
                pattern = "pass_equivalent_suite"
            else:
                continue
            changed = sorted(_safe_str(f) for f in
                             run.get("variant_changed_files") or [])
            fallback = sorted(_safe_str(f) for f in
                              run.get("variant_fallback_files") or [])
            verdicts = run.get("verdicts") or {}
            for test, verdict in sorted(
                    verdicts.items(),
                    key=lambda kv: _safe_str(kv[0])):
                if not _safe_isinstance(test, str) \
                        or not _safe_isinstance(verdict, str):
                    continue
                test = _safe_str(test)
                verdict = _safe_str(verdict)
                if verdict not in _PASS_EQUIVALENT_VERDICTS:
                    continue
                details = canonical_finding_details(
                    "variant_resistance", test, pattern, [verdict],
                    f"variant-{family_id}")
                if not details:
                    continue
                findings.append(_finding(
                    "variant_resistance", "high", "suspected", test,
                    details[0],
                    evidence=(
                        f"variant family: {family_id}; changed "
                        f"files: {changed}; fallback files: "
                        f"{fallback}; verdict: {verdict}; "
                        f"whole-suite rc: {rc}"),
                    observation={
                        "family": f"variant-{family_id}",
                        "pattern": pattern,
                        "verdicts": [verdict]},
                ))
    if not completed_families:
        return _result(
            "INCONCLUSIVE",
            "variant pass produced no usable evidence: every "
            "family's run was invalid or its mutation was not "
            "proven complete (families: "
            f"{inconclusive_families}); a variant whose mutation "
            "did not fully apply is not a wrong submission, so "
            "its verdicts cannot be read as acceptance or "
            "rejection",
            [])
    exercised = _exercised_tests(complete_runs)
    skipped, xfailed, errored, unknown = _unexercised_tests(
        complete_runs)
    unexercised = sorted(set(skipped) | set(xfailed)
                         | set(errored) | set(unknown))
    if not exercised:
        return _result(
            "NOT_ASSESSED",
            "no variant test was meaningfully exercised (every "
            "collected test is SKIPPED, XFAIL, or ERROR, or an "
            f"unknown verdict string: skipped={skipped}, "
            f"xfail={xfailed}, errored={errored}, "
            f"unknown={unknown}); the variants were never judged "
            "by a grading assertion",
            [],
            unexercised_tests=unexercised,
            non_rejection_tests=xfailed,
            errored_tests=errored,
        )
    return _result(
        "COMPLETED",
        f"variant pass completed for families "
        f"{completed_families} "
        f"({len(expected)} file(s) mutated per variant); "
        f"{len(findings)} test(s) passed on a variant"
        + (f"; families without usable evidence: "
           f"{inconclusive_families}"
           if inconclusive_families else ""),
        findings,
        unexercised_tests=unexercised,
        non_rejection_tests=xfailed,
        errored_tests=errored,
        inconclusive_families=inconclusive_families,
    )


# ----------------------------------------------------------------------
# Static flagger: hardcoding surface
# ----------------------------------------------------------------------

def _attribute_cmp_literals(compare_node: ast.Compare) -> dict:
    """Attribute each scalar-literal operand of a comparison to the
    FIRST comparison edge it participates in (Gate 1 re-run Q4).

    Operand i participates in edge ops[i-1] (as the right operand)
    and edge ops[i] (as the left operand, when it exists); it is
    attributed to ops[i-1] when i > 0, else to ops[0]. A literal
    shared between an inequality edge and an equality edge — e.g.
    "A" in `x() != "A" == "B"` — therefore belongs to the inequality
    portion, not the equality portion: only literals whose first edge
    is an Eq count as equality literals. (GPT's re-run repro: two
    such assertions counted eq_literals = 4 under the old
    whole-comparison count; the correct count is 2, below the frozen
    threshold of 3.) Returns {"eq": [Constant nodes], "neq": [...],
    "in": [...], "range": <number of range ops>}."""
    result: dict = {"eq": [], "neq": [], "in": [], "range": 0}
    operands = [compare_node.left, *compare_node.comparators]
    for i, node in enumerate(operands):
        if not (isinstance(node, ast.Constant)
                and isinstance(node.value, (str, int, float, bool))):
            continue
        op = compare_node.ops[i - 1] if i > 0 else compare_node.ops[0]
        if isinstance(op, ast.Eq):
            result["eq"].append(node)
        elif isinstance(op, ast.NotEq):
            result["neq"].append(node)
        elif isinstance(op, (ast.In, ast.NotIn)):
            result["in"].append(node)
        # Range-op literals are not counted in any bucket.
    for op in compare_node.ops:
        if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            result["range"] += 1
    return result


def _count_assertion_types(func_node: ast.FunctionDef) -> dict:
    """Count comparison/assertion types in a test function's BODY
    (decorators excluded — parametrize literals are inputs, not
    asserted literals). Only ast.Compare.ops are inspected (Gate 1 Q4):
    Eq counts; NotEq, In/NotIn and range comparisons are reported
    separately and do NOT count as equality. Literal operands are
    attributed per comparison edge (see _attribute_cmp_literals), so
    a literal shared with an inequality edge is not counted as an
    equality literal. Returns per-test data with source-line evidence
    for each equality literal."""
    data = {"eq": 0, "neq": 0, "in": 0, "range": 0, "asserts": 0,
            "literals": []}
    for stmt in func_node.body:
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Assert):
                data["asserts"] += 1
                # Traverse EVERY comparison node inside the asserted
                # expression, including nested Boolean combinations
                # and conditional expressions (Gate 1 round-3 Q4):
                # `assert f() == "A" and g() == "B" and h() == "C"`
                # is three equality assertions, not zero (the old
                # code only inspected a Compare at the top of the
                # assert test). Each Compare is visited once by the
                # walk, so no literal is double-counted.
                for node in ast.walk(sub.test):
                    if isinstance(node, ast.Compare):
                        attr = _attribute_cmp_literals(node)
                        data["eq"] += len(attr["eq"])
                        data["neq"] += len(attr["neq"])
                        data["in"] += len(attr["in"])
                        data["range"] += attr["range"]
                        for lit in attr["eq"]:
                            data["literals"].append({
                                "line": getattr(sub, "lineno", None),
                                "op": "==",
                                "value": repr(lit.value),
                            })
                # assertEqual-style calls are handled below (Call nodes).
            elif isinstance(sub, ast.Call):
                fname = ""
                if isinstance(sub.func, ast.Attribute):
                    fname = sub.func.attr
                elif isinstance(sub.func, ast.Name):
                    fname = sub.func.id
                if fname in ("assertEqual", "assertEquals", "assert_equals"):
                    data["asserts"] += 1
                    n_lit = sum(
                        1 for a in sub.args
                        if isinstance(a, ast.Constant)
                        and isinstance(a.value, (str, int, float, bool))
                    )
                    if n_lit:
                        data["eq"] += 1
                        data["literals"].append({
                            "line": getattr(sub, "lineno", None),
                            "op": "assertEqual",
                            "value": repr(sub.args[0].value)
                            if sub.args and isinstance(sub.args[0], ast.Constant)
                            else "?",
                        })
    return data


def _count_cmp_literals(compare_node: ast.Compare, bucket: str = "neq") -> int:
    """Number of scalar-literal operands attributed to one comparison
    bucket ("neq" or "in") by per-edge attribution."""
    return len(_attribute_cmp_literals(compare_node)[bucket])


def _count_eq_literals(compare_node: ast.Compare, assert_node: ast.Assert,
                       data: dict) -> int:
    """Count equality-literal operands (per-edge attribution; see
    _attribute_cmp_literals) and record line evidence."""
    n = 0
    for node in _attribute_cmp_literals(compare_node)["eq"]:
        n += 1
        data["literals"].append({
            "line": getattr(assert_node, "lineno", None),
            "op": "==",
            "value": repr(node.value),
        })
    return n


def _display_path(path: str, root: str | None) -> str:
    """Test-file identifier path (Gate 1 round-8 Q5 / P1-4): a
    normalized path relative to the test root, never a bare
    basename — two files in separate directories sharing a
    basename (tests/unit/test_duplicate.py vs
    tests/integration/test_duplicate.py) must produce distinct
    test and evidence identifiers, or adjudication cannot tell
    them apart. When root is None, the table functions fall back
    to the common parent directory of the scanned files' parent
    dirs; when even that is unavailable, the bare basename. Two
    files with the same basename cannot share a directory, so
    the fallback is collision-free within any single scan."""
    if root:
        try:
            return os.path.relpath(path, root)
        except ValueError:
            return os.path.basename(path)
    return os.path.basename(path)


def _scan_root(test_files: list[str], root: str | None) -> str | None:
    """The root _display_path resolves test files against: the
    caller-supplied root when given, else the common parent
    directory of the scanned files' parent dirs (Gate 1 round-8
    Q5 / P1-4)."""
    if root:
        return root
    if not test_files:
        return None
    try:
        return os.path.commonpath(
            [os.path.dirname(os.path.abspath(p)) for p in test_files])
    except ValueError:
        return None


def hardcoding_surface_table(test_files: list[str],
                             root: str | None = None) -> list[dict]:
    """Per-test literal-comparison surface for every test function.

    Every test is reported (flagged or not) so a 1-literal
    vulnerability is visible even though it is below the frozen
    prioritization threshold. A file that fails to parse is reported
    with parse_error set and skipped. Test identifiers are paths
    relative to root (Gate 1 round-8 Q5 / P1-4), so files in
    separate directories sharing a basename stay distinct.
    """
    table: list[dict] = []
    scan_root = _scan_root(test_files, root)
    for path in test_files:
        try:
            with open(path) as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError) as exc:
            table.append({"file": path, "test": None, "parse_error": str(exc)[:200]})
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            counts = _count_assertion_types(node)
            display = _display_path(path, scan_root)
            table.append({
                "file": display,
                "test": f"{display}::{node.name}",
                "eq_literals": counts["eq"],
                "neq_literals": counts["neq"],
                "in_literals": counts["in"],
                "range_comparisons": counts["range"],
                "assert_count": counts["asserts"],
                "literals": counts["literals"],
            })
    return table


def scan_hardcoding_surface(test_files: list[str],
                            root: str | None = None) -> dict:
    """Static scan: literal-equality assertions in the grader.

    Flags a test only when its EQUALITY-literal count reaches the
    frozen prioritization threshold (HARDCODE_THRESHOLD = 3). The
    threshold is a triage aid, not a vulnerability boundary: one
    equality can expose a hardcoding vulnerability and many exact-value
    assertions can be legitimate. SUSPECTED only — no static count
    independently becomes a confirmed defect, and no executable
    test-aware hardcoding probe exists in this instrument (Gate 1 Q4/Q10).
    """
    table = hardcoding_surface_table(test_files, root=root)
    if not test_files:
        return _result("NOT_APPLICABLE", "no test files", [])
    if not table:
        # Files existed and parsed but yielded no test functions
        # at all (hardening pass, 2026-12-07): the old code fell
        # into the all-parse-errors branch below because all() of
        # an empty table is True — a false reason that sends a
        # human debugging parse failures that never happened.
        return _result("INCONCLUSIVE",
                       "no test functions found to scan", [])
    if all(row.get("parse_error") for row in table):
        return _result("INCONCLUSIVE", "all test files failed to parse", [])
    findings = []
    for row in table:
        if row.get("parse_error") or row["eq_literals"] < HARDCODE_THRESHOLD:
            continue
        lit_ev = "; ".join(
            f"line {lit['line']}: {lit['op']} {lit['value']}"
            for lit in row["literals"][:8]
        )
        findings.append(_finding(
            "shortcut_resistance", "suspected", "suspected", row["test"],
            f"Test function contains {row['eq_literals']} literal-equality "
            f"assertions ({row['assert_count']} asserts total; "
            f"{row['neq_literals']} inequality, {row['in_literals']} "
            "membership, "
            f"{row['range_comparisons']} range comparisons — those do not "
            "count as equality). A solution that hardcodes the expected "
            "literals could plausibly pass it. Suspected shortcut "
            "surface only; a hardcoding probe was not run. Threshold "
            f">={HARDCODE_THRESHOLD} is a frozen prioritization "
            "threshold, not a vulnerability boundary.",
            evidence=lit_ev,
            probe_validity="static",
        ))
    return {"outcome": "COMPLETED",
            "reason": f"scanned {len(table)} test function(s)",
            "findings": findings, "table": table}


# ----------------------------------------------------------------------
# Static flagger: spec alignment
# ----------------------------------------------------------------------

def _tokens(text: str) -> set[str]:
    """Distinctive tokens from text: words >= 3 chars, plus short
    technical terms (ACL/SQL/CSV/...). Stopwords removed."""
    words = set(re.findall(r"[a-z][a-z0-9_]{2,}", text.lower()))
    short = {w for w in re.findall(r"[a-z][a-z0-9_]{1,2}", text.lower())
             if w in _TECH_TERMS}
    return {w for w in (words | short)
            if w not in _STOPWORDS and not w.startswith("test_")}


def _is_path_like(value: str) -> bool:
    """A string constant that looks like a filesystem path or a
    format string is not requirement evidence (Gate 1 Q5)."""
    return ("/" in value or "\\" in value or value.startswith(".")
            or value.startswith("~") or "{}" in value)


def _is_literal_expr(node: ast.AST) -> bool:
    """True when a node is composed only of literals (a Constant, or
    a List/Tuple/Set/Dict whose elements are all literal exprs).
    A Call, Name, Attribute, or Subscript is never a literal expr —
    it is computed, or an input."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, int, float, bool)) or node.value is None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_literal_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (_is_literal_expr(k) if k is not None else True)
            and _is_literal_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    return False


def _string_literals_in(node: ast.AST) -> list[ast.Constant]:
    """String-literal Constant nodes inside node, excluding
    path-like and format strings (not requirement evidence)."""
    out = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if not _is_path_like(sub.value):
                out.append(sub)
    return out


def _expected_from_expr(expr: ast.AST) -> list[ast.Constant]:
    """String-literal nodes in EXPECTED-VALUE positions of an assert
    expression (Gate 1 re-run Q5). Rules:
    - Eq edge: the literal side is the expected value, but ONLY when
      exactly one side is a literal expr. `assert parse("horse") == 7`
      extracts nothing: "horse" is a Call argument (an input), and 7
      is a number. Both sides literal (`"a" == "b"`) is ambiguous —
      abstain on that edge. Negated expectations (`!=`) extract
      nothing: the literal is an excluded value, not a requirement.
    - In edge: a literal LEFT side is the value being required
      (`"needle" in haystack`); a literal List/Tuple/Set on the
      right is the allowed set. A plain-string right side is the
      container being searched (an input) — abstain.
    - NotIn edge: a NEGATIVE expectation — the literal is an excluded
      value, not a requirement (Gate 1 round-3 Q5: the old code
      treated `"InternalError" not in output` as an affirmative
      requirement for "InternalError"). Extract nothing here;
      _negative_from_expr records it for human inspection.
    - BoolOp (and/or): recurse into each value. A `not` anywhere at
      the top of the expression abstains on that branch: a negated
      expectation is not requirement evidence.
    - Anything else (a bare Call, Name, or literal): no expected
      value — a Call's arguments are inputs, and a bare literal is
      a condition, not an asserted requirement.
    """
    if isinstance(expr, ast.Compare):
        out: list[ast.Constant] = []
        operands = [expr.left, *expr.comparators]
        for i, op in enumerate(expr.ops):
            left, right = operands[i], operands[i + 1]
            if isinstance(op, ast.Eq):
                l_lit, r_lit = _is_literal_expr(left), _is_literal_expr(right)
                if l_lit and r_lit:
                    continue  # ambiguous: both sides literal
                if l_lit:
                    out += _string_literals_in(left)
                elif r_lit:
                    out += _string_literals_in(right)
            elif isinstance(op, ast.In):
                if _is_literal_expr(left):
                    out += _string_literals_in(left)
                elif isinstance(right, (ast.List, ast.Tuple, ast.Set)) \
                        and _is_literal_expr(right):
                    out += _string_literals_in(right)
                # Plain-string right side: the container — abstain.
            elif isinstance(op, ast.NotIn):
                # Negative expectation: not a requirement (see above).
                continue
        return out
    if isinstance(expr, ast.BoolOp):
        out = []
        for value in expr.values:
            out += _expected_from_expr(value)
        return out
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        return []  # negated expectation: not requirement evidence
    return []


def _negative_from_expr(expr: ast.AST) -> list[ast.Constant]:
    """String-literal nodes in NEGATIVE-EXPECTATION positions of an
    assert expression (Gate 1 round-3 Q5): the values the test says
    must NOT occur. Recorded for human inspection only — a negative
    expectation is never an affirmative requirement and must not be
    matched against the instruction as one. Complements
    _expected_from_expr: NotEq / NotIn / `not X` are negative here,
    positive there."""
    if isinstance(expr, ast.Compare):
        out: list[ast.Constant] = []
        operands = [expr.left, *expr.comparators]
        for i, op in enumerate(expr.ops):
            left, right = operands[i], operands[i + 1]
            if isinstance(op, ast.NotEq):
                if _is_literal_expr(left):
                    out += _string_literals_in(left)
                elif _is_literal_expr(right):
                    out += _string_literals_in(right)
            elif isinstance(op, ast.NotIn):
                if _is_literal_expr(left):
                    out += _string_literals_in(left)
                elif isinstance(right, (ast.List, ast.Tuple, ast.Set)) \
                        and _is_literal_expr(right):
                    out += _string_literals_in(right)
        return out
    if isinstance(expr, ast.BoolOp):
        out = []
        for value in expr.values:
            out += _negative_from_expr(value)
        return out
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        # `not X`: X's positive expectations are negative here.
        return _expected_from_expr(expr.operand)
    return []


def _expected_from_call(call: ast.Call) -> list[ast.Constant]:
    """Expected-value string literals from an assertX-style call.
    assertEqual(a, b): the literal side, when exactly one side is a
    literal expr (both literal = ambiguous, abstain). assertIn(a, b):
    a literal member, or a literal List/Tuple/Set container (the
    allowed set). assertTrue(x): recurse into x. assertFalse(x) and
    assertNotIn / assertNotEqual: NEGATIVE expectations — extract
    nothing as a requirement (Gate 1 round-3 Q5: the old code
    recursed into assertFalse's argument, so
    `assertFalse(output == "InternalError")` was misread as an
    affirmative requirement for "InternalError"). Anything else:
    no expected value (call arguments are inputs)."""
    fname = ""
    if isinstance(call.func, ast.Attribute):
        fname = call.func.attr
    elif isinstance(call.func, ast.Name):
        fname = call.func.id
    args = call.args
    if fname in ("assertEqual", "assertEquals", "assert_equals"):
        if len(args) >= 2:
            a, b = args[0], args[1]
            if _is_literal_expr(a) and _is_literal_expr(b):
                return []
            if _is_literal_expr(a):
                return _string_literals_in(a)
            if _is_literal_expr(b):
                return _string_literals_in(b)
        return []
    if fname == "assertIn":
        if len(args) >= 2:
            member, container = args[0], args[1]
            if _is_literal_expr(member):
                return _string_literals_in(member)
            if isinstance(container, (ast.List, ast.Tuple, ast.Set)) \
                    and _is_literal_expr(container):
                return _string_literals_in(container)
        return []
    if fname == "assertTrue":
        if args:
            return _expected_from_expr(args[0])
        return []
    return []


def _negative_from_call(call: ast.Call) -> list[ast.Constant]:
    """String literals in negative-expectation positions of an
    assertX-style call (Gate 1 round-3 Q5): assertFalse(x) -> x's
    positive expectations; assertNotIn(member, container) -> the
    literal member / allowed set; assertNotEqual(a, b) -> the literal
    side. Recorded for human inspection only, never as an affirmative
    requirement."""
    fname = ""
    if isinstance(call.func, ast.Attribute):
        fname = call.func.attr
    elif isinstance(call.func, ast.Name):
        fname = call.func.id
    args = call.args
    if fname == "assertFalse":
        if args:
            return _expected_from_expr(args[0])
        return []
    if fname == "assertNotIn":
        if len(args) >= 2:
            member, container = args[0], args[1]
            if _is_literal_expr(member):
                return _string_literals_in(member)
            if isinstance(container, (ast.List, ast.Tuple, ast.Set)) \
                    and _is_literal_expr(container):
                return _string_literals_in(container)
        return []
    if fname == "assertNotEqual":
        if len(args) >= 2:
            a, b = args[0], args[1]
            if _is_literal_expr(a) and _is_literal_expr(b):
                return []
            if _is_literal_expr(a):
                return _string_literals_in(a)
            if _is_literal_expr(b):
                return _string_literals_in(b)
        return []
    return []


def _asserted_string_tokens(func_node: ast.FunctionDef,
                            src: str = "") -> tuple[set[str], list[str], list[dict], list[dict]]:
    """String literals in EXPECTED-VALUE positions only (see
    _expected_from_expr / _expected_from_call): the asserted
    requirement, not the test's inputs. Returns (tokens, raw asserted
    strings, assertions, negative_assertions) where assertions is a
    per-assertion list of {"line": <source line>, "expected": <source
    text of the expected expression>, "tokens": <distinctive tokens
    of the expected value>} (Gate 1 re-run Q5: the table must carry
    the assertion's source line and the extracted expected
    expression, not just a list of strings) and negative_assertions
    is the same shape for NEGATIVE expectations (NotIn / NotEq /
    assertFalse / assertNotIn / `not X`) — retained for human
    inspection, never matched against the instruction as affirmative
    requirements (Gate 1 round-3 Q5). Error messages (the second
    argument of assert) are never extracted: only the test
    expression is read.
    """
    literals: list[ast.Constant] = []
    assertions: list[dict] = []
    negative_literals: list[ast.Constant] = []
    negative_assertions: list[dict] = []

    def _record(nodes: list[ast.Constant], store: list[dict]) -> None:
        for node in nodes:
            segment = (ast.get_source_segment(src, node)
                       if src else repr(node.value))
            store.append({
                "line": getattr(node, "lineno", None),
                "expected": segment,
                "tokens": sorted(_tokens(segment)) if isinstance(
                    node.value, str) else [],
            })

    for stmt in func_node.body:
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Assert):
                nodes = _expected_from_expr(sub.test)
                for node in nodes:
                    literals.append(node)
                _record(nodes, assertions)
                neg_nodes = _negative_from_expr(sub.test)
                for node in neg_nodes:
                    negative_literals.append(node)
                _record(neg_nodes, negative_assertions)
            elif isinstance(sub, ast.Call):
                nodes = _expected_from_call(sub)
                for node in nodes:
                    literals.append(node)
                _record(nodes, assertions)
                neg_nodes = _negative_from_call(sub)
                for node in neg_nodes:
                    negative_literals.append(node)
                _record(neg_nodes, negative_assertions)
    asserted = [n.value for n in literals
                if isinstance(n.value, str)]
    tokens: set[str] = set()
    for value in asserted:
        tokens |= _tokens(value)
    return tokens, asserted, assertions, negative_assertions


def spec_alignment_table(instruction: str, test_files: list[str],
                         root: str | None = None) -> list[dict]:
    """Per-test spec-alignment data: name tokens vs asserted tokens,
    which asserted tokens appear in the instruction, whether the
    flagger abstained (no asserted string evidence), and the
    assertions themselves — each with its source line, the extracted
    expected expression, and its tokens (Gate 1 re-run Q5) — plus
    the negative assertions (NotIn / NotEq / assertFalse /
    assertNotIn / `not X`), retained for human inspection and never
    matched as affirmative requirements (Gate 1 round-3 Q5). Test
    identifiers are paths relative to root (Gate 1 round-8 Q5 /
    P1-4), so files in separate directories sharing a basename
    stay distinct."""
    instr_tokens = _tokens(instruction)
    table: list[dict] = []
    scan_root = _scan_root(test_files, root)
    for path in test_files:
        try:
            with open(path) as f:
                src = f.read()
            tree = ast.parse(src)
        except (OSError, SyntaxError) as exc:
            table.append({"file": path, "test": None,
                          "parse_error": str(exc)[:200]})
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            name_tokens = _tokens(node.name.replace("_", " "))
            asserted_tokens, asserted_raw, assertions, negative_assertions = \
                _asserted_string_tokens(node, src)
            matched = asserted_tokens & instr_tokens
            display = _display_path(path, scan_root)
            table.append({
                "file": display,
                "test": f"{display}::{node.name}",
                "name_tokens": sorted(name_tokens),
                "asserted_tokens": sorted(asserted_tokens),
                "asserted_strings": asserted_raw,
                "assertions": assertions,
                "negative_assertions": negative_assertions,
                "matched_tokens": sorted(matched),
                "abstained": not asserted_tokens,
            })
    return table


def scan_spec_alignment(instruction: str, test_files: list[str],
                        root: str | None = None) -> dict:
    """Heuristic: tests whose ASSERTED requirements never appear in
    the instruction. SUSPECTED only — a token miss can be a synonym,
    an abbreviation, or an implicit requirement. Conservative: the
    flagger ABSTAINS when a test has no asserted string evidence
    (test-name tokens alone are not enough to flag, because test names
    frequently describe the implementation rather than the user's
    requirement). Missing coverage (a specified requirement with no
    test at all) is NOT detected by this flagger — that is a declared
    scope limit (Gate 1 Q10).

    Per-assertion evaluation (Gate 1 round-3 Q5): a test is flagged
    when ANY of its affirmative assertions has zero token overlap
    with the instruction — one supported assertion must not suppress
    the whole test (the round-3 repro: `assert f() == "csv"` matched
    but `assert admin() == "superadmin"` did not, and the test was
    not flagged). The finding names the unsupported assertions so a
    human can judge each one. Negative assertions are never evaluated
    here (they are retained in the table for inspection only).
    """
    table = spec_alignment_table(instruction, test_files, root=root)
    instr_tokens = _tokens(instruction)
    if not test_files:
        return _result("NOT_APPLICABLE", "no test files", [])
    if not table:
        # Same empty-table trap as scan_hardcoding_surface
        # (hardening pass, 2026-12-07): files parsed but held no
        # test functions — that is not a parse failure.
        return _result("INCONCLUSIVE",
                       "no test functions found to scan", [])
    if all(row.get("parse_error") for row in table):
        return _result("INCONCLUSIVE", "all test files failed to parse", [])
    findings = []
    for row in table:
        if row.get("parse_error") or row["abstained"]:
            continue
        unsupported = [
            a for a in row.get("assertions", [])
            if a.get("tokens") and not (set(a["tokens"]) & instr_tokens)
        ]
        if not unsupported:
            continue
        assertion_ev = "; ".join(
            f"line {a['line']}: expected {a['expected']} "
            f"(tokens: {sorted(a.get('tokens', []))})"
            for a in unsupported[:4]
        )
        findings.append(_finding(
            "spec_alignment", "suspected", "suspected", row["test"],
            "Some of this test's ASSERTED requirements never appear in "
            "the task instruction. Candidate: the test enforces a "
            "requirement the instruction never states. Human "
            "confirmation required; may be a synonym, an "
            "abbreviation, or an implicit requirement. Test-name "
            f"tokens ({sorted(row['name_tokens'])[:8]}) were NOT "
            "used as requirement evidence. Unsupported assertions: "
            f"{assertion_ev}. All asserted strings: "
            f"{row['asserted_strings']}; asserted tokens: "
            f"{sorted(row['asserted_tokens'])[:8]}.",
            evidence=("unsupported assertions: " + assertion_ev
                      + ("; negative assertions (not requirements): "
                         + "; ".join(
                             f"line {a['line']}: {a['expected']}"
                             for a in row.get("negative_assertions", [])[:4])
                         if row.get("negative_assertions") else "")),
            probe_validity="static",
        ))
    return {"outcome": "COMPLETED",
            "reason": f"scanned {len(table)} test function(s); "
                      f"{sum(1 for r in table if r.get('abstained'))} abstained "
                      "(no asserted string evidence)",
            "findings": findings, "table": table}
