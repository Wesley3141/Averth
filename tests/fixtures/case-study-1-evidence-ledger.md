# Case-study ledger fixture

Source: `case-study-1/v0-run/evidence_ledger.json` at commit
`9b0396d` on the public `case-study-1` branch of this repository.

`case-study-1-evidence-ledger.json` preserves every source field except
`files`, the large Django workspace file-hash snapshot. No verdicts,
commands, observation digests, counts, or timestamps were changed.
The checks digest matches `try-it/fixtures/case-study-1-checks.json`.

This is a historical report-rendering fixture, not a new verification
run or a complete workspace snapshot. The try-it tests previously read
an absent `case-study-1/v0-run/evidence_ledger.json` from another branch,
which made ten tests fail in a fresh checkout of master.
