#!/usr/bin/env python3
"""Idempotent Codespace bootstrap for a PAPA NET Git Terminal.

Runs from the devcontainer ``postStartCommand`` on every Codespace start:
  1. installs a pinned, checksum-verified Xray release into ``.papa-terminal/bin`` (skipped when present),
  2. restarts the pull agent (``terminal/agent.py``) detached, so stop/start cycles stay safe.

Nothing here contacts PAPA NET: the agent enrolls and pulls its desired configuration afterwards.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent
STATE_DIR = BASE / ".papa-terminal"
BIN_DIR = STATE_DIR / "bin"
WORK_DIR = STATE_DIR / "work"
XRAY = BIN_DIR / "xray"
PID_FILE = STATE_DIR / "agent.pid"
LOG_FILE = STATE_DIR / "agent.log"
MANIFEST = json.loads((ROOT / "xray-paths.json").read_text(encoding="utf-8"))


def log(message: str) -> None:
    print(f"[papa-bootstrap] {message}", flush=True)


def acquire_lock():
    """One bootstrap at a time (postCreate + postStart can overlap)."""
    try:
        import fcntl
    except ImportError:  # non-Linux developer machine
        return None
    handle = (STATE_DIR / "bootstrap.lock").open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another bootstrap run is in progress")
        raise SystemExit(0)
    return handle


def detect_asset() -> str:
    machine = platform.machine().lower()
    assets = MANIFEST["xray"]["assets"]
    if machine in ("x86_64", "amd64"):
        return assets["amd64"]
    if machine in ("aarch64", "arm64"):
        return assets["arm64"]
    raise SystemExit(f"unsupported architecture: {machine}")


def fetch(url: str, timeout: int = 60) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "papa-net-git-terminal/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def release_metadata() -> dict:
    repo = MANIFEST["xray"]["repo"]
    version = str(MANIFEST["xray"]["version"] or "latest")
    path = "latest" if version == "latest" else f"tags/{version}"
    return json.loads(fetch(f"https://api.github.com/repos/{repo}/releases/{path}", timeout=30))


def resolve_asset(metadata: dict, asset_name: str) -> tuple[str, str]:
    entry = next((a for a in metadata.get("assets", []) if a.get("name") == asset_name), None)
    if not entry:
        raise SystemExit(f"release does not publish {asset_name}")
    url = str(entry.get("browser_download_url") or "")
    if not url.startswith("https://github.com/"):
        raise SystemExit("unexpected asset URL")
    pinned = str((MANIFEST["xray"].get("pinnedSha256") or {}).get(asset_name) or "")
    digest = pinned or str(entry.get("digest") or "")
    if not re.fullmatch(r"(sha256:)?[a-f0-9]{64}", digest):
        raise SystemExit("release does not publish a supported SHA-256 digest")
    return digest.split(":")[-1], url


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def install_xray() -> None:
    if XRAY.is_file() and os.access(XRAY, os.X_OK):
        log("xray already installed")
        return
    asset = detect_asset()
    digest, url = resolve_asset(release_metadata(), asset)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    archive = WORK_DIR / asset
    log(f"downloading {asset}")
    archive.write_bytes(fetch(url, timeout=300))
    actual = sha256_file(archive)
    if actual != digest:
        archive.unlink(missing_ok=True)
        raise SystemExit(f"checksum mismatch for {asset}: {actual} != {digest}")
    with zipfile.ZipFile(archive) as bundle:
        with bundle.open("xray") as source, (WORK_DIR / "xray").open("wb") as target:
            shutil.copyfileobj(source, target)
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(WORK_DIR / "xray", 0o755)
    os.replace(WORK_DIR / "xray", XRAY)
    archive.unlink(missing_ok=True)
    log("xray installed")


def stop_previous_agent() -> None:
    if not PID_FILE.is_file():
        return
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except ValueError:
        PID_FILE.unlink(missing_ok=True)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        return
    except PermissionError:
        log(f"cannot signal previous agent pid {pid}")
        return
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    PID_FILE.unlink(missing_ok=True)


def start_agent() -> None:
    stop_previous_agent()
    with LOG_FILE.open("a", encoding="utf-8") as log_handle:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "agent.py")],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(BASE),
        )
    PID_FILE.write_text(f"{process.pid}\n", encoding="utf-8")
    log(f"agent started (pid {process.pid})")


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    lock = acquire_lock()
    try:
        install_xray()
        start_agent()
    finally:
        if lock is not None:
            lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
