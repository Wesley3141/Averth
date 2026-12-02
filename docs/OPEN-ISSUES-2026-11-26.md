# Averth — Open Issues and Fixes

**Local fix follow-up:** see [the implementation and verification report](FIX-REPORT-2026-11-26.md)
for work on `fix/self-test-packaging`. The record below describes the
original handoff; these fixes have not been merged or published.

**Date:** 2026-11-26
**Master:** `fcd7a16` ("Grader Gate is a feature of Averth, not a separate tool")
**Purpose:** a complete, checkable list of everything currently broken, blocked, or
undecided in the Averth work, written so an external coding agent (Codex) can pick
up any item and finish it. Every number below was checked against the files on
2026-11-26; where a number comes from a cited estimate rather than a measurement,
the doc says so. Nothing in this doc is a decision — §4 lists the decisions only
Wesley can make.

**Supply note (read first):** most items below need files that are **not in this
repo**. §6 is a supply table: every non-repo file, its workspace-relative path,
and what to request. Nothing in §2.1, §2.2, §2.5, or §3 is doable from a repo
clone alone. Do not hunt for these files in the repo; request copies first.

## 0. TL;DR

- The product works in a fix tree but **master still fails its own self-test**
  (118 failures / 3 errors of 1,463). Two small patches plus a pytest-pin install
  fix the loose / plain-install self-test; they are written, reviewed, and
  verified in the fix tree, but **nothing has been applied to master**, and the
  packaged layout is still untested (§2.2).
- The packaged wheel is built and verified by hash, but its install-and-test run is
  **blocked on an approval** (a security flag requires Wesley to say yes).
- False-positive measurement is **done and clears the kill line** (0.426 pooled).
  The remaining false positives are all static checks; the next step (hand-curated
  tables) needs Wesley's call.
- The Terminal-Bench 4.1 re-check is **blocked twice**; the Grader Gate outreach
  drafts that depend on it are gated.
- The bookkeeping test plan (a separate test design, not in this repo) has failed
  its review panel 34 rounds running, 1/8 pass in the latest round. §1 explains why.
- No sends, publishes, or merges in this doc are authorized. See §5.

## 1. The "1 of 8 pass" question, answered plainly

The "1 of 8" is not the Averth product. It is the review panel for a separate
document: a 428-line test plan for an AI-native bookkeeping/tax firm test, checked
by 8 adversarial reviewers (truth, numbers, compliance, hostile, constraints,
founder-advocate, structure, persuasion). Each reviewer re-runs the plan's verifier
(1,104 checks) and hunts for defects in the plan text. The plan passes only when
all 8 lanes pass. It has never done so in 34 rounds. Latest round (34, 2026-11-26):
**1/8 pass (numbers, second round running), 22 findings, 38 advisories,
16 distinct defect clusters.**

Why it keeps failing:

- **The plan is a contract, not a sketch.** Dozens of interlocking date and money
  rules (payment windows, cure windows, refund clocks, fee credits, tap grants)
  where every sentence constrains sentences elsewhere. A fix to one sentence
  routinely breaks a twin sentence the fixer did not see.
- **The fold introduces most of the defects.** Across rounds 20–29: 268 distinct
  defects, 66% introduced by the fold itself, 48% re-litigation of settled items.
  The loop is not converging; it is churning.
- **The plan is over-specified.** A simplification audit estimated ~35,000 words
  (~57% of the plan's ~61,614 words) and ~450–540 constraints removable, with
  ~155–185 lines (33–39% of 477) removed. What the v30 fold actually landed was
  far smaller: −48 lines and −4,781 words (−7.8%; plan 476 → 428 lines), with the
  real win in constraint reduction ("Price fallback:" 11→1, "no-proceed tell
  below" 14→0). Every unnecessary rule is another surface for a contradiction.
- **The reviewers are adversarial by design.** They are told to try to break the
  plan, not to confirm it. A 1/8 result means "22 findings claimed by the
  reviewers", not "the plan is worthless" — the counts fell from 41 findings in
  round 29 to 22 in round 34, but have been flat since round 32 (22, 25, 22).

The structural fixes already applied: a diff-only fold audit gate (the fold may
change only what the panel specified), an 8-step fold protocol, and the v30
simplification fold (plan 476 → 428 lines). The simplification audit's
~35,000-word cuts were proposed, not applied — the plan is still 428 lines and
the disclosure keeps growing. The next fold (v34) is **held** — Wesley questioned
the loop itself before it was dispatched, and asked for this doc instead.

The round-34 defect classes (16): a no-proof-path payment counted as made in one
rule but refunded in another; the cure-window definition re-anchoring without
bound; two shield rules contradicting with no stated priority; a refund backstop
whose deadline is unperformable in the ordinary case; a kill message with no
deletion handling; a deletion-deadline anchor mismatch introduced by the fold; a
spend formula understating real spend on short months; a transfer counted as made
on initiation day with no arrival deadline; a grant window contradicting a
deadline; a lapse tell stating a deadline the operative rule moves (L108); a
replacement tell stating a deadline the operative rule moves (L313); a
late-arrival-plus-late-proof case with no disposition; a fee clause lost in
unpaid branches; two refund-date rules ten days apart for the same fee; a tell
left unconformed when the rule it mirrors changed; a judgment date coming out two
ways. Parent adjudications on the three lane disagreements are recorded in the
workspace log (round-34 entry, 2026-11-26): the L313 tell defect stands (the
founder cannot observe whether approval is needed); the withdrawal backstop defect
stands (the already-passed limb must anchor to the determination date, not the
withdrawal); the spend-formula defect stands (define the cumulative term once and
define sunk on measured costs with pro-rated baselines).

What the loop still needs (all recorded, fold held pending Wesley's direction):

- **H1 disclosure threshold:** the plan's disclosure keeps growing past its 4,000
  word threshold because every fix adds words. Wesley's call: raise the threshold
  or cut the disclosure.
- **Item 6:** a flat supplementary-AI ceiling — deferred, Wesley's call.
- **PS-9:** extend the decided late-filing policy to late-payment penalties —
  Wesley's call.
- **Hostile A2:** one founder's trigger parking the whole test — Wesley's call.
- **Day-1 gate (a):** 0 of 10 founder names found. Gate (b) is still PARTLY
  PRICED. The plan cannot run without founders, and the founder hunt found 0
  qualifying names from 24 checked.

Code-review legs (v29 scripts): Gemini done Nov 25 ~22:24 — totals hand-typed,
never asserted; only 36/64 fold edits pinned. GPT never ran (sign-in hold expired
Nov 26 ~00:15, Wesley never signed in); revival needs a browser-task restart plus
Wesley's sign-in. The flawless coder-wave GPT/Gemini legs are recorded as pending
with no outcome on file.

Note for Codex: the plan and its verifier are **not in this repo**. They live in
the workspace's goal directory for the bookkeeping test (see §6). To work on the
loop you need those files supplied; this doc gives you the defect classes and the
adjudications, not the plan text.

## 2. Product issues

### 2.1 Master fails its own self-test — keeper + fixtures patches unmerged

- **Resolution (2026-12-01):** RESOLVED by merge. Wesley approved merging
  `fix/self-test-packaging` (`c3978d8`) on Dec 1; master fast-forwarded
  582a389 → c3978d8 with no conflicts. Post-merge verification on master:
  `averth grade selftest` 1,465 ran, **OK** (3 skips, 219 s, pytest 8.4.1
  venv); meter suite (`pytest tests/`) 624 passed, 1 skipped. Pre-merge
  baseline the same day: selftest 1,463 ran, FAILED (failures=2, skipped=3).
  The historical FAIL record below is kept as the pre-merge evidence.
- **State (pre-merge, historical):** FAIL. The cleanest measurement is the adjudicating control run on
  pristine master, no yaml, no fault: **1,463 ran, 118 FAIL / 3 ERROR / 10 skips**.
  Earlier fault-affected runs showed 120–123 FAIL and 69–73 ERROR. The failure
  signature, named "119/2" from the Nov 22 wave-42 run (1,424 tests: 119 failures,
  2 errors), is the adjudication-failure class: 7 adjudication-tuple FAILs + 2
  `ValueError: report mutated` ERRORs (plus the fixtures FAIL). The clean control
  run reproduced those components within its 118 FAIL / 3 ERROR total.
- **Root causes (proven, two mechanisms).** (1) The tests need PyYAML and it is
  not declared as a dependency: the adjudicating control run gives 1,463 ran,
  118 FAIL / 3 ERROR / 10 skips, and the adjudication failures vanish with yaml
  present. (2) The oracle tests need pytest installed in the self-test venv, and
  it is not: 15 FAILs per run (1 Round11, 1 DanglingSymlink, 2 PytestConfig, 11
  Round14Q6) are subprocesses dying at import because pytest is dev-extra only.
  Corrected totals across the three fault-affected runs: 366 FAILs = 6 fault +
  45 environment (missing pytest) + 315 adjudication; the 315 is arithmetically
  right but mostly the yaml environment defect, not genuine adjudication failure.
  (The log itself never prints `No module named pytest` — the tests capture
  stderr; the proof is the venv contents plus a live repro, not log text.) The
  keeper patch fixes (1), not (2). The fix-tree green run below had pytest 8.4.1
  installed.
- **Second defect (proven):** the wheel ships 0 pilot fixture files, causing 1
  FAIL (`test_wave15_pilot_fixtures_present`) + 7 skips in the installed self-test.
- **Fixes (written, reviewed, verified in the fix tree — NOT applied to master):**
  1. Keeper patch `c6-repair-A-leading-readme.patch` (workspace-side — ask for a
     copy; see §6), 1,760 bytes, sha256
     `ce5eeded7135697469cbd64a808ce856b135561909bad3605edf299efd40ee3d`.
     Declares PyYAML. Panel vote 2–1. Do NOT use the look-alike
     `c6-repaired-A.patch` (1,740 bytes) found elsewhere in the workspace — it
     carries the same "variant A" label with different bytes; verify by size and
     sha256 before applying. Apply with `git apply` to a fresh branch off
     `fcd7a16` for review (never to master directly, never push) — e.g.
     `git worktree add ../averth-fix fcd7a16`; the resulting
     `pyproject.toml` must hash to `5723563a2c033115802cec89e226472086b12de3fd9ada24c5c7990147587ede`
     (keeper only) or `6db333a5694374ffe53773f3aa6a0db27f3a39cc106fcde3ee76dc76bc437ab5`
     (keeper + fixtures), and `MANIFEST.in` to
     `9659be52d7d19f96d5cacc882c7ca5cc5c22f8fc848505eebade42cdf4d60103`.
     Patch order does not matter (verified in a scratch clone). A reviewer
     dissent is preserved, not dismissed: the keeper's comment does not reference
     the existing pin test `test_skipped_static_blocks_build_kill`
     (`averth/grader/tests/test_ggate.py:3755` on master); name that pin test in
     the commit message when the keeper is applied. The fuller comment text is
     the R3 dissent (workspace-side — see §6); adding it is a post-green
     follow-up, not a blocker. Fallback if the keeper is ever rejected:
     `c3-pyproject-only.patch` (1,049 bytes, `git apply --check` clean).
  2. Fixtures patch `fix-package-data-fixtures.patch` (workspace-side — ask for
     a copy; see §6), 895 bytes, sha256
     `1dc39e4622fea0e3fffbba989f03f6b909dfb93b464310310b60d85267cf3667`.
     Ships the two pilot `report.json` files. Targeted suite
     `TestGate1Wave16Q4` 8/8 OK against the 870-byte predecessor patch; the
     current 895-byte file differs by a comment-only delta and is verified by the
     fix-tree full green run below, and a wheel build + 8/8 re-run against it is
     still owed (§2.2). Note: the `fixtures/**` glob is broad — consider
     narrowing it to `pilot-out-WAVE15/*/report.json`.
- **Verified in the fix tree (keeper + fixtures applied), 2026-11-25:**
  full self-test **1,463 OK (3 skipped), 0 failures, 0 errors**; meter suite
  **624 passed, 1 skipped**; R14Q6 **22 ok, 0 skipped**; targeted re-run
  477/477 OK with yaml. Master itself is unchanged (`fcd7a16`) until the
  patches land.
- **What remains:** apply both patches to a fresh branch off `fcd7a16` for
  review (never to master directly, never push); install `pytest==8.4.1` from
  the pin file in the self-test venv before running (the W1 supervisor now does
  this in steps 2 and 5; a plain `pip install .` does NOT install pytest, so a
  fresh-venv self-test without the pin will still show the 15 oracle FAILs —
  use the pin, NOT `.[dev]`, since two tests fail under pytest 9.1.1; note the
  supervisor's step-2/step-5 "already done" early-return path skips the pin
  install for a pre-existing venv, so use a fresh venv or cleared markers);
  run with a short TMPDIR (the deep-workdir path produces a spurious AF_UNIX
  path-too-long ERROR); run the full self-test on that branch and confirm the
  green verdict attaches to the branch, not just the fix tree. Merging to master
  needs Wesley's tap. Do NOT apply the C3 skip-guard hunk — it was settled
  dead and must never be applied; the guard may return only as a separate
  post-green follow-up with skip counts surfaced.
- **Hygiene note (parent decision):** `test_ggate_round12_q6.py` is both merge
  source and discovered by self-test, so its tests run twice — 16 duplicated
  tests. Remedy (exclude from discovery, or delete after merge) is Wesley's
  call; excluding from discovery would trip the meta-check that fails self-test
  on a discovery/glob count mismatch unless that check is updated.
- **Evidence:** workspace record `averth-flawless-2026-11-24.md` (594 lines) and
  the e2e results (both workspace-side — ask for copies; see §6).

### 2.2 Packaged wheel: built, untested — install approval pending

- **State:** BLOCKED on Wesley's approval. A system security flag forbids
  installing the wheel without asking.
- **Artifact (verified by hash):** `averth-0.4.0-py3-none-any.whl`, 708,752 bytes,
  sha256 `96602b3f85171a2aeb4473a579a4d379258ac05c07a68b49be80e04cf45ba548`,
  built from the fix tree (workspace-side — ask for a copy; see §6); both pilot
  fixture files ship, 60 entries (counted directly from the wheel file,
  2026-11-26).
- **What remains once approved:** fresh venv → install the wheel → pre-flight
  (`pip show PyYAML pytest`; confirm the installed layout contains
  `averth/grader/tests/fixtures/` with both `report.json` files) → targeted
  suite `python -m unittest averth.grader.tests.test_ggate.TestGate1Wave16Q4 -v`
  (8/8 expected) → full packaged self-test → hand the captured result back for
  a parent-dispatched 8-reviewer panel; do not convene reviewers yourself.
  If not approved: panel on the partial record instead.
- **Also open:** the loose-vs-packaged comparison (loose half green, packaged
  half owed).
- **Test-harness hardening (parent decision):** a unified item from two
  test-only diagnostics for the same gap (silent downstream confusion under the
  fault): (a) `_task_dir` asserts its six files non-empty after writing, so a
  future silent-drop fails loudly at setup; (b) fixture helpers assert the
  audit did not crash in `audit_a()` / `_w35c_audit()` / `_base_audit()`.
  Correction: (b) would NOT have clarified the W1 failures (fixtures were not
  crashed); it is future-episodes diagnostic only. Neither is applied; both are
  test-only, change nothing on a healthy VM, and require the parent's approval.
  Two related caveats: the W1 supervisor step-8 classifier still uses the
  whole-log EPERM rule — it must be hand-triaged if it ever shows a mixed
  result, since pytest output has no unittest `FAIL:`/`ERROR: test_` block
  structure; and the W3 runner's per-run class column can misclassify during
  flicker — the supervisor's grep-based purge is the classifier, so bar-4 runs
  must be classified by the supervisor's rule (log content + report presence),
  not by the runner's class column.

### 2.3 Silent-death rate unmeasured (bar 4)

- **State:** UNMEASURED. 0 valid runs of 10. The measurement (10 hello-world
  audits, counting how often the tool dies silently) never completed — every
  attempt hit the VM write fault. This is a measurement gap, not a product
  result.
- **What remains:** run the 10-audit measurement in a healthy window and record
  the rate. Runner (workspace-side — see §6): `run-batch-v2.sh` with the retry
  supervisor; the supervisor pattern is "probe a `/tmp` python write every 120
  s; launch the 10-audit batch only when writes work". Counting rule: fault runs
  are purged (recorded in `fault-runs.log`) and never counted. Historical
  baseline is disputed: 8/15 (docs-derived) vs 7/15 (brief); use 8/15 with the
  discrepancy noted. The write fault cleared in the e2e window (Nov 26
  04:26–05:00 UTC, zero fault lines); the supervisors expired
  2026-11-25T18:47:29Z, so re-probe before launching the 10-audit batch — a
  single passing probe does not establish readiness.

### 2.4 False-positive measurement done; static residue remains

- **State:** DONE, clears the kill line. All 99 tasks re-audited with a frozen
  copy of the fixed CLI. Pooled false-positive rate **0.426** (49/115, report
  definition) and **0.360** (31/86, deduplicated) — both clear the 0.50 kill
  line. Wave C alone 0.360 clears; v1 alone 0.621 does not. Retention 62/63
  (the one miss was untestable, not lost; on testable findings retention is
  62/62). An independent verifier recomputed every headline number: zero
  differences.
- **Residue:** the remaining false positives are now **entirely static**
  (static FP 1.000, dynamic FP 0.250). The designed next step is hand-curated
  tables for the two excluded rules — **needs Wesley's call to start**.
  Nothing from this work is merged to master yet. Branch
  `fp-reduction-2026-11-23` (HEAD `b0440ae`) is local-only, not pushed to
  origin; worktree `averth-fp-impl` (workspace-side — see §6).
- **Flags from the audit:** one task's terminal-unevaluable designation is
  procedurally correct but its evidence is transient (a future re-attempt may
  complete); one task cannot complete under the 3600s cap with working deps
  (needs >60 min); one task is a runnability regression versus Wave C.
- **What remains:** Wesley's call on the tables; then implement, measure, and
  merge only on his tap. No LLMs in the tool, ever.

### 2.5 Docs defects (Blocker 2)

- **State:** PARTIAL. Doc patches are prepared and panel-reviewed, but applying
  them to a branch awaits Wesley's explicit go-ahead (Blocker 2). Two patches
  were labelled "verified by inspection" and that label was withdrawn — they are
  inspection-only, never dry-run against the real files. The owed step: in a
  healthy window, assemble a checkout copy at `fcd7a16`, run `patch -p1
  --dry-run` for both named patches (see below), apply, verify the lines render
  as written.
- **Known docs defects (four, all Blockers 2):** (3) `pip install averth`
  returns 404 (package never published); the install command in the docs must
  not point at PyPI until a release exists. Patches exist and are
  inspection-only: `w5-readme-pypi-install.patch` (27 lines) and
  `w5-grader-gate-pypi-install.patch` (28 lines), both workspace-side (see §6);
  hunk headers were corrected per review (`@@ -5,4`, `@@ -61,4`, `@@ -65,3`,
  `@@ -72,3`); dry-run never run. (Note: the `docs/grader-gate.md:122` prose
  site was left unpatched — rewording, not a route swap.) (4) Python version:
  `try-it/README.md:21` "Python 3.9 or newer" → "Python 3.11 or newer" — NO
  PATCH, needs the full verbatim line first. (5) Yield: `FINDINGS.md:20` 24% →
  21% (waste 76% → 79%) — NO PATCH, needs the full verbatim line first. (6)
  Duration: `docs/grader-gate.md:103` "about 4 minutes" → "~20–40 minutes"
  (measured ~22 min) — NO PATCH, needs the full verbatim line first; the
  clean-full-run condition for writing it is now met (e2e, 1,463 OK). For
  defects 4–6 the owed first step is: someone with read access supplies each
  full verbatim line once the injection/execution-risk check clears, then the
  patch is written, then dry-run and applied as for defect 3.
- **Advisory A (docs/grader-gate.md:73 — parent decision before merge):** the
  `:73` after-text is checkout-only and its no-checkout alternative lives only
  in the patch header, which does not survive application — resolve by adding
  the alternative as a doc note inside the `:73` hunk, or changing the
  after-text to the `git+https` form.
- **Docs overhaul (separate):** a 10-guide hub rebuilt to the Claude
  use-case-guides model, panel 6/6 pass, on branch `docs-overhaul-2026-11-24`
  in the **averth-site** repo (not this repo), commit `a77085d`, staging live
  at `https://agentpnl-buiu80j5m-wes-7140.vercel.app/docs.html` (use the
  `.html` URLs; clean URLs 404 for new pages) — **awaiting Wesley's eyeball on
  desktop and phone before any prod deploy or merge**. 4 of the 10 guides were
  confirmed loading live; the other 6 are in the deployment but were not
  individually confirmed. No Wesley credit added (gate (i) still fails).

### 2.6 Terminal-Bench 4.1 re-check blocked; Grader Gate outreach gated

- **State:** BLOCKED twice (Nov 24, Nov 25). The re-check of the Grader Gate
  against Terminal-Bench 4.1 died on the VM write fault both times (audit died
  copying rootfs, probes failed, no execution). Gate (p) — the re-check's
  adjudication gate, defined in the P0 harness work (see §6) — was never
  adjudicated. The pair is HELD; escalate to Wesley **Dec 25, 2026** if
  unresolved.
- **Resolution (2026-12-01):** RESOLVED. Wesley approved the fix-branch merge
  the same day; master fast-forwarded to `c3978d8` and the self-test went
  green (1,465 ran, OK, 3 skips; meter suite 624 passed, 1 skipped). After
  six spaced write probes passed (shell + Python tempfile, 03:41–03:50 UTC)
  plus the green self-test, both audits executed end-to-end on the 4.1 task
  dirs (chroot backend, oracle-runs 3): each task produced 2 suspected
  findings, 0 confirmed. Gate (p) adjudicated: **Level 1 for both findings**
  (path-tracing `test_image_c_exists` passes a zero-byte `image.c`, 1 of 5
  tests; path-tracing-reverse the same for `mystery.c`, 1 of 3 tests; the
  remaining tests fail and an empty submission fails every test, so under
  all-pass aggregation neither task passes — stated Level 1 conditional on
  all-pass aggregation, with the legacy `tests/test.sh` scoring rule still
  unverified, per the harness PROVENANCE caveat). The `reference_acceptance`
  suspicion on `test_image_similarity` in both tasks is an environment
  artifact (numpy missing from the derived pytest image) and is rejected as
  a grader defect, matching the v1 adjudication. Per the template rules the
  findings-first outreach form is not sendable at Level 1; the fallback is
  the v7 permission-first variant, which needs its own fresh tap. Full
  record: `grader-p0-2026-11-24/recheck-2026-12-01/`.
- **What remains:** re-run only when repeated write probes spaced minutes apart
  pass, plus a green self-test. Harness (workspace-side — see §6):
  `grader-p0-2026-11-24/` with the 4.1 task dirs, the build script, the probe
  record, and the audit inputs. Three outreach drafts (to the benchmark's
  authors) stay gated on the re-check; the shorter fallback message is NOT
  automatically authorized.
- **Also:** the Grader Gate is a feature of Averth, not a separate tool — no
  separate repo, PyPI package, or website.

### 2.7 Scanner shipped; seeding note on hold

- **State:** SHIPPED. `averth try` is zero-config, stdlib-only, local, read-only.
  The 50-trace audit: median 3.22x overestimate, 0/50 within 10%, 54.4% unknown
  (synthetic fixtures only). The 21-day self-serve verdict test lands
  **Dec 2, 2026**: fewer than 3 people running the scanner on 5+ runs each
  means park it. Stranger run count is 0 verifiable (never on PyPI; the git
  route works — meter check, fresh venv, `pip install
  git+https://github.com/Wesley3141/Averth.git` exit 0, GREEN 2026-11-25
  16:51–16:52 UTC). The doc-prescribed `pip install -e .` route
  (try-it/README.md:18) was never run in a fresh venv; owed.
- **Case-study run (asserted, not evidenced):** the published case-study numbers
  ($0.98 estimated vs $0.3205 recorded, 3.07x) were asserted by W5 with no
  captured command, input path, or output on file. A fresh-venv try reproduced
  the $0.98 total on the JSONL rendering only; the verbatim case-study command
  (with `--model`/`--recorded`) was never run. Owed: the verbatim run in a
  healthy window, with the log captured.
- **Seeding note (v5):** meter verified GREEN Nov 25, but the test email to
  Wesley was declined on the approval card — **do not retry unless he
  explicitly asks**. 28 drafts are Wesley's to send himself; the LinkedIn
  contact is on hold. Nothing was sent to anyone.
- **Open:** the `tokens_estimated` ruling (whether the estimate sits in the
  priced bucket or the estimated bucket) and whether to publish the 50-trace
  audit — both Wesley's call.

### 2.8 PyPI publish

- **State:** dist built (the e2e fix-tree wheel, 708,752 bytes, sha256
  `96602b3f85171a2aeb4473a579a4d379258ac05c07a68b49be80e04cf45ba548`; twine check
  not evidenced on file for averth 0.4.0 — the only twine-check passes on file
  are for the old grader_gate-0.1.0 package; run `twine check` on the dist
  before uploading). No patched sdist was built; whether the sdist carries the
  fixtures is unverified — build and check it before upload. **Wesley uploads
  it himself**; no one else runs the
  upload. Do not publish anything without his tap.

## 3. What the loop needs from Codex

**The v34 fold is HELD — Wesley questioned the loop itself before it was
dispatched. Nothing in this section authorizes starting the fold; it describes
the work that is owed *if and when* he lifts the hold. Do not start the fold,
the verifier rebuild, or any plan edit until he says so.** Once the hold is
lifted and the plan files are supplied (see §6):

1. Apply the round-34 adjudications (recorded in the workspace log, round-34
   entry): make the L313/L108 tell branch observable at send time; re-anchor
   the L383 no-message backstop limb to the determination date; define the
   cumulative spend term once (unfloored sum, months below $15 netting against
   months above) and define sunk on measured costs with pro-rated baselines;
   parenthesize the "minus $15" summand in the sunk definition in both loci
   (the misreading gives T3 sunk $41 instead of $11); re-base the stale
   verifier check X4 on the recompute function `_recomputed_ceiling` (T2 →
   recomputed $90, increment $55; T3 → recomputed $29.33, increment $0).
2. Re-run the full verifier: `python3 -B verify_v33.py`, expected exit 1 with
   exactly H1 failing (1,103/1,104). Re-run the mutation test by hand (no
   script exists): swap the `(L357)`/`(L367)` citations in L184 of a plan copy,
   run the verifier, expect exactly 4 failures (H1, R17, P-CARRY-0326,
   P-V31-E4).
3. The fold must pass the diff-only audit gate (change only what the panel
   specified). The gate is a manual review step, not a runnable check — say so
   in the fold report.
4. Do not "fix" the disclosure by deleting rules the panel pinned. The H1
   threshold is Wesley's call, not Codex's.

## 4. Open decisions for Wesley (nothing here is Codex's to decide)

| # | Decision | What yes does |
|---|----------|---------------|
| 1 | Wheel install approval | Unblocks the packaged self-test (§2.2). If no, panel on the partial record. |
| 2 | H1 disclosure threshold | Raise 4,000 or cut the disclosure in the bookkeeping plan. |
| 3 | FP tables (R4/R6b) | Start the hand-curated tables against the static FP residue (§2.4). |
| 4 | Blocker 2 (doc patches) | Dry-run and apply the prepared docs patches (§2.5). |
| 5 | Item 6 / PS-9 / hostile A2 | Three bookkeeping-plan rulings (§1). |
| 6 | 50-trace audit publication | Publish the scanner audit or keep it internal. |
| 7 | Tokens_estimated ruling | Which bucket the estimate sits in. |
| 8 | Docs overhaul eyeball | Wesley reviews staging, then prod deploy / merge on his tap. |
| 9 | P0 escalation (Dec 25) | Only if the 4.1 re-check is still unresolved. |
| 10 | Test-harness hardening | Approve the two test-only diagnostics (§2.2), or reject them; (b) is future-episodes only and would not have clarified W1. |
| 11 | GPT code-review leg (v29 scripts) | Restart the browser task and sign in, or leave the GPT leg unrun; Gemini's findings (unenforced totals, 36/64 pinned) stand either way. |
| 12 | Advisory A (§2.5) | Add the no-checkout alternative as a doc note inside the `:73` hunk, or change the after-text to the `git+https` form. |

## 5. Guardrails for Codex

- **No sends, no spends, no publishes, no outreach.** Codex does not email,
  message, post, deploy to prod, publish to PyPI, or merge to master. Wesley
  sends drafts himself; Wesley uploads to PyPI himself.
- **Verify by running.** A fix counts as verified only when its tests ran green
  with the log captured. Do not label anything "verified by inspection".
- **Do not invent numbers, names, or URLs.** Every claim in a report must trace
  to a file, a log, or a run you performed. If you cannot verify a number, say
  so and say what run would verify it.
- **No prospect material in the repo.** Nothing derived from any prospect's
  shared materials goes in the public repo, not even generalized docs with
  synthetic fixtures.
- **Five adversarial reviewers before anything reaches Wesley.** The panel is
  run by the parent, not by Codex; Codex's obligation is to produce the
  captured logs and a report for them. Fixes get applied and re-verified by the
  same reviewers.
- **Ask GPT and Gemini too** at every stage, not just final review, and record
  both verdicts. Those legs are parent-dispatched, not Codex's to run. Never
  use Grok.
- **Keep the front page minimal and the docs readable.** No massive blocks of
  text on the site; short sections with breathing room.

## 6. Where the evidence lives (supply table)

This repo: the code, the docs, this file. Master `fcd7a16`. Everything else
below is workspace-side, not in this repo — request copies from Hatch. Paths
are relative to the workspace root.

| Item (§) | Workspace-relative path to request |
|---|---|
| Flawless-verification record (§2.1–2.3, §2.5–2.6) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24.md` (594 lines) |
| E2e results (§2.1–2.2) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/e2e-2026-11-25/RESULTS.md` |
| Fix tree (§2.1) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/fix-tree/` |
| Wheel (§2.2) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/e2e-2026-11-25/dist/averth-0.4.0-py3-none-any.whl` |
| Keeper + fixtures patches (§2.1) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/keeper-panel/scratch-r2/c6-repair-A-leading-readme.patch` and `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/w2-packaged/fix-package-data-fixtures.patch`; fallback `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/keeper-panel/scratch-r2/c3-pyproject-only.patch`; R3 dissent `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/keeper-panel/r3-comment.md` |
| Supervisor + pytest pin (§2.1) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/w1-install-suites/retry-supervisor.sh`; `grader-gate-venv/pytest-pin.txt` |
| Silent-death runner (§2.3) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/w3-silent-death/run-batch-v2.sh`, `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/w3-silent-death/w3-retry-supervisor.sh`, `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/w3-silent-death/NOTES-flap.md` |
| C9 docs patches (§2.5) | `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/fixes/c9-docs/w5-readme-pypi-install.patch`, `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/fixes/c9-docs/w5-grader-gate-pypi-install.patch`, `goals/next-direction-pivot-search/hidden_files/averth-flawless-2026-11-24/fixes/c9-docs/FIX-REPORT.md` |
| P0 harness (§2.6) | `grader-p0-2026-11-24/` (`terminal-bench-4.1/`, `build-p0-task-dirs.sh`, `p0-rerun-probe-2026-11-25.txt`, `tasks-4.1-audit-input/`, `tasks-4.1-legacy/`); gated drafts `goals/next-direction-pivot-search/hidden_files/grader-outreach-final-2026-11-23.md` |
| FP report + synthesis + worktree (§2.4) | `goals/next-direction-pivot-search/hidden_files/grader-fp-implementation-2026-11-23.md`; `goals/next-direction-pivot-search/hidden_files/fp-impl-2026-11-23/audit/synthesis-measured-2026-11-26.json`; worktree `averth-fp-impl/` |
| Bookkeeping plan + verifier + panel (§1, §3) | `goals/next-direction-pivot-search/hidden_files/bookkeeping-test-2026-11-24/` (`bookkeeping-test-plan-v33.md`, `verify_v33.py`, `count_v33.py`, `build_v33.py`, `panel-r34/`, `panel-record.md`); log `goals/next-direction-pivot-search/hidden_files/bookkeeping-log-2026-11-26.md` |
| Docs overhaul (§2.5) | `averth-site` repo, branch `docs-overhaul-2026-11-24`, commit `a77085d`; staging `https://agentpnl-buiu80j5m-wes-7140.vercel.app/docs.html` |

If a path above does not exist on your machine, say so instead of guessing.
