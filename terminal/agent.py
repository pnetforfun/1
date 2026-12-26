#!/usr/bin/env python3
"""PAPA NET Git Terminal agent (pull only).

Runs inside a GitHub Codespace next to a pinned Xray with two plain listeners (XHTTP + WebSocket).
It enrolls once with a single-use token, then about once a minute it reports health evidence and
cumulative per-user counters to the PAPA Worker and applies the desired Xray configuration when its
version changes. No inbound control port is opened: the control plane never pushes into a Codespace.

State lives in ``.papa-terminal/`` next to the repository so a stop/start cycle keeps the enrollment.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

AGENT_VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent
STATE_DIR = BASE / ".papa-terminal"
XRAY = STATE_DIR / "bin" / "xray"
STATE_FILE = STATE_DIR / "state.json"
ENROLL_FILE = STATE_DIR / "enroll.json"
CONFIG_FILE = STATE_DIR / "xray.json"
CANDIDATE_FILE = STATE_DIR / "xray.json.candidate"
MANIFEST = json.loads((ROOT / "xray-paths.json").read_text(encoding="utf-8"))
AGENT_CFG = MANIFEST["agent"]
DEFAULTS = MANIFEST["defaults"]
SYNC_SECONDS = int(AGENT_CFG["syncSeconds"])
VISIBILITY_REFRESH_SECONDS = int(AGENT_CFG["visibilityRefreshSeconds"])
MAX_RESTARTS = int(AGENT_CFG["maxRestartsPerWindow"])


def log(message: str) -> None:
    print(f"[papa-terminal] {message}", flush=True)


def acquire_lock():
    """A single agent instance per Codespace (bootstrap may restart it at any time)."""
    try:
        import fcntl
    except ImportError:  # non-Linux developer machine
        return None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handle = (STATE_DIR / "agent.lock").open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another agent instance is already running")
        raise SystemExit(0)
    return handle


def load_state() -> dict:
    if STATE_FILE.is_file():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            log("state file unreadable; starting fresh")
    return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, STATE_FILE)


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()[:12]
    except OSError:
        return "noboot"


def runtime_epoch(state: dict) -> str:
    # Any Xray restart or a new VM resets the counters, so the epoch must change with them.
    return f"{state.get('instance', '?')}-{boot_id()}-{state.get('epochGen', 0)}"


def request(url: str, body=None, timeout: int = 20):
    headers = {"User-Agent": f"PAPA-NET-Terminal-Agent/{AGENT_VERSION}"}
    data = None
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def enroll_material() -> dict | None:
    env = {
        key: os.environ.get(key, "").strip()
        for key in ("PAPA_ORIGIN", "PAPA_SERVER_ID", "PAPA_TERMINAL_ID", "PAPA_ENROLL_TOKEN")
    }
    if all(env.values()):
        return env
    if ENROLL_FILE.is_file():
        try:
            data = json.loads(ENROLL_FILE.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        material = {
            "PAPA_ORIGIN": str(data.get("origin") or data.get("PAPA_ORIGIN") or "").strip(),
            "PAPA_SERVER_ID": str(data.get("serverId") or data.get("PAPA_SERVER_ID") or "").strip(),
            "PAPA_TERMINAL_ID": str(data.get("terminalId") or data.get("PAPA_TERMINAL_ID") or "").strip(),
            "PAPA_ENROLL_TOKEN": str(data.get("token") or data.get("PAPA_ENROLL_TOKEN") or "").strip(),
        }
        if all(material.values()):
            return material
    return None


def enroll(state: dict) -> bool:
    material = enroll_material()
    if not material:
        log("no enrollment material (set the PAPA_* Codespaces secrets or .papa-terminal/enroll.json)")
        return False
    try:
        reply = request(
            material["PAPA_ORIGIN"].rstrip("/") + "/agent/terminal/enroll",
            {
                "serverId": material["PAPA_SERVER_ID"],
                "terminalId": material["PAPA_TERMINAL_ID"],
                "enrollToken": material["PAPA_ENROLL_TOKEN"],
            },
        )
    except urllib.error.HTTPError as exc:
        log(f"enrollment rejected ({exc.code})")
        return False
    except Exception as exc:  # network, DNS, TLS, malformed JSON
        log(f"enrollment failed: {type(exc).__name__}")
        return False
    key = str(reply.get("key") or "")
    if not key:
        log("enrollment reply without a key")
        return False
    state.update(
        {
            "origin": material["PAPA_ORIGIN"].rstrip("/"),
            "serverId": material["PAPA_SERVER_ID"],
            "terminalId": material["PAPA_TERMINAL_ID"],
            "key": key,
            "agentGeneration": reply.get("agentGeneration", 0),
            "instance": state.get("instance") or os.urandom(8).hex(),
            "epochGen": state.get("epochGen", 0),
            "configVersion": state.get("configVersion", ""),
        }
    )
    save_state(state)
    log("enrolled")
    return True


class Xray:
    """Single supervised Xray process (plain XHTTP + WS inbounds)."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.restarts: list[float] = []
        self.version = ""

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, state: dict) -> bool:
        if self.running():
            return True
        if not CONFIG_FILE.is_file():
            return False
        if not XRAY.is_file():
            log("xray binary missing; run terminal/bootstrap.sh")
            return False
        now = time.time()
        self.restarts = [stamp for stamp in self.restarts if now - stamp < 300]
        if len(self.restarts) >= MAX_RESTARTS:
            log("too many xray restarts in the last 5 minutes; waiting")
            return False
        self.restarts.append(now)
        self.process = subprocess.Popen(
            [str(XRAY), "run", "-c", str(CONFIG_FILE)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        state["epochGen"] = int(state.get("epochGen", 0)) + 1
        state["xrayStartedAt"] = int(now)
        save_state(state)
        self.version = self.read_version()
        log(f"xray started (pid {self.process.pid}, epoch {state['epochGen']})")
        return True

    def stop(self) -> None:
        if not self.running():
            return
        assert self.process is not None
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def read_version(self) -> str:
        try:
            output = subprocess.run(
                [str(XRAY), "version"], capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except Exception:
            return ""
        return output.splitlines()[0][:80] if output else ""


def apply_desired(state: dict, xray: Xray, desired: dict) -> bool:
    """Validate the candidate config, replace atomically, restart, and bump the counter epoch."""
    if not isinstance(desired, dict) or not isinstance(desired.get("xray"), dict):
        log("desired configuration malformed")
        return False
    CANDIDATE_FILE.write_text(json.dumps(desired["xray"], separators=(",", ":")), encoding="utf-8")
    try:
        result = subprocess.run(
            [str(XRAY), "run", "-test", "-c", str(CANDIDATE_FILE)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        log(f"xray config test could not run: {type(exc).__name__}")
        CANDIDATE_FILE.unlink(missing_ok=True)
        return False
    if result.returncode != 0:
        log("desired configuration rejected by xray -test")
        CANDIDATE_FILE.unlink(missing_ok=True)
        state["configOk"] = False
        save_state(state)
        return False
    os.replace(CANDIDATE_FILE, CONFIG_FILE)
    state["configVersion"] = str(desired.get("version") or "")
    state["configOk"] = True
    save_state(state)
    xray.stop()
    started = xray.start(state)
    log(f"configuration {state['configVersion']} applied")
    return started


def port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def build_health(state: dict, xray: Xray, ports: dict) -> dict:
    running = xray.running()
    listening = {name: port_listening(port) for name, port in ports.items()}
    config_ok = bool(state.get("configOk")) and CONFIG_FILE.is_file()
    probe_ok = all(listening.values())
    return {
        "ok": running and config_ok and probe_ok,
        "configOk": config_ok,
        "running": running,
        "version": xray.version or xray.read_version(),
        "selfProbeOk": probe_ok,
        "ports": {name: {"listening": value} for name, value in listening.items()},
        "agent": AGENT_VERSION,
    }


def read_counters(endpoint: str) -> dict | None:
    try:
        output = subprocess.run(
            [str(XRAY), "api", "statsquery", f"--server={endpoint}"],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout
        reply = json.loads(output)
    except Exception:
        return None
    counters: dict[str, list[int]] = {}
    for stat in reply.get("stat", []):
        fields = str(stat.get("name", "")).split(">>>")
        if len(fields) != 4 or fields[0] != "user" or fields[2] != "traffic":
            continue
        index = {"uplink": 0, "downlink": 1}.get(fields[3])
        if index is None:
            continue
        try:
            value = int(stat.get("value", 0))
        except (TypeError, ValueError):
            continue
        counters.setdefault(fields[1], [0, 0])[index] = value
    return counters


def ensure_public_ports(ports: dict) -> bool:
    """Public visibility reverts to private on every Codespace restart, so re-apply it."""
    codespace = os.environ.get("CODESPACE_NAME", "").strip()
    if not codespace:
        return False
    gh = shutil.which("gh")
    if not gh:
        log("gh CLI unavailable; cannot re-apply public port visibility")
        return False
    ok = True
    for port in ports.values():
        try:
            result = subprocess.run(
                [gh, "codespace", "ports", "visibility", f"{port}:public", "--codespace", codespace],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as exc:
            log(f"port visibility failed: {type(exc).__name__}")
            ok = False
            continue
        if result.returncode != 0:
            log("port visibility rejected: " + (result.stderr or "").strip()[:160])
            ok = False
    return ok


def advertised_urls(ports: dict, paths: dict) -> dict:
    codespace = os.environ.get("CODESPACE_NAME", "").strip()
    domain = (os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN") or "app.github.dev").strip().lstrip(".")
    if not codespace:
        return {}
    return {
        "originUrl": f"https://{codespace}-{ports['xhttp']}.{domain}{paths['xhttp']}",
        "wsUrl": f"https://{codespace}-{ports['ws']}.{domain}{paths['ws']}",
    }


def sync(state: dict, ports: dict, paths: dict, health: dict, counters: dict | None, visibility_ok: bool):
    body = {
        "serverId": state["serverId"],
        "terminalId": state["terminalId"],
        "key": state["key"],
        "agentGeneration": state.get("agentGeneration"),
        "runtimeEpoch": runtime_epoch(state),
        "configVersion": state.get("configVersion", ""),
        "xray": health,
        "advertised": {**advertised_urls(ports, paths), "visibilityOk": visibility_ok},
    }
    if counters is not None:
        body["counters"] = counters
    return request(state["origin"].rstrip("/") + "/agent/terminal/sync", body)


def main() -> int:
    lock = acquire_lock()
    try:
        return run()
    finally:
        if lock is not None:
            lock.close()


def run() -> int:
    state = load_state()
    if not state.get("instance"):
        state["instance"] = os.urandom(8).hex()
        save_state(state)
    xray = Xray()
    ports = {
        "xhttp": int(state.get("xhttpPort") or DEFAULTS["xhttpPort"]),
        "ws": int(state.get("wsPort") or DEFAULTS["wsPort"]),
    }
    paths = {"xhttp": state.get("xhttpPath") or "/xh", "ws": state.get("wsPath") or "/ws"}
    next_sync = 0.0
    next_visibility = 0.0
    visibility_ok = False
    while True:
        try:
            if not state.get("key"):
                if not enroll(state):
                    time.sleep(SYNC_SECONDS)
                    continue
                next_sync = 0.0
            if CONFIG_FILE.is_file() and not xray.running():
                xray.start(state)
            now = time.time()
            if now >= next_visibility:
                visibility_ok = ensure_public_ports(ports)
                next_visibility = now + VISIBILITY_REFRESH_SECONDS
            if now >= next_sync:
                health = build_health(state, xray, ports)
                counters = read_counters(DEFAULTS["statsEndpoint"]) if xray.running() else None
                try:
                    reply = sync(state, ports, paths, health, counters, visibility_ok)
                except urllib.error.HTTPError as exc:
                    if exc.code == 401:
                        # The admin revoked this terminal (disable, delete, re-enroll): stop serving.
                        log("agent key rejected; stopping xray and dropping the enrollment")
                        state.pop("key", None)
                        save_state(state)
                        xray.stop()
                    elif exc.code == 404:
                        log("runtime disabled or terminal unknown")
                    else:
                        log(f"sync rejected ({exc.code})")
                    next_sync = time.time() + SYNC_SECONDS
                    time.sleep(3)
                    continue
                except Exception as exc:
                    log(f"sync failed: {type(exc).__name__}")
                    next_sync = time.time() + SYNC_SECONDS
                    time.sleep(3)
                    continue
                if isinstance(reply.get("ports"), dict):
                    ports = {name: int(reply["ports"].get(name, ports[name])) for name in ports}
                    state["xhttpPort"], state["wsPort"] = ports["xhttp"], ports["ws"]
                if isinstance(reply.get("paths"), dict):
                    paths = {name: str(reply["paths"].get(name, paths[name])) for name in paths}
                    state["xhttpPath"], state["wsPath"] = paths["xhttp"], paths["ws"]
                save_state(state)
                stats = reply.get("stats") if isinstance(reply.get("stats"), dict) else {}
                if stats.get("error") == "counter_regression":
                    # Xray counters went backwards inside one epoch: force a fresh baseline.
                    state["epochGen"] = int(state.get("epochGen", 0)) + 1
                    save_state(state)
                    log("counter regression reported; epoch advanced")
                desired = reply.get("config")
                if isinstance(desired, dict) and str(desired.get("version") or "") != state.get("configVersion", ""):
                    if apply_desired(state, xray, desired):
                        visibility_ok = ensure_public_ports(ports)
                        next_visibility = time.time() + VISIBILITY_REFRESH_SECONDS
                        next_sync = 0.0  # report the applied version immediately
                        time.sleep(2)
                        continue
                next_sync = time.time() + SYNC_SECONDS + random.random() * 3
        except Exception as exc:  # never let the loop die on an unexpected error
            log(f"loop error: {type(exc).__name__}")
        time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
