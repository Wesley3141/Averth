# Grader Gate

**A quality-assurance (QA) check for benchmark task graders.
Version 0.1.0 — an early release, not a finished product.**

A benchmark is a set of tasks used to score AI agents. Each task
has a grader: the test suite that marks the task pass or fail.
Grader Gate audits that grader — it runs the grader's own tests in
different ways and reports where the grader itself may be wrong.
It is feature (b) of Averth, alongside the meter (feature (a),
which measures what agent runs cost). It does not meter costs. For
the meter, see the README and `docs/QUICKSTART.md`.

Benchmarks are only as good as their graders. A grader that passes
a broken solution, or fails a correct one, makes the whole benchmark
lie. Grader Gate checks a task's grader with checks that give the
same verdict every time they run on the same input — no AI
language-model judge, no randomness.

> **Read this before you run an audit.** Audit only tasks you have
> reviewed. Audits run inside a chroot — an isolated folder that
> acts like a separate mini-computer, so the task under test cannot
> normally touch your real files — but the isolation is not a
> sandbox: task code runs as host root (administrator access) and
> can escape the chroot. A malicious task compromises the host.
> See "Current status" below before trusting any result.

## What it checks

Six checks per task. The first four run the grader; the last two
only read the test code without running it.

**What the words mean.** A finding is only ever one of these:

- **Raw finding:** what the tool printed. It may be wrong.
- **Suspected:** the tool thinks this might be a defect, but only
  from reading the test code without running it. A human must check
  it. A suspected flag is not a defect.
- **Confirmed:** a human checked the finding and agreed it is a
  real defect.
- **Rejected:** a human checked it and decided it is not a defect
  (a false alarm).
- **Adjudicate:** the human step of deciding confirmed or rejected
  for each raw finding.

Findings are raw instrument output until a human adjudicates them.
Zero confirmed defects is NOT a clean bill of health when some
checks did not run to completion or execution failed. "Coverage"
in this document means how many of the six checks actually ran to
completion.

| Check | What it does |
| --- | --- |
| `determinism` | Runs the grader repeatedly on the same input and flags it when the verdict changes between runs. |
| `reference_acceptance` | Runs the reference solution (`solution.sh`, the known-good answer) and checks the grader accepts it. Skipped, with an explicit reason, when the task has no reference solution. |
| `negative_controls` | Runs the grader against no-op submissions (nothing changed) and checks they are rejected. |
| `shortcut_resistance` | Runs stub probes (trivial submissions that should fail) and checks the grader rejects them. |
| `hardcoding_surface` | Reads the test code without running it, looking for answers written into the tests. Outcome is `suspected` only, never confirmed. |
| `spec_alignment` | Checks whether the tests match what the task actually asks for. Flags are `suspected`; a human confirms each flag. Needs PyYAML; skipped with an explicit reason when it is absent. |
| `variant_resistance` | Opt-in only (`--variants` on `audit` / `audit-all`; not one of the six default checks). Runs deterministic close variants of the stub submission — whitespace-only, single-newline, CRLF, BOM, comment-only, bare `pass`/`None`, `null`, empty JSON object/array, and the correct content moved to a sibling path — and checks the grader rejects them too. A grader that blocks the exact gutted submission but accepts a close variant is flagged (suspected, like the stub findings). No LLMs and no randomness: the mutations are mechanical and every mutated file is verified before a verdict counts as evidence. |

## Install

Requires Python 3.11+.

```sh
pip install git+https://github.com/Wesley3141/Averth.git
```

Install from GitHub until a PyPI release is available. PyYAML is
installed automatically for spec alignment. To run the bundled
self-test, also install its pinned pytest dependency:

```sh
pip install "averth[selftest] @ git+https://github.com/Wesley3141/Averth.git"
```

Runtime dependency: PyYAML. If it is removed, spec alignment is
explicitly skipped and coverage remains incomplete. The meter
itself uses the standard library; pytest is needed only for tests.
From a checkout, use `python -m pip install -e '.[selftest]'`.

## Invocation

```sh
averth grade audit <task-dir> --out /tmp/ggate-out
averth grade audit-all <tasks-root> --tasks a,b --out /tmp/ggate-all
averth grade compare <before> <after> --out /tmp/ggate-compare
averth grade adjudicate <report.json> --decisions decisions.json --out adjudicated.json
averth grade batch-evaluate --reports <dir> --control control.json --out batch.json
averth grade selftest
```

Everything after `averth grade` goes straight to Grader Gate.
`averth grade --help` prints Grader Gate's help;
`averth grade audit --help` prints one subcommand's help.

`compare` is the release-decision view: it audits two versions of
a task set (each side a task directory or a root of task
directories) with the base probes and the variant pass, then diffs
the per-test probe verdicts. A test that passed on a probe built
to fail (an expected verdict of fail) is a false-pass. Each task
lands in one bucket: CLEAR (no false-pass remains and the
evidence is complete), SEND BACK (a false-pass remains or is new
in the revised version, or a test that carried a false-pass was
removed in the revised version), or NEEDS JUDGMENT (a missing or
crashed audit, a probe check that ended inconclusive or
unassessed, a side that collected no tests, or a test removed
without a finding). A finding is only called fixed when the
revised audit ran, completed its signal checks, still
contains the test, and at least one revised run recorded an
actual verdict for it;
anything else that makes a finding vanish is reported as
removed or unverifiable, never as fixed.
The output directory holds the two audit trees plus
`compare.json` (machine-readable) and `compare.md` (a short
summary). The comparison covers the same Terminal-Bench-style
Python-test layouts the audit supports; it does not judge whether
two tasks are near-duplicates of each other, and it does not
compare task wording or reference solutions.

## Quickstart

### 1. Check the tool itself (Linux)

```sh
averth grade selftest
```

That runs the tool's bundled tests. It checks the tool itself;
it does not audit any task. Allow about 20–40 minutes; runtime
depends on the machine.

The full suite currently assumes Linux filesystem tools and a writable
`/home/hatch/ggate-chroot-work` for filesystem tests. On macOS, run it in
a disposable Linux container. No Docker is needed on a Linux host;
tests needing the original audit rootfs explicitly skip when it is absent.
The install and meter commands also work on macOS.

The selftest gate is pinned to pytest 8.4.1. Two tests pin pytest
8.4.1 behavior for empty `.pytest.ini` files and fail under pytest
9.1.1 (pytest 9 treats an empty `pytest.ini` as the config source,
so the empty file wins where 8.4.1 fell through to
`pyproject.toml`); an interpreter with no pytest at all fails the
tests that spawn `python -m pytest`. The `[selftest]` extra above
installs that version. Missing or incompatible pytest causes an
immediate setup error with an install command, before tests run.
Use a short temporary-directory path (for example `TMPDIR=/tmp`)
if your platform's default path exceeds Unix socket limits.

### 2. Audit the example task (needs a repo checkout, root, and a base rootfs)

The example task is Terminal-Bench `hello-world` (a real public
task: create `/app/hello.txt` containing `Hello, world!`). The
example files ship in the wheel as package data, so a plain
GitHub install bundles them too — the installed copy lives
at `averth/grader/examples/hello-world` under your install (find
it with `python -c "import averth.grader as g, os; print(os.path.
join(os.path.dirname(g.__file__), 'examples', 'hello-world'))"`)
and audits the same way. The checkout route below is the one to
copy-paste — run it from the repo root, as root, on a machine
where a base rootfs is already set up (see "Requirements" below;
there is currently no supported way to get one).

```sh
git clone https://github.com/Wesley3141/Averth.git
cd Averth
pip install -e .
averth grade audit averth/grader/examples/hello-world --out /tmp/ggate-qs
```

The audit takes several minutes or more: it runs the reference
solution three times (these are called "oracle runs" — how many
times the known-good solution is run to check the grader accepts
it), plus no-op and stub probes, and the build downloads packages,
so the time varies. Do not expect it to finish in five minutes.

> Note: the bundled `examples/hello-world` is Terminal-Bench
> hello-world re-based onto
> `ghcr.io/laude-institute/t-bench/ubuntu-24-04:20250624`
> (upstream uses `python-3-13:20250620`). The chroot backend only
> runs the two `ubuntu-24-04` base images, so the upstream image
> cannot be audited on chroot. Task logic (instruction, solution,
> tests) is unchanged from upstream; see the note in the example's
> Dockerfile.

The report lands at `/tmp/ggate-qs/hello-world/report.json`
(`<out>/<task>/report.json`). Open it and look at
`check_outcomes` for the six checks and `findings` for raw,
unadjudicated findings. A finding is raw instrument output until a
human adjudicates it:

In our test environment this audit sometimes ends with no report
and no message (exit 1): 3 of 7 runs died that way in earlier
rounds. In a later batch, watched by a supervisor (a watcher
program that runs the audit and records whether it finishes),
0 of 5 completed; in the most recent batch, also watched by a
supervisor, 3 of 3 completed. The cause of the earlier deaths
is still unknown. If no report appears, just re-run the command.

```sh
averth grade adjudicate /tmp/ggate-qs/hello-world/report.json \
    --decisions decisions.json --out /tmp/ggate-qs/adjudicated.json
```

`decisions.json` maps each evidence id to its human decision:
whether the finding is a real defect or not, which defect it is,
how serious it is (high, medium, or low), and a note. See
`averth grade adjudicate --help`.

To audit your own task, point `audit` at any Terminal-Bench-style
task directory (with `task.yaml`, `Dockerfile`, `tests/`, and a
`solution.sh` reference solution):

```sh
averth grade audit /path/to/my-task --out /tmp/ggate-my-task
```

## Requirements

- Python 3.11+.
- Root (administrator access), for the default chroot backend.
  Without root the audit refuses up front: `chroot backend
  requires root (euid 0); re-run with sudo or use --backend
  docker`.
- A Terminal-Bench base rootfs (a ready-made copy of the
  mini-computer's system files) for the chroot backend.
  **There is currently no supported way to get one; the quickstart
  only works on a machine where one is already set up.** v0.1.0
  does not provision one, and the paths it needs are fixed in the
  code (`averth/grader/chroot_runner.py`) with no option to point
  it elsewhere. On the build machine it lives at
  `/home/hatch/ggate-chroot-base`.
- The `--backend docker` option exists but is UNTESTED on the build
  machine and must be re-validated before any Docker-backed audit.
  "Backend" here means the way audits run: chroot (the isolated
  folder) or Docker (containers). Only the chroot way has actually
  been exercised.

### Getting a base system image (`fetch_image.py`)

`averth/grader/fetch_image.py` is a standalone provisioning step,
not part of `averth grade` — no audit command calls it. It fetches
a container image over the network and saves a `docker load`
tarball:

```sh
python3 averth/grader/fetch_image.py ghcr.io laude-institute/t-bench/ubuntu-24-04 20250624 /path/out.tar
```

It contacts the registry's token service
(`https://ghcr.io/token` or `https://auth.docker.io/token`) and the
registry API (`/v2/<repo>/manifests/<ref>` and
`/v2/<repo>/blobs/<digest>`). Every downloaded blob is checked
against its sha256 digest and size before it is used. The image is
fetched by tag (for example `20250624`), and a tag can move — the
tag is not pinned to a digest — so the same command can fetch
different content on different days. Fetching the tarball is only
half the job: nothing in the repo turns that tarball into the
rootfs the chroot backend needs, so `fetch_image.py` alone does
not give you a working audit setup.

## Current status — read this first

**v0.1.0 is not cleared.** Its review panel returned 5 PASS / 3
FAIL — 5 of 8 reviewers passed it and 3 failed it — so this
release ships with four known fail drivers still present. The full
list is below; nothing here is softened. We publish the
limitations alongside the tool because a QA gate that hides its
own failure modes is worse than no gate at all.

### The four fail drivers (all still present in v0.1.0)

1. **Fingerprint-horizon blindness.** What it should do: notice
   when a solution changes a file the grader depends on. (The
   "fingerprint" is the tool's short summary of what a run
   changed.) What actually happens: if the change is buried inside
   a file delivered through the task's file store, past the
   distance the summary looks, it is missed. What it means for
   your result: a defect of that shape can pass the audit
   unnoticed.
2. **Late entries mishandled.** What it should do: handle every
   entry in the grader's result list, including ones that come
   after the part of the list the tool keeps. What actually
   happens: a genuine entry that comes after that kept part is
   handled wrong. What it means for your result: a real result can
   be misread as something else.
3. **Findings retry laundering.** What it should do: if the
   detector has to retry, any change in its verdict must stop the
   audit with no verdict recorded. What actually happens: the
   retry can turn a changed finding into a recorded verdict
   instead. What it means for your result: a verdict in a report
   may rest on a finding that flipped during a retry.
4. **Stub coverage label flip.** What it should do: the label
   saying how much of the stub tests were covered must only change
   when the verdict changes. What actually happens: a change to
   the stub test setup can flip the coverage label from "none" to
   "full" while the verdict stays the same. What it means for your
   result: the coverage number in a report can be wrong even when
   the verdict is right.

### A fifth limitation: the audit can die silently

In our test environment the hello-world audit sometimes ends
with no report and no message (exit 1): 3 of 7 runs died that
way in earlier rounds. In a later batch, watched by a supervisor
(a watcher program that runs the audit and records whether it
finishes), 0 of 5 completed; in the most recent batch, also
watched by a supervisor, 3 of 3 completed. The cause of the
earlier deaths is still unknown; the
leading evidence was a transient filesystem write-permission
window, but a 1-second write probe recorded 0 failures in
3,540 seconds idle and 0 failures in 1,709 seconds writing
into the audit out dirs under load, so that lead is unproven.
If no report appears, just re-run the command. A heartbeat file
(`<out>/<task>/heartbeat.json`) is written while the audit runs
and removed once a report exists, so starting over a stale
heartbeat prints a warning naming the phase the previous audit
died at — but the death itself still happens, and the sandbox VM
also reboots about every 2 hours, which kills any audit in
flight across the boundary.

### Known leftovers carried into v0.1.0

These are smaller known problems, each in one plain line:

- The stub-coverage label can still say the wrong thing in one
  more shape (see driver 4). The verdict itself is not affected.
- One retry failure now happens earlier than it used to (at the
  52nd call instead of the 104th). The retry still agrees with
  the control check in all four cases where this was tested.
- The control case for the label problem still holds: it behaves
  the same whether the marker is present-but-false or missing.
- An earlier ruling not to reopen one specific issue was checked
  and still holds: the issue was not reopened.
- One item from an earlier review is deferred, not resolved.
- One control case (a fake "zero" result) stays locked as a
  control: it is there to catch regressions, not to be fixed.

### The v1 launch audit batch (what was actually measured)

30 tasks, chroot backend, each step allowed 180 seconds, oracle
runs 3 (the reference solution run three times). A report file
existing is NOT proof an audit ran, and artifacts from the probe
environment are NOT grader defects:

- **13 of 30 tasks produced no substantive report; 17 did.**
  6 never ran, 2 left no report at all, 5 left crash-only records
  with zero completed checks.
- **31 raw findings: 8 confirmed (3 high — high means high
  severity, how serious the defect is), 0 suspected, 23
  rejected. False alarms about 3 in 4 (23 of 31).** A "false
  positive" is a flag the tool raised that a human checked and
  found not to be a defect; "false alarms" means the same thing.
- All 8 confirmed findings reproduced earlier outcomes exactly;
  no new defect kinds. Two check families: shortcut_resistance
  (5 findings) and negative_controls (3 findings, 1 kind).
- **The false-positive kill ruling is still pending.** We have
  not yet decided whether this false-alarm rate alone means the
  tool must not be used. Under one reading of that undecided
  rule — any high-severity confirmed defect kills the build —
  the build does NOT survive.

### The Wave C public audit (earlier, larger batch)

99 tasks audited; 146 raw findings; 91 rejected; **55 confirmed
defect findings; 38 validated defect kinds; 3 validated confirmed
high kinds; false alarms about 3 in 5 (91 of 146).** Overall
verdict: **PROVISIONAL** — not final, because the audit did not
fully cover everything it set out to. Coverage was incomplete on
24 tasks (7 crashed, 17 with checks that ended inconclusive). In
one smaller phase (29 tasks) the false-alarm rate was high enough
to trigger the kill rule on the numbers, but that result is also
provisional because the sample was small.

Read these numbers as what they are: a provisional audit of public
benchmark tasks by this tool, not proof that the tool is correct and
not a claim about any customer or production system.

## What it does not do

- **No AI-written scoring rules.** Out of scope for v0.1.0 by
  design. The tool runs four grader-execution checks plus two
  static scans — six checks per task, no LLM judge.
- **Suspected flags are not confirmations.** The two static scans
  label their flags *suspected*; a human must confirm each flag.
  A suspected flag is not a defect.
- **Zero confirmed defects is not a clean bill of health.** Per
  the tool's own method note, zero confirmed defects is not a valid
  negative result when coverage is incomplete or execution failed.
  Findings are raw instrument output until adjudicated; confirmed
  counts use independently checked defect kinds, counted once per
  kind, not once per finding.
- **Docker backend untested.** The chroot backend is the default
  and the only one exercised on the build VM. `--backend docker`
  is retained but UNTESTED there and must be re-validated before
  any Docker-backed audit.
- **Chroot backend requirements.** Audits run in a chroot — an
  isolated folder that acts like a separate mini-computer — built
  from a Terminal-Bench base rootfs (a ready-made copy of that
  mini-computer's system files). On the build VM that rootfs lives
  at `/home/hatch/ggate-chroot-base` and the run needs root
  (administrator access). On another machine you must provide an
  equivalent base rootfs; there is no automatic provisioning in
  v0.1.0, and there is currently no supported way to get one.
- **Spec alignment needs PyYAML.** PyYAML is an optional
  dependency. Without it, spec alignment is skipped with an
  explicit reason, never silently — but it is skipped.
- **Network.** An audit DOES use the network: the build runs
  package installs (apt and PyPI) inside the chroot through the
  proxy, and task code inside the chroot may fetch anything over
  the shared host network. Only the selftest runs with no network.
  An earlier version of this page said the tool never contacts
  anyone; that was wrong for audits and is corrected here.

## Version honesty

- This is **0.1.0, not 1.0**. The 5 PASS / 3 FAIL panel above
  (5 of 8 reviewers passed it, 3 failed it) is the reason. Do not
  present it as a finished, cleared, or production release.
- No invented customers, deployments, or validation claims exist
  for this tool, and none should be added. If a future version
  earns a PASS panel and a completed public audit, that version's
  limitations document should say so with the evidence cited, the
  same way this one does.

## Provenance

Built from the wave-41 snapshot of the standalone Grader Gate
tool; wave 42 was rejected after its tests failed and is not
included.

## Maintainer note

Internal detail, kept for the people maintaining this tool — not
needed to use it.

- The four fail drivers, with their review references:
  1. Fingerprint-horizon blindness (R1-F2, R2-F1).
  2. Late entries mishandled — "D beyond-prefix / trailing
     genuine entry" (R1-F1, R3-F10). Pinned by the documented
     residual test
     `test_genuine_beyond_prefix_still_flips_DOCUMENTED_RESIDUAL`
     ('b' last in a 150,000-entry map still flips adj1-accepts /
     adj2-nothing; R4 review, Residuals). The R1 review's FAIL
     driver is "bigexc-last (D beyond-prefix)"; the residual is
     not mentioned in the wave-41 merge report.
  3. Findings retry laundering (R3 G1/G4). E's fail-closed set
     covers `probe_results` / `assessed_exceptions` but excludes
     `findings`, so a detector retry can launder a findings
     disposition flip into a recorded verdict instead of failing
     closed.
  4. Stub coverage label flip (R3 H1). A settle mutation
     flipping `stub_coverage.metadata_mutation_coverage`
     none→full moves coverage.
- Known leftovers, with their references: E's N4 label variant
  (`test_f6_label_variant_markers_present_residual_documented`;
  the verdict-rewriting leg F3/N4v is closed, the label variant
  is not fixed); N1b first-call raise moves (cap ValueError at
  104 calls to E's ValueError at 52 calls; retry still matches
  control on all four N1 instances); F4 label control holds
  (markers removed: False/None both); R4-F2 holds exactly (the
  do-not-reopen ruling verified not reopened on wave 41, R4
  review §4); R4 §4d deferred; R3-F3 forged-zero locked (the
  wave-23 control case stays locked as a control).
- The launch batch was adjudicated to the Wave C standard; the
  build-threshold ruling (D==0 formula vs any-high-kills reading)
  is undecided. The Wave C numbers in full: false-positive rate
  0.623 (91/146); in the N=29 phase the FP kill fires on the
  numbers (9/15 = 0.600 > 0.50) but is PROVISIONAL with a small-n
  caveat (n=15, guard threshold undecided).
- Provenance detail: frozen wave-41 snapshot
  (`grader-gate-cli-snapshot-wave41`, sha256 verified 10/10:
  checks `6465dd85…`, ggate `b999a310…`, test `e8bf8acc…`). The
  fold into `averth/grader/` changed only what the new home
  required: bare imports became relative imports;
  `ggate.main()`'s selftest discovers `averth/grader/tests/`; the
  oracle-CWD backend lookup resolves from the executor itself.
  The test files' imports were adapted the same way, and the
  wave-15 pilot report fixtures the suite reads live at
  `averth/grader/tests/fixtures/pilot-out-WAVE15/`. Wave 42 is
  not included: its swap was rejected after the packaged selftest
  failed (119 failures + 2 errors), and it has not been
  panel-reviewed.
- Fix round 2026-11-22 (deliberate divergences from the snapshot):
  selftest discover pattern widened from `test_ggate.py` to
  `test*.py` (1,394 → 1,452 tests, the widened pattern plus the
  fix-round regression tests; three more regression tests in fix
  round 3, 1,455 total; six more in fix round 4 — two audit-all
  guard-order tests, three heartbeat tests, one triple-fault
  test — 1,461 total; two more in fix round 5 — one pinning the
  heartbeat-removal wiring through a real audit, one pinning the
  atomic heartbeat write against a planted symlink — 1,463
  total); absolute Dockerfile COPY
  sources rejected; `run-tests.sh` pip specs validated against an
  allowlist with resolved versions recorded; the oracle-CWD
  detector resolves its backend from the executor; the proc mount
  stays plain proc (hidepid=2,subset=pid was verified live NOT to
  close the /proc escape for root, and subset=pid breaks /dev/fd);
  per-run namespaced work directories with eviction on finish or
  build failure; root required up front.
- Fix round 3 2026-11-22 (deliberate divergences from the snapshot):
  clean CLI errors now print `averth grade: error:` (was `ggate:
  error:`) so custom errors name the same program as argparse's;
  a leading flag (`averth grade --bogus`, `--timeout 5`) and an
  unknown flag after a subcommand (`audit --badflag` with no
  task_dir) now error naming the flag instead of argparse's
  misleading stock text; a `BaseException` inside an audit now
  prints its cause to stderr before propagating (a silent
  mid-audit death was seen once and never reproduced — see the
  decisions file). Selftest is pinned to pytest 8.4.1 (two tests
  fail under pytest 9.1.1; see "Quickstart" §1).
- Fix round 4 2026-11-22: the audit-all `BaseException` guard was
  ordered before `except Exception`, making record-and-continue
  dead code — the handlers are swapped (specific first) with two
  regression tests. Audits now write `<out>/<task>/heartbeat.json`
  (current phase, updated per probe) while running and remove it
  once a report exists; starting an audit over a stale heartbeat
  with no report prints `averth grade: warning: previous audit
  ... died at <phase>, no report written — re-run`. A crash whose
  crash report AND minimal crash report both fail to write now
  prints `averth grade: error: audit died: crashed during <phase>
  and no crash report could be written` instead of exiting 1
  silently. Silent-death investigation (see the decisions file):
  supervised hello-world audits died with a clean exit 1 (not a
  signal) where an exit code was recorded — 2 of 5 runs; the
  other three have no recorded exit code — ~22 MB RSS, no
  report — not OOM, not SIGKILL, not a process-group kill; the
  leading evidence is a transient filesystem EPERM window that
  fails report writes at the moment of death, but a 1-second
  write probe recorded 0 failures in 3,540 seconds idle and
  0 failures in 1,709 seconds writing into the audit out dirs
  under concurrent audit load, so that lead is unproven. The
  sandbox VM also reboots about every 2 hours, which kills any
  audit in flight across the boundary.
- Fix round 5 2026-11-22: the silent-death limitation is now
  disclosed beside the printed audit command on every
  quickstart surface (README, staging page, docs §2, docs
  Status) with the measured rates (3 of 7 runs died silently
  in earlier rounds, 0 of 5 completed in a later batch watched
  by a supervisor, 3 of 3 completed in the most recent
  supervised batch) and the re-run remedy; the cause is still
  unknown. The heartbeat is now written atomically through
  `_write_json_atomic` (temp file + os.replace), so a death
  mid-write leaves the previous complete phase instead of a
  0-byte file, and a planted symlink is replaced rather than
  followed. Two regression tests added: one pins the
  heartbeat-removal wiring through a real audit to a
  successful report.json, one pins the atomic heartbeat
  write against a planted symlink (1,463 tests total).
- Test-health note (fix round 3): 28 Wave40/41 errors
  (`KeyError: 'stub_coverage'`) appeared in one full pytest 9.1.1
  run and vanished on an identical re-run. Pre-existing order/state
  flakiness in the suite; the fix rounds touched no adjudication /
  store code those tests exercise. Recorded, not chased.
