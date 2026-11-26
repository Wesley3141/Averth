# Repository fixes — 2026-11-26

The repo-local installation, packaging, and documentation fixes are on
`fix/self-test-packaging`, based on `582a389`. Local master was fast-forwarded
from `555905e` before creating this branch. No fixes have been merged,
pushed, published, or deployed.

The external patches listed in [the handoff](OPEN-ISSUES-2026-11-26.md)
were not supplied. These are independently reconstructed fixes, not applications
of those hash-pinned patches.

## Changes

- PyYAML>=6 is installed by default, so grader spec alignment has its
  required parser. The old `[yaml]` extra remains compatible. Missing YAML
  still leaves coverage incomplete: `test_skipped_static_blocks_build_kill`
  remains in the suite. No C3 skip guard was added.
- `[selftest]` and `[dev]` install pytest 8.4.1. Missing or incompatible
  pytest now produces an immediate setup error and installation command,
  instead of many misleading oracle failures.
- Wheel and source archive include both pilot `report.json` fixtures,
  with a narrow `pilot-out-WAVE15/*/report.json` package-data pattern.
- CLI unit tests stub backend prerequisites when testing argument errors,
  exception handling, and stale-heartbeat reporting. The backend-refusal
  test verifies the availability check runs and restores its original
  state. Root-refusal tests remain separate and unchanged.
- The CLI JSON regression uses 200 nesting levels, above the sanitizer's
  50-level cap but below Python 3.11's JSON recursion limit. The separate
  1,000-level in-memory regression remains unchanged.
- Ten meter tests previously depended on a ledger absent from master.
  A documented historical report fixture from public commit `9b0396d`
  restores that dependency, omitting only the large workspace file-hash
  map. All verdicts, observations, digests, and counts are preserved.
- Install docs use GitHub, require Python 3.11+, explain self-test setup
  and Linux assumptions, and remove a machine-local pytest-pin path.
  The archived mini-SWE yield is corrected to 21% (79% waste).

## Verification

Logs, generated reports, and distributions are captured locally under
`/tmp/averth-verification/`. These are new artifacts; their hashes do not
match the external fix-tree artifacts in the original handoff.

| Check | Captured result | Log |
| --- | --- | --- |
| Meter suite, Python 3.11.18 | 647 passed, 1 skipped | `meter.log` |
| Full Linux checkout self-test | 1,465 run; 0 failures/errors; 19 skipped | `linux-checkout-selftest.log` |
| Final installed-wheel full self-test | 1,465 run; 0 failures/errors; 19 skipped | `linux-wheel-selftest-final.log` |
| Installed-wheel fixture and setup tests | 10 passed | `linux-wheel-targeted.log` |
| Installed-source-archive fixture tests | 8 passed | `linux-sdist-targeted.log` |
| Fresh plain editable install | Installs Averth and PyYAML; `pip check` passes | `plain-install.log`, `plain-pip-check.log` |
| Plain install without test extra | Self-test exits 2 with pytest installation command | `plain-selftest-setup.log` |
| Wheel and source archive metadata | Both pass `twine check` | `twine.log` |
| Artifact contents | Both pilot files match source bytes; wheel has pinned extras and no bytecode | `artifacts.json` |
| Public case-study trajectory, freshly downloaded | $0.98 estimated vs $0.3205 supplied recorded; 3.07x | `downloaded-case-study.log` |
| Archived 12-run trace | 21% terminal-path yield, 79% waste | `miniswe.log` |

The 19 grader skips use existing guards for missing rootfs/task directories,
host CA configuration, or a non-reproducing overflow-GID condition. No new
skip guards were added. These results do not verify live chroot execution.
The meter skip is an external wave-2 trajectory set that is not in this clone.
Optional benchmark tests used an inert API-key placeholder and stubbed calls;
no paid model requests were made.

The initial macOS grader run failed on Linux tools, workspace paths, and
host-specific assumptions. The full suite was therefore verified in a
disposable Linux container, with the checkout mounted read-only. Meter
tests and editable-install checks ran on macOS. The final wheel test runs
from `/tmp`, imports the installed package, and does not use the checkout
through `PYTHONPATH` (see `wheel-import-location.json`).

### Commands

The Linux container is named `averth-verification-20261126`, from the official
`python:3.11-bookworm` image. It mounts this checkout at `/src` read-only and
the local results directory at `/verification`. The checkout environment is
`/tmp/averth-checkout` on the host; the wheel and source-archive environments
are `/tmp/averth-wheel` and `/tmp/averth-sdist` inside the container.

```sh
# Fresh editable install, using Python 3.11 or newer:
python3 -m venv /tmp/averth-plain
/tmp/averth-plain/bin/python -m pip install -e .

# Test/build environment:
python3 -m venv /tmp/averth-checkout
/tmp/averth-checkout/bin/python -m pip install -e '.[selftest]' build twine anthropic scikit-learn
ANTHROPIC_API_KEY=averth-local-test-placeholder TMPDIR=/tmp /tmp/averth-checkout/bin/python -m pytest tests/ -q -rs
/tmp/averth-checkout/bin/python -m build --no-isolation --outdir /tmp/averth-verification/dist
/tmp/averth-checkout/bin/python -m twine check /tmp/averth-verification/dist/*

# Linux checkout suite:
docker exec --env PYTHONPATH=/src --env TMPDIR=/tmp averth-verification-20261126 python -m averth.cli grade selftest

# Linux wheel suite, after installing the local wheel with its [selftest] extra:
docker exec averth-verification-20261126 /tmp/averth-wheel/bin/averth grade selftest
```

The downloaded trajectory's SHA-256 matches the committed fixture:
`3b1ef41c4e8bb36dd0f2d925ae80d4ecb39a25df73b39be64a2392a06ebf1ca0`.
The public trace replay verifies metering and report generation, not a fresh
Django repair, customer acceptance, or invoice reconciliation.

### Built artifacts

Both artifacts are in `/tmp/averth-verification/dist/`:

| Artifact | Bytes | SHA-256 |
| --- | --- | --- |
| `averth-0.4.0-py3-none-any.whl` | 709,921 | `4c50c74e463aa7102dcaef12df8a1f707feff407c12a1b93ae821786ea2a8362` |
| `averth-0.4.0.tar.gz` | 767,888 | `9128fa66b3231fc50f296225949d50bf3af86856c46c6da0d368f1e438af0d72` |

The checkout self-test took 151.878 seconds and the installed-wheel test
141.122 seconds in this Linux container. The 20–40 minute allowance in
the setup docs comes from the historical handoff, not these container runs.
The full logs, this report, and an unstaged patch including new files are
bundled in `/tmp/averth-verification/review-evidence.zip` for parent review.

## Still open

The original workspace files in §6 of the handoff were not supplied.
The 10-audit silent-death measurement and Terminal-Bench 4.1 re-check need
that harness, tasks, and a real base rootfs; unit tests do not replace them.
The static false-positive implementation is on an unshared local worktree,
and the curated-table decision remains Wesley's. No results for these items
were fabricated or inferred from the self-test.

The bookkeeping-plan fold remains held and its plan/verifier are not in
this repo. The separate site overhaul, external review legs and reviewer
panel, outreach, publication decisions, and PyPI upload remain outside
this fix branch. No reviewers were convened and no review verdicts claimed.
