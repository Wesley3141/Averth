"""Grader Gate — deterministic QA gate for benchmark task graders.

Folded into Averth from the frozen wave-41 snapshot (Grader Gate
v0.1.0, not 1.0). Audits one Terminal-Bench / Harbor task's grader
(its pytest suite) with deterministic checks only: determinism,
reference acceptance, negative controls, and shortcut resistance
(no-op + stub probes; test-aware hardcoding is a static scan,
suspected only). No LLM judge. An audit DOES use the network at
build time (apt/PyPI inside the chroot, through the proxy); only
the selftest runs locally with no network.

Entry point: ``averth grade ...`` (``averth.cli.main`` forwards to
``averth.grader.ggate.main``). ``averth grade selftest`` runs the
bundled unit suite (no Docker needed).

TRUST WARNING: audit only tasks you have reviewed. With the
default chroot backend, task code runs as host root and can escape
the chroot; a malicious task compromises the host.

This is version 0.1.0, not 1.0: the wave-41 review panel returned
5 PASS / 3 FAIL, so the four FAIL drivers are still present in this
code. Read docs/grader-gate.md (limitations) before trusting any
result. There are no customers, deployments, or validation claims
for this tool.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
