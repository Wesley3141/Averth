# Changelog

## Unreleased

### Fixed

- Grader Gate version comparison no longer calls a vanished
  finding "fixed" unless the revised run proves it. A before-side
  false-pass is now labeled fixed only when the revised audit
  exists, its signal checks completed, its test inventory was
  collected, and the test is still present in the revised
  version. A test that carried a false-pass and was removed in
  the revised version is labeled "removed" and sends the task
  back (the probe answer now passes with nothing testing it); a
  removed test without a finding, and a finding whose revised
  evidence is missing or inconclusive ("unverifiable"), can
  never produce CLEAR: they force NEEDS JUDGMENT unless a
  remaining or new false-pass, or a removed defect-bearing
  test, already forces SEND BACK. Found
  by Wesley Deklich (2026-12-07) with two cases the suite did
  not catch; both are regression tests now.
- Grader Gate hardening pass (2026-12-07), same fail-closed
  rule throughout: absence of evidence is never a pass. The
  version comparison now also refuses "fixed" when the revised
  side's signal checks collected but never exercised the test
  (skip-marked, xfail, or errored under probe conditions) or
  when the revised audit's own coverage record is incomplete;
  a false-pass finding that names no test now blocks the
  release instead of vanishing from the diff; two reports that
  collected zero tests can no longer CLEAR; a test recorded
  under a different id format is "unverifiable", not "removed";
  variant families that ended inconclusive now reach the
  release gate as an evidence gap; and malformed report shapes
  (a string crash record, a non-list findings container,
  non-mapping inputs) produce judgment calls instead of
  crashing the comparison or reading as clean.
- Reference acceptance is symmetric: a clean acceptance now
  needs >= 2 valid oracle runs, the same bar a confirmed
  rejection already had. A single all-passed run is
  INCONCLUSIVE instead of COMPLETED.
- The version comparison now requires an actual verdict, not
  just presence: a test that stays in the revised inventory
  (collected) but has no recorded verdict in any revised run
  is "unverifiable", never "fixed", and its task cannot CLEAR.
  A finding is called fixed only on a before-and-after verdict.
  Reproduced by Wesley Deklich (2026-12-07) against the first
  hardening build; regression test added.
- Runner test inventory is recursive and sees async tests, so
  collection verification no longer disables itself on tasks
  whose tests live in subdirectories or are `async def`; the
  static scans see async tests too and report an honest "no
  test functions found to scan" instead of claiming every file
  failed to parse; an empty solution.sh no longer counts as a
  reference solution.
- Meter: calls whose usage was never reported are recorded as
  unknown, never as measured $0.00. This closes three paths: a
  JSONL model event with no token fields (the format now also
  accepts an explicit `usage_known`), an OpenAI response with
  no usage object, an empty usage shell, or non-numeric token
  fields, and a LangChain result with missing or malformed
  token usage.

### Added

- Grader Gate version comparison (`averth grade compare BEFORE
  AFTER --out <dir>`). Audits two versions of a task set (each
  side a task directory or a root of task directories) with the
  base probes and the variant pass, then diffs the per-test probe
  verdicts: which tests passed on a probe built to fail (an
  expected verdict of fail) before, which still do, and which are
  new. Each task is rolled up into a release bucket: CLEAR (no
  false-pass remains and the evidence is complete), SEND BACK (a
  false-pass remains or appeared in the revised version, or a
  test that carried a false-pass was removed there), or NEEDS
  JUDGMENT (a missing or crashed audit, a probe check that
  ended inconclusive or unassessed on either side, a side that
  collected no tests, or a test removed without a finding).
  Output
  is `compare.json` plus a short `compare.md` summary alongside
  the two audit trees. Deterministic, no LLMs, same task layouts
  as the audit.

- Grader Gate variant pass (opt-in: `--variants` on `audit` and
  `audit-all`). Deterministic close variants of the gutted (stub)
  submission — whitespace-only, single-newline, CRLF, and BOM
  format mutations; comment-only, bare `pass` / `None`, `null`,
  and empty JSON object/array content mutations; and the correct
  content moved to a sibling path (case-swapped or prefixed
  filename) — are graded as extra probes and reported as a
  seventh, opt-in check, `variant_resistance`. No LLMs and no
  randomness: the mutations are mechanical, generated from the
  oracle-touched file list, and every mutation is verified
  file-by-file (size + checksum markers, plus the chroot
  mid/final snapshot cross-check) before any verdict is read as
  evidence; a variant whose mutation did not fully apply is
  inconclusive, never a finding. Findings are suspected/high,
  like the stub findings: a test passing on a fully mutated
  variant while the task still fails overall is the Level 1
  class, and a whole suite passing on a variant is reported
  separately as whole-suite acceptance. The point is the
  generalization question a re-test asks: a grader that blocks
  the exact gutted submission may still accept a close variant
  of it. Without `--variants`, audits and reports are unchanged.

- Grader Gate v0.1.0, folded in from the frozen wave-41 snapshot as
  `averth/grader/` and runnable as `averth grade ...` (subcommands:
  `audit`, `audit-all`, `adjudicate`, `batch-evaluate`, `selftest`).
  It audits a Terminal-Bench / Harbor task's grader with four
  grader-execution checks plus two static scans — six checks per
  task, no LLM judge. An audit DOES use the network at build time
  (apt/PyPI inside the chroot, through the proxy); only the selftest
  runs with no network. The bundled Terminal-Bench `hello-world`
  example task lives at `averth/grader/examples/hello-world/` and
  now ships in the wheel as package data. See
  `docs/grader-gate.md` for the quickstart and the full,
  unsoftened limitations: v0.1.0 is NOT cleared (review panel 5 PASS
  / 3 FAIL — 5 of 8 reviewers passed it, 3 failed it — with four
  FAIL drivers still present: fingerprint-horizon blindness, late
  entries mishandled, findings retry laundering, stub coverage
  label flip); in the launch audit batch 13 of 30 tasks produced
  no substantive report (17 did); of 31 raw findings, 8 were
  confirmed (3 high) and 23 rejected — false alarms about 3 in 4 —
  and the FP kill ruling is still pending (under the
  any-high-kills reading the build does NOT survive). The
  `--backend docker` option is untested; only the chroot backend
  has been exercised. No customers, deployments, or validation
  claims.
- Audits now write `<out>/<task>/heartbeat.json` (current phase,
  updated per probe) while running and remove it once a report
  exists; starting an audit over a stale heartbeat with no report
  prints a warning naming the phase the previous audit died at.
  A crash whose crash report AND minimal crash report both fail
  to write now prints an `audit died` error instead of exiting 1
  silently. The silent-death limitation is still open: in our test
  environment the hello-world audit sometimes ends with no report
  and no message (exit 1) — 3 of 7 runs died that way in earlier
  rounds. In a later batch, watched by a supervisor (a watcher
  program that runs the audit and records whether it finishes),
  0 of 5 completed; in the most recent batch, also watched by a
  supervisor, 3 of 3 completed. The cause of the earlier deaths
  is still unknown. If no report appears, re-run the command.
- `audit-all` no longer aborts the whole batch on one task's plain
  exception: the `BaseException` guard was ordered before `except
  Exception`, making record-and-continue dead code; the handlers
  are swapped so a task error is recorded, the batch continues,
  and `summary.json` is written.
- `averth[selftest]` extra installs pytest 8.4.1, the version needed
  by the grader's subprocess oracle tests. Self-test reports a setup
  error before discovery when pytest is absent or incompatible.

### Fixed

- Grader Gate's chroot image builder now supports the Dockerfile
  `ARG` instruction (defaults recorded as build-time variables,
  visible to `RUN` steps and to expansion in later instructions,
  `ENV` taking precedence, never persisted into the image env)
  and expands glob wildcards in `COPY` sources against the build
  context, as Docker does. Before this fix, bn-fit-modify
  (`ARG BN_URL=...`, curled by the next `RUN`) crashed the build
  with "unsupported Dockerfile instruction: ARG" and
  mahjong-winninghand (`COPY protected/*.json /app/`) with "COPY
  source does not exist", so neither task could be audited at
  all; both crashes surfaced in the 2026-12-02 v1 re-run. A glob
  pattern with no matches, a pattern escaping the build context,
  and an invalid `ARG` name are build errors (fail closed).
- Grader Gate's derived pytest image now installs the test
  dependencies a task declares at build time in its `install.sh`
  (e.g. path-tracing's `uv pip install pillow==11.2.1
  numpy==2.3.1`), not only the ones declared in `run-tests.sh`.
  Before this fix those packages landed in the build's uv project
  venv, which the harness's system-python pytest never sees, so
  tests importing them died with `ModuleNotFoundError` and the
  oracle baseline came out partial (path-tracing 4 of 5 tests,
  path-tracing-reverse 2 of 3, in the 2026-12-01 P0 re-check) and
  the resulting `reference_acceptance` flags were environment
  artifacts, not grader defects. Declared specs are validated
  against the same allowlist as `run-tests.sh` specs, deduplicated
  by package name with the `run-tests.sh` declaration winning, and
  recorded with per-file provenance (`test_deps_provenance`) in the
  audit's grading-preparation record; tokens that are not
  installable specs are recorded as skipped, never installed. A
  declared dependency that cannot be installed still makes the
  audit fidelity-inconclusive instead of running probes on a
  partial environment.
- Wheel and source archive include both pilot report fixtures used by
  the bundled grader tests. The package-data pattern is restricted to
  `fixtures/pilot-out-WAVE15/*/report.json`.
- Try-it tests use a committed historical case-study ledger extract
  instead of an absent path from another branch.
- CLI unit tests mock backend prerequisites instead of depending on
  the original VM's rootfs. The JSON round-trip regression uses a
  depth supported by Python 3.11, still beyond the sanitizer's cap;
  the separate in-memory 1,000-level regression is preserved.
- Setup docs use the GitHub install route, require Python 3.11+,
  document the self-test dependency extra, and correct the mini-SWE
  trace yield from 24% to 21%. Full self-test platform assumptions
  are documented instead of claiming it works anywhere.

### Changed

- Minimum Python raised from 3.9 to 3.11: the grader engine uses
  `list[str] | None` annotations, which require a newer interpreter.
- PyYAML>=6 is a runtime dependency so Grader Gate spec alignment
  runs on a normal install. The old `[yaml]` extra remains an alias.
  Missing YAML still leaves coverage incomplete; the existing
  `test_skipped_static_blocks_build_kill` regression pins that behavior.

## 0.4.0 — 2026-11-12

### Added

- Zero-config local scan (`averth try` with no trace argument):
  scans the last 10 local Claude Code sessions
  (`~/.claude/projects/**/**/*.jsonl`) and Codex rollouts
  (`~/.codex/sessions/**/*.jsonl`) by mtime, meters them with the
  existing importers, and writes `averth-scan.html`. Codex subagent
  rollouts are excluded by default (counted as skipped, with the
  reason); the subagent check scans the whole file for its
  `session_meta` record and every candidate is examined before the
  10-cap is applied, so the skipped count is honest past the cap.
  A non-regular file (FIFO, socket) named `*.jsonl`, or a
  permission-denied subdirectory, is skipped with the reason
  instead of being opened. A session file that fails to parse is skipped with a
  warning counted in the report, never silently dropped, and if all
  fail the command exits 2. The scan note reports the total found
  ("N session(s) scanned (of M found; newest N)" when the cap
  applies). `--format`, `--model`, and `--recorded` are refused in
  scan mode (exit 2, naming the offending flag); `--recorded` is
  never used for D5 in any mode. The receipt is written before the
  HTML report in both modes, and a receipt path equal to the HTML
  report path or the input trace file (or `--out` equal to the input
  trace) is refused up front, with or without `--force`, as is a
  receipt path naming an existing directory. No-sessions,
  only-subagent, all-parse-fail, and no-model-calls errors name the
  next step to take.
- "Averth Agent PR Receipt (trace-observed)": compact Markdown for pasting into a
  GitHub PR description, written as `<stem>-receipt.md` next to the
  HTML report (same stem rule; `--receipt PATH` overrides) in both
  scan mode and explicit-trace mode, and printed to stdout in scan
  mode. Contents: the resolution scope line, generated date, source
  sessions (or the single source with its kind in explicit mode), a
  scan note in scan mode, a trace-recorded vs metered estimate cost
  table (with the known systematic ~3.2x overestimate disclosed:
  on the 50-trace public audit the metered estimate ran ~3.2x the
  trace-recorded cost on every trace, median 3.22x, 0/50 within 10%),
  the default-checks table, the unknown rate (with the 15% bar
  stated), a "What to do next" section generated from the verdicts,
  and an honesty footer (no cost per accepted outcome; estimates are
  not bills; the recorded figure is what the trace reports and is
  not verified against any invoice or bill; default checks are
  trace-observed, not human-written). New `averth/receipt.py`;
  hostile session ids / filenames are escaped so they cannot form
  Markdown links, end a code span, or inject raw HTML.
- Default checks (trace-observed): five checks that need no
  human-written checks, judged only on what the transcript shows by
  a judge separate from V0 (evidence-v0 is not installed in the
  meter venv; nothing shells out to it or depends on it). New
  `averth/default_checks.py`: D1 tests executed, D2 build passed,
  D3 files touched vs files tested (stem matching only; actual
  coverage never inferred; the named-test branch is gated on the
  test run's outcome exactly like the bare-suite branch, and only
  the last test command's named files are matched), D4
  duplicate-invocation overhead (never meter retries; 5+ duplicate
  invocations fail — a pinned judgment call, not a measured bar:
  on the 50-trace public audit the duplicate-count distribution
  was {0: 2, 1: 16, 2: 8, 3: 7, 4: 7, 5: 3, 6: 2, 8: 1, 10: 1,
  11: 1, 20: 2}, so 10/50 fail at >=5 and 24/50 at >=3; 1–4 duplicate
  invocations → VERIFIED; no tool commands at all → NOT OBSERVED; the
  count is shown when any tool command was observed), D5
  trace-recorded vs estimated cost (agree within 5% of the recorded
  figure, inclusive; a partial recorded-cost record is
  NOT OBSERVED; any Codex session is EXTERNAL-UNVERIFIABLE; the
  operator-supplied `--recorded` figure is never used for D5; a
  recorded $0.00 is a recorded cost, not an absence; no ratio is
  stated when the recorded cost is $0.00). Evidence
  comes from a new read-only extraction pass over the raw transcript
  (Claude `tool_use`/`tool_result`, Codex `response_item`
  function_call/output, mini-SWE-agent bash fences). Outcome
  signals: Claude `tool_result` `is_error` is treated as the
  transcript's observed outcome (no numeric exit code is present on
  the command records the judge reads; the judge assumes Claude
  Code sets `is_error` from the command's exit status, which is not
  verified against Claude Code's documentation); a command with no
  outcome signal is NOT OBSERVED, never guessed. Mini-SWE-agent
  trajectories carry a per-command exit status (`<returncode>` in
  the following user message), which the extractor parses and
  D1/D2/D3 judge on. Codex `function_call_output` carries no exit code
  in the documented format, so Codex test/build commands are
  NOT OBSERVED unless a record carries an `exit_code` field.
  Trajectory detection scans the top-level keys incrementally in
  chunks until `messages` is found or the outermost object closes
  (capped at 16 MiB): a fixed 64 KiB sniff prefix silently missed
  the key on trajectories whose leading `info` object is larger
  than the prefix (3 of the 50 public-audit trajectories), reading
  them as carrying no tool records at all. The same streaming scan
  backs `averth try` format detection, whose old 1 MiB prefix had
  the same hole for a trajectory with a larger leading block.
  111 tests in `tests/test_self_serve_scan.py` (discovery with a fake
  home, extraction, every verdict including the NOT OBSERVED paths,
  receipt escaping, CLI scan and explicit-trace behavior).
  `try-it/README.md` documents the scan, the receipt, and the D1-D5
  semantics.
- One-command try-it (`averth try`): meter
  a trace file and write a self-contained shareable HTML report. It
  accepts a mini-SWE-agent trajectory (new `averth/importers/miniswe.py`,
  which reproduces the published case-study events, as parsed event
  records),
  Averth JSONL, a Langfuse export, a Claude Code session, or a Codex
  rollout, with `--recorded` for the
  recorded-cost comparison and `--ledger`/`--checks` for a V0 verdict
  summary (the checks digest is verified and refuses on mismatch).
  `try-it/reproduce-case-study.py` replays the full published
  case-study reproduction from public sources and checks the
  published numbers listed in its PUBLISHED table, plus a gold-patch
  cross-check and consistency checks that are not published numbers.
  It does not recheck the 3.84x 12-run leaderboard gap, the
  0-tool-failures claim, or the $0.9832 unrounded total. See
  `try-it/README.md`.
- One-command try-it (`averth try`) now meters a single session file
  explicitly: `averth try <path-to-session.jsonl>` (or a Codex
  rollout) meters that one file, auto-detected by a tally over
  record types (strong markers: Claude assistant/user records with
  a message.content list, Codex response_item records; weak markers
  decide only with corroboration — see try-it/README.md) or forced
  with `--format claude|codex`. This is also how a Codex subagent
  rollout excluded from the scan is metered. A Claude session or
  Codex rollout with no model calls (no usage records found) exits
  2 with that reason instead of calling the file an empty export.
  The receipt labels the single source with its kind (Claude
  session / Codex rollout), as for trajectories.

### Corrected

- Price table v8 (verified 2026-10-23 from Anthropic's own pricing
  page, docs.anthropic.com/en/docs/about-claude/pricing):
  `anthropic:claude-opus-4-6` corrected from $15.00/$75.00 to
  $5.00/$25.00 per 1M tokens ($0.50 cached). The $15/$75 figure was
  Opus 4.1's price, wrongly carried onto Opus 4.6 in v6/v7; Opus 4.1
  keeps its own $15.00/$75.00 entry ($1.50 cached) as a distinct
  model. This supersedes the v6/v7 totals for the tarsur385
  Opus 4.6 lanes (11 django, 37 astropy, 42 matplotlib, 51 xarray),
  which were rerun under v8 with addenda in their POC files. The
  v7 changelog note saying the entry was "untouched pending a
  decision" is superseded by this correction.

### Fixed

- The scan receipt's source list no longer repeats the same string
  for distinct sessions: a session's display name is now
  `source/<path below the source root>` (the project slug for
  Claude, the date path for Codex) instead of a bare
  `source/basename`, so ten files all named `session.jsonl` in
  different projects list as ten distinct sources (e.g.
  `claude/proj-a/session.jsonl`, `claude/proj-b/session.jsonl`).
  The HTML report's source note uses the same names.
- The no-sessions and no-model-calls errors no longer suggest the
  placeholder form `averth try <trace-file>`, which could not meter
  a session file: both now say averth try <file> and name the
  accepted file kinds (a Claude session, Codex rollout,
  mini-SWE-agent trajectory, Averth JSONL, or Langfuse export).
  The all-parse-fail error changed the same way, from
  `averth try <trace-file>` to `` `averth try <file>` ``.
- D5 (trace-recorded vs estimated cost) no longer judges FAILED when
  the metered estimate is $0.00 and the recorded cost is nonzero:
  a $0.00 estimate means no priced usage was observed in the trace,
  so there is nothing to compare against the recorded figure — the
  verdict is now NOT OBSERVED, with an observation stating that no
  priced usage was observed ("metered estimate is $0.00 — no priced
  usage was observed in the trace, so there is nothing to compare
  against the recorded $0.3200"). A missing estimate is treated the
  same way. Unchanged: recorded $0.00 with a nonzero estimate still
  FAILED (the recorded figure is a value the trace asserts), both
  figures $0.00 still VERIFIED, and disagreeing nonzero figures
  still FAILED with the ratio. On the 50-trace public audit no
  number moves (every audit trace has a metered estimate above $0).
- D5's FAILED observation no longer claims agreement it did not
  find: the observation is now built per verdict. The VERIFIED
  observation keeps "agree within 5%"; the FAILED observation
  reads "differ by N%, tolerance 5%" (e.g. recorded $0.0100 vs
  metered estimate $0.0045, ratio 0.45x, differ by 55%).
- D5's documented 5% tolerance is inclusive in fact as well as in
  words: the comparison now carries a 1e-9 float slack, because
  0.0105/0.0100 is 1.0500000000000000444 in binary float and a bare
  `<= 0.05` rejected a mathematically exact +5% (recorded $0.0100
  vs metered estimate $0.0105 read FAILED, "differ by 5%,
  tolerance 5%") while 0.21/0.20 — also exactly +5% — passed by
  float luck. Both exact-5% cases now VERIFY, on both sides of the
  boundary; a genuinely over-tolerance case (+6%) still FAILED.
- D1 (tests executed) no longer counts a heredoc file-creation write
  as a test run: `cat <<'EOF' > test_x.py` is `cat` writing a file,
  not a test execution, so its rc 0 no longer makes D1 VERIFIED
  (and the same write no longer counts as a build command for D2).
  The classifier strips the write (fence line through its terminator)
  before pattern-matching, so words in the written script's body
  (e.g. `import unittest`) cannot match either; shell text outside
  the write still classifies on its own merits, and D4
  duplicate-invocation counting is unchanged (repeated identical
  writes still count as duplicates). On the 50-trace public audit
  this corrects D1 from 7 VERIFIED / 9 FAILED / 34 NOT OBSERVED to
  4 / 10 / 36 (`django__django-11532` VERIFIED → FAILED on its
  genuine final pytest run, rc 1; `django__django-14493` and
  `sphinx-doc__sphinx-7910` VERIFIED → NOT OBSERVED); the unknown
  rate moves 53.6% → 54.4%.
- The checks file is hashed on its raw bytes at load, re-hashed before the ledger is built and
  written, and a net change between load and re-hash refuses to write
  output with exit code 2. The timing is a single net-change check: an
  edit reverted byte-for-byte before the re-hash escapes detection, as
  does any edit made after the re-hash, in the window where the ledger
  and report are written. A checks file deleted, unreadable,
  replaced by a directory, or replaced by a non-regular file
  between load and the re-hash refuses the same way, except the
  message states the file was unreadable rather than changed, and
  names only the load-time digest, and a refused
  run attempts to remove any stale ledger and
  report from a reused output directory (best-effort; a removal
  failure is warned about on stderr but does not change the exit
  code) instead of leaving a pass-looking report behind. If
  --checks names one of the output files, directly, or through a
  hardlink or symlink, the run refuses with
  exit 2 and attempts to remove the other stale output (if both
  outputs are the same file, both are left in place), leaving
  the colliding file byte-identical. For --checks runs, the digest
  is printed in the Markdown report and on success (observe-only runs
  print none and record null), and the re-hash refusal message states
  how to redo the run: restore the frozen file matching the load-time
  digest and re-run. A checks file that cannot be loaded at all
  refuses with exit code 2 and an `error: cannot load checks file ...`
  line (no digest exists yet; a stale-removal warning may also
  appear on stderr). The stale `evidence-v0/build/`
  copy of the tool, which had none of this fix, is deleted and `build/`
  is now ignored.

- V0 evidence verifier, loader and judge hardening (same change as above):
  a --runs file whose exit_code is a string, float, bool, or list
  refuses at load with exit 2 and stale removal, instead of
  judging a false verdict; a trace model event with bool,
  non-integral float (such as 12.5), negative, or non-numeric
  string token counts, or a bool case_id, refuses
  at load with exit 2, while an integral float such as 12.0 or a
  numeric string such as "10" counts as its integer value;
  deeply nested allowlist, runs, and ingest files refuse with
  exit 2 instead of escaping with an uncaught RecursionError
  (the suite pins a 20000-deep file for each); ingest input nested deeper than 100, measured from the parsed
  file root, refuses with exit 2 at load (so a list-wrapped
  record's own limit is one level lower); below that bound a
  nested record is ingested as a run, so a record the loader
  accepts can always be written; while a deeply
  nested trace line is counted unparseable and tolerated
  (rc 0); a cited run missing its exit code and another
  evidence field now reports every applicable flag and resets its
  evidence identity, and each wrong-typed evidence value in the
  row is neutralised instead of being recorded as if it were real
  (to None, except evidence_source, which takes its "none"
  sentinel); a cited run with a wrong-typed label, command_raw,
  or trust_tier reports an invalid_* flag and never verifies on
  the malformed value; an int or float epoch start_timestamp is
  accepted by design (parse_time documents epoch seconds, millis,
  micros, and nanos) and is normalised to ISO in the row rather
  than recorded verbatim as a bare number, while
  end_timestamp must be a string or null, a deliberate asymmetry,
  since an epoch number is a legitimate timestamp representation
  under the tool's own contract, not a wrong-typed evidence
  value; a missing or unreadable --ingest file
  refuses with exit 2 and stale removal instead of silently
  completing with a clean-looking empty report; an output path
  hardlinked to another file refuses with exit 2 instead of
  overwriting the victim; a --execute run whose interpreter or
  runner binary is missing refuses with exit 2 and stale removal
  instead of a traceback; a non-string task_intent or
  task_intent_source refuses at load with exit 2; fresh output
  files are created without execute permission; an ingested
  record with a wrong-typed label, command, or working directory
  no longer stringifies the value into a run: the label falls
  back to the command, a non-string working directory becomes
  the empty string, and a non-string command means no run at all
  (non-string stdout and stderr are still coerced to str, since
  they feed only the digest), and a list or argv command with a
  non-string element means no run at all instead of joining its
  Python repr into a command; an unreadable file in the target
  repo refuses with exit 2 and stale removal instead of a
  traceback; any input file (--runs, --trace, --ingest, or
  --allowlist, as well as --checks) naming an output file refuses
  with exit 2 instead of being overwritten with ledger or report
  content; outputs are now written to a temp file in the same
  directory and renamed into place, with the mode applied to the
  temp inode before the rename and the output path verified
  after the rename to still name the temp inode, be regular,
  and not be hardlinked, with the written file's mode and bytes
  verified through its open file descriptor, so a hardlink or
  symlink flipped in between the check and each file's own
  write is refused with exit 2 by that file's identity check,
  which holds up to that file's own verification (after both
  files are written the tool re-checks both output paths still
  name the files it wrote, twice in a row, so a swap of the first
  file during the second file's check is caught by the next pass,
  and the ledger is re-checked once more after the two passes,
  so the residual window for each output opens only after that output's last check (the report's last check is in the second pass, the ledger's is that final check)),
  the tool never truncates or
  overwrites a victim and never touches a victim's mode, and a
  rewrite changes the output inode while keeping a pre-existing
  file's mode, masked to the permission bits, so a pre-planted
  setuid stale output cannot make the ledger setuid; the collision check
  runs again after the re-hash, and again after the ledger is built and
  once more after the ledger and report are written, so a checks path
  swapped to an output file with byte-identical content refuses instead
  of being destroyed, and a post-write refusal removes both outputs
  instead of leaving the colliding file in place; a non-string, non-null test_target refuses at
  load with exit 2, and direct judge() calls now validate the
  check_type, the applicability, and the string fields the judge
  copies into a row, as load_checks does; a timed-out --execute
  run is recorded with exit code 124 in both runners; a trace
  event with case_id 0 counts as one case; ingest input nested deeper than 100, measured from the parsed
  file root, refuses with exit 2 at load (so a list-wrapped
  record's own limit is one level lower); below that bound a
  nested record is ingested as a run, so a record the loader
  accepts can always be written; the written file's
  mode and bytes are verified through its open file descriptor,
  including setuid, setgid, and sticky bits, so a temp inode
  whose mode or content is tampered with after
  the write refuses with exit 2 and the poisoned output-path
  entry is unlinked; an int or float epoch start_timestamp is
  normalised to ISO in the judged row rather than recorded
  verbatim as a bare number.

### Added

- Codex CLI rollout importer (`averth trace <file> --format codex`,
  also accepted by `averth advise --format codex`): one rollout file
  at a time, never a directory. Codex token_count snapshots are
  cumulative, so the importer counts deltas between snapshots;
  the model comes from turn_context, and a token_count seen before
  any turn_context is priced at the documented fallback estimate
  and flagged unpriced. Compaction resets the baseline instead of
  going negative. Tool records are not emitted as spend, no retry
  is inferred, and every case ends outcome-unknown, so no
  cost-per-success is quoted from a Codex import alone. The
  rollout format is undocumented and changes across versions, so
  the importer accepts both payload-wrapped and flattened lines
  and validates loudly; dollars are list-price estimates until
  checked against a real Codex bill, and subagent rollouts with a
  replayed parent prefix can overcount (flagged in stats).
- Price table v7 (verified 2026-10-23 from each vendor's own pricing
  page; `PRICE_TABLE_UPDATED` 2026-10-23, America/Chicago local date):
  OpenAI `gpt-4o-2024-05-13` ($2.50/$10.00, $1.25 cached) and
  `gpt-4o-mini-2024-07-18` ($0.15/$0.60, $0.075 cached) as snapshots
  listed on their base-model pages; `gpt-4.1` ($2.00/$8.00, $0.50
  cached) and `gpt-4.1-mini` ($0.40/$1.60, $0.10 cached); `gpt-5.2`
  and `gpt-5.2-high` ($1.75/$14.00, $0.175 cached — high is GPT-5.2 at
  high reasoning effort, same model); `gpt-5-mini` ($0.25/$2.00,
  $0.025 cached); `o1-mini` and `o1-mini-2024-09-12` ($1.10/$4.40,
  $0.55 cached); Anthropic `claude-opus-4-5` and
  `claude-4.5-opus-high` ($5.00/$25.00, $0.50 cached — the dataset
  label is Opus 4.5 at high effort, never a remap to Opus 4.6) and
  `claude-4.5-haiku-high` ($1.00/$5.00, $0.10 cached); Z.ai `glm-5`
  and `glm-5-high` ($1.00/$3.20, $0.20 cached). Deliberately NOT
  added: `deepseek:deepseek-chat` (alias retired July 2026;
  peak/off-peak dual pricing, no single standard rate),
  `google:gemini-1.5-pro-002` (absent from Google's models page),
  `minimax:minimax-m2.5-high` and `qwen-2.5-72b-instruct` (no single
  vendor list price verified). The pre-existing Opus 4.6 $15/$75
  entry is untouched in v7 pending a decision: Anthropic's current
  page lists Opus 4.6 at $5/$25, which would rewrite earlier
  Opus 4.6 lane totals if applied.
- Token provenance: `Tracker.log_model_call` accepts
  `tokens_estimated`; spend computed from estimated (chars/4, not
  recorded) tokens is accumulated as `estimated_token_spend` and
  lands in the Estimated bucket, not Priced, including across the
  ledger round-trip (`LEDGER_ATTEMPT_KEYS` carries
  `estimated_token_cost`). Converters and the JSONL importer accept
  and validate a `tokens_estimated` flag. Reports label the Priced
  bucket "vendor list prices on trace-supplied token counts, not
  verified as provider-recorded usage", name fallback-price, vendor-
  price-on-estimated-token, and tool-estimate contributions in the
  COST BASIS banner, and print an "of which vendor prices on
  estimated tokens" line when that spend is nonzero.
- JSONL outcome-unknown: `averth/importers/jsonl.py` passes
  `auto_end_unknown=True` to `events_to_tracker`, so a JSONL case
  with recorded calls but no end line ends outcome_unknown (cost
  $0 failed, yield n/a) instead of auto-failed. Explicit JSONL end
  events accept `outcome_unknown` (rejected with `success: true`);
  `Tracker.end_attempt` forces `success=False` when
  `outcome_unknown=True`. Other importers keep the historical failed
  auto-end.
- Context-tax completeness: `Tracker.end_attempt` sets
  `context_tax_incomplete` when a nonzero-baseline attempt skipped
  a step because its input price was 0 (fallback-priced or
  vendor-billed calls). Reports print context tax n/a with a
  "growth is not free" note in that case, and "partial" when the
  flag is set and tax is nonzero. The zero-token-first-step case
  still reports tax $0.00 by definition.
- Retry-finding decomposition: `pnl()` now exposes
  `cost_retry_path_failed`, `cost_retry_path_success`, and
  `cost_retry_path_unknown`, and the retry-waste finding decomposes
  its headline into the waste-lens model figure plus retry-path
  tool spend. The text waste accounting prints a "Retry-path
  tools" line when that spend is nonzero, so the finding and the
  lens reconcile on the page.
- `tests/test_wave5.py` — regression tests for every wave-5 fix.

### Added

- `averth trace --format claude` — Claude Code session JSONL importer
  (`averth/importers/claude.py`): one session file at a time, deduplication
  by message id, sidechain records excluded by default, total-context
  mapping so cache reads that dwarf uncached input do not crash or get
  capped, cache-creation tokens priced at full input price (not at the
  cache-read discount, and not at a separate write rate, which Averth
  does not model). No retry inference, no tool spend, no acceptance
  label is invented from a transcript; cost per accepted outcome stays
  UNKNOWN unless labels are joined separately.
- Price table v6: adds `anthropic:claude-haiku-4-5-20251001` at
  $1.00 input / $5.00 output per 1M, verified from Anthropic's Haiku
  4.5 pricing, 2026-10-22.
- Outcome-unknown attempts: a trace with spend but no result marker
  or acceptance label is now reported as OUTCOME UNKNOWN, excluded
  from failed spend and from successes, with yield n/a when no known
  outcome exists, instead of being labelled 100% failed.
- Price table v5: GPT-4o and GPT-4o-mini list prices, Z.ai glm-5.3
  ($1.40 input / $0.26 cached input / $4.40 output per 1M tokens), and
  a `gpt-4o-2024-08-06` snapshot alias at the GPT-4o price (that
  snapshot is listed on the GPT-4o model page, which prices GPT-4o
  text tokens at $2.50 input / $1.25 cached input / $10.00 output
  per 1M tokens, verified 2026-10-22), plus vendor cached rates for
  GPT-4o ($1.25) and GPT-4o-mini ($0.075).
- Vendor cached-input pricing in the tracker: `pricing.MODEL_CACHED_PRICES`
  is now consumed by `Tracker.log_model_call`, so a model with a
  published cached rate (glm-5.3 at $0.26) is priced at that rate, not
  at the generic 0.10 cache-read discount. Reports name the vendor
  cached models instead of claiming a single generic discount rate.
- `averth advise` — BYOK LLM advisor with three modes: `recommend` (the one
  change worth testing, with arithmetic), `explain` (plain-English receipt
  for budget owners), `investigate` (why an attempt cost what it did,
  vs p50/p95). Keys via `AVERTH_ANTHROPIC_KEY` / `AVERTH_OPENAI_KEY`;
  `--show-prompt` prints exactly what the LLM would see without spending
  the call. Caller free text is `[DATA]`-delimited against prompt injection.
- `pilot-sim/` — clean-install prospect simulation: fake 25-ticket
  production traces (Langfuse/LangSmith/OTel), fresh venv, uncached GitHub
  install, numeric receipt assertions (attempts, bucket sums, retries,
  failures, unknown calls).
- `tests/test_chaos.py` — 22 adversarial tests: malformed files, garbage
  costs, null usage, unicode models, absurd token counts, orphan spans.
- `--anomaly` flag on `averth trace` — runaway lens: flags cost outliers
  above p95 with their dominant driver, ranked by dollars. Cost-anomaly
  detection, never attack attribution ("inspect, not accusations").

### Fixed

- Text reports printed "-$0" for the priced bucket when it was a
  tiny negative float (rounding residue): `dollars()` now renders
  any nonzero value below half a micro-dollar as "$0". Exact zero
  keeps the standard "$0.00" rendering.
- The retry-waste finding fired on attempts with zero retries and
  labelled failed-run spend as retry spend: it no longer fires
  when `retries == 0` (failed spend keeps its own finding), and
  when it fires its detail decomposes into the waste-lens figure
  so the two lenses can no longer diverge silently.
- JSONL end events now accept an outcome-unknown outcome without
  requiring a `success` field (a missing success defaults to
  False, and is forced False for unknown outcomes).

### Fixed

- Langfuse importer dropped cached tokens to $0: it now reads cached
  tokens from `usageDetails` / OpenAI-style cached fields and passes
  them through as `cached_input_tokens`. Combined with vendor cached
  pricing above, the reconstructed AcruxCore msg-06 trace now totals
  $0.001972, matching the vendor-computed figure (316 non-cached
  input, 1,600 cached input, 253 output), instead of $0.001075.
  The msg-06 trace used here is reconstructed from the POC totals,
  not the original trace file, which was not left in the workspace.
- OTel importer marked any ERROR span as a terminal failure: an
  attempt is now recovered, not failed, when substantive non-ERROR
  work starts after the last ERROR span, with retries scoped to the
  failed branch or call so post-recovery work is not counted as
  waste. `validation-traces/otel-live/verify_expected.py` now asserts
  the recovered rule for both traces (21 checks pass).
- Reports labelled tokens-x-vendor-price spend "Measured" even when
  tokens were estimated or prices were fallback: that label is
  removed, replaced by "Priced (tokens x vendor prices; token
  provenance unverified)" plus a COST BASIS banner on every report.
  No true "Measured" label exists until token provenance is carried
  through tracker/importers.
- Price table pin test: `unknown:glm-5.3` and `zai:glm-5.3` are now in
  `PINNED_MODEL_PRICES`, and the `gpt-4o-2024-08-06` snapshot alias
  is pinned, so the combined wave-1 tree no longer fails
  `test_all_model_prices_pinned`.
- Price table date was set to the UTC date (2026-10-23) while
  `price_vintage()` compares against local date, so the whole CLI
  failed on US local dates still on Oct 22. Date is now 2026-10-22,
  the local date the verification work ran, and the suite passes
  in America/Chicago as well as UTC.
- Claude importer kept the FIRST record per message id, undercounting
  output by about 99% on a real session where streaming records grow
  (7 then 402): it now keeps the per-field maximum across duplicates.
  The Simon Willison session now totals $0.19 priced, output 9,708,
  outcome unknown, failed $0.00, instead of $0.14 estimated, output
  96, 100% failed.
- Zero-token traces no longer read as cost reports: reports print
  NOT A COST REPORT and replace failed, yield, and context figures
  with n/a when a trace has no model events and no tokens.
- Langfuse importer missed the real cached-token field
  `input_cached_tokens` used in the AcruxCore msg-06 trace, so that
  trace totalled $0.001556 with cached 0 instead of the vendor
  $0.001972. The alias is added, with a regression test, and the
  real trace now totals $0.001972 with cached 1,600.
- Fresh installs crashed: `report.py` imported uncommitted `averth/_money.py`.
- Cases with zero billable events were silently dropped from receipts
  (LangSmith/Langfuse/OTel now emit a `start` marker per case).
- OTel importer never set `usage_known`: missing usage rendered as $0.00
  measured (looking free) instead of flagged unknown.
- Advisor prompt injection: retry reasons/case IDs now `[DATA]`-delimited;
  SYSTEM prompt treats them as data only.


## 0.3.0 — 2026-10-03

### Changed

- Historical policy screening now reports completed runs that crossed a
  threshold and their recorded spend by outcome. It no longer presents final
  run totals as savings or predicts which outcomes a live policy would lose.
- Reports warn when an outcome is inferred from trace execution status and
  when list-price model costs still need reconciliation against an invoice.
- Demo output explicitly identifies simulated tickets and business values.
- Removed the former product-name alias and metadata fallback. Integrations
  and fixtures now use Averth names only.
- Regenerated sample and validation reports with the current accounting
  rules, and made validation scripts runnable from this repository.

### Compatibility

- `simulate_policy()` now returns `flagged_runs`, `flagged_failed`,
  `flagged_success`, `flagged_failed_spend`, `flagged_success_spend`,
  `flagged_spend`, and `flagged_share`. Callers using the old stop/savings
  result keys must update their code and wording.
- The LangChain callback is exported as `AverthCallbackHandler`. Old
  integration aliases and old metadata prefixes are no longer accepted.
- Exported attempts include `outcome_inferred`; older ledgers without it
  continue to load and are treated as inferred when exported again.

### Validation

- 258 unit tests pass with Python 3.9; LangChain and OpenAI optional
  dependencies are installed and their integration tests pass.
- OpenTelemetry trace checks and the archived LangGraph event-stream
  reproducibility check pass. The LangGraph snapshots were regenerated from
  the archived events after the failed-attempt accounting rule changed, so
  that check is not an independent live-run comparison.

### Known limits

- Customer cost per accepted outcome requires their acceptance labels, tool
  costs, labor rate, and billing data. [PILOT.md](PILOT.md) specifies the
  inputs and the claims to withhold when they are missing.
- The mini-SWE public trace computes $17.49 at estimated tokens and list
  prices against $4.55 of recorded spend. Its traces omit cache-read counts;
  this comparison cannot isolate token-estimation error from billing effects.
