"""Chroot execution backend for ggate — same public interface as runner.py.

METHOD CHANGE (parent-directed 2026-11-15, recorded honestly): Docker
container execution is blocked on this VM (setns blocked in the agent
userns; runc init bare EPERM in the host userns; nspawn blocked on the
sysfs mount). Audits run in a chroot of the Terminal-Bench base rootfs
instead. Isolation is weaker (host namespaces and network), but the
grader tests run inside the task's Ubuntu filesystem, so the four checks'
evidence is still real.

How it works:
- Pristine base rootfs: /home/hatch/ggate-chroot-base, extracted from
  laude-institute/t-bench/ubuntu-24-04:20250624 (3 layers, no whiteouts).
  The :latest tag was verified identical (same config + layer shas), so
  the acl task's FROM ...:latest resolves to the same base.
- build_image(task_dir, tag): copies the base to a per-run built root
  under /home/hatch/ggate-chroot-work/<tag>-<pid>-<uuid8>/built
  (namespaced per run, fix round 2026-11-22 R8 F8 — the old shared
  <tag>/built let concurrent same-tag audits rmtree each other's
  root), copies the task to
  /ggate-task and its tests to /tests inside it, parses the task
  Dockerfile and applies FROM/WORKDIR/ENV/COPY/RUN verbatim inside the
  chroot, then installs pytest. The host task dir is NEVER mounted — the
  read-only guarantee holds by construction (copy-in/discard).
  WORKDIR tracking starts from the BASE IMAGE's WorkingDir (read from
  the base tarball's image config, usually /app — Gate 1 wave 17):
  the old "/" seed made every probe run from / while the oracle's
  effective CWD in Docker is /app, so relative-path solutions wrote
  to the wrong place (Wave B: 10 probe-CWD artifacts).
- Each probe runs in a FRESH copy of the built root (plain cp -a;
  reflink is not supported on this fs), because probes are stateful (the
  oracle writes outputs) and the Docker design gives each probe a fresh
  container. The copy is deleted after the probe. Every probe copy is
  re-normalized to uid/gid 0:0 and its root re-chmodded 0755 (Gate 1
  wave 17): shutil.copytree does NOT preserve ownership, so fresh
  copies arrive with the overflow gid 65534 and shadow-utils
  (useradd/groupadd) fails rewriting /etc/passwd, and the base
  rootfs's 2770 root dir made runuser exec fail with "Permission
  denied" for any non-root user (Wave B: 6 ACL artifacts).
- /dev/null, /dev/zero, /dev/urandom, /dev/full are bind-mounted into
  each chroot (mknod is blocked on this VM, so device nodes cannot be
  created; bind mounts work). /proc is mounted (procfs) and /dev/fd is
  a symlink to /proc/self/fd (plus /dev/stdin|stdout|stderr), so bash
  process substitution <(...) works (Gate 1 wave 17: without it the
  log-summary-date-ranges solution loop and the tree-directory-parser
  build-time hash failed with "/dev/fd/63: No such file or directory").
  A devpts mount is present (apt complains "Is /dev/pts mounted?"
  without it). Mounts do not
  persist across exec calls on this VM, so every mount is created and
  removed inside the single process that uses it.
- Network: the chroot shares the host netns; proxy env vars are passed
  by NAME only (values inherited from this process's env, never on the
  command line or in logs).

TRUST BOUNDARY (fix round 2026-11-22, R8 F1): the chroot is NOT a
sandbox. Task code (Dockerfile RUN steps, solution.sh, run-tests.sh,
the task's own tests) runs as host root in the host pid, mount, and
network namespaces, and the host /proc is mounted inside the chroot,
so task code can walk out through /proc/<host-pid>/root and read or
write host files. Audit only tasks you have reviewed; any task code
runs as host root and can escape the chroot; a malicious task
compromises the host. A proc mount with hidepid=2,subset=pid was
tried and does NOT close this: root inside the chroot still lists
/proc/1/root, and subset=pid breaks /dev/fd (bash process
substitution fails), so the mount stays plain proc and the warning
above is the mitigation. User namespaces / bwrap were not attempted
(blocked on this VM).

Known fidelity deltas vs Docker (recorded, not hidden):
- /ggate-task and /tests are writable copies, not read-only mounts (the
  read-only remount is blocked). A solution that wrote into its own task
  dir would succeed here and fail under Docker. The selected tasks'
  solutions write to /app (absolute) or the WORKDIR, so this does not
  affect them; it is noted for the record.
- The oracle's outputs persist only within a single probe copy, exactly
  as a fresh Docker container would behave.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import uuid

from .runner import (
    JUNIT_PATH,
    MAX_ARG_STRLEN,
    RunnerError,
    SAFE_CMD_BYTES,
    _is_skipped_path,
    dockerfile_copy_dest_dirs,
    _PROXY_VARS,
    _parse_absent_check,
    _parse_meta_markers,
    _parse_stub_markers,
    _parse_stub_stage_markers,
    _parse_variant_markers,
    _test_file_hashes,
    base_probe_result,
    check_inventory,
    check_inventory_exact,
    classify_pytest_run,
    expected_test_inventory,
    grading_preparation,
    merge_verdicts,
    parse_collect_only_output,
    parse_copy_args,
    parse_pytest_junit,
    parse_pytest_verbose,
    run_summary,
)

BASE_ROOT = "/home/hatch/ggate-chroot-base"
BASE_TARBALL = "/home/hatch/tb-base-20250624.tar"
WORK_ROOT = "/home/hatch/ggate-chroot-work"
DEV_NODES = ("null", "zero", "urandom", "full")

# Mounts table read for mounted-path exclusion (Gate 1 wave 18 Q3).
# Tests may point this at a synthetic mounts file.
_PROC_MOUNTS = "/proc/mounts"

# Top-level directories never copied into a disposable collect copy
# (Gate 1 round-4 / wave 18 floor): the probe root has device nodes
# bind-mounted under dev/ and /proc mounted, and sys/ is excluded
# defensively. Kept as the floor under the mounted-path exclusion,
# which covers mounts at ANY depth.
_TOP_LEVEL_MOUNTS = frozenset({"dev", "proc", "sys"})

# Narrow skip list (Gate 1 Q7): inputs, caches, /proc, /sys, /dev only.
# A legitimate oracle deliverable under /tmp, /var, /usr or /etc must
# NOT be silently excluded from touched detection.
SKIP_PREFIXES = (
    "/tests", "/ggate-task",
    "/proc", "/sys", "/dev", "/root/.cache", "/root/.pytest_cache",
)

DEFAULT_TIMEOUT_S = 600

# tag -> {"root", "workdir", "env", "instructions", "python_version",
#         "pytest_version"}
_IMAGES: dict[str, dict] = {}

# tag -> per-run work directory (fix round 2026-11-22, R8 F8).
# Set when a build starts so evict_image can remove a partial run
# directory even when the build failed before _IMAGES was populated.
_RUN_DIRS: dict[str, str] = {}

_BASE_IDENTITY: dict | None = None


def _base_identity() -> dict:
    """Identity of the pristine base rootfs: the source tarball's
    sha256, its config sha and layer shas (read from the tarball
    manifest). Cached per process. Recorded in every audit's
    environment record (Gate 1 Q6)."""
    global _BASE_IDENTITY
    if _BASE_IDENTITY is not None:
        return _BASE_IDENTITY
    rec: dict = {"tarball": BASE_TARBALL}
    try:
        h = hashlib.sha256()
        with open(BASE_TARBALL, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        rec["tarball_sha256"] = h.hexdigest()
        with tarfile.open(BASE_TARBALL) as tf:
            manifest = json.loads(tf.extractfile("manifest.json").read())
            entry = manifest[0]
            rec["config_sha256"] = entry["Config"].rsplit(".", 1)[0]
            rec["layer_shas"] = [
                layer.rsplit(".", 1)[0].split("/")[-1]
                for layer in entry["Layers"]
            ]
    except Exception as exc:  # noqa: BLE001 - record, don't fail
        rec["identity_error"] = str(exc)[:300]
    _BASE_IDENTITY = rec
    return rec


_BASE_CONFIG: dict | None = None


def _base_config() -> dict:
    """The base image's OCI config JSON (parsed from the tarball
    manifest's Config blob), cached per process. {} when the
    tarball or the config cannot be read — the caller treats that
    as unknown, never as a default."""
    global _BASE_CONFIG
    if _BASE_CONFIG is not None:
        return _BASE_CONFIG
    cfg: dict = {}
    try:
        with tarfile.open(BASE_TARBALL) as tf:
            manifest = json.loads(tf.extractfile("manifest.json").read())
            cfg = json.loads(
                tf.extractfile(manifest[0]["Config"]).read())
            if not isinstance(cfg, dict):
                cfg = {}
    except Exception:  # noqa: BLE001 - record, don't fail
        cfg = {}
    _BASE_CONFIG = cfg
    return cfg


def _base_workdir() -> dict:
    """The base image's effective WORKDIR (Gate 1 wave 17): the
    WORKDIR every probe must start from unless the task Dockerfile
    changes it. Read from the base image config's WorkingDir — the
    same value Docker itself uses as the image's default working
    directory — so the chroot seed matches Docker exactly.

    Returns {"workdir": str | None, "source": str}:
    - WorkingDir present: {"workdir": <value>,
      "source": "base-image-config:<value>"}.
    - Config readable but no WorkingDir: {"workdir": "/",
      "source": "docker-default:/"} (Docker defaults to / when the
      image sets no WorkingDir).
    - Config unreadable: {"workdir": None,
      "source": "unknown: base image config unreadable"} — the
      caller seeds "/" but records workdir_unknown, and the audit
      fails closed on the affected checks instead of trusting an
      unverified CWD.
    """
    cfg = _base_config()
    if not cfg:
        return {"workdir": None,
                "source": "unknown: base image config unreadable"}
    inner = cfg.get("config") or {}
    wd = inner.get("WorkingDir")
    if isinstance(wd, str) and wd:
        return {"workdir": wd, "source": f"base-image-config:{wd}"}
    return {"workdir": "/", "source": "docker-default:/"}


def image_record(image_tag: str, task_dir: str) -> dict:
    """Full environment record for a chroot-built task root (Gate 1 Q6):
    base-rootfs identity, applied Dockerfile instructions, working
    directory, environment, Python interpreter version, pytest version,
    and test-file hashes."""
    info = _IMAGES.get(image_tag, {})
    return {
        "backend": "chroot",
        "image_tag": image_tag,
        "base_rootfs": BASE_ROOT,
        "base_identity": _base_identity(),
        "from_ref": info.get("from_ref"),
        "applied_instructions": info.get("instructions", []),
        "workdir": info.get("workdir"),
        # Gate 1 wave 17: the WORKDIR the probes actually ran from
        # is only meaningful against the effective Docker WORKDIR
        # (base image WorkingDir + task Dockerfile WORKDIRs). The
        # seed, its source, and the unknown-flag let the audit
        # cross-check the probe CWD and fail closed when it cannot
        # be verified. probe_capabilities is the live verification
        # (user switching + /dev/fd) run in a disposable probe copy
        # at build time; a backend that predates it records None.
        "base_workdir": info.get("base_workdir"),
        "workdir_source": info.get("workdir_source"),
        "workdir_unknown": info.get("workdir_unknown"),
        "probe_capabilities": info.get("probe_capabilities"),
        "env": info.get("env", {}),
        "python_version": info.get("python_version"),
        "pytest_version": info.get("pytest_version"),
        "pytest_required": info.get("pytest_required"),
        "pytest_fidelity": info.get("pytest_fidelity"),
        "grader_setup": info.get("grader_setup"),
        "test_deps": info.get("test_deps"),
        "test_deps_installed_versions": info.get(
            "test_deps_installed_versions", {}),
        "test_deps_fidelity": info.get("test_deps_fidelity"),
        # Wave 15 / Fix 3: COPY destination dirs, parsed at
        # image-record time from the task Dockerfile (see
        # runner.dockerfile_copy_dest_dirs); recorded here so the
        # audit's cwd_policy can cite them. Seeded with the base
        # image's WORKDIR (Gate 1 wave 17): a `COPY ./` under the
        # base WORKDIR /app lands in /app, not /.
        "task_data_dirs": (info.get("task_data_dirs")
                           or dockerfile_copy_dest_dirs(
                               task_dir,
                               info.get("base_workdir") or "/")),
        "test_file_hashes": _test_file_hashes(task_dir),
    }


def available() -> bool:
    # Fix round 2026-11-22 (R8 F6): the chroot backend needs root
    # (mount/chroot as uid 0). Without the euid check a non-root
    # operator passed available() and died midway with an opaque
    # mount/chroot error instead of a clear refusal.
    return (os.geteuid() == 0 and shutil.which("chroot") is not None
            and os.path.isdir(BASE_ROOT))


def require_root() -> None:
    """Raise RunnerError unless this process runs as root (euid 0).

    Called by ggate.main before EXECUTOR.available() so the refusal
    names the fix (sudo or --backend docker) instead of the generic
    backend-unavailable message.
    """
    if os.geteuid() != 0:
        raise RunnerError(
            "chroot backend requires root (euid 0); re-run with sudo "
            "or use --backend docker")


# Build-progress hook (fix round 2026-11-22, R6 F5): ggate sets a
# callable via set_build_progress() for the build_image call so the
# operator sees per-step progress ("copying base rootfs ...",
# "RUN ...", "installing pytest ...") instead of one silent
# "building image ..." line for the whole apt-bound build. None
# means silent (unit tests, library callers). The hook is module
# global and single-threaded: audits run one build at a time.
_BUILD_PROGRESS = None


def set_build_progress(fn) -> None:
    """Set (or clear, with None) the build-progress callback."""
    global _BUILD_PROGRESS
    _BUILD_PROGRESS = fn


def _progress(msg: str) -> None:
    """Best-effort build-progress emit; never raises."""
    fn = _BUILD_PROGRESS
    if fn is None:
        return
    try:
        fn(msg)
    except Exception:
        pass


def _run_dir_for(image_tag: str) -> str:
    """Per-run work directory for a tag (fix round 2026-11-22,
    R8 F8): WORK_ROOT/<tag>-<pid>-<uuid8>. The sanitized tag alone
    used to be the directory, so two concurrent audits of the same
    task — or two tasks sanitizing to the same tag — shared one
    built root and build_image's rmtree could delete a root another
    audit was probing. The tag stays the display name and the
    _IMAGES key; only the directory is namespaced."""
    return os.path.join(
        WORK_ROOT,
        f"{image_tag}-{os.getpid()}-{uuid.uuid4().hex[:8]}")


def evict_image(image_tag: str) -> None:
    """Evict a built image from _IMAGES and remove its per-run
    work directory (fix round 2026-11-22, R8 F8). Called when an
    audit finishes or its build fails, so a failed build cannot
    leave a stale partial root registered for later reuse, and a
    finished audit does not leave its 100+ MB built root on disk.
    Only removes directories under WORK_ROOT; a test-planted
    _IMAGES entry pointing elsewhere is popped but not deleted.
    """
    info = _IMAGES.pop(image_tag, None)
    run_dir = _RUN_DIRS.pop(image_tag, None)
    if not run_dir and info:
        run_dir = os.path.dirname(info.get("root") or "")
    if not run_dir:
        return
    work_real = os.path.realpath(WORK_ROOT)
    if os.path.realpath(run_dir).startswith(work_real + os.sep):
        shutil.rmtree(run_dir, ignore_errors=True)


# Interface compatibility with runner.py (ggate.py calls these names).
docker_available = available


def _strip_proxy_userinfo(url: str) -> str:
    """Drop any userinfo (username:password@) from a proxy URL.

    Fix round 2026-11-22 (R8 observation): proxy vars are passed
    into the chroot env, where root task code can read them
    (printenv, /proc/self/environ). A proxy URL embedding
    credentials would hand them to the audited task. The host,
    port, and path are kept — only the credentials are removed.
    """
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.username and not parts.password:
        return url
    host = parts.hostname or ""
    if parts.port is not None:
        try:
            host += f":{parts.port}"
        except ValueError:
            pass
    netloc = host
    return urlunsplit((parts.scheme, netloc, parts.path,
                       parts.query, parts.fragment))


def _proxy_env() -> dict[str, str]:
    """Proxy vars present in this process's env (values never logged).

    Fix round 2026-11-22 (R8 observation): userinfo is stripped
    from proxy URLs before they are passed into the chroot, so
    proxy credentials never reach task code.
    """
    return {v: _strip_proxy_userinfo(os.environ[v])
            for v in _PROXY_VARS if v in os.environ}


def _base_env() -> dict[str, str]:
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "TEST_DIR": "/tests",
    }


def _exec_in_root(root: str, workdir: str, env: dict[str, str],
                  argv: list[str], timeout_s: int) -> tuple[int, str]:
    """Run argv inside the chroot at workdir. Returns (rc, combined out).

    The command is passed as argv (no host-side shell), so no quoting
    hazards. The in-chroot cwd is set via a bash wrapper: chroot has no
    --chdir option. The process runs in its own session
    (start_new_session=True) so a timeout kills the WHOLE process group
    (chroot + bash + pytest + children) via killpg — a timeout on the
    direct child alone does not terminate its descendants (Gate 1 Q6-E).
    Returns rc=-1 on timeout.
    """
    cmd = [
        "chroot", root, "/bin/bash", "-c",
        'cd "$1"; shift; exec "$@"', "_", workdir,
    ] + argv
    # Wave 15 / Fix 1 defense in depth: a single argv element over
    # MAX_ARG_STRLEN makes execve fail with E2BIG; raise a named
    # RunnerError instead of letting Popen raise a bare OSError
    # [Errno 7] that kills the audit with no report. The kernel
    # limit counts the terminating NUL byte, so an element of
    # exactly MAX_ARG_STRLEN payload bytes already needs one more
    # byte and is rejected here (Gate 1 wave 16 / Fix 1, Q3).
    for el in cmd:
        n = len(el.encode("utf-8", "surrogatepass"))
        if n + 1 > MAX_ARG_STRLEN:
            raise RunnerError(
                "chroot argv element too long: "
                f"{n} bytes needs {n + 1} with the terminating NUL, "
                f"over MAX_ARG_STRLEN {MAX_ARG_STRLEN} "
                f"(command {argv[0]!r}, element starts {el[:80]!r}); "
                "refusing to exec instead of failing with a bare "
                "OSError [Errno 7] Argument list too long"
            )
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, env=env, start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        out, _ = proc.communicate()
        return -1, out + f"\nTIMEOUT after {timeout_s}s: chroot {root} {' '.join(argv)}"


def _ensure_dev_fd_links(root: str) -> None:
    """Create the /dev/fd + /dev/std{in,out,err} symlinks inside
    the chroot (Gate 1 wave 17): /dev/fd -> /proc/self/fd and the
    three std links -> /proc/self/fd/{0,1,2}, the layout a stock
    Ubuntu /dev carries. Bash process substitution <(...) opens
    /dev/fd/63, so without these links (and a mounted /proc) it
    fails with "/dev/fd/63: No such file or directory" (Wave B:
    log-summary-date-ranges, tree-directory-parser). Idempotent:
    a link already pointing at the right target is left alone; a
    stale entry of any other kind is replaced. A dangling link is
    harmless when /proc is not mounted — opens fail ENOENT either
    way, and the build-time capability check reports it."""
    dev = os.path.join(root, "dev")
    os.makedirs(dev, exist_ok=True)
    for name, target in (
            ("fd", "/proc/self/fd"),
            ("stdin", "/proc/self/fd/0"),
            ("stdout", "/proc/self/fd/1"),
            ("stderr", "/proc/self/fd/2")):
        path = os.path.join(dev, name)
        try:
            if os.path.islink(path) and os.readlink(path) == target:
                continue
            if os.path.lexists(path):
                os.unlink(path)
            os.symlink(target, path)
        except OSError:
            pass


def _mount_devs(root: str) -> None:
    """Bind-mount the minimal device nodes into the chroot, plus a
    devpts mount (apt complains "Is /dev/pts mounted?" without it;
    the mount itself is harmless and some tools need a pty), plus a
    proc mount with the /dev/fd symlinks (Gate 1 wave 17 — see
    _ensure_dev_fd_links). The proc mount is best-effort: if it
    fails, the mount is simply absent and the build-time
    capability check (dev_fd_ok) reports it, so the audit fails
    closed instead of silently grading against a broken /dev/fd."""
    for node in DEV_NODES:
        target = os.path.join(root, "dev", node)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if not os.path.exists(target):
            open(target, "a").close()
        # Fix round 2026-11-22 (R8 F6): a failed bind mount used to
        # raise a raw CalledProcessError out of build_image; convert
        # it to RunnerError so mount failures surface as runner
        # errors, not raw subprocess exceptions.
        try:
            subprocess.run(
                ["mount", "--bind", f"/dev/{node}", target],
                capture_output=True, check=True, timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            raise RunnerError(
                f"bind-mount of /dev/{node} into chroot failed "
                f"(rc={exc.returncode}); the chroot backend needs "
                f"root and mount privileges: "
                f"{exc.stderr.decode('utf-8', 'replace').strip()[:200]}"
            ) from exc
    pts = os.path.join(root, "dev", "pts")
    os.makedirs(pts, exist_ok=True)
    subprocess.run(
        ["mount", "-t", "devpts", "devpts", pts],
        capture_output=True, timeout=60,
    )
    proc = os.path.join(root, "proc")
    os.makedirs(proc, exist_ok=True)
    # NOTE (fix round 2026-11-22, R8 F1): the proc mount stays a
    # plain host-proc mount. hidepid=2,subset=pid was verified live
    # NOT to close the /proc/<host-pid>/root escape (probes run as
    # root, and root sees all processes under hidepid), and
    # subset=pid breaks /dev/fd (bash process substitution fails),
    # so the hardened mount is strictly worse. The trust warning
    # in the module docstring / ggate help is the mitigation.
    subprocess.run(
        ["mount", "-t", "proc", "proc", proc],
        capture_output=True, timeout=60,
    )
    _ensure_dev_fd_links(root)


class CleanupError(RunnerError):
    """A probe/collect root could not be unmounted or deleted (Gate 1
    wave 18 Q3). Raised instead of silently leaving the tree behind:
    a failed unmount or a surviving directory after rmtree is a
    real leftover, and the caller (or the audit report) must see it.
    Subclasses RunnerError so existing RunnerError handling still
    applies."""


def _read_mount_points(mounts_file: str | None = None) -> set[str] | None:
    """Mount points from the mounts table, realpath-normalized.
    Returns None when the table cannot be read (callers then treat
    the mounted set as empty — the pre-copy special-file scan and
    verified cleanup still protect the copy, but a mount the table
    would have revealed is not excluded). /proc/mounts encodes
    spaces/tabs/newlines/backslashes as octal escapes; decode
    \\040/\\011/\\012 before \\134 so a literal backslash followed
    by digits is not double-decoded."""
    path = mounts_file if mounts_file is not None else _PROC_MOUNTS
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    out: set[str] = set()
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        mp = (parts[1].replace("\\040", " ").replace("\\011", "\t")
              .replace("\\012", "\n").replace("\\134", "\\"))
        out.add(os.path.realpath(mp))
    return out


def _mounted_paths_under(root: str,
                         mounts: set[str] | None = None) -> set[str]:
    """Mount points at or below root (excluding root itself), from
    the mounts table (Gate 1 wave 18 Q3). These are the paths a copy
    or a manifest walk must never descend into: a mount at ANY depth
    (not just top-level dev/proc/sys) shadows the underlying tree,
    and copying it would copy the live mounted filesystem instead
    of the probe content. An unreadable mounts table yields an
    empty set (see _read_mount_points)."""
    if mounts is None:
        mounts = _read_mount_points()
    if not mounts:
        return set()
    root_real = os.path.realpath(root)
    prefix = root_real + os.sep
    return {m for m in mounts if m.startswith(prefix)}


def _is_under_any(path: str, roots: set[str]) -> bool:
    """True if path is one of roots or lies below one of them.
    Both sides must already be normalized the same way (realpath)."""
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def _special_file_kind(mode: int) -> str | None:
    """Human-readable kind for an unsupported special file, else
    None. Regular files, directories and symlinks are copyable;
    anything else (FIFO, socket, device) is not (Gate 1 wave 18
    Q3)."""
    import stat as _stat
    if _stat.S_ISFIFO(mode):
        return "named pipe (FIFO)"
    if _stat.S_ISSOCK(mode):
        return "socket"
    if _stat.S_ISCHR(mode):
        return "character device"
    if _stat.S_ISBLK(mode):
        return "block device"
    return None


def _copy_ignore_for(source_root: str, mounted: set[str],
                     top_level: frozenset[str] = frozenset()):
    """shutil.copytree ignore callable (Gate 1 wave 18 Q3): exclude
    the top-level floor (dev/proc/sys, when given) at the source
    root itself, plus every actually-mounted path at ANY depth.
    Mounted subtrees are pruned from the descent, so copytree never
    walks into a live mounted filesystem. The top-level floor is
    scoped to the source root so a nested dir named dev/proc/sys
    (real content) is still copied."""
    src_real = os.path.realpath(source_root)

    def _ignore(dirpath, names):
        ignored: set[str] = set()
        d_real = os.path.realpath(dirpath)
        if d_real == src_real:
            ignored.update(n for n in names if n in top_level)
        for name in names:
            if _is_under_any(os.path.join(d_real, name), mounted):
                ignored.add(name)
        return ignored

    return _ignore


def _check_copy_source(source_root: str, mounted: set[str],
                       top_level: frozenset[str] = frozenset()) -> None:
    """Pre-copy scan (Gate 1 wave 18 Q3): walk the source once and
    reject unsupported special files BEFORE any copy starts — a FIFO,
    socket or device outside the excluded paths raises RunnerError
    naming the path, never silently skipped, never a partial copy.
    Excluded subtrees (top-level floor + mounted paths) are pruned,
    so special files inside a mounted tree are not flagged: that
    tree is not copied at all. Symlinks pass (copytree copies the
    link, never the target). An unreadable or missing source is a
    RunnerError too — fail closed before copying."""
    import stat as _stat
    src_real = os.path.realpath(source_root)
    try:
        st = os.lstat(src_real)
    except OSError as exc:
        raise RunnerError(
            f"copy source {source_root!r} is not readable: {exc}")
    kind = _special_file_kind(st.st_mode)
    if kind is not None:
        raise RunnerError(
            f"unsupported special file in copy source: "
            f"{source_root!r} is a {kind} — refusing to copy "
            f"(Gate 1 wave 18 Q3)")
    if not _stat.S_ISDIR(st.st_mode):
        return
    for dirpath, dirnames, filenames in os.walk(
            src_real, topdown=True, followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            if dirpath == src_real and d in top_level:
                dirnames.remove(d)
                continue
            if _is_under_any(full, mounted):
                dirnames.remove(d)
        for name in filenames:
            full = os.path.join(dirpath, name)
            if _is_under_any(full, mounted):
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            kind = _special_file_kind(st.st_mode)
            if kind is not None:
                raise RunnerError(
                    f"unsupported special file in copy source: "
                    f"{full!r} is a {kind} — refusing to copy "
                    f"(Gate 1 wave 18 Q3)")


def _unmount_devs(root: str) -> None:
    # Unmount /proc first (Gate 1 wave 17): it was mounted by
    # _mount_devs alongside the device nodes. Every target is
    # attempted (Gate 1 wave 18 Q3): a mount that was never
    # established, or was already released, reports "not mounted"
    # / "no mount point specified" (umount rc 32) — benign, not a
    # failure — so a copy-time failure before _mount_devs ran does
    # not turn into a spurious cleanup error. Any OTHER nonzero
    # return code, a umount that did not run, or a mount that is
    # still present afterwards raises CleanupError listing every
    # failed target: a failed unmount must not silently leave a
    # live mount behind.
    targets = [os.path.join(root, "proc"),
               os.path.join(root, "dev", "pts")]
    targets += [os.path.join(root, "dev", node) for node in DEV_NODES]
    failures: list[str] = []
    for target in targets:
        try:
            res = subprocess.run(
                ["umount", target], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{target}: umount did not run: {exc}")
            continue
        if res.returncode == 0:
            if os.path.ismount(target):
                failures.append(
                    f"{target}: umount returned 0 but the mount is "
                    f"still present")
            continue
        err = (res.stderr or b"").decode("utf-8", "replace").strip()
        if "not mounted" in err or "no mount point" in err:
            continue
        failures.append(
            f"{target}: umount rc={res.returncode}: {err}")
    if failures:
        raise CleanupError("unmount failed: " + "; ".join(failures))


def _teardown_root(root: str) -> None:
    """Unmount + delete a probe/collect root, reporting every
    failure (Gate 1 wave 18 Q3). Both steps always run; failures
    are combined into one CleanupError so a failed unmount cannot
    hide a failed deletion (or vice versa). Called from the
    _probe_root / _disposable_copy finally blocks, so a cleanup
    failure propagates (chained to any in-body exception) instead
    of silently leaving a tree behind."""
    errors: list[str] = []
    try:
        _unmount_devs(root)
    except CleanupError as exc:
        errors.append(str(exc))
    try:
        _remove_tree(root)
    except CleanupError as exc:
        errors.append(str(exc))
    if errors:
        raise CleanupError("; ".join(errors))


def _remove_tree(path: str) -> None:
    """Best-effort removal of a probe/collect root (Gate 1 wave 18):
    make every directory owner-writable first, then rmtree. A
    copied /proc tree carries 0555 directories, and on this host's
    work filesystem plain rmtree(ignore_errors=True) silently fails
    to remove them even as root (verified live: rm -rf exits 1 with
    EACCES, the tree stays — the round-4 guard runaway had to be
    cleared with chmod -R u+w first). Directories only: unlinking a
    file needs write permission on its parent directory, never on
    the file itself, so file modes are left untouched — and a
    bind-mounted device node (a file) is never re-moded. Symlinks
    are never followed or chmodded. Runs AFTER _unmount_devs, so the
    mount points are normally plain empty directories by then; if
    an unmount failed, the chmod attempts on the live pseudo-fs
    fail silently (procfs/sysfs reject chmod) and the rmtree then
    fails exactly as it would have before — no worse. This cannot
    help a copy whose process was SIGKILLed mid-copytree (no
    finally runs at all); such an orphan still needs the manual
    chmod -R u+w + rm -rf cleanup.
    Gate 1 wave 18 Q3: deletion is VERIFIED — if the tree still
    exists after rmtree, raise CleanupError naming it instead of
    silently returning (a failed unmount leaves a live mount the
    rmtree cannot remove; the caller must hear about it). The
    chmod walk prunes actually-mounted subtrees, so teardown never
    descends into a live mount that failed to unmount."""
    import stat as _stat
    root_real = os.path.realpath(path)
    mounted = _mounted_paths_under(root_real)
    try:
        for dirpath, dirnames, _filenames in os.walk(
                root_real, topdown=True, followlinks=False):
            for d in list(dirnames):
                if _is_under_any(os.path.join(dirpath, d), mounted):
                    dirnames.remove(d)
            try:
                st = os.lstat(dirpath)
            except OSError:
                continue
            if _stat.S_ISLNK(st.st_mode):
                continue
            try:
                os.chmod(dirpath,
                         _stat.S_IMODE(st.st_mode) | 0o200)
            except OSError:
                pass
    except OSError:
        pass
    shutil.rmtree(root_real, ignore_errors=True)
    if os.path.lexists(root_real):
        raise CleanupError(
            f"removal failed: {path!r} still exists after rmtree")


@contextlib.contextmanager
def _probe_root(tag: str):
    """Fresh copy of the built root for one probe; deleted afterwards."""
    built = _IMAGES[tag]["root"]
    # Fix round 2026-11-22 (R8 F8): probe/collect dirs live beside
    # the built root inside its per-run directory, not under a
    # shared WORK_ROOT/<tag> — two concurrent same-tag audits must
    # never share a directory. Deriving from the built root keeps
    # test-planted _IMAGES entries (roots under WORK_ROOT/<tag>)
    # working unchanged.
    probe = os.path.join(os.path.dirname(built),
                         "probe-" + uuid.uuid4().hex[:12])
    os.makedirs(os.path.dirname(probe), exist_ok=True)
    # Gate 1 wave 18 Q3: same shape as _disposable_copy — the
    # pre-copy scan rejects special files before any copy starts,
    # actually-mounted paths at any depth are excluded from the
    # copy, and the ENTIRE copy operation (copytree + ownership
    # normalization + root-mode repair + _mount_devs) sits inside
    # try/finally, so a copy-time failure still tears the partial
    # probe down instead of leaving it on disk. A copy failure is
    # a RunnerError, not a bare shutil error.
    mounted = _mounted_paths_under(built)
    _check_copy_source(built, mounted)
    try:
        try:
            shutil.copytree(built, probe, symlinks=True,
                            ignore=_copy_ignore_for(built, mounted))
            # Gate 1 wave 17: copytree does NOT preserve ownership —
            # fresh files arrive with the overflow gid 65534, so
            # shadow-utils (useradd/groupadd) fails rewriting
            # /etc/passwd in the copy even though the built root was
            # normalized at build time; and the copied root dir keeps
            # the base rootfs's 2770 mode, so a non-root user cannot
            # traverse / and runuser exec fails with "Permission
            # denied" (Wave B ACL artifacts). Re-normalize ownership
            # and re-apply the traversable root mode on every probe
            # copy (cheap: a full walk of the base takes ~0.1 s).
            _normalize_ownership(probe)
            try:
                os.chmod(probe, 0o755)
            except OSError:
                pass
        except (shutil.Error, OSError) as exc:
            raise RunnerError(
                f"probe copy of {built!r} failed: {exc}") from exc
        _mount_devs(probe)
        yield probe
    finally:
        _teardown_root(probe)


@contextlib.contextmanager
def _disposable_copy(source_root: str, tag: str):
    """A disposable copy of an EXISTING probe root (Gate 1 round-4
    Q6A): collect-only runs here, in a copy of the post-setup state,
    so collection-time side effects (module-level imports, fixtures,
    conftest code) cannot change the probe root subsequently used for
    the grading run. Deleted afterwards. Separate from _probe_root,
    which copies the BUILT root; this copies a probe root."""
    copy = os.path.join(os.path.dirname(source_root),
                        "collect-" + uuid.uuid4().hex[:12])
    os.makedirs(os.path.dirname(copy), exist_ok=True)
    # Copy everything EXCEPT the top-level dev/, proc/ and sys/
    # directories: the probe root has the device nodes bind-mounted
    # under dev/ (null, zero, urandom, full), and copying /dev/zero
    # as a regular file reads an infinite stream (a runaway copy
    # filled 443 GB before it was killed, Gate 1 round-4 fix wave
    # 4) — and, since wave 17 mounts /proc into the probe root,
    # the same hazard via /proc: every run_pytest call copied the
    # live host /proc (round-4 guard repro8 wrote 362 GB logical
    # from /proc/1/task/1/pagemap before it was killed, Gate 1
    # wave 18). sys/ is not currently mounted but is excluded
    # defensively, so no mounted pseudo-filesystem is ever walked
    # into a copy. _mount_devs re-binds the nodes and re-mounts
    # proc into the copy below, so none of the three is needed
    # from the source. The ignore is scoped to the source root
    # itself so a nested dir named dev/proc/sys (if one ever
    # exists) is still copied.
    # Gate 1 wave 18 Q3: the top-level floor is NOT enough — a
    # mount (or a special file) at ANY depth below the source root
    # broke the same way (a FIFO at <probe-root>/run/virtual made
    # copytree raise SpecialFileError and left the partial
    # collect-* dir behind, because the try/finally started AFTER
    # copytree). So: (1) _mounted_paths_under reads /proc/mounts
    # and every actually-mounted path below the source root is
    # excluded from the copy at any depth, on top of the floor;
    # (2) _check_copy_source walks the source FIRST and rejects
    # unsupported special files (FIFO/socket/device) with a
    # RunnerError before any copy starts; (3) the ENTIRE copy
    # operation — copytree + ownership normalization + root-mode
    # repair + _mount_devs — sits inside try/finally, so a
    # copy-time exception still tears the partial destination
    # down via _teardown_root (verified unmount + verified
    # removal, CleanupError on failure).
    mounted = _mounted_paths_under(source_root)
    _check_copy_source(source_root, mounted, _TOP_LEVEL_MOUNTS)
    try:
        try:
            shutil.copytree(source_root, copy, symlinks=True,
                            ignore=_copy_ignore_for(
                                source_root, mounted, _TOP_LEVEL_MOUNTS))
            # Gate 1 wave 17: same ownership/mode repair as
            # _probe_root — copytree does not preserve ownership,
            # so a collect-only run that switches users or rewrites
            # /etc files would hit the same overflow-gid /
            # non-traversable-root failures. (The top-level dev/ is
            # excluded from this copy by design, so the /dev/fd
            # links are recreated by _mount_devs below.)
            _normalize_ownership(copy)
            try:
                os.chmod(copy, 0o755)
            except OSError:
                pass
        except (shutil.Error, OSError) as exc:
            raise RunnerError(
                f"disposable copy of {source_root!r} failed: "
                f"{exc}") from exc
        _mount_devs(copy)
        yield copy
    finally:
        _teardown_root(copy)


def _env_for(tag: str) -> dict[str, str]:
    env = _base_env()
    env.update(_proxy_env())
    env.update(_IMAGES[tag]["env"])
    if _IMAGES[tag].get("ca_bundle"):
        # Point in-chroot TLS clients at the copied egress CA
        # bundle (in-chroot path; the host path does not exist
        # inside the root).
        env["SSL_CERT_FILE"] = CHROOT_CA_BUNDLE
        env["REQUESTS_CA_BUNDLE"] = CHROOT_CA_BUNDLE
    return env


def _chroot_run(image_tag: str, task_dir: str, inner_cmd: str,
                timeout_s: int, container_name: str | None = None) -> tuple[int, str]:
    """Run one probe in a fresh chroot copy. Interface-compatible with
    runner._docker_run: returns (returncode, combined output). task_dir
    and container_name are ignored (the task is already copied inside
    the built root; there are no persistent containers in chroot)."""
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    with _probe_root(image_tag) as probe:
        return _exec_in_root(
            probe, workdir, env, ["/bin/bash", "-c", inner_cmd], timeout_s
        )


# Interface compatibility: ggate.py calls runner._docker_run.
_docker_run = _chroot_run


def chroot_collects_tests(image_tag: str, rel: str,
                          timeout_s: int = 60) -> bool | None:
    """Whether pytest collects >=1 test from one explicitly named
    file under /tests, decided by collection INSIDE the chroot
    (Gate 1 round-10 Q6 P0-1 — the replacement for runner.py's
    deleted host-side collection).

    Runs `python3 -m pytest /tests/<rel> --collect-only -q
    -p no:cacheprovider` in a fresh probe copy of the built root
    (_probe_root), with the image's workdir and env (_env_for).
    Task-controlled import-time code can therefore only touch the
    discarded probe copy, never host paths. This reuses the same
    _probe_root copy every probe already makes (bounded by the
    already-built image); no NEW unbounded copy is introduced.
    Maps pytest exit code 0 -> True (at least one test collected
    from the single-file target), 5 -> False ("no tests
    collected": provably collects none), anything else
    (collection error, timeout rc -1, ...) -> None (unprovable,
    fail closed). An image tag that is not built, or a rel that
    escapes /tests (absolute or containing ".."), also returns
    None."""
    if image_tag not in _IMAGES:
        return None
    if not rel or os.path.isabs(rel) or ".." in rel.split("/"):
        return None
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    with _probe_root(image_tag) as probe:
        rc, _out = _exec_in_root(
            probe, workdir, env,
            ["python3", "-m", "pytest", f"/tests/{rel}",
             "--collect-only", "-q", "-p", "no:cacheprovider"],
            timeout_s,
        )
    if rc == 0:
        return True
    if rc == 5:
        return False
    return None


def chroot_collect_set(image_tag: str, target: str,
                       timeout_s: int = 60) -> set[str] | None:
    """The set of test node ids pytest collects from one target
    under /tests, decided by collection INSIDE the chroot (Gate 1
    round-12 Q6 / P0-2 layer 2 — the production supplier for
    runner.pytest_command_equivalence's collect_set_fn).

    Runs `python3 -m pytest <target> --collect-only -q
    -p no:cacheprovider` in a fresh probe copy of the built root
    (_probe_root), with the image's workdir and env (_env_for),
    where target is "/tests" or "/tests/<rel>". Task-controlled
    import-time code can therefore only touch the discarded probe
    copy, never host paths. Maps pytest exit code 0 -> the set of
    collected node ids (a parsed-empty set on rc 0 is
    contradictory evidence and returns None), 5 -> the empty set
    ("no tests collected"), anything else (collection error,
    timeout rc -1, ...) -> None (unprovable, fail closed). An
    image tag that is not built, or a target that is not /tests
    or under it (including any ".." escape), also returns None.
    Does NOT change chroot_collects_tests behavior."""
    if image_tag not in _IMAGES:
        return None
    if not target or not isinstance(target, str):
        return None
    normalised = os.path.normpath(target)
    if normalised != "/tests" \
            and not normalised.startswith("/tests/"):
        return None
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    with _probe_root(image_tag) as probe:
        rc, out = _exec_in_root(
            probe, workdir, env,
            ["python3", "-m", "pytest", normalised,
             "--collect-only", "-q", "-p", "no:cacheprovider"],
            timeout_s,
        )
    if rc == 0:
        ids = parse_collect_only_output(out)
        return set(ids) if ids else None
    if rc == 5:
        return set()
    return None


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _file_sha256(host_path: str) -> str | None:
    """sha256 of a regular file, WITHOUT following symlinks
    (Gate 1 re-run Q6-C: O_NOFOLLOW-style protection — the old open()
    followed a symlink inside the root to a file outside it and
    returned the external file's hash). Returns None for symlinks,
    non-regular files, and unreadable paths."""
    import stat
    try:
        st = os.lstat(host_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        fd = os.open(host_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        h = hashlib.sha256()
        with os.fdopen(fd, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _expect_absent_clause(path: str) -> str:
    """One expect-absent test clause: if the path exists, print the
    GGATE_UNEXPECTED_PRESENT marker for it. Same marker text and
    per-path check as the old joined precheck (Wave 15 / Fix 1)."""
    return (
        f"[ -e {_shell_quote(path)} ] && "
        f"printf 'GGATE_UNEXPECTED_PRESENT:%s\\n' {_shell_quote(path)} ; "
    )


def _expect_absent_chunks(expect_absent: list[str],
                          max_bytes: int = 32768) -> list[str]:
    """Split the expect-absent precheck into byte-bounded bash -c
    command strings, each far below MAX_ARG_STRLEN (131,072).

    Wave 15 / Fix 1: the old code joined every clause into ONE
    bash -c argument; dna-assembly's 1,549-path touched list
    joined to 193,264 bytes and Popen raised OSError [Errno 7],
    killing the audit with no report. Chunks are built by byte
    budget (not path count), so arbitrarily long paths stay safe;
    a single clause can never exceed the budget on its own
    (paths are bounded by PATH_MAX). The per-chunk commands are
    pure reads, so running them as separate invocations before
    the setup stage is equivalent to the old single invocation.
    """
    chunks: list[str] = []
    cur = ""
    for p in expect_absent:
        clause = _expect_absent_clause(p)
        if cur and len((cur + clause).encode("utf-8",
                                             "surrogatepass")) > max_bytes:
            chunks.append(cur)
            cur = ""
        cur += clause
    if cur:
        chunks.append(cur)
    return chunks


def _run_expect_absent_precheck(probe: str, workdir: str,
                                env: dict[str, str],
                                expect_absent: list[str],
                                timeout_s: int) -> tuple[str, bool]:
    """Run the expect-absent precheck in byte-bounded chunks in the
    probe copy. Returns (combined_output, timed_out); the combined
    output is concatenated ahead of the setup-stage output, so
    marker parsing sees the markers in the same order as before.
    A chunk's exit code is meaningless (the last clause's [ -e ]
    decides it), so only a timeout (rc -1) is treated as a
    failure; any other rc is ignored. No file is staged in the
    probe: a staged list file would pollute _manifest_delta's
    artifact_hashes, which enumerates this very probe copy in
    run_pytest below — that pollution path is why the chunked
    form is used instead of the file form from the Fix 1 design.
    """
    out = ""
    for chunk in _expect_absent_chunks(expect_absent):
        rc, chunk_out = _exec_in_root(
            probe, workdir, env, ["/bin/bash", "-c", chunk], timeout_s)
        out += chunk_out
        if rc == -1:
            return out, True
    return out, False


def run_pytest(image_tag: str, task_dir: str, setup_cmd: str,
               timeout_s: int, expect_absent: list[str] | None = None,
               setup_stages: list[str] | None = None,
               grading_mode: str = "native",
               data_generation_commands: list[str] | None = None) -> dict:
    """Run the grader (pytest on /tests) after a SEPARATE, CHECKED
    setup stage, in ONE fresh probe copy (Gate 1 Q2/Q6-A).

    Stage 1 (setup): the expect-absent pre-check (run in
    byte-bounded chunks before the stage — Wave 15 / Fix 1, the
    old single joined string exceeded MAX_ARG_STRLEN), then
    setup_cmd. If setup fails or times out, pytest NEVER runs and
    the result is setup_failed/timeout. Stage 2 (pytest): structured --junitxml
    reporting (read back from the probe copy before it is deleted),
    merged with the -v parse for XFAIL/XPASS, classified by
    classify_pytest_run into a distinct run state. The stub probe's
    changed files are cross-checked against before/after content
    snapshots of the touched files (Gate 1 Q7). The returned dict
    carries the JUnit failures dictionary, the stub stage exit codes,
    the inventory check against the test files' expected ids, the
    post-setup oracle-artifact hashes (for determinism's
    input-equivalence requirement), and an environment fingerprint

    Execution modes (Gate 1 round-4 Q6B): grading_mode "native"
    reproduces the task's declared grader preparation — EVERY
    data-generation command in the recorded ordered list (from the
    task's run-tests.sh, e.g. "uv run python
    $TEST_DIR/generate_data.py") is replayed in the probe copy AFTER
    the setup stages and BEFORE pytest, in the task's own order and
    environment (Gate 1 round-5 Q6: the old code replayed a single
    command, so a second generation step was silently dropped).
    "frozen" does not replay them: determinism is assessed on the
    equivalent (build-time) inputs. A failed native-preparation step
    fails the setup (pytest never runs); a timeout aborts it. The
    mode and the preparation outcome are recorded in the result
    ("grading_mode", "native_preparation" with per-step "steps":
    [{command, returncode, status, log}]) so every finding can be
    traced to the mode that produced it. The data-generation
    commands are taken from the data_generation_commands argument
    when given, else from the image's recorded grader_setup.

    Collect-only (Gate 1 round-4 Q6A): the inventory comes from a
    collect-only pytest invocation in a SEPARATE disposable copy of
    the post-setup (and, in native mode, post-preparation) state —
    never in the probe root subsequently used for grading. Pytest
    collection can execute module-level imports, fixtures, and
    conftest code with side effects; running it in the grading root
    made the grading run non-equivalent to a single grading
    invocation.
    (Gate 1 re-run Q1/Q2/Q6/Q7).

    setup_stages (Gate 1 round-3 Q7A): when given, the setup is
    executed as SEPARATE stages in the same probe copy, in order
    (e.g. [oracle stage, mutation stage] for the stub probe), with
    the touched-file snapshot taken AFTER the oracle stage and BEFORE
    the mutation stage. A failed stage fails the setup (pytest never
    runs) and the failing stage index is recorded. The single-command
    form (setup_cmd) is retained for oracle/noop/metadata setups.
    """
    if grading_mode not in ("native", "frozen"):
        raise ValueError(
            f"unknown grading_mode {grading_mode!r} (want 'native' or "
            "'frozen')")
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    pytest_cmd = (
        "python3 -m pytest /tests -v "
        f"--junitxml={JUNIT_PATH} -p no:cacheprovider 2>&1"
    )
    result = base_probe_result(setup_cmd)
    result["grading_mode"] = grading_mode
    # Pytest-fidelity gate (defense in depth; audit_task gates too):
    # if the build could not reproduce the task's declared pytest
    # version, pytest NEVER runs — a run on the wrong or missing
    # runner would otherwise surface as a misleading
    # collection_failed instead of a setup failure.
    fidelity = _IMAGES[image_tag].get("pytest_fidelity", "ok")
    deps_fidelity = _IMAGES[image_tag].get("test_deps_fidelity", "ok")
    result["pytest_fidelity"] = fidelity
    result["test_deps_fidelity"] = deps_fidelity
    if fidelity != "ok" or deps_fidelity != "ok":
        bad = (f"pytest fidelity not ok: {fidelity}"
               if fidelity != "ok" else "")
        if deps_fidelity != "ok":
            bad += (f" test-deps fidelity not ok: {deps_fidelity}"
                    if bad else
                    f"test-deps fidelity not ok: {deps_fidelity}")
        result.update({
            "setup_returncode": None, "setup_status": "failed",
            "returncode": None, "status": "setup_failed",
            "collection_status": "not_attempted",
            "setup_log": f"{bad}; pytest not run.",
            "log": f"{bad}; pytest not run.",
        })
        return result
    with _probe_root(image_tag) as probe:
        # Wave 15 / Fix 1: the expect-absent precheck runs in
        # byte-bounded chunks BEFORE the setup stage, in the same
        # probe copy; the chunk outputs are concatenated into
        # setup_out ahead of the stage output, so marker parsing
        # (and ordering) is unchanged. A precheck timeout aborts
        # the probe before any stage runs (fail closed).
        precheck_out = ""
        if expect_absent:
            precheck_out, precheck_timed_out = _run_expect_absent_precheck(
                probe, workdir, env, expect_absent, timeout_s)
            if precheck_timed_out:
                result.update({
                    "setup_log": precheck_out, "log": precheck_out,
                    "returncode": -1, "status": "timeout",
                    "collection_status": "not_attempted",
                })
                return result
        touched = _IMAGES[image_tag].get("stub_snapshot_files", [])
        before_hashes = {
            p: _file_sha256(os.path.join(probe, p.lstrip("/")))
            for p in touched
        }
        # The snapshot the stub cross-check compares against: after
        # the oracle stage, before the mutation stage (Gate 1
        # round-3 Q7A). For a single-command setup there is no stage
        # boundary, so it is the pre-setup snapshot (old behaviour).
        mid_hashes = dict(before_hashes)
        stage_rcs: list[int] = []
        if setup_stages:
            # Stage-split execution: each stage runs in the SAME
            # probe copy, in order. The expect-absent pre-check
            # already ran in chunks before the first stage. A failed
            # stage fails the setup (pytest never runs); a timeout
            # aborts it. The combined setup output is parsed for
            # markers as usual.
            setup_out = precheck_out
            rc_setup = 0
            for i, stage in enumerate(setup_stages):
                rc_stage, out_stage = _exec_in_root(
                    probe, workdir, env,
                    ["/bin/bash", "-c", stage],
                    timeout_s,
                )
                setup_out += out_stage
                stage_rcs.append(rc_stage)
                if i == 0:
                    mid_hashes = {
                        p: _file_sha256(os.path.join(probe, p.lstrip("/")))
                        for p in touched
                    }
                if rc_stage == -1:
                    rc_setup = -1
                    break
                if rc_stage != 0:
                    rc_setup = rc_stage
                    break
        else:
            rc_setup, stage_out = _exec_in_root(
                probe, workdir, env,
                ["/bin/bash", "-c", setup_cmd], timeout_s,
            )
            setup_out = precheck_out + stage_out
        result["setup_log"] = setup_out
        result["log"] = setup_out
        result["setup_stage_returncodes"] = stage_rcs
        truncated, changed = _parse_stub_markers(setup_out)
        oracle_rc, mutation_rc = _parse_stub_stage_markers(setup_out)
        v_applied, v_changed, v_fallback, v_mutation_rc = \
            _parse_variant_markers(setup_out)
        meta = _parse_meta_markers(setup_out)
        result.update({
            "stub_truncated": truncated, "stub_changed_files": changed,
            "stub_oracle_rc": oracle_rc, "stub_mutation_rc": mutation_rc,
            "variant_applied": v_applied,
            "variant_changed_files": v_changed,
            "variant_fallback_files": v_fallback,
            "variant_mutation_rc": v_mutation_rc,
            "stub_kind": ("metadata"
                          if meta["metadata_changed_dirs"]
                          or meta["metadata_oracle_rc"] is not None
                          or meta["metadata_invalidated"] is not None
                          else "content" if truncated is not None else None),
            "metadata_changed_dirs": meta["metadata_changed_dirs"],
            "metadata_invalidated": meta["metadata_invalidated"],
            "metadata_oracle_rc": meta["metadata_oracle_rc"],
            "metadata_mutation_rc": meta["metadata_mutation_rc"],
            "metadata_getfacl_rc": meta["metadata_getfacl_rc"],
            "unexpected_present": _parse_absent_check(setup_out),
        })
        result["state_validated"] = not result["unexpected_present"]
        if rc_setup == -1:
            result.update({
                "returncode": -1, "status": "timeout",
                "collection_status": "not_attempted",
            })
            return result
        if rc_setup != 0:
            result.update({
                "setup_returncode": rc_setup, "setup_status": "failed",
                "returncode": rc_setup, "status": "setup_failed",
                "collection_status": "not_attempted",
                "setup_failed_stage": (
                    len(stage_rcs) - 1 if setup_stages else None),
            })
            return result
        result["setup_returncode"] = rc_setup
        result["setup_status"] = "ok"
        after_hashes = {
            p: _file_sha256(os.path.join(probe, p.lstrip("/")))
            for p in touched
        }
        snapshot_changed = sorted(
            p for p in touched if mid_hashes.get(p) != after_hashes.get(p)
        )
        result.update({
            "stub_snapshot_changed_files": snapshot_changed,
            "stub_snapshot_mismatch": sorted(changed) != snapshot_changed
            if result["stub_kind"] == "content" else False,
            # Variant pass (2026-12-03): the same mid-vs-final
            # snapshot cross-checks the variant mutation — the
            # files whose content (or presence, for the rename
            # family) differs after the mutation stages must be
            # exactly the files the variant markers claim
            # changed. Only meaningful on a variant probe (the
            # APPLIED marker present); other probes record no
            # mismatch.
            "variant_snapshot_changed_files": snapshot_changed,
            "variant_snapshot_mismatch":
            sorted(v_changed) != snapshot_changed
            if v_applied is not None else False,
        })
        # Native grader preparation (Gate 1 round-4 Q6B, round-5
        # Q6): in native-fidelity mode, replay EVERY data-generation
        # command in the recorded ordered list in the probe copy
        # AFTER the setup stages (the agent solution is applied
        # first; the grader's own preparation runs next, exactly as
        # run-tests.sh does) and BEFORE pytest. In frozen-input mode
        # no step is replayed — determinism is assessed on the
        # equivalent build-time inputs. A failed preparation step
        # fails the setup (pytest never runs); a timeout aborts it.
        # The preparation outcome is recorded per step, never
        # silently skipped.
        dg_cmds = data_generation_commands
        if dg_cmds is None:
            dg = (_IMAGES[image_tag].get("grader_setup") or {}).get(
                "data_generation")
            if isinstance(dg, list):
                # Ordered list of step dicts (Gate 1 round-5 Q6).
                dg_cmds = [s.get("command") for s in dg
                           if isinstance(s, dict) and s.get("command")]
            elif isinstance(dg, dict) and dg.get("command"):
                # Legacy wave-3 shape: a singular dict.
                dg_cmds = [dg["command"]]
            else:
                dg_cmds = []
        else:
            dg_cmds = list(dg_cmds)
        prep_out = ""
        prep_steps: list[dict] = []
        if grading_mode == "native" and dg_cmds:
            for dg_cmd in dg_cmds:
                rc_prep, step_out = _exec_in_root(
                    probe, workdir, env, ["/bin/bash", "-c", dg_cmd],
                    timeout_s,
                )
                prep_steps.append({
                    "command": dg_cmd,
                    "returncode": rc_prep,
                    "status": ("ok" if rc_prep == 0 else
                               "timeout" if rc_prep == -1 else "failed"),
                    "log": step_out[-2000:],
                })
                prep_out += step_out
                if rc_prep != 0:
                    break
            result["native_preparation"] = {
                "mode": "native",
                # "command" is the single command when exactly one
                # exists, else None; "commands" is the authoritative
                # ordered list; "steps" is the per-step outcome.
                "command": dg_cmds[0] if len(dg_cmds) == 1 else None,
                "commands": list(dg_cmds),
                "steps": prep_steps,
                "returncode": (prep_steps[-1]["returncode"]
                               if prep_steps else None),
                "status": (prep_steps[-1]["status"]
                           if prep_steps else "failed"),
                "log": prep_out[-2000:],
            }
            result["log"] = setup_out + prep_out
            last_rc = prep_steps[-1]["returncode"] if prep_steps else 1
            if last_rc == -1:
                result.update({
                    "returncode": -1, "status": "timeout",
                    "collection_status": "not_attempted",
                })
                return result
            if last_rc != 0:
                result.update({
                    "setup_returncode": last_rc, "setup_status": "failed",
                    "returncode": last_rc, "status": "setup_failed",
                    "collection_status": "not_attempted",
                })
                return result
        else:
            result["native_preparation"] = {
                "mode": grading_mode,
                "command": (dg_cmds[0] if len(dg_cmds) == 1 else None),
                "commands": list(dg_cmds),
                "steps": [],
                "returncode": None,
                "status": ("skipped (frozen-input mode: data frozen at "
                           "build)" if grading_mode == "frozen"
                           else "skipped (no data generation to replay)"),
                "log": "",
            }
        # Oracle-artifact hashes (Gate 1 re-run Q1): the files the
        # setup created or changed, compared against the built root.
        # Determinism requires equivalent oracle-generated inputs
        # before confirmed/high; differing artifacts mean unresolved
        # input instability, not grader nondeterminism. Computed
        # AFTER the native preparation step, so the hashes reflect
        # the state pytest actually grades (in frozen mode there is
        # no preparation step, so this is unchanged).
        artifact_hashes = _manifest_delta(
            _IMAGES[image_tag].get("manifest", {}), probe)
        result["artifact_hashes"] = artifact_hashes
        result["artifact_digest"] = hashlib.sha256(
            json.dumps(artifact_hashes, sort_keys=True).encode("utf-8")
        ).hexdigest()
        result["environment_fingerprint"] = _environment_fingerprint(image_tag)
        # Collect-only inventory (Gate 1 round-3 Q6C, isolated Gate 1
        # round-4 Q6A): the expected collection inventory comes from a
        # validated collect-only pytest invocation in a SEPARATE
        # disposable copy of the post-setup (and, in native mode,
        # post-preparation) state — never in the probe root
        # subsequently used for grading. Collection must see the
        # post-setup state (the setup may create files the tests
        # import), but collection-time side effects (module-level
        # imports, fixtures, conftest code) must not change the
        # grading run. Dynamic parameterised cases are included —
        # the AST inventory cannot know them. If collection itself
        # fails, the run is collection_failed and the grading pytest
        # never runs (it would fail the same way).
        collect_cmd = (
            "python3 -m pytest /tests --collect-only -q "
            "-p no:cacheprovider 2>&1"
        )
        with _disposable_copy(probe, image_tag) as collect_root:
            rc_collect, collect_out = _exec_in_root(
                collect_root, workdir, env,
                ["/bin/bash", "-c", collect_cmd], timeout_s,
            )
        result["collect_only_log"] = collect_out
        if rc_collect == -1:
            result.update({
                "returncode": -1, "status": "timeout",
                "collection_status": "not_attempted",
                "collect_only_inventory": [],
            })
            return result
        if rc_collect != 0:
            result.update({
                "returncode": rc_collect, "status": "collection_failed",
                "collection_status": "failed",
                "collect_only_inventory": [],
            })
            return result
        collect_ids = parse_collect_only_output(collect_out)
        result["collect_only_inventory"] = collect_ids
        rc_test, test_out = _exec_in_root(
            probe, workdir, env, ["/bin/bash", "-c", pytest_cmd], timeout_s,
        )
        result["log"] = setup_out + prep_out + test_out
        junit_text = None
        junit_host = os.path.join(probe, JUNIT_PATH.lstrip("/"))
        try:
            with open(junit_host, encoding="utf-8", errors="replace") as f:
                junit_text = f.read()
        except OSError:
            junit_text = None
        if rc_test == -1:
            result.update({
                "returncode": -1, "status": "timeout",
                "collection_status": "not_attempted",
            })
            return result
        junit = parse_pytest_junit(junit_text) if junit_text else None
        verbose = parse_pytest_verbose(test_out)
        verdicts = merge_verdicts(junit, verbose)
        status, collection_status = classify_pytest_run(
            rc_test, junit, verbose, test_out)
        result.update({
            "returncode": rc_test, "status": status,
            "collection_status": collection_status, "verdicts": verdicts,
            "test_ids": sorted(verdicts),
            "summary": run_summary(verdicts),
            "failures": (junit or {}).get("failures", {}),
        })
        # Inventory verification (Gate 1 round-3 Q6C): the collected
        # ids must match the collect-only inventory EXACTLY (full
        # parameterised ids, no base-name collapsing). Any mismatch —
        # missing or unexpected — means collection differed between
        # two identical invocations and the run is not a valid
        # grading run. The AST inventory is kept only as a fallback
        # when collect-only produced no inventory (it should not
        # happen when it succeeded).
        collect_ids = result.get("collect_only_inventory")
        if collect_ids:
            mismatch = check_inventory_exact(result["test_ids"], collect_ids)
            result["inventory_mismatch"] = mismatch
            if mismatch["missing"] or mismatch["unexpected"]:
                result["status"] = "collection_failed"
                result["collection_status"] = "failed"
        else:
            expected = expected_test_inventory(
                _host_test_files(task_dir),
                tests_root=os.path.join(task_dir, "tests"))
            if expected:
                mismatch = check_inventory(result["test_ids"], expected)
                result["inventory_mismatch"] = mismatch
                if mismatch["missing"]:
                    result["status"] = "collection_failed"
                    result["collection_status"] = "failed"
        return result


def _host_test_files(task_dir: str) -> list[str]:
    """Host-side tests/**/*.py paths for inventory verification,
    discovered RECURSIVELY (matching ggate._test_files and
    runner._host_test_files — the old flat listdir made the
    inventory guard blind to nested test files, lane 2
    finding 6)."""
    tests_dir = os.path.join(task_dir, "tests")
    if not os.path.isdir(tests_dir):
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(tests_dir):
        dirs.sort()
        for f in sorted(files):
            if f.endswith(".py"):
                found.append(os.path.join(root, f))
    return sorted(found)


def _environment_fingerprint(image_tag: str) -> str:
    """A compact identity of the execution environment a probe ran
    in: required + actual pytest versions and the base-rootfs
    tarball sha. Determinism requires the same environment across
    the runs it compares (Gate 1 re-run Q1)."""
    info = _IMAGES.get(image_tag, {})
    base = _base_identity()
    return "|".join([
        str(info.get("pytest_required")),
        str(info.get("pytest_version")),
        str(base.get("tarball_sha256")),
        str(info.get("workdir")),
    ])


def set_stub_snapshot_files(image_tag: str, files: list[str]) -> None:
    """Tell run_pytest which files to snapshot before/after a stub
    setup, so the stub's changed-files claim can be cross-checked
    against before/after content hashes (Gate 1 Q7). Called by
    ggate.py after solution_touched_files and before the stub probe."""
    if image_tag in _IMAGES:
        _IMAGES[image_tag]["stub_snapshot_files"] = list(files)


def _has_symlink_ancestor(root: str, host_path: str) -> bool:
    """True if any path component between root and host_path (exclusive
    of root, inclusive of the file itself) is a symlink. Defence in
    depth alongside os.walk(followlinks=False), which already prunes
    symlinked directories."""
    rel = os.path.relpath(host_path, root)
    parts = rel.split(os.sep)
    cur = root
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def _scan_symlinks(root: str) -> dict[str, str]:
    """{in-chroot absolute path: link target} for every symlink in the
    root (files and directories), excluding SKIP_PREFIXES. Symlinks
    are metadata, recorded separately — never hashed, never followed
    (Gate 1 re-run Q6-C). Gate 1 wave 18 Q3: actually-mounted paths
    at any depth are pruned too (a mount at e.g. /run/virtual is
    not under a SKIP_PREFIX); entries under a mount are never
    recorded, so the walk never enumerates a live mounted
    filesystem."""
    import stat
    root = os.path.realpath(root)
    mounted = _mounted_paths_under(root)
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                # Prune skipped subtrees from the walk (Gate 1 wave
                # 17): /proc is mounted in the chroot now, and
                # descending into it would enumerate host processes.
                # Entries under a skipped prefix are never recorded,
                # so pruning is exactly equivalent to the old
                # per-entry skip.
                dirnames.remove(d)
                continue
            if _is_under_any(full, mounted):
                dirnames.remove(d)
                continue
            if os.path.islink(full):
                try:
                    out[rel] = os.readlink(full)
                except OSError:
                    out[rel] = "unreadable"
                dirnames.remove(d)
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                continue
            if _is_under_any(full, mounted):
                continue
            if os.path.islink(full):
                try:
                    out[rel] = os.readlink(full)
                except OSError:
                    out[rel] = "unreadable"
    return out


def _manifest(root: str) -> dict[str, tuple[int, str | None]]:
    """{in-chroot absolute path: (size, sha256)} for regular files,
    excluding SKIP_PREFIXES, __pycache__ and .pyc files. Content
    hashes (not just size/mtime) decide whether a file changed
    (Gate 1 Q7: the truncation counter must record real content
    changes). Symlinks are NEVER followed and never hashed: only
    objects verified by lstat to be regular files, with no symlink
    ancestor, are hashed (Gate 1 re-run Q6-C). Gate 1 wave 18 Q3:
    actually-mounted paths at any depth are pruned too (see
    _scan_symlinks)."""
    import stat
    root = os.path.realpath(root)
    mounted = _mounted_paths_under(root)
    out: dict[str, tuple[int, str | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                # Prune skipped subtrees (Gate 1 wave 17 — see
                # _scan_symlinks): /proc is mounted in the chroot
                # now; entries under it are never recorded.
                dirnames.remove(d)
                continue
            if _is_under_any(full, mounted):
                dirnames.remove(d)
                continue
            if os.path.islink(full):
                dirnames.remove(d)
        for fn in filenames:
            host_path = os.path.join(dirpath, fn)
            rel = "/" + os.path.relpath(host_path, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                continue
            if _is_under_any(host_path, mounted):
                continue
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            if _has_symlink_ancestor(root, host_path):
                continue
            try:
                st = os.lstat(host_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            out[rel] = (st.st_size, _file_sha256(host_path))
    return out


def _manifest_full(root: str) -> dict[str, tuple[int, int, str | None]]:
    """{in-chroot absolute path: (size, mtime_ns, sha256)} for regular
    files — the built root's baseline, captured once at build time.
    Same no-follow rules as _manifest. Gate 1 wave 18 Q3:
    actually-mounted paths at any depth are pruned too (see
    _scan_symlinks)."""
    import stat
    root = os.path.realpath(root)
    mounted = _mounted_paths_under(root)
    out: dict[str, tuple[int, int, str | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                # Prune skipped subtrees (Gate 1 wave 17 — see
                # _scan_symlinks): /proc is mounted in the chroot
                # now; entries under it are never recorded.
                dirnames.remove(d)
                continue
            if _is_under_any(full, mounted):
                dirnames.remove(d)
                continue
            if os.path.islink(full):
                dirnames.remove(d)
        for fn in filenames:
            host_path = os.path.join(dirpath, fn)
            rel = "/" + os.path.relpath(host_path, root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                continue
            if _is_under_any(host_path, mounted):
                continue
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            if _has_symlink_ancestor(root, host_path):
                continue
            try:
                st = os.lstat(host_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            out[rel] = (st.st_size, st.st_mtime_ns, _file_sha256(host_path))
    return out


def _manifest_delta(built_manifest: dict[str, tuple[int, int, str | None]],
                    probe_root: str) -> dict[str, str | None]:
    """Files the setup created or changed, vs the built-root baseline:
    {in-chroot path: sha256} for new/changed regular files, and
    {path: None} for files the setup removed. A file is hashed only
    when it is new or its (size, mtime) differs from the baseline
    (probe copies preserve mtimes via cp -a, so an oracle-written
    file always differs); unchanged files are skipped without hashing.
    Same no-follow rules as _manifest. Gate 1 wave 18 Q3:
    actually-mounted paths at any depth are pruned too (see
    _scan_symlinks) — a file shadowed by a mount is reported as
    removed (it is not visible in the probe) rather than hashed
    from the mounted filesystem's contents."""
    import stat
    probe_root = os.path.realpath(probe_root)
    mounted = _mounted_paths_under(probe_root)
    out: dict[str, str | None] = {}
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(probe_root, followlinks=False):
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            rel = "/" + os.path.relpath(full, probe_root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                # Prune skipped subtrees (Gate 1 wave 18 — same as
                # _manifest/_manifest_full/_scan_symlinks): /proc is
                # mounted in the chroot now, and descending into it
                # enumerates host processes for nothing (the
                # per-file skip below already kept its contents out
                # of the hashes, so this changes no result, only
                # the walk).
                dirnames.remove(d)
                continue
            if _is_under_any(full, mounted):
                dirnames.remove(d)
                continue
            if os.path.islink(full):
                dirnames.remove(d)
        for fn in filenames:
            host_path = os.path.join(dirpath, fn)
            rel = "/" + os.path.relpath(host_path, probe_root).replace(os.sep, "/")
            if _is_skipped_path(rel, SKIP_PREFIXES):
                continue
            if _is_under_any(host_path, mounted):
                continue
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            if _has_symlink_ancestor(probe_root, host_path):
                continue
            try:
                st = os.lstat(host_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen.add(rel)
            base = built_manifest.get(rel)
            if base is not None and base[0] == st.st_size \
                    and base[1] == st.st_mtime_ns:
                continue
            out[rel] = _file_sha256(host_path)
    for rel in sorted(set(built_manifest) - seen):
        out[rel] = None
    return out


def solution_touched_files(image_tag: str, task_dir: str,
                           timeout_s: int) -> tuple[list[str], dict]:
    """List files the oracle solution creates or modifies, via a
    before/after manifest diff over a fresh probe copy. Returns
    (touched, meta); meta records the oracle exit code and whether
    the oracle succeeded (Gate 1 Q7: never inspect the diff of a
    failed oracle — a failed oracle's filesystem is not a solution's
    outputs). Same narrowed skip list as runner.solution_touched_files.
    """
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    with _probe_root(image_tag) as probe:
        before = _manifest(probe)
        before_links = _scan_symlinks(probe)
        rc, _out = _exec_in_root(
            probe, workdir, env,
            ["/bin/bash", "-c", "bash /ggate-task/solution.sh"], timeout_s,
        )
        after = _manifest(probe)
        after_links = _scan_symlinks(probe)
    meta: dict = {"oracle_returncode": rc, "oracle_ok": rc == 0}
    if rc != 0:
        return [], meta
    touched = sorted(
        set(after) - set(before)
        | {p for p in set(before) & set(after) if before[p] != after[p]}
    )
    meta["symlinks_created"] = sorted(set(after_links) - set(before_links))
    meta["symlinks_removed"] = sorted(set(before_links) - set(after_links))
    meta["symlinks_changed"] = sorted(
        p for p in set(before_links) & set(after_links)
        if before_links[p] != after_links[p]
    )
    return touched, meta


# The find command for the ACL snapshot directory list. Every
# -path pattern is SINGLE-QUOTED: the patterns contain globs
# (e.g. /dev/*), and an unquoted glob is expanded by the inner
# bash -c before find ever sees it — /dev/* expands to the live
# device nodes (/dev/null, /dev/pts, ...) and find then dies with
# "paths must precede expression". That is what the Wave 2 smoke
# test caught (unquoted patterns, acl metadata detection).
_ACL_FIND_CMD = (
    "find / -xdev -type d \\( -path '/proc' -o -path '/proc/*' "
    "-o -path '/sys' -o -path '/sys/*' -o -path '/dev' "
    "-o -path '/dev/*' -o -path '/tests' -o -path '/tests/*' "
    "-o -path '/ggate-task' -o -path '/ggate-task/*' \\) -prune "
    "-o -type d -print"
)


def _getfacl_batches(dirs: list[str], max_count: int = 500,
                      max_bytes: int = SAFE_CMD_BYTES) -> list[list[str]]:
    """Split directories into getfacl batches bounded BOTH by count
    (500, the old rule) and by the joined command's byte length
    (Wave 15 / Fix 1: the old count-only batching is the same
    arg-length class — 500 very long paths could join past
    MAX_ARG_STRLEN. Real rootfs paths keep a 500-batch near
    30 KB, but the byte bound makes it safe for any input).
    A single quoted path longer than max_bytes cannot occur
    (paths are bounded by PATH_MAX); it would form a batch of
    one rather than looping forever.
    Wave 16 Q3 audit: the byte bound needs no NUL adjustment.
    SAFE_CMD_BYTES is a conservative budget (half the kernel
    limit), and the joined command is one argv element of
    _exec_in_root, which rejects NUL-overlong elements itself.
    """
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_len = len("getfacl -p ")
    for d in dirs:
        q = _shell_quote(d)
        add = len(q.encode("utf-8", "surrogatepass")) + 1
        if cur and (len(cur) >= max_count
                    or cur_len + add > max_bytes):
            batches.append(cur)
            cur = []
            cur_len = len("getfacl -p ")
        cur.append(d)
        cur_len += add
    if cur:
        batches.append(cur)
    return batches


def _dir_acl_snapshot(probe: str) -> dict[str, str]:
    """{in-chroot directory path: getfacl output} for every directory
    in the probe root (excluding /proc, /sys, /dev, /tests,
    /ggate-task). Implemented as one `find` for the directory list
    plus batched `getfacl` invocations (one process per batch), so
    the snapshot is a single consistent read, not a per-directory
    subprocess per directory. Directories getfacl cannot read are
    recorded with an explicit error marker, never silently skipped.
    Runs INSIDE the chroot (getfacl is a task-env tool, installed by
    the acl task's Dockerfile; it need not exist on the host)."""
    workdir = "/"
    env = _base_env()
    env.update(_proxy_env())
    rc, out = _exec_in_root(
        probe, workdir, env,
        ["/bin/bash", "-c", _ACL_FIND_CMD],
        300,
    )
    if rc != 0:
        raise RunnerError(f"directory listing for ACL snapshot failed: {out[-500:]}")
    dirs = [d.strip() for d in out.splitlines() if d.strip()]
    snap: dict[str, str] = {}
    # Batch getfacl calls to stay well inside ARG_MAX while keeping
    # the process count small: at most 500 paths AND at most
    # SAFE_CMD_BYTES per joined invocation (Wave 15 / Fix 1).
    for batch in _getfacl_batches(dirs):
        # getfacl prints one "# file: <path>" header per argument,
        # in argument order; split on those headers to attribute
        # each block to its directory.
        rc, out = _exec_in_root(
            probe, workdir, env,
            ["/bin/bash", "-c",
             "getfacl -p " + " ".join(_shell_quote(d) for d in batch)],
            300,
        )
        if rc != 0 and not out.strip():
            raise RunnerError(f"getfacl snapshot failed: {out[-500:]}")
        current: str | None = None
        buf: list[str] = []
        for line in out.splitlines():
            if line.startswith("# file: "):
                if current is not None:
                    snap[current] = "\n".join(buf)
                current = line[len("# file: "):].strip()
                buf = [line]
            elif current is not None:
                buf.append(line)
        if current is not None:
            snap[current] = "\n".join(buf)
        # A directory getfacl could not read produces no block; mark
        # it explicitly rather than treating absence as "no ACLs".
        for d in batch:
            if d not in snap:
                snap[d] = "GGATE_GETFACL_UNREADABLE"
    return snap


def solution_touched_metadata(image_tag: str, task_dir: str,
                              timeout_s: int) -> tuple[list[str], dict]:
    """Directories whose ACLs the oracle changes (metadata-only
    oracle effects). Runs the oracle in a fresh probe copy and diffs
    a getfacl snapshot of every directory before/after. Returns
    (changed_dirs, meta); meta records the oracle exit code, the
    snapshot sizes, and whether the oracle succeeded. A failed
    oracle's metadata is never inspected (same rule as
    solution_touched_files). The chroot implementation of the
    metadata detection the Docker backend cannot provide
    (docker diff does not report ACL changes)."""
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    with _probe_root(image_tag) as probe:
        before = _dir_acl_snapshot(probe)
        rc, _out = _exec_in_root(
            probe, workdir, env,
            ["/bin/bash", "-c", "bash /ggate-task/solution.sh"], timeout_s,
        )
        after = _dir_acl_snapshot(probe)
    meta: dict = {"oracle_returncode": rc, "oracle_ok": rc == 0,
                  "dirs_before": len(before), "dirs_after": len(after)}
    if rc != 0:
        return [], meta
    changed = sorted(
        set(after) - set(before)
        | {p for p in set(before) & set(after) if before[p] != after[p]}
    )
    meta["dirs_changed"] = len(changed)
    return changed, meta


# ----------------------------------------------------------------------
# Dockerfile parsing + image build
# ----------------------------------------------------------------------

_ENV_VAR_RE = re.compile(r"\$(\{)?([A-Za-z_][A-Za-z0-9_]*)(\})?")


def _expand_env(text: str, env: dict[str, str]) -> str:
    """Expand $VAR / ${VAR} against env (unknown vars expand to '')."""
    def repl(m: re.Match) -> str:
        return env.get(m.group(2), "")
    return _ENV_VAR_RE.sub(repl, text)


def _resolve_workdir(current: str, wd: str,
                     env: dict[str, str]) -> tuple[str | None, str | None]:
    """Apply one Dockerfile WORKDIR instruction (Gate 1 wave 17).

    The arg is expanded against env first (Docker expands $VAR /
    ${VAR} in WORKDIR args), then resolved: absolute replaces the
    current WORKDIR, relative joins onto it (normpath). Returns
    (new_workdir, None) on success, or (None, reason) when the
    WORKDIR cannot be resolved — empty after expansion, or still
    containing "$" (an expansion the static env could not satisfy):
    the caller keeps the previous WORKDIR and records
    workdir_unknown, so the audit fails closed instead of probing
    from a guessed directory.
    """
    expanded = _expand_env(wd.strip(), env)
    if not expanded or "$" in expanded:
        return None, (
            f"WORKDIR {wd!r} unresolvable after env expansion "
            f"(expanded to {expanded!r})")
    if expanded.startswith("/"):
        return expanded, None
    return os.path.normpath(os.path.join(current, expanded)), None


def _join_continuations(lines: list[str]) -> list[str]:
    """Join backslash-newline continuations (Docker/shell semantics:
    the backslash and newline are removed)."""
    joined: list[str] = []
    buf = ""
    for line in lines:
        if line.rstrip("\n").endswith("\\") and not line.rstrip("\n").endswith("\\\\"):
            buf += line.rstrip("\n")[:-1]
        else:
            buf += line
            joined.append(buf)
            buf = ""
    if buf:
        joined.append(buf)
    return joined


def _parse_dockerfile(path: str) -> list[tuple[str, str]]:
    """Parse a Dockerfile into (INSTRUCTION, args) pairs. Only the
    instructions the selected tasks use are supported; anything else
    raises RunnerError at build time."""
    with open(path) as f:
        raw = f.readlines()
    logical = _join_continuations(raw)
    out: list[tuple[str, str]] = []
    for line in logical:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        instr = parts[0].upper()
        args = parts[1] if len(parts) > 1 else ""
        out.append((instr, args))
    return out


_ARG_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_arg_args(args: str, prior: dict[str, str]) -> dict[str, str]:
    """Parse an ARG instruction's args into {NAME: default}.

    Docker semantics: `ARG NAME=default` declares a build-time
    variable usable by later instructions (and visible to RUN as an
    environment variable) that does NOT persist into the image env.
    `ARG NAME` without a default takes the build-time value; this
    builder has no --build-arg channel, so it records an empty
    default. A default may reference earlier ARGs (expanded against
    `prior`). An invalid name is a build error, fail closed —
    silently ignoring a malformed ARG would build a different image
    than the Dockerfile describes (bn-fit-modify declares
    `ARG BN_URL=https://...` and curls it in the next RUN; before
    this, ARG raised "unsupported Dockerfile instruction" and the
    task could not be audited at all).
    """
    out: dict[str, str] = {}
    try:
        tokens = shlex.split(args)
    except ValueError as exc:
        raise RunnerError(f"unparsable ARG instruction: {args!r} ({exc})")
    for token in tokens:
        name, eq, default = token.partition("=")
        if not _ARG_NAME_RE.match(name):
            raise RunnerError(f"invalid ARG name in {args!r}: {name!r}")
        out[name] = _expand_env(default, {**prior, **out}) if eq else ""
    if not out:
        raise RunnerError(f"empty ARG instruction: {args!r}")
    return out


def _parse_env_args(args: str, env: dict[str, str]) -> dict[str, str]:
    """Parse an ENV instruction's args into {KEY: value}."""
    result: dict[str, str] = {}
    tokens = shlex.split(args)
    if tokens and "=" not in tokens[0]:
        # Legacy form: ENV KEY VALUE (rest of the line is the value).
        result[tokens[0]] = _expand_env(" ".join(tokens[1:]), env)
        return result
    for tok in tokens:
        if "=" not in tok:
            raise RunnerError(f"unparsable ENV token: {tok!r} in {args!r}")
        key, value = tok.split("=", 1)
        result[key] = _expand_env(value, env)
    return result


ALLOWED_BASE_IMAGES = (
    "ghcr.io/laude-institute/t-bench/ubuntu-24-04:20250624",
    "ghcr.io/laude-institute/t-bench/ubuntu-24-04:latest",
)
# The :latest tag was verified identical to :20250624 (same config +
# layer shas), so both resolve to the same base rootfs. Anything else
# is rejected: FROM is validated by EXACT allowed image reference,
# not by substring (Gate 1 re-run Q6-D).

DEFAULT_PYTEST_VERSION = "8.4.1"


class PytestFidelityError(RunnerError):
    """The required pytest version cannot be reproduced in the
    chroot. The audit for that task is fidelity-inconclusive — it
    must NOT run on an arbitrary pytest version and must NOT be
    silently accepted (Gate 1 re-run Q6-B)."""


def _required_pytest_version(task_dir: str) -> str:
    """The pytest version the task's own run-tests.sh specifies
    (e.g. `uv pip install pytest==8.4.1`), or the default 8.4.1.
    The task's declared runner version is the fidelity target."""
    import re as _re
    try:
        with open(os.path.join(task_dir, "run-tests.sh")) as f:
            text = f.read()
    except OSError:
        return DEFAULT_PYTEST_VERSION
    m = _re.search(r"pytest==([0-9][0-9A-Za-z.+-]*)", text)
    return m.group(1) if m else DEFAULT_PYTEST_VERSION


def _pytest_version_in(root: str, workdir: str, env: dict[str, str]) -> str | None:
    """The pytest version importable inside the root, or None."""
    rc, out = _exec_in_root(
        root, workdir, env,
        ["python3", "-c", "import pytest; print(pytest.__version__)"], 120,
    )
    return out.strip() if rc == 0 and out.strip() else None


def _resolve_chown(root: str, spec: str) -> tuple[int, int]:
    """Resolve a COPY --chown=<user>[:<group>] spec against the root's
    /etc/passwd and /etc/group (Gate 1 round-3 Q6D). Returns
    (uid, gid); gid is -1 when no group is given and none can be
    resolved (os.chown leaves the gid unchanged). A numeric id is
    used as-is; a name must resolve in the root's files, else
    RunnerError — the unsupported COPY form is rejected, never
    silently ignored (the old code accepted --chown and ignored it,
    so a task whose tests check file ownership would have been
    graded against wrong ownership)."""
    if ":" in spec:
        user, group = spec.split(":", 1)
    else:
        user, group = spec, None

    def _lookup(filename: str, name: str, field: int) -> int | None:
        try:
            with open(os.path.join(root, filename)) as f:
                for line in f:
                    parts = line.rstrip("\n").split(":")
                    if len(parts) > field and parts[0] == name:
                        return int(parts[field])
        except (OSError, ValueError):
            pass
        return None

    if user.isdigit():
        uid = int(user)
    else:
        uid = _lookup("etc/passwd", user, 2)
        if uid is None:
            raise RunnerError(
                f"COPY --chown user {user!r} not found in the root's "
                "/etc/passwd")
    if group is None:
        if user.isdigit():
            gid = -1
        else:
            gid = _lookup("etc/passwd", user, 3)
            gid = -1 if gid is None else gid
    elif group.isdigit():
        gid = int(group)
    else:
        gid = _lookup("etc/group", group, 2)
        if gid is None:
            raise RunnerError(
                f"COPY --chown group {group!r} not found in the root's "
                "/etc/group")
    return uid, gid


def _chown_copied(path: str, uid: int, gid: int) -> None:
    """Apply ownership to a copied path (recursively for directories),
    without following symlinks. A chown failure is a build error:
    the ownership could not be reproduced."""
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except OSError as exc:
        raise RunnerError(f"COPY --chown failed on {path!r}: {exc}")
    if os.path.isdir(path) and not os.path.islink(path):
        for dirpath, dirnames, filenames in os.walk(
                path, followlinks=False):
            for name in dirnames + filenames:
                p = os.path.join(dirpath, name)
                try:
                    os.chown(p, uid, gid, follow_symlinks=False)
                except OSError as exc:
                    raise RunnerError(
                        f"COPY --chown failed on {p!r}: {exc}")


def _apply_copy(task_dir: str, root: str, workdir: str, args: str) -> None:
    """Apply a COPY instruction. Sources are relative to the task dir
    (build context); dest relative to the current WORKDIR.

    Docker COPY semantics (Gate 1 re-run Q6-D — the old code copied
    a source DIRECTORY itself when the source lacked a trailing
    slash, which Docker never does):
    - A directory source copies its CONTENTS into the dest directory
      (the dest is created as a directory), regardless of a trailing
      slash on the source.
    - A file source copies into the dest directory (when the dest
      ends in "/", is an existing directory, or there are multiple
      sources) or to the dest path itself.
    - Multiple sources require a directory dest.
    - A source containing glob wildcards (`*`, `?`, `[`) is
      expanded against the build context (Docker semantics); the
      matches become the sources, and a pattern with no matches is
      a build error.
    Sources must stay inside the build context (a ".." escape is a
    build error, fail closed). --chown=<user>[:<group>] is resolved
    against the root's /etc/passwd and /etc/group and applied to the
    copied entries (Gate 1 round-3 Q6D); an unresolvable user/group
    rejects the COPY. Any other flag is rejected. JSON-array form
    (`COPY ["src", "dest"]`) is parsed by runner.parse_copy_args
    (Gate 1 wave 16 / Fix 2, Q5 — the old shlex-only split misread
    the dest as `/app/]` and then failed the build on the
    nonexistent source). An unparsable COPY is a build error, never
    a guessed copy.
    """
    parsed = parse_copy_args(args)
    if parsed is None:
        raise RunnerError(f"unparsable COPY instruction: {args!r}")
    flag_tokens, src_list, dest = parsed
    flags = [t for t in flag_tokens if t.startswith("--")]
    chown: tuple[int, int] | None = None
    for flag in flags:
        if not flag.startswith("--chown="):
            raise RunnerError(f"unsupported COPY flag: {flag}")
        chown = _resolve_chown(root, flag[len("--chown="):])
    if dest.startswith("/"):
        dest_abs = dest
    else:
        dest_abs = os.path.normpath(os.path.join(workdir, dest))
    dest_is_dir = dest.endswith("/") or len(src_list) > 1
    # Glob sources (Docker expands wildcards in COPY sources
    # against the build context; mahjong-winninghand's
    # `COPY protected/*.json /app/` crashed the build with "COPY
    # source does not exist: 'protected/*.json'" before this). The
    # pattern itself must pass the same context-escape checks as a
    # literal source BEFORE expansion; matches are then plain
    # context-relative paths and go through the per-source checks
    # below unchanged. A pattern matching nothing is a build error,
    # as in Docker.
    expanded_srcs: list[str] = []
    for src in src_list:
        if any(c in src for c in "*?["):
            norm_pat = os.path.normpath(src)
            if os.path.isabs(norm_pat) or norm_pat == ".." \
                    or norm_pat.startswith("../"):
                raise RunnerError(
                    f"COPY source escapes the build context: {src!r}")
            matches = sorted(
                os.path.relpath(p, task_dir)
                for p in glob.glob(os.path.join(task_dir, norm_pat)))
            if not matches:
                raise RunnerError(
                    f"COPY source does not exist: {src!r}")
            expanded_srcs.extend(matches)
        else:
            expanded_srcs.append(src)
    src_list = expanded_srcs
    dest_is_dir = dest.endswith("/") or len(src_list) > 1
    # Gate 1 wave 18 Q3: mounts under the build context, if any,
    # are excluded from directory copies (same rule as the probe
    # copies); special files are rejected before copying.
    mounted = _mounted_paths_under(task_dir)
    for src in src_list:
        # The source must stay inside the build context.
        # Fix round 2026-11-22 (R8 F2): an absolute source used to
        # escape the context — os.path.join(task_dir, "/etc/passwd")
        # is "/etc/passwd" — so COPY /etc/shadow (or ~/.ssh keys)
        # copied host files into the built root, where task code
        # could read them. Docker rejects absolute COPY sources;
        # so do we, fail closed as RunnerError like the ".." check.
        norm_src = os.path.normpath(src)
        if os.path.isabs(norm_src):
            raise RunnerError(
                f"COPY source is absolute (must be inside the build "
                f"context): {src!r}")
        if norm_src == ".." or norm_src.startswith("../"):
            raise RunnerError(f"COPY source escapes the build context: {src!r}")
        host_src = os.path.join(task_dir, norm_src)
        if not os.path.exists(host_src):
            raise RunnerError(f"COPY source does not exist: {src!r}")
        # Reject unsupported special files before copying: copy2
        # on a FIFO blocks forever opening it for read, and
        # copytree raises SpecialFileError mid-copy.
        _check_copy_source(host_src, mounted)
        if os.path.isdir(host_src) and not os.path.islink(host_src):
            # Directory source: copy its CONTENTS into the dest
            # directory (Docker semantics), never the directory
            # itself, trailing slash or not.
            dest_dir = os.path.join(root, dest_abs.lstrip("/"))
            os.makedirs(dest_dir, exist_ok=True)
            for child in os.listdir(host_src):
                c_src = os.path.join(host_src, child)
                c_dst = os.path.join(dest_dir, child)
                if os.path.isdir(c_src) and not os.path.islink(c_src):
                    shutil.copytree(c_src, c_dst, symlinks=True,
                                    ignore=_copy_ignore_for(c_src,
                                                            mounted))
                else:
                    shutil.copy2(c_src, c_dst, follow_symlinks=False)
                if chown is not None:
                    _chown_copied(c_dst, *chown)
        else:
            if dest_is_dir or os.path.isdir(
                os.path.join(root, dest_abs.lstrip("/"))
            ):
                dst = os.path.join(
                    root, dest_abs.lstrip("/"), os.path.basename(src)
                )
            else:
                dst = os.path.join(root, dest_abs.lstrip("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(host_src, dst, follow_symlinks=False)
            if chown is not None:
                _chown_copied(dst, *chown)


def _host_ca_bundle() -> str | None:
    """Host path of the egress-proxy CA bundle, if one is available.

    The egress proxy intercepts TLS, so in-chroot TLS clients (pip)
    must trust its CA. The bundle is public key material (not a
    credential); the host exposes its path via SSL_CERT_FILE.
    Returns None when no bundle is found — the caller then proceeds
    without it and pip fails closed with a fidelity error instead
    of silently skipping verification.
    """
    for cand in (os.environ.get("SSL_CERT_FILE"),
                 "/run/hatch/egress-tls/ca-bundle.pem"):
        if cand and os.path.isfile(cand):
            return cand
    return None


# Path of the CA bundle inside the chroot (copied at build time).
CHROOT_CA_BUNDLE = "/etc/ssl/certs/hatch-egress-ca.pem"


def _normalize_ownership(root: str) -> int:
    """Re-own every entry under root to uid 0 / gid 0 (no symlink
    following). Returns the number of entries re-owned.

    Why this is needed: the agent runs as uid 0 inside a user
    namespace whose gid map covers only gid 0, and files created
    under the work root arrive with the unmapped overflow gid 65534
    (the process's egid maps to the overflow gid on that
    filesystem). shadow-utils (groupadd/useradd, used by the acl
    task's Dockerfile) preserves a file's group via
    fchown(fd, 0, <existing gid>) when it rewrites /etc/group,
    /etc/gshadow, /etc/passwd, /etc/shadow; fchown to the unmapped
    gid 65534 fails with EPERM, so groupadd dies with "failure while
    writing changes to /etc/group" on a fresh copy — while the same
    command succeeds once the files carry gid 0 (verified live:
    chown -R 0:0 makes the whole acl RUN step pass). Normalizing
    once at build time makes every in-chroot tool that preserves
    ownership work; probe copies inherit the fixed ownership. The
    base image's group distinctions are already lost by the copy
    (everything arrives as 65534), so nothing is lost by
    normalizing to 0. Gate 1 wave 18 Q3: actually-mounted paths at
    any depth are pruned from the walk — lchown on a live mount
    would touch mounted-filesystem state instead of the copy.
    """
    import stat as _stat
    fixed = 0
    root = os.path.realpath(root)
    mounted = _mounted_paths_under(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in list(dirnames):
            if _is_under_any(os.path.join(dirpath, d), mounted):
                dirnames.remove(d)
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_uid != 0 or st.st_gid != 0:
                try:
                    os.lchown(p, 0, 0)
                    fixed += 1
                except OSError:
                    pass
    try:
        st = os.lstat(root)
        if st.st_uid != 0 or st.st_gid != 0:
            os.lchown(root, 0, 0)
            fixed += 1
    except OSError:
        pass
    return fixed


def _ensure_pytest(root: str, workdir: str, env: dict[str, str],
                   timeout_s: int, log: list[str],
                   required_version: str) -> None:
    """Provision EXACTLY pytest==<required_version> (the version the
    task's run-tests.sh specifies, default 8.4.1). An arbitrary
    importable pytest version is NOT accepted (Gate 1 re-run Q6-B):
    the old code returned early on any importable pytest and fell
    back to the distro python3-pytest (7.4.4 on Ubuntu 24.04) — a
    concrete runtime-fidelity difference from the tasks' declared
    runner. If the required version cannot be reproduced, raise
    PytestFidelityError: the caller records the audit
    fidelity-inconclusive instead of running probes on the wrong
    runner. The apt python3-pytest fallback is REMOVED — it can only
    ever supply the wrong version.

    pip is installed via apt when absent, then pytest is installed
    with --break-system-packages: the base image's Python is
    PEP 668 externally-managed, so a plain `pip install` refuses
    (rc=1) — that is what the Wave 2 smoke test caught. The flag is
    safe here because the chroot is a disposable copy that runs only
    the task's own tests; the pinned version (not the install
    location) is the fidelity property. A venv was considered and
    rejected: python3-venv is not installable from this image's apt
    sources (no candidate even after apt-get update), so a venv
    cannot be created without ensurepip. pip reaches PyPI through
    the intercepting egress proxy, so it is also given --cert
    pointing at the copied CA bundle (see _host_ca_bundle) when
    one was installed at build time; without it TLS verification
    fails and the install raises PytestFidelityError rather than
    silently skipping verification.
    """
    have = _pytest_version_in(root, workdir, env)
    if have == required_version:
        log.append(
            f"pytest {have} already present (required {required_version}).")
        return
    if have is not None:
        log.append(
            f"pytest {have} present, required is {required_version}; "
            "reinstalling via pip ...")
    rc, _ = _exec_in_root(
        root, workdir, env, ["python3", "-m", "pip", "--version"], 120
    )
    if rc != 0:
        log.append("pip not present; installing python3-pip via apt ...")
        _progress("pip not present; installing python3-pip via apt ...")
        rc, out = _exec_in_root(
            root, workdir, env,
            ["/bin/sh", "-c",
             "apt-get update && DEBIAN_FRONTEND=noninteractive "
             "apt-get install -y python3-pip"],
            timeout_s,
        )
        log.append(out[-2000:])
        if rc != 0:
            raise PytestFidelityError(
                f"cannot install pip in chroot (rc={rc}); "
                f"pytest {required_version} cannot be reproduced")
    log.append(f"installing pytest=={required_version} via pip ...")
    _progress(f"installing pytest=={required_version} via pip ...")
    pip_cmd: list[str] = [
        "python3", "-m", "pip", "install", "--quiet", "--no-cache-dir",
        "--break-system-packages",
    ]
    if env.get("SSL_CERT_FILE"):
        # Explicit CA for the intercepting egress proxy (pip's
        # vendored TLS stack does not pick up the store by itself).
        pip_cmd += ["--cert", env["SSL_CERT_FILE"]]
    pip_cmd += [f"pytest=={required_version}"]
    rc, out = _exec_in_root(root, workdir, env, pip_cmd, timeout_s)
    log.append(out[-2000:])
    if rc != 0:
        raise PytestFidelityError(
            f"pip install pytest=={required_version} failed (rc={rc}); "
            "required runner version cannot be reproduced")
    have = _pytest_version_in(root, workdir, env)
    if have != required_version:
        raise PytestFidelityError(
            f"pytest install reported success but version is {have!r}, "
            f"required {required_version}")
    log.append(f"pytest {have} installed (required {required_version}).")


class TestDepsFidelityError(RunnerError):
    """A declared test dependency cannot be reproduced in the chroot.
    The audit for that task is fidelity-inconclusive — it must NOT
    run probes on a partial environment (Gate 1 round-3 Q6A)."""


def _ensure_test_deps(root: str, workdir: str, env: dict[str, str],
                      timeout_s: int, log: list[str],
                      specs: list[str]) -> dict[str, str]:
    """Install the task's declared test dependencies (the
    run-tests.sh `uv pip install` specs and the install.sh pip
    declarations, minus pytest itself) into system python
    at build time (Gate 1 round-3 Q6A; install.sh source added by
    the P0 fix, 2026-12-02 — tasks that declare their test deps at
    build time landed them in a uv project venv the CLI's system
    pytest never sees, so their tests died on imports and the
    oracle baseline came out partial). The task's run-tests.sh
    installs them into a throwaway venv; the CLI runs pytest from
    system python, so without this step the tests cannot import
    their dependencies at all (csv-to-parquet needs pandas/pyarrow,
    pandas-sql-query needs pandas/duckdb — neither is installed by
    the task Dockerfile into system python). Same pip discipline as
    _ensure_pytest (--break-system-packages, --cert for the egress
    proxy). A spec that cannot be installed raises
    TestDepsFidelityError: the caller records the audit
    fidelity-inconclusive instead of running probes on a partial
    environment. pip is already present (installed by
    _ensure_pytest, which runs first).

    Returns the resolved installed versions {name: version} (fix
    round 2026-11-22, R8 F3): the declared specs are mostly
    unpinned ("latest from PyPI"), so the audit record must say
    which versions actually landed. A version query that fails
    returns {} and is logged, never fatal.
    """
    if not specs:
        return {}
    log.append(f"installing test deps via pip: {' '.join(specs)} ...")
    _progress(f"installing test deps via pip: {' '.join(specs)} ...")
    pip_cmd: list[str] = [
        "python3", "-m", "pip", "install", "--quiet", "--no-cache-dir",
        "--break-system-packages",
    ]
    if env.get("SSL_CERT_FILE"):
        pip_cmd += ["--cert", env["SSL_CERT_FILE"]]
    pip_cmd += list(specs)
    rc, out = _exec_in_root(root, workdir, env, pip_cmd, timeout_s)
    log.append(out[-2000:])
    if rc != 0:
        raise TestDepsFidelityError(
            f"pip install {' '.join(specs)} failed (rc={rc}); declared "
            "test dependencies cannot be reproduced")
    versions = _installed_dep_versions(root, workdir, env, specs)
    if versions:
        rendered = ", ".join(f"{n}=={v}"
                             for n, v in sorted(versions.items()))
        log.append(f"test deps installed: {rendered}.")
        _progress(f"test deps installed: {rendered}.")
    else:
        log.append(f"test deps installed: {' '.join(specs)}.")
    return versions


def _installed_dep_versions(root: str, workdir: str, env: dict[str, str],
                            specs: list[str]) -> dict[str, str]:
    """Resolved installed versions for the requested specs, via
    `pip list --format=json` inside the chroot. Names are matched
    case-insensitively with -/_ normalized; a spec whose package
    is absent from the listing is omitted (never invented)."""
    names: dict[str, str] = {}
    for spec in specs:
        m = re.match(r"^([A-Za-z0-9_.\-]+)", spec)
        if m:
            names[m.group(1).lower().replace("_", "-")] = m.group(1)
    if not names:
        return {}
    try:
        rc, out = _exec_in_root(
            root, workdir, env,
            ["python3", "-m", "pip", "list", "--format=json"], 120)
        if rc != 0:
            return {}
        listed = json.loads(out)
    except Exception:
        return {}
    found: dict[str, str] = {}
    for entry in listed:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("name", "")).lower().replace("_", "-")
        if key in names:
            found[names[key]] = str(entry.get("version", ""))
    return found


def _cap_marker_rc(out: str, name: str) -> int | None:
    """The integer after a GGATE_CAP_<NAME>=<n> marker line, or None
    when the marker is absent or malformed."""
    for line in out.splitlines():
        if line.startswith(name + "="):
            try:
                return int(line[len(name) + 1:].strip())
            except ValueError:
                return None
    return None


def _verify_probe_capabilities(image_tag: str) -> dict:
    """Live verification of the probe environment's two Wave B
    failure modes, in a disposable probe copy of the built root
    (Gate 1 wave 17). Returns {"user_switch_ok": bool,
    "user_switch_detail": str, "dev_fd_ok": bool,
    "dev_fd_detail": str}.

    - user switching: create a throwaway user and run a command as
      it (exactly what the ACL task's tests do via runuser). Fails
      when the probe copy's root dir is not traversable (runuser:
      failed to execute bash: Permission denied) or when useradd
      cannot rewrite /etc/passwd (overflow gid).
    - /dev/fd: bash process substitution <(...) (the
      log-summary-date-ranges solution loop). Fails when /proc is
      not mounted or /dev/fd is missing.

    The copy is discarded afterwards, so the throwaway user never
    reaches any graded probe. Any exception inside the check leaves
    both capabilities False (fail closed) with the detail recorded.
    One extra probe copy per build (~1 s); it is the only live proof
    the fixes hold for this image.
    """
    caps: dict = {
        "user_switch_ok": False, "user_switch_detail": "",
        "dev_fd_ok": False, "dev_fd_detail": "",
    }
    workdir = _IMAGES[image_tag]["workdir"]
    env = _env_for(image_tag)
    try:
        with _probe_root(image_tag) as probe:
            _rc, out = _exec_in_root(
                probe, workdir, env,
                ["/bin/bash", "-c",
                 "useradd -m -s /bin/bash ggate-capcheck 2>&1; "
                 "echo GGATE_CAP_USERADD_RC=$?; "
                 "runuser -u ggate-capcheck -- /bin/true 2>&1; "
                 "echo GGATE_CAP_RUNUSER_RC=$?"],
                120,
            )
            caps["user_switch_detail"] = out[-500:]
            add_rc = _cap_marker_rc(out, "GGATE_CAP_USERADD_RC")
            run_rc = _cap_marker_rc(out, "GGATE_CAP_RUNUSER_RC")
            caps["user_switch_ok"] = (add_rc == 0 and run_rc == 0)
            rc, out = _exec_in_root(
                probe, workdir, env,
                ["/bin/bash", "-c",
                 "cat <(echo ggate-dev-fd-ok) 2>&1"],
                60,
            )
            caps["dev_fd_detail"] = out[-500:]
            caps["dev_fd_ok"] = (rc == 0 and "ggate-dev-fd-ok" in out)
    except Exception as exc:  # noqa: BLE001 - fail closed, record it
        detail = f"capability check error: {exc}"[:500]
        caps["user_switch_detail"] = detail
        caps["dev_fd_detail"] = detail
    return caps


def build_image(task_dir: str, image_tag: str,
                timeout_s: int = 1200) -> str:
    """Build the task env inside a chroot. Returns the build log.

    Thin wrapper over _build_image_inner (fix round 2026-11-22,
    R8 F8): any build failure evicts the image — _IMAGES entry and
    per-run work directory — after the inner finally has unmounted
    the chroot, so a failed build can never leave a stale partial
    root registered for later reuse. A successful build stays
    registered until the caller (ggate.audit_task) evicts it when
    the audit finishes.
    """
    try:
        return _build_image_inner(task_dir, image_tag, timeout_s)
    except Exception:
        evict_image(image_tag)
        raise


def _build_image_inner(task_dir: str, image_tag: str,
                       timeout_s: int = 1200) -> str:
    """Build the task env inside a chroot. Returns the build log.

    Creates <WORK_ROOT>/<tag>-<pid>-<uuid8>/built from the pristine
    base, copies the task in, applies the Dockerfile verbatim,
    installs pytest. The built root is registered in _IMAGES for
    later probes. The work directory is namespaced per run (fix
    round 2026-11-22, R8 F8): two concurrent audits of the same
    task used to share WORK_ROOT/<tag>/built, and build_image's
    rmtree could delete a root another audit was probing. The
    caller (ggate.audit_task) evicts the image when the audit
    finishes, which removes the per-run directory.
    """
    if not available():
        raise RunnerError("chroot unavailable: binary or base rootfs missing")
    task_dir = os.path.abspath(task_dir)
    dockerfile = os.path.join(task_dir, "Dockerfile")
    if not os.path.isfile(dockerfile):
        raise RunnerError(f"no Dockerfile in {task_dir}")
    log: list[str] = [f"chroot build for {image_tag} from {task_dir}"]

    tag_dir = _run_dir_for(image_tag)
    built = os.path.join(tag_dir, "built")
    os.makedirs(tag_dir, exist_ok=True)
    _RUN_DIRS[image_tag] = tag_dir
    _progress(f"copying base rootfs ({BASE_ROOT}) ...")
    log.append(f"copying base rootfs ({BASE_ROOT}) -> {built} ...")
    # Gate 1 wave 18 Q3: pre-copy special-file scan + mounted-path
    # exclusion, same as the probe copies — the pristine base has
    # neither (verified: no special files, no mounts), so this is
    # fail-closed defense, not a behavior change.
    base_mounted = _mounted_paths_under(BASE_ROOT)
    _check_copy_source(BASE_ROOT, base_mounted)
    shutil.copytree(BASE_ROOT, built, symlinks=True,
                    ignore=_copy_ignore_for(BASE_ROOT, base_mounted))
    # Gate 1 wave 17: the base rootfs's root dir is mode 2770, and
    # copytree preserves it — a non-root user then cannot traverse
    # / inside the chroot, so runuser exec fails with "Permission
    # denied" (Wave B ACL artifacts). The Docker rootfs root is
    # 0755; apply the same here. (_normalize_ownership below fixes
    # uid/gid, never modes.)
    try:
        os.chmod(built, 0o755)
    except OSError:
        pass

    # Copy the task in (host originals are never mounted, never modified).
    # Gate 1 wave 18 Q3: same pre-copy scan + mounted-path exclusion
    # as the probe copies — a FIFO in the task dir would otherwise
    # raise SpecialFileError mid-copy (or block copy2 forever).
    task_mounted = _mounted_paths_under(task_dir)
    _check_copy_source(task_dir, task_mounted)
    shutil.copytree(task_dir, os.path.join(built, "ggate-task"),
                    symlinks=True, dirs_exist_ok=True,
                    ignore=_copy_ignore_for(task_dir, task_mounted))
    shutil.copytree(os.path.join(task_dir, "tests"),
                    os.path.join(built, "tests"),
                    symlinks=True, dirs_exist_ok=True,
                    ignore=_copy_ignore_for(
                        os.path.join(task_dir, "tests"), task_mounted))
    log.append("task copied to /ggate-task, tests to /tests (copies).")
    _progress("task copied to /ggate-task, tests to /tests.")

    # Host DNS config into the chroot: the egress proxy hostname
    # (hatch-egress-proxy) resolves via the host's /etc/hosts and its
    # nameservers via /etc/resolv.conf; the base image's files know
    # neither, so apt/pip/uv inside the chroot cannot resolve the proxy
    # without these copies. These files hold no credentials (IPs and
    # nameserver addresses only).
    for name in ("hosts", "resolv.conf"):
        shutil.copy2(os.path.join("/etc", name),
                     os.path.join(built, "etc", name))
    log.append("host /etc/hosts + /etc/resolv.conf copied in (DNS fix).")

    # Re-own the copied root to uid/gid 0: files arrive with the
    # unmapped overflow gid 65534, which makes shadow-utils
    # (groupadd/useradd) fail with EPERM on fresh copies (see
    # _normalize_ownership). Done once here; probe copies inherit it.
    n_fixed = _normalize_ownership(built)
    log.append(f"ownership normalized to 0:0 ({n_fixed} entries).")

    # Egress-proxy CA bundle into the chroot (same pattern as the
    # DNS fix above): pip reaches PyPI through the intercepting
    # proxy and its TLS verification fails without this CA. Only
    # the public bundle is copied, never any proxy credential.
    ca_installed = False
    host_ca = _host_ca_bundle()
    if host_ca:
        shutil.copy2(host_ca, os.path.join(built, "etc", "ssl",
                                           "certs",
                                           "hatch-egress-ca.pem"))
        ca_installed = True
        log.append("egress CA bundle copied to /etc/ssl/certs/ "
                   "(in-chroot TLS trust).")
    else:
        log.append("WARNING: no host CA bundle found; in-chroot pip "
                   "TLS verification will fail (fidelity-inconclusive).")

    # Gate 1 wave 17: seed the WORKDIR from the base image's
    # WorkingDir (usually /app), not "/". The old "/" seed made
    # every probe run from / while Docker runs the same image from
    # /app, so relative-path solutions wrote to the wrong place
    # (Wave B: 10 probe-CWD artifacts). An unreadable base config
    # seeds "/" but records workdir_unknown, and the audit fails
    # closed on the affected checks instead of trusting it.
    _base_wd = _base_workdir()
    workdir = _base_wd["workdir"] or "/"
    workdir_unknown = (
        None if _base_wd["workdir"] is not None else _base_wd["source"])
    env: dict[str, str] = {}
    # Dockerfile ARG defaults (build-time only): visible to RUN
    # steps and to variable expansion in later instructions, with
    # ENV taking precedence (Docker semantics); never stored in the
    # image env, so probes do not see them.
    build_args: dict[str, str] = {}
    instructions: list[list[str]] = []
    required_pytest = _required_pytest_version(task_dir)
    _IMAGES[image_tag] = {"root": built, "workdir": workdir,
                          "base_workdir": _base_wd["workdir"],
                          "workdir_source": _base_wd["source"],
                          "workdir_unknown": workdir_unknown,
                          "probe_capabilities": None,
                          "env": env,
                          "instructions": instructions,
                          "pytest_required": required_pytest,
                          "pytest_fidelity": "ok",
                          "ca_bundle": ca_installed}
    log.append(f"base WORKDIR {_base_wd['workdir']} "
               f"({_base_wd['source']})")
    try:
        _mount_devs(built)
        full_env = {**build_args, **_env_for(image_tag)}
        for instr, args in _parse_dockerfile(dockerfile):
            instructions.append([instr, args])
            if instr == "FROM":
                # Exact allowed-image validation (Gate 1 re-run Q6-D):
                # the first token is the image reference; anything
                # but an exact ALLOWED_BASE_IMAGES entry fails closed.
                # A multi-stage `AS` form is rejected (unsupported).
                ref_tokens = args.split()
                ref = ref_tokens[0] if ref_tokens else ""
                if ref not in ALLOWED_BASE_IMAGES or len(ref_tokens) != 1:
                    raise RunnerError(
                        f"unsupported base image (only "
                        f"{ALLOWED_BASE_IMAGES} are available, single-stage "
                        f"FROM only): {args!r}"
                    )
                _IMAGES[image_tag]["from_ref"] = ref
                log.append(f"FROM {args} (base rootfs used as-is)")
            elif instr == "WORKDIR":
                resolved, why = _resolve_workdir(workdir, args, full_env)
                if resolved is None:
                    # Unresolvable WORKDIR: keep the previous one and
                    # record it — the audit fails closed on the
                    # affected checks (see workdir_unknown) instead
                    # of probing from a guessed directory.
                    workdir_unknown = why
                    _IMAGES[image_tag]["workdir_unknown"] = why
                    log.append(f"WORKDIR UNRESOLVABLE: {why}")
                else:
                    workdir = resolved
                    _IMAGES[image_tag]["workdir"] = workdir
                    full_env = {**build_args, **_env_for(image_tag)}
                    log.append(f"WORKDIR {workdir}")
            elif instr == "ARG":
                new_args = _parse_arg_args(args, build_args)
                build_args.update(new_args)
                full_env = {**build_args, **_env_for(image_tag)}
                log.append(f"ARG {sorted(new_args)}")
            elif instr == "ENV":
                new = _parse_env_args(args, {**full_env, **env})
                env.update(new)
                _IMAGES[image_tag]["env"] = env
                full_env = {**build_args, **_env_for(image_tag)}
                log.append(f"ENV {sorted(new)}")
            elif instr == "COPY":
                _apply_copy(task_dir, built, workdir,
                            _expand_env(args, {**build_args, **env}))
                log.append(f"COPY {args}")
            elif instr == "RUN":
                log.append(f"RUN {args}")
                _progress(f"RUN {args[:160]}")
                rc, out = _exec_in_root(
                    built, workdir, full_env, ["/bin/sh", "-c", args],
                    timeout_s,
                )
                log.append(out[-4000:])
                if rc != 0:
                    raise RunnerError(
                        f"Dockerfile RUN failed (rc={rc}): {args!r}\n"
                        f"{out[-4000:]}"
                    )
            else:
                raise RunnerError(
                    f"unsupported Dockerfile instruction: {instr} {args!r}"
                )
        try:
            _ensure_pytest(built, _IMAGES[image_tag]["workdir"],
                           _env_for(image_tag), timeout_s, log,
                           required_pytest)
        except PytestFidelityError as exc:
            # The required runner version cannot be reproduced: do
            # NOT run probes on a wrong pytest version. Record the
            # fidelity failure; audit_task marks the audit
            # fidelity-inconclusive (Gate 1 re-run Q6-B).
            _IMAGES[image_tag]["pytest_fidelity"] = f"inconclusive: {exc}"
            log.append(f"PYTEST FIDELITY: {exc}")
        # Grading preparation (Gate 1 round-3 Q6A): reproduce the
        # task's own grading preparation, parsed from run-tests.sh
        # and the task's install.sh pip declarations (P0 fix,
        # 2026-12-02). The declared test dependencies are installed into system
        # python (the task venv is NOT reproduced: same package
        # versions, system python instead — a recorded fidelity
        # note, not a silent difference). Data generation, when the
        # task regenerates inputs before pytest, is executed ONCE at
        # image build by the task's own Dockerfile (pandas-sql-query:
        # `RUN uv run python /app/generate_data.py`) and the prepared
        # state is reused across probes — per-probe regeneration
        # with unseeded randomness would make determinism measure
        # DATA variation, not grader variation, so determinism is
        # assessed on the frozen input and the deviation is recorded
        # here and in the method record. If the preparation cannot be
        # parsed, or a declared dep cannot be installed, the audit
        # is fidelity-inconclusive (recorded, never silently run on
        # a partial environment).
        prep = grading_preparation(task_dir)
        _IMAGES[image_tag]["grader_setup"] = prep
        _IMAGES[image_tag]["test_deps"] = prep["test_deps"]
        if prep["unparsed_lines"]:
            _IMAGES[image_tag]["test_deps_fidelity"] = (
                "inconclusive: run-tests.sh has unparsed preparation "
                f"lines: {prep['unparsed_lines']}")
            log.append(
                "GRADING SETUP: "
                f"{_IMAGES[image_tag]['test_deps_fidelity']}")
        else:
            _IMAGES[image_tag]["test_deps_fidelity"] = "ok"
            _IMAGES[image_tag]["test_deps_installed_versions"] = {}
            if prep["test_deps"]:
                try:
                    _IMAGES[image_tag][
                        "test_deps_installed_versions"] = _ensure_test_deps(
                        built, _IMAGES[image_tag]["workdir"],
                        _env_for(image_tag), timeout_s, log,
                        prep["test_deps"])
                except TestDepsFidelityError as exc:
                    _IMAGES[image_tag]["test_deps_fidelity"] = (
                        f"inconclusive: {exc}")
                    log.append(f"TEST DEPS FIDELITY: {exc}")
        if prep.get("data_generation"):
            # Ordered list of generation steps (Gate 1 round-5 Q6):
            # log every step, in order — a single-step log line
            # silently dropped the second step.
            for dg in prep["data_generation"]:
                log.append(
                    "GRADING SETUP: data generation "
                    f"{dg['script']} (randomness: {dg['randomness']}) — "
                    "generated once at image build by the task's own "
                    "Dockerfile; NOT regenerated per probe; determinism "
                    "assessed on the frozen input (see method record).")
        if prep["test_deps"]:
            log.append(
                "GRADING SETUP: test deps installed into system python "
                f"(task venv not reproduced): {prep['test_deps']}")
        # Record interpreter + pytest versions for the environment
        # record (Gate 1 Q6).
        rc, out = _exec_in_root(
            built, _IMAGES[image_tag]["workdir"], _env_for(image_tag),
            ["python3", "--version"], 60,
        )
        _IMAGES[image_tag]["python_version"] = out.strip() if rc == 0 else None
        _IMAGES[image_tag]["pytest_version"] = _pytest_version_in(
            built, _IMAGES[image_tag]["workdir"], _env_for(image_tag))
        # Baseline manifest for per-probe oracle-artifact diffs
        # (Gate 1 re-run Q1): captured once, after the build.
        _IMAGES[image_tag]["manifest"] = _manifest_full(built)
    finally:
        _unmount_devs(built)
    # Gate 1 wave 17: live probe-environment capability check in a
    # disposable probe copy (discarded afterwards). Proves the two
    # Wave B environment failure modes are actually fixed in THIS
    # image — user switching (useradd + runuser) and /dev/fd
    # (process substitution) — and records the result in the image
    # record so the audit can fail closed when either is unavailable.
    caps = _verify_probe_capabilities(image_tag)
    _IMAGES[image_tag]["probe_capabilities"] = caps
    log.append(
        "PROBE CAPABILITIES: user_switch_ok="
        f"{caps['user_switch_ok']} dev_fd_ok={caps['dev_fd_ok']}")
    if not caps["user_switch_ok"]:
        log.append(
            "PROBE CAPABILITIES: user switching unavailable: "
            f"{caps['user_switch_detail']}")
    if not caps["dev_fd_ok"]:
        log.append(
            "PROBE CAPABILITIES: /dev/fd unavailable: "
            f"{caps['dev_fd_detail']}")
    log.append("build complete.")
    _progress("build complete.")
    return "\n".join(log)
