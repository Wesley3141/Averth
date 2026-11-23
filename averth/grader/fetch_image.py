#!/usr/bin/env python3
"""Fetch a container image via the registry HTTP API and save a
`docker load`-compatible tarball.

Why this exists: dockerd's Go HTTP client cannot complete TLS handshakes
to registries through this VM's egress proxy (consistent "TLS handshake
timeout"), while Python's and curl's HTTPS through the same proxy works
fine and fast. So the image is fetched with Python (stdlib only) and
loaded into Docker with `docker load`, bypassing dockerd's registry
client entirely. The image content is identical — same digests, verified
by sha256 on every blob.

Usage:
  python3 fetch_image.py ghcr.io laude-institute/t-bench/ubuntu-24-04 20250624 /path/out.tar
  python3 fetch_image.py registry-1.docker.io library/hello-world latest /path/out.tar

Token services:
  ghcr.io -> https://ghcr.io/token?service=ghcr.io
  registry-1.docker.io -> https://auth.docker.io/token?service=registry.docker.io
"""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile

TOKEN_SERVICES = {
    "ghcr.io": ("https://ghcr.io/token", "ghcr.io"),
    "registry-1.docker.io": ("https://auth.docker.io/token", "registry.docker.io"),
}

MANIFEST_LIST_TYPES = {
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
}


def _curl(url, token=None, accept=None, out_path=None):
    """GET via curl (reliable through this VM's egress proxy; Python's
    urllib intermittently gets connections reset mid-response here).
    Retries on all errors. Returns response bytes, or None when out_path
    is given (body written to the file)."""
    cmd = ["curl", "-sS", "-L", "--fail", "--retry", "5", "--retry-delay", "2",
           "--retry-all-errors", "--max-time", "600"]
    if token:
        cmd += ["-H", f"Authorization: Bearer {token}"]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    if out_path:
        cmd += ["-o", out_path]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise SystemExit(f"curl failed ({proc.returncode}) for {url}: "
                         f"{proc.stderr.decode(errors='replace')[-300:]}")
    return None if out_path else proc.stdout


def get_token(registry, repo):
    base, service = TOKEN_SERVICES[registry]
    url = f"{base}?service={service}&scope=repository:{repo}:pull"
    return json.loads(_curl(url))["token"]


def get_manifest(registry, repo, ref, token):
    accept = ", ".join([
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ])
    url = f"https://{registry}/v2/{repo}/manifests/{ref}"
    data = json.loads(_curl(url, token, accept))
    if data.get("mediaType") in MANIFEST_LIST_TYPES or "manifests" in data:
        for m in data["manifests"]:
            plat = m.get("platform", {})
            if plat.get("architecture") == "amd64" and plat.get("os") == "linux":
                digest = m["digest"]
                return json.loads(_curl(
                    f"https://{registry}/v2/{repo}/manifests/{digest}",
                    token, accept))
        raise SystemExit("no linux/amd64 manifest in index")
    return data


def fetch_blob(registry, repo, digest, token, out_path, expect_size=None):
    url = f"https://{registry}/v2/{repo}/blobs/{digest}"
    _curl(url, token, out_path=out_path)
    h = hashlib.sha256()
    total = 0
    with open(out_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    actual = "sha256:" + h.hexdigest()
    if actual != digest:
        raise SystemExit(f"digest mismatch for {digest}: got {actual}")
    if expect_size is not None and total != expect_size:
        raise SystemExit(f"size mismatch for {digest}: got {total}, want {expect_size}")
    return total


def main():
    # Fix round 2026-11-22 (R8 F7): the old code unpacked
    # sys.argv[1:5] bare — missing args raised IndexError, and an
    # unknown registry raised KeyError. Validate the argument count,
    # the registry, and repo/ref before interpolating them into
    # URLs. repo is a registry path (lowercase, /-separated, no ..
    # components); ref is a tag or a sha256: digest.
    if len(sys.argv) != 5:
        raise SystemExit(
            "usage: fetch_image.py <registry> <repo> <ref> <out.tar>\n"
            "  registry: ghcr.io or registry-1.docker.io\n"
            "  repo: e.g. laude-institute/t-bench/ubuntu-24-04\n"
            "  ref: tag (e.g. 20250624) or sha256:<hex> digest\n"
            "  out.tar: destination tarball path")
    registry, repo, ref, out_tar = sys.argv[1:5]
    if registry not in TOKEN_SERVICES:
        raise SystemExit(
            f"unknown registry: {registry!r} "
            f"(supported: {sorted(TOKEN_SERVICES)})")
    if not re.fullmatch(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*", repo) \
            or ".." in repo.split("/"):
        raise SystemExit(f"invalid repo: {repo!r}")
    if not (re.fullmatch(r"[A-Za-z0-9_.\-]+", ref)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", ref)):
        raise SystemExit(f"invalid ref: {ref!r}")
    work = out_tar + ".parts"
    os.makedirs(work, exist_ok=True)
    print(f"token for {repo} ...", flush=True)
    token = get_token(registry, repo)
    print("manifest ...", flush=True)
    manifest = get_manifest(registry, repo, ref, token)
    config_digest = manifest["config"]["digest"]
    layers = manifest["layers"]
    print(f"config {config_digest}, {len(layers)} layers", flush=True)

    cfg_path = os.path.join(work, "config.json")
    fetch_blob(registry, repo, config_digest, token, cfg_path,
               manifest["config"].get("size"))
    layer_files = []
    for i, layer in enumerate(layers):
        digest = layer["digest"]
        print(f"layer {i+1}/{len(layers)} {digest} "
              f"({layer.get('size', 0) // 1024 // 1024} MB) ...", flush=True)
        blob_path = os.path.join(work, f"layer{i}.tar")
        fetch_blob(registry, repo, digest, token, blob_path, layer.get("size"))
        layer_files.append((digest, blob_path))

    # Assemble a docker-load tarball.
    config_hex = config_digest.split(":", 1)[1]
    manifest_json = [{
        "Config": f"{config_hex}.json",
        "RepoTags": [f"{repo}:{ref}"],
        "Layers": [f"{d.split(':', 1)[1]}/layer.tar" for d, _ in layer_files],
    }]
    with tarfile.open(out_tar, "w") as tf:
        # config
        with open(cfg_path, "rb") as f:
            data = f.read()
        ti = tarfile.TarInfo(f"{config_hex}.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
        # manifest.json
        mj = json.dumps(manifest_json).encode()
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(mj)
        tf.addfile(ti, io.BytesIO(mj))
        # layers
        for digest, blob_path in layer_files:
            hexd = digest.split(":", 1)[1]
            ti = tarfile.TarInfo(f"{hexd}/layer.tar")
            ti.size = os.path.getsize(blob_path)
            with open(blob_path, "rb") as f:
                tf.addfile(ti, f)
    print(f"wrote {out_tar} ({os.path.getsize(out_tar) // 1024 // 1024} MB)", flush=True)


if __name__ == "__main__":
    main()
