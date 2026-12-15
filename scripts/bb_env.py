"""bb_env.py — run the bb CLI from launchd/cron, outside any bb thread.

Inside a thread bb exports BB_CLI and BB_SERVER_URL. Outside, the CLI targets the
local server on 127.0.0.1:38886; after the server moved to another machine that
server only answers HTTP 410 `server_moved`, so every call fails.

On a machine whose server moved away, the host daemon keeps an authenticated local
proxy to the remote server on a random 127.0.0.1 port that is not written anywhere.
This module finds it: the daemon PID owns the port in `~/.bb/host-daemon-port`;
among the daemon's few loopback listeners the proxy is the one where
`bb environment list` succeeds. The result is cached.

`bb_command(*args)` returns (argv, env) ready for subprocess.run.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lib_aw import STATE_DIR  # noqa: E402

BB_HOME = Path(os.environ.get("BB_DATA_DIR") or Path.home() / ".bb")
DAEMON_CLI = BB_HOME / "npm/lib/node_modules/bb-app/host-daemon/dist/bb"
APP_CLI = Path("/Applications/bb.app/Contents/Resources/app.asar.unpacked/node_modules/bb-app/host-daemon/dist/bb")
CACHE = STATE_DIR / "bb_server_url.json"
VERIFY_TIMEOUT_SEC = 30
# launchd PATH often lacks /usr/sbin, where lsof lives.
LSOF = shutil.which("lsof") or "/usr/sbin/lsof"


def bb_cli() -> str | None:
    """Daemon-managed CLI first: bare `bb` on a launchd PATH can be a stale build."""
    for c in (os.environ.get("BB_CLI"), str(DAEMON_CLI), shutil.which("bb"), str(APP_CLI)):
        if c and Path(c).exists():
            return c
    return None


def _daemon_pid() -> int | None:
    try:
        port = int((BB_HOME / "host-daemon-port").read_text().strip())
    except (OSError, ValueError):
        return None
    r = subprocess.run([LSOF, "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
                       capture_output=True, text=True, timeout=10)
    pids = [int(p) for p in r.stdout.split() if p.isdigit()]
    return pids[0] if pids else None


def _daemon_node_dir(pid: int) -> str | None:
    """The CLI is a `#!/usr/bin/env node` script; reuse the daemon's node."""
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    first = (r.stdout.strip().split() or [""])[0]
    return str(Path(first).parent) if first.endswith("/node") else None


def _loopback_ports(pid: int) -> list[int]:
    r = subprocess.run([LSOF, "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN"],
                       capture_output=True, text=True, timeout=10)
    return sorted({int(m) for m in re.findall(r"127\.0\.0\.1:(\d+) \(LISTEN\)", r.stdout)})


def _env(cli: str, server_url: str | None, node_dir: str | None) -> dict:
    env = dict(os.environ)
    path = [p for p in (node_dir, str(Path(cli).parent)) if p] + [env.get("PATH", "/usr/bin:/bin")]
    env["PATH"] = ":".join(path)
    if server_url:
        env["BB_SERVER_URL"] = server_url
    return env


def _works(cli: str, env: dict) -> bool:
    try:
        r = subprocess.run([cli, "environment", "list", "--limit", "1", "--json"],
                           capture_output=True, text=True, timeout=VERIFY_TIMEOUT_SEC, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.lstrip().startswith("[")


def _discover(cli: str) -> tuple[str | None, str | None]:
    pid = _daemon_pid()
    if pid is None:
        return None, None
    node_dir = _daemon_node_dir(pid)
    try:
        own = int((BB_HOME / "host-daemon-port").read_text().strip())
    except (OSError, ValueError):
        own = None
    # The daemon listens on a handful of loopback ports; the proxy is the one where
    # the CLI works. (An HTTP probe is not enough: the remote sits behind a WAF.)
    for port in _loopback_ports(pid):
        if port == own:
            continue
        url = f"http://127.0.0.1:{port}"
        if _works(cli, _env(cli, url, node_dir)):
            return url, node_dir
    return None, node_dir


def bb_command(*args: str) -> tuple[list[str], dict]:
    """argv + env for one bb CLI call. Raises RuntimeError when bb is unreachable."""
    cli = bb_cli()
    if not cli:
        raise RuntimeError("bb CLI not found")
    if os.environ.get("BB_SERVER_URL"):  # inside a thread: bb already set it up
        return [cli, *args], _env(cli, None, None)
    try:
        cached = json.loads(CACHE.read_text())
    except (OSError, ValueError):
        cached = {}
    pid = _daemon_pid()
    # A cache is valid only for the daemon that opened that port: a restart moves it.
    if cached.get("cli") == cli and cached.get("server_url") and cached.get("pid") == pid:
        env = _env(cli, cached["server_url"], cached.get("node_dir"))
        if time.time() - cached.get("checked_at", 0) < 600:
            return [cli, *args], env
        if _works(cli, env):
            _save(cli, cached["server_url"], cached.get("node_dir"), pid)
            return [cli, *args], env
    # A local installation may have a working default server and no host daemon.
    default_env = _env(cli, None, None)
    if _works(cli, default_env):
        return [cli, *args], default_env
    url, node_dir = _discover(cli)
    if url is None:
        raise RuntimeError("bb server unreachable: no local daemon proxy answers "
                           "(server moved and daemon not running?)")
    _save(cli, url, node_dir, pid)
    return [cli, *args], _env(cli, url, node_dir)


def _save(cli: str, url: str, node_dir: str | None, pid: int | None) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps({"cli": cli, "server_url": url, "node_dir": node_dir,
                                 "pid": pid, "checked_at": time.time()}))
