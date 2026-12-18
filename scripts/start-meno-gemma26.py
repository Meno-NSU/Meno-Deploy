#!/usr/bin/env python3
"""Everest only. Run with python3 start-meno-gemma26.py [--status].

Uses the installed vLLM 0.35.0 environment, Gemma 4 26B and the tuned
Meno JSON shortlist (16K, MTP K=5). Requires the existing relay on 9022.
Does not stop processes, switch routes, download models or pick another GPU.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.request import urlopen

ROOT = Path("/workspace/data/meno-gemma26-h100-20261208")
RELEASE = ROOT / "deploy26-ragu-mtp5-json16k-20261217-ae38e03"
RUNTIME = ROOT / "deploy26-vllm035-20261210"
LOCK = Path("/workspace/data/codex-speed-audit-20261121/ragas-supplemental-v1/window/manager.lock")
LOG = RELEASE / "service.log"
NAME = "gemma-4-26B-A4B-it"


def pinned(path, sha):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"Unexpected release file: {path}")
    return json.loads(data)


def get(port, path):
    with urlopen(f"http://127.0.0.1:{port}/{path}", timeout=5) as response:
        return json.load(response), response.headers.get("X-Meno-Audit-Backend")


def ready(argv):
    listeners = subprocess.check_output(["ss", "-ltnpH", "sport = :9031"], text=True)
    if not listeners:
        return False
    pids = set(re.findall(r"pid=(\d+)", listeners))
    if len(pids) != 1 or Path("/proc", pids.pop(), "cmdline").read_bytes().decode().rstrip("\0").split("\0") != argv:
        raise SystemExit("Port 9031 is in use by a different service")
    try:
        for port in (9031, 9022):
            result, backend = get(port, "v1/models")
            if port == 9022 and backend != "h100":
                raise SystemExit("Relay is not serving H100")
            if not any(m["id"] == NAME and m["root"] == argv[3] and m["max_model_len"] == 100000
                       for m in result["data"]):
                raise SystemExit(f"Unexpected model on {port}")
    except OSError:
        return False
    print(f"Ready: {NAME} + tuned_json MTP K=5, 100000 tokens, 9022 -> 9031")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="Check only, never start")
    args = parser.parse_args()
    launch = pinned(ROOT / "arena-identity-20261210/canonical-launch.private.json",
                    "abdd4067406694cf66e5b39f6fcea36043b97a89c5d040dd317c83a0b1a9e4f4")
    env = pinned(RUNTIME / "primary-launch.private.json",
                 "f0599fee60c6637b505a4dea1c3bc0047fd611d0e8342c164e4d1280dd403645")["env_overrides"]
    manifest = pinned(RELEASE / "release.json",
                      "8ce130e393459e863c75c2625af6ab5801d974cd7bdd21f43f79a135b7fc756c")
    argv = launch["argv"]
    if ready(argv):
        return
    if args.status:
        raise SystemExit(f"Not ready. See {LOG}")
    os.umask(0o077)
    with LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if get(9022, "__audit_status")[0]["backend"] != "h100":
            raise SystemExit("Check the relay route first")
        gpu = manifest["gpu"]
        query = ["nvidia-smi", "-i", gpu, "--format=csv,noheader,nounits"]
        free = int(subprocess.check_output(query + ["--query-gpu=memory.free"]))
        pids = set(map(int, subprocess.check_output(query + ["--query-compute-apps=pid"]).split()))
        if free < 74000 or not pids.issubset(manifest["resident_pids"]):
            raise SystemExit(f"Assigned H100 busy ({free} MiB free). Check nvidia-smi")
        if subprocess.check_output(["ss", "-ltnH", "sport = :9031"]):
            raise SystemExit("Port 9031 is busy")
        for path in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if os.fsencode(argv[1]) in path.read_bytes().split(b"\0"):
                    raise SystemExit("Gemma is already starting")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
        print(f"Starting on {gpu}. Log: {LOG}", flush=True)
        with LOG.open("ab") as log:
            child = subprocess.Popen(argv, cwd=launch["cwd"], env=dict(env, HOME=str(Path.home()), LANG="C.UTF-8"),
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        for _ in range(300):
            if child.poll() is not None:
                raise SystemExit(f"Gemma exited ({child.returncode}). See {LOG}")
            if ready(argv):
                return
            time.sleep(2)
        raise SystemExit(f"Readiness timed out. Check PID {child.pid} and {LOG}")


if __name__ == "__main__":
    main()
