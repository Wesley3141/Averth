"""Select 10 audit tasks from the cloned Terminal-Bench repo.

MANDATORY eligibility (all must hold; a task failing any of these is
not eligible at all):
- solution.sh present (oracle exists; reference acceptance is testable)
- tests/test_outputs.py present with >=1 test function
- Dockerfile FROM the common t-bench ubuntu-24-04 base

RANKING PREFERENCES (not eligibility — they only order the list):
- run-tests.sh is the stock boilerplate (only pytest install)
- tests do not call the network (no requests/urllib/socket/curl/wget/http)
- tests do not use randomness or wall-clock time (deterministic-friendly)
- no extra installs in run-tests.sh beyond pytest
- small: few test functions, short max_test_timeout_sec

SELECTION BIAS (Gate 1 Q10, declared): preferring tasks without
obvious randomness or time usage reduces environmental risk, but it
also biases the sample AWAY from tasks where nondeterminism is more
likely. The 10 selected tasks are a deliberately narrow,
deterministic-friendly sample; claims about grader nondeterminism
prevalence do NOT generalize beyond it.

Prints the ranked table plus the counts for each level (total,
mandatory-eligible, per-preference, clean). The coordinator picks 10
diverse ones.
"""
import os, re, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "..", "grader-gate-tb", "original-tasks")

STOCK_MARKERS = ["uv pip install pytest==8.4.1", "uv venv .tbench-testing"]
NET_RE = re.compile(r"\b(requests|urllib|socket|httpx|aiohttp)\b|"
                    r"curl|wget|https?://", re.IGNORECASE)
RAND_RE = re.compile(r"\b(random|randint|choice|shuffle|time\.sleep|"
                     r"datetime\.now|time\.time)\b")

# Same rule as chroot_runner.ALLOWED_BASE_IMAGES (Gate 1 re-run Q6-D):
# the token after FROM must be an exact allowed reference and the only
# token. A multi-stage `AS` form, a --platform flag, a digest pin, or
# a mere mention of the image in a comment does NOT count. Single-stage
# only: exactly ONE FROM instruction in the whole Dockerfile (Gate 1
# round-5 Q10).
ALLOWED_BASE_IMAGES = (
    "ghcr.io/laude-institute/t-bench/ubuntu-24-04:20250624",
    "ghcr.io/laude-institute/t-bench/ubuntu-24-04:latest",
)

# Frozen Gate 1 selection (coordinator-picked, diverse). The
# selection does not change; new checks only annotate it.
SELECTED_10 = [
    "jsonl-aggregator", "regex-log", "ilp-solver", "csv-to-parquet",
    "countdown-game", "classifier-debug", "pandas-sql-query",
    "huarong-dao-solver", "constraints-scheduling",
    "acl-permissions-inheritance",
]

SEED_RE = re.compile(
    r"random\.seed\s*\(|np\.random\.seed\s*\(|numpy\.random\.seed\s*\(|"
    r"random\.Random\s*\(|default_rng\s*\(\s*\d|seed\s*=\s*\d",
    re.IGNORECASE)
GEN_SCRIPT_RE = re.compile(r"([\w./$/-]*generat\w*\.py)", re.IGNORECASE)


def dockerfile_base_ok(dockerfile):
    """True iff the Dockerfile has EXACTLY ONE FROM instruction and it
    names exactly one of the allowed t-bench base images with a single
    token (single-stage only). Gate 1 round-5 Q10 data-quality caveat:
    the old code returned on the FIRST FROM instruction, so a
    multi-stage build whose first stage was allowed passed — it did
    not establish single-stage eligibility. A Dockerfile whose FROM
    is a different image but which mentions the allowed image in a
    comment (or anywhere else) does NOT validate."""
    froms: list[str] = []
    for raw in dockerfile.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"FROM\s+(.+)", line, re.IGNORECASE)
        if m:
            froms.append(m.group(1))
    if len(froms) != 1:
        return False
    ref_tokens = froms[0].split()
    ref = ref_tokens[0] if ref_tokens else ""
    return ref in ALLOWED_BASE_IMAGES and len(ref_tokens) == 1


def setup_randomness(task_dir, run_tests):
    """Setup-driven randomness for one task, from run-tests.sh only.

    Returns (kind, generator): kind is "none" (run-tests.sh does not
    invoke a data-generation script), "seeded" (it does, and the
    generator seeds its RNG), or "unseeded-regenerates" (it does, and
    no seeding is visible in the generator). A generator invoked by
    run-tests.sh but absent from disk is reported unseeded (seeding
    cannot be verified)."""
    invoked = GEN_SCRIPT_RE.findall(run_tests)
    if not invoked:
        return "none", ""
    for cand in invoked:
        base = os.path.basename(cand)
        for loc in (os.path.join(task_dir, "tests", base),
                    os.path.join(task_dir, base)):
            src = read(loc)
            if src:
                return ("seeded" if SEED_RE.search(src)
                        else "unseeded-regenerates"), base
        return "unseeded-regenerates", base + " (not on disk)"
    return "none", ""


def read(p):
    try:
        with open(p, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main():
    rows = []
    total = 0
    for name in sorted(os.listdir(ROOT)):
        d = os.path.join(ROOT, name)
        if not os.path.isdir(d):
            continue
        total += 1
        sol = os.path.isfile(os.path.join(d, "solution.sh"))
        tpath = os.path.join(d, "tests", "test_outputs.py")
        tests = read(tpath)
        n_tests = len(re.findall(r"^\s*def test_", tests, re.M))
        dockerfile = read(os.path.join(d, "Dockerfile"))
        base_ok = dockerfile_base_ok(dockerfile)
        # Mandatory eligibility: oracle + tests + base. (The old
        # version reported len(rows) as "eligible" while its docstring
        # listed stock/no-net/no-rand as criteria — those were ranking
        # preferences, not filters. The counts below separate them.)
        if not sol or not tests or n_tests == 0 or not base_ok:
            continue
        run_tests = read(os.path.join(d, "run-tests.sh"))
        stock = all(m in run_tests for m in STOCK_MARKERS)
        extra_install = bool(re.search(r"uv pip install (?!pytest)", run_tests))
        net = bool(NET_RE.search(tests))
        rand = bool(RAND_RE.search(tests))
        setup_rand, setup_gen = setup_randomness(d, run_tests)
        yaml = read(os.path.join(d, "task.yaml"))
        m = re.search(r"max_test_timeout_sec:\s*([\d.]+)", yaml)
        timeout = float(m.group(1)) if m else 9999
        cat = re.search(r"category:\s*(\S+)", yaml)
        cat = cat.group(1) if cat else "?"
        diff = re.search(r"difficulty:\s*(\S+)", yaml)
        diff = diff.group(1) if diff else "?"
        rows.append(dict(name=name, n=n_tests, stock=stock, extra=extra_install,
                         base=base_ok, net=net, rand=rand, timeout=timeout,
                         cat=cat, diff=diff, setup_randomness=setup_rand,
                         setup_gen=setup_gen))
    # Rank: stock, no-net, no-rand, no-extra, then fewest tests, shortest timeout
    def key(r):
        return (not r["stock"], r["net"], r["rand"], r["extra"],
                r["n"], r["timeout"])
    rows.sort(key=key)
    print(f"{'task':45s} {'n':>3} {'stock':5} {'net':5} {'rand':5} {'extra':5} {'t/o':>6}  cat/diff")
    for r in rows[:40]:
        print(f"{r['name']:45s} {r['n']:3d} {str(r['stock']):5} "
              f"{str(r['net']):5} {str(r['rand']):5} {str(r['extra']):5} {r['timeout']:6.0f}  {r['cat']}/{r['diff']}")
    clean = [r for r in rows if r["stock"] and not r["net"]
             and not r["rand"] and not r["extra"]]
    print(f"\ntotal task dirs: {total}")
    print(f"mandatory-eligible (oracle + tests + TB base): {len(rows)}")
    print(f"  stock run-tests.sh: {sum(1 for r in rows if r['stock'])}")
    print(f"  no network in tests: {sum(1 for r in rows if not r['net'])}")
    print(f"  no randomness/time in tests: {sum(1 for r in rows if not r['rand'])}")
    print(f"  no extra installs: {sum(1 for r in rows if not r['extra'])}")
    print(f"clean (all preferences): {len(clean)}")
    regen = [r for r in rows if r["setup_randomness"] != "none"]
    print(f"setup regenerates test inputs: {len(regen)} "
          f"({sum(1 for r in regen if r['setup_randomness'] == 'seeded')} seeded, "
          f"{sum(1 for r in regen if r['setup_randomness'] == 'unseeded-regenerates')} unseeded)")
    print("\nsetup randomness (frozen selected 10; selection unchanged):")
    by_name = {r["name"]: r for r in rows}
    clean_names = {r["name"] for r in clean}
    for name in SELECTED_10:
        r = by_name.get(name)
        if r is None:
            print(f"  {name:45s} NOT ELIGIBLE under fixed FROM parser!")
        else:
            gen = f" ({r['setup_gen']})" if r["setup_gen"] else ""
            print(f"  {name:45s} {r['setup_randomness']:22s}"
                  f"{'clean' if name in clean_names else 'not-clean'}{gen}")

if __name__ == "__main__":
    main()
