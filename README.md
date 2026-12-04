# Averth

**One command on your traces reveals the change worth testing.** Averth measures the fully-loaded cost of every AI agent run — model spend, retries, tool calls, human review — and names the single fix worth trying first.

```bash
pip install git+https://github.com/Wesley3141/Averth.git
averth trace traces.json --format langfuse
```

Runs locally. Your traces never leave your machine.

Requires Python 3.11+. Install from GitHub until a PyPI release is available.

Averth has two features that share one repo and
one install: **(a) the meter** — what most of this page is about, it
measures what your AI agent runs cost; **(b) Grader Gate** — it checks
the tests that decide whether an AI agent passed a benchmark task (a
benchmark is a set of tasks used to score agents; the grader is the
test suite that marks each task pass or fail). Grader Gate audits
benchmark task graders, it does not meter costs. Each has its own
quickstart below. Do not confuse the two: the meter reads your traces,
Grader Gate runs a task's grader.

## The problem

Token dashboards tell you what the model cost. They don't tell you what the workflow cost. In practice:

- **Retries and failed runs** burn tokens that never produce an outcome
- **Context growth** compounds cost across steps (4.7x in our simulations)
- **Human review time** is real spend that never appears on the model bill
- **Averages lie** — the top 5% of attempts often consume the majority of budget

Teams discover this when the invoice arrives, not when the workflow ships.

## What Averth does

Averth reads the traces you already have (Langfuse, LangSmith, OpenTelemetry, or JSONL) and produces a trustworthy cost receipt:

- **Fully-loaded cost per attempt** — model spend, retry paths, tool calls, and human review time, shown as separate lines
- **Data quality, stated honestly** — every dollar labeled by where
  the number came from. "Vendor-billed" means the vendor's own bill.
  "Priced" means we looked up the vendor's published price and
  applied it to token counts from your trace (not verified as
  provider-recorded usage). "Estimated" means we guessed the token
  count from the text, or used a fallback price or a tool estimate.
  "Unknown" means we could not tell. Spend from estimated tokens
  lands in Estimated, never Priced. Missing usage data is flagged
  loudly, never rendered as free. The extra cost of growing context
  on fallback-priced runs prints n/a, not $0.00.
- **The five cost layers** — context compounding, tool spend, yield
  ratio (usable output per dollar spent), heavy-tail outliers (a few
  very expensive attempts), and per-model attribution, explaining
  *why* the number is what it is
- **One change worth testing** — top retry reasons, costliest attempts, and failed-run waste, pointing at the single highest-leverage fix

What it is not: another cost dashboard. The output of an Averth run is a concrete change to test, with before/after cost and agreed output quality compared together.

## Quickstart — part (a): the meter

**Already have traces?** This is the whole pilot (swap in your own
trace file):

```bash
pip install git+https://github.com/Wesley3141/Averth.git
averth trace run-2026-09.json --format langfuse --html report.html
```

**No trace handy?** From a checkout, this file works as-is
(verified from the repo root):

```bash
averth trace validation-traces/otel-live/trace-a-sequential-retry.json --format otel --html report.html
```

Supported formats: `langfuse`, `langsmith`, `otel`, `jsonl`, `claude`
(Claude Code session JSONL, one session file at a time), `codex`
(Codex CLI rollout JSONL, one rollout file at a time). Each importer
has its own limits; see the importer docs for the details. The
text receipt prints to stdout; `--html` writes a shareable report.

**Just want to try it on one trace?** `averth try <trace>` meters
a mini-SWE-agent trajectory (a recorded run of an agent working
through a software task), a JSONL events file, or a Langfuse
export and writes one self-contained HTML report you can share.

It can also compare against a recorded cost (`--recorded`), add a
V0 verdict summary from your saved cost record (`--ledger` + `--checks`), and write an "Averth
Agent PR Receipt (trace-observed)" (Markdown for pasting into a PR
description). With no trace at all, plain `averth try` scans your
last 10 local Claude Code / Codex sessions instead — zero-config,
no flags. The receipt also carries five default checks judged only
on what the transcript shows (tests executed, build passed, files
touched vs files tested, duplicate-invocation overhead,
trace-recorded vs estimated cost), needing no human-written checks.
See `try-it/README.md`.

**Want the AI read on it?** Bring your own key — your own Anthropic
or OpenAI API key (the password-like code that lets Averth ask that
company's AI a question) — and get the recommendation:

```bash
export AVERTH_ANTHROPIC_KEY=...   # or AVERTH_OPENAI_KEY; used once, never stored
averth advise run-2026-09.json --format langfuse --mode recommend
```

Three modes: `recommend` (the one change worth testing), `explain` (plain English for the budget owner), `investigate` (why an attempt cost what it did). `--show-prompt` prints exactly what the LLM would see, no call spent. The advisor only reads sanitized cost aggregates, never your prompts or data.

**Want to catch runaways?** Flag the cost outliers before finance does:

```bash
averth trace run-2026-09.json --format langfuse --anomaly
```

Attempts in the most expensive 5% of attempts with their dominant driver, ranked by dollars. Cost anomalies only, never attack attribution ("inspect, not accusations").

**Want to instrument a live agent?** See [docs/QUICKSTART.md](docs/QUICKSTART.md) — three minutes with the `Tracker` API, plus a LangChain callback handler for zero-code instrumentation.

**Evaluating for a pilot?** See [docs/PILOT.md](docs/PILOT.md) for the evidence standard: accepted-outcome labels (a label a human adds saying whether the run's result was actually usable) and actual billing inputs. Trace completion alone is not an accepted outcome.

## Grader Gate — part (b): the grader auditor

Averth also ships Grader Gate v0.1.0, a quality-assurance (QA)
check that runs the same tests the same way every time — no AI
judge, no randomness — for benchmark task graders (Terminal-Bench
and Harbor are collections of benchmark tasks; the grader is the
test suite that marks each task pass or fail). It is a separate
tool, not a layer on the meter: it audits a task's grader, it does
not meter costs. It runs four grader-execution checks plus two
static scans — six checks per task, no LLM judge. An opt-in
variant pass (`averth grade audit --variants`) adds a seventh
check, `variant_resistance`: deterministic close variants of the
gutted submission (whitespace-only, comment-only, bare
`pass`/`None`, empty JSON, CRLF/BOM, the right content at a
renamed path) are graded as extra probes, so a grader that blocks
the exact gutted submission but accepts a close variant of it is
flagged too.

**Check the tool itself** (Linux; install the self-test dependencies
first):

```bash
pip install "averth[selftest] @ git+https://github.com/Wesley3141/Averth.git"
averth grade selftest
```

The full suite assumes Linux filesystem tools and a writable grader work
directory. On macOS, use a disposable Linux container; see the
[self-test setup](docs/grader-gate.md#1-check-the-tool-itself-linux).

**Audit the example task** (needs a repo checkout, root, and a
base rootfs — see below):

```bash
git clone https://github.com/Wesley3141/Averth.git
cd Averth
pip install -e .
averth grade audit averth/grader/examples/hello-world --out /tmp/ggate-qs
```

In our test environment this audit sometimes ends with no report and no message (exit 1): 3 of 7 runs died that way in earlier rounds. In a later batch, watched by a supervisor (a watcher program that runs the audit and records whether it finishes), 0 of 5 completed; in the most recent batch, also watched by a supervisor, 3 of 3 completed. The cause of the earlier deaths is still unknown. If no report appears, just re-run the command.

Audits run inside a chroot — an isolated folder that acts like a
separate mini-computer, so the task under test cannot normally
touch your real files — and need root (administrator access) plus
a Terminal-Bench base rootfs (a ready-made copy of that
mini-computer's system files). The rootfs must be provided by the
operator: v0.1.0 does not provision one, and there is currently no
supported way to get one. Requires Python 3.11+. Audit only tasks
you have reviewed: task code runs as host root and can escape the
chroot, so a malicious task compromises the host.

**v0.1.0 is not cleared:** its review panel returned 5 PASS / 3
FAIL (5 of 8 reviewers passed it, 3 failed it), so four known FAIL
drivers are still present — fingerprint-horizon blindness; late
entries mishandled; findings retry laundering; stub coverage label
flip. The `--backend docker` option is untested; only the chroot
backend has been exercised. In its launch audit batch 13 of 30
tasks produced no substantive report (17 did); of 31 raw findings,
8 were confirmed (3 high-severity) and 23 rejected — false alarms about 3
in 4 — and the false-alarm kill ruling is still pending (under one
reading of that undecided rule — any high-severity confirmed defect
kills the build — the build does NOT survive). There are no
customers, no deployments, and no validation claims for this tool.
Read [docs/grader-gate.md](docs/grader-gate.md) before trusting any
result. Full quickstart in that doc.

## A third, experimental tool — not part (a) or (b)

The V0 evidence verifier (`evidence-v0/`) checks whether the
evidence in a run supports the checks a human wrote for it. It has
268 tests passing, no registry install, no live benchmark, no
paying customer, no validated repair, no measured savings, and no
real workflow run yet. See evidence-v0/README.md and
evidence-v0/INSTALL.md. It is separate from the meter install
above.

## Honest by design

- **No outcome labels, no cost-per-success.** Without accepted-outcome labels joined to traces, cost per successful outcome renders as UNKNOWN. An error-free trace is not an accepted outcome.
- **Missing usage is flagged, never zero-filled.** Calls with no token data are recorded at $0.00 and labeled unknown, with a loud warning — never presented as free.
- **Prices are versioned and dated.** Every report stamps the price-table vintage (currently v8, dated 2026-10-23); a warning fires when the table is older than 90 days.
- **Read-only.** The meter makes no network calls and exfiltrates no data. The ledger contains cost/token/timing metadata only — no prompts, completions, or tool payloads.

## Repository layout

For contributors — what lives where:

```
averth/            the package (tracker, importers, reporting, policy sim)
averth/grader/     Grader Gate v0.1.0 (averth grade ...) — see docs/grader-gate.md
tests/             624 passing, 1 skipped, including an adversarial chaos suite
pilot-sim/         clean-install prospect simulation (fake traces, all formats)
examples/          demo.py — simulated 2,000-ticket month across all five layers; validated-diagnoses/ — the 40-POC outreach-ready index plus all 43 counted A-lane POC files (see examples/validated-diagnoses/README.md for what the dollars are not)
docs/              QUICKSTART, PILOT, VALIDATION, and design docs
benchmark/         pinned-ticket benchmark + deployment-gate shadow harness
validation-traces/ saved trace fixtures with expected outputs
```

## Local verification

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,langchain,openai]'
.venv/bin/python -m pytest -q
```

Or prove the prospect path end to end (fresh venv, install from GitHub, fake production traces in all three formats, numeric receipt assertions):

```bash
./pilot-sim/run_prospect_sim.sh
```

## License

MIT. See `LICENSE`.
