#!/usr/bin/env python3
"""bb_turns.py — incremental SQLite collector for agent turn runtime across bb.

Reads threads across all hosts and providers from the bb CLI (`bb thread list`,
`bb project list`, `bb environment list`, `bb machine list`) and incrementally
fetches `bb thread log <tid> --after-seq <last_seq> --json`, storing per-turn
intervals (`turn/started` → terminal turn event) in `<state_dir>/bb_turns.sqlite`.

Only threads whose lifetime overlaps the requested window and whose `updatedAt`
advanced (or that still have an open turn) are queried, so steady-state ticks
take seconds even with thousands of historical threads.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import bb_env
import bb_threads
from lib_aw import STATE_DIR, TRACKER_CONFIG, iso, real_project_from_cwd

DB_PATH = STATE_DIR / "bb_turns.sqlite"

THREAD_LIST_PAGE_SIZE = 2000
LOG_PAGE_SIZE = 1000
BB_TIMEOUT_SEC = 60
MAX_WORKERS = 6

# Terminal turn event types emitted by bb providers.
TERMINAL_TURN_TYPES = frozenset({
    "turn/completed",
    "turn/failed",
    "turn/cancelled",
    "turn/stopped",
    "turn/interrupted",
})

# Cap for a hung/aborted turn that never received a terminal event.
UNCLOSED_TURN_CAP_SEC = 3600.0
# If an active thread emitted an event within this window, treat it as still
# running up to `now` (capped by UNCLOSED_TURN_CAP_SEC).
OPEN_TURN_GRACE_SEC = 900.0
MIN_TURN_SEC = 1.0

# Extra worktree path markers used by remote/custom setups in addition to lib_aw.
_EXTRA_WORKTREE_SEPARATORS = ("/.worktrees/", "/_wt/")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bb_threads (
  thread_id TEXT PRIMARY KEY,
  project_id TEXT,
  project_name TEXT,
  resolved_project TEXT,
  raw_project TEXT,
  environment_id TEXT,
  environment_path TEXT,
  host_id TEXT,
  host_name TEXT,
  provider_id TEXT,
  title TEXT,
  parent_thread_id TEXT,
  status TEXT,
  created_at_ms INTEGER,
  updated_at_ms INTEGER,
  last_seq INTEGER NOT NULL DEFAULT 0,
  last_synced_updated_at_ms INTEGER NOT NULL DEFAULT 0,
  open_turn_id TEXT,
  open_turn_start_seq INTEGER,
  open_turn_start_ms INTEGER,
  open_turn_last_event_ms INTEGER,
  open_turn_provider_thread_id TEXT,
  synced_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_bb_threads_updated ON bb_threads(updated_at_ms);

CREATE TABLE IF NOT EXISTS bb_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bb_turns (
  thread_id TEXT NOT NULL,
  turn_key TEXT NOT NULL,
  start_seq INTEGER NOT NULL,
  end_seq INTEGER,
  start_ts REAL NOT NULL,
  end_ts REAL NOT NULL,
  status TEXT NOT NULL,
  closed INTEGER NOT NULL DEFAULT 1,
  provider_thread_id TEXT,
  PRIMARY KEY (thread_id, turn_key)
);
CREATE INDEX IF NOT EXISTS ix_bb_turns_range ON bb_turns(end_ts, start_ts);
CREATE INDEX IF NOT EXISTS ix_bb_turns_thread ON bb_turns(thread_id);
"""


@dataclass
class OpenTurnState:
    turn_key: str
    start_seq: int
    start_ms: int
    last_event_ms: int
    provider_thread_id: str = ""


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA busy_timeout = 15000")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.executescript(SCHEMA)
    return con


def _bb_json(*args: str, timeout: int = BB_TIMEOUT_SEC) -> object:
    argv, env = bb_env.bb_command(*args, "--json")
    out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    if out.returncode != 0:
        msg = (out.stderr or out.stdout).strip()[:200]
        raise RuntimeError(f"bb {' '.join(args)} failed: {msg}")
    return json.loads(out.stdout)


def _as_list(data: object) -> list[dict]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "events", "environments", "threads", "projects", "machines"):
            val = data.get(key)
            if isinstance(val, list):
                return val
    raise ValueError("unexpected bb list response")


def _fetch_projects() -> dict[str, dict]:
    items = _as_list(_bb_json("project", "list", "--include-personal"))
    return {p["id"]: p for p in items if isinstance(p, dict) and p.get("id")}


def _fetch_machines() -> list[dict]:
    return [m for m in _as_list(_bb_json("machine", "list")) if isinstance(m, dict) and m.get("id")]


def _detect_local_host_id(machines: list[dict]) -> str:
    """Never infer identity from connection status or OS alone."""
    explicit = (os.environ.get("BB_HOST_ID") or "").strip() or TRACKER_CONFIG.bb_local_host_id
    if explicit:
        return explicit

    def short(name: str) -> str:
        return name.strip().split(".", 1)[0].casefold()

    names = {short(socket.gethostname())}
    if sys.platform == "darwin":
        try:
            names.add(short(subprocess.check_output(
                ["/usr/sbin/scutil", "--get", "LocalHostName"],
                text=True, timeout=2, stderr=subprocess.DEVNULL,
            )))
        except (OSError, subprocess.SubprocessError):
            pass
    names.discard("")
    matches = {str(m["id"]) for m in machines if short(m.get("name") or "") in names}
    return matches.pop() if len(matches) == 1 else ""


def _fetch_environments() -> dict[str, tuple[str, str]]:
    """Return {env_id: (path, host_id)} across active and destroyed environments."""
    envs: dict[str, tuple[str, str]] = {}
    for flag in ([], ["--status", "destroyed"]):
        try:
            items = _as_list(_bb_json("environment", "list", "--limit", "100000", *flag))
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            if not flag:
                raise
            continue
        for e in items:
            if isinstance(e, dict) and e.get("id"):
                envs[e["id"]] = (e.get("path") or "", e.get("hostId") or "")
    return envs


def _fetch_all_threads() -> list[dict]:
    """Fetch live, archived and hidden threads with pagination."""
    by_id: dict[str, dict] = {}
    try:
        offset = 0
        while True:
            batch = _as_list(_bb_json(
                "thread", "list",
                "--include-archived", "--include-hidden",
                "--limit", str(THREAD_LIST_PAGE_SIZE),
                "--offset", str(offset),
            ))
            if not batch:
                break
            new_count = 0
            for t in batch:
                tid = t.get("id") if isinstance(t, dict) else None
                if tid and tid not in by_id:
                    new_count += 1
                if tid:
                    by_id[tid] = t
            if len(batch) < THREAD_LIST_PAGE_SIZE:
                break
            if new_count == 0:
                raise ValueError("bb thread list pagination stalled")
            offset += len(batch)
        return list(by_id.values())
    except RuntimeError as exc:
        if "unknown option" not in str(exc).lower():
            raise
        # Fallback for older bb CLI versions without --include-archived.
        for flag in ([], ["--archived"], ["--include-hidden"]):
            for t in _as_list(_bb_json("thread", "list", *flag)):
                if isinstance(t, dict) and t.get("id"):
                    by_id[t["id"]] = t
        return list(by_id.values())


def _fetch_thread_log_after(thread_id: str, after_seq: int) -> list[dict]:
    """Fetch all events for `thread_id` with seq > after_seq in chronological order."""
    events: list[dict] = []
    cur = after_seq
    while True:
        args = ["thread", "log", thread_id, "--limit", str(LOG_PAGE_SIZE)]
        if cur > 0:
            args.extend(["--after-seq", str(cur)])
        batch = _as_list(_bb_json(*args))
        if not batch:
            break
        events.extend(batch)
        last_seq = max((int(e.get("seq") or 0) for e in batch), default=0)
        if last_seq <= cur:
            raise ValueError("bb log pagination stalled")
        if len(batch) < LOG_PAGE_SIZE:
            break
        cur = last_seq
    return events


# ── project resolution ────────────────────────────────────────────────────────
def _strip_worktree(path: str) -> str:
    if not path:
        return ""
    norm = path.replace("\\", "/")
    for sep in ("/.task-runner/worktrees/", "/.git/worktrees/", *_EXTRA_WORKTREE_SEPARATORS):
        if sep in norm:
            norm = norm.split(sep, 1)[0]
    return norm.rstrip("/")


def _norm_path_for_compare(path: str) -> str:
    if not path:
        return ""
    p = Path(path).expanduser()
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _match_title_rules(title: str) -> str:
    if not title:
        return ""
    for pattern, project in TRACKER_CONFIG.bb_title_rules.items():
        if re.search(pattern, title):
            return project
    return ""


def _is_container_project(proj: dict | None) -> bool:
    """True when a bb project acts as a multi-project container rather than one product."""
    if not proj:
        return False
    if proj.get("kind") == "personal":
        return True
    if (proj.get("name") or "").strip().lower() in ("personal", "workspace hub"):
        return True
    container_roots = {_norm_path_for_compare(str(r)) for r in TRACKER_CONFIG.bb_container_roots}
    if not container_roots:
        return False
    for src in proj.get("sources") or []:
        sp = src.get("path") if isinstance(src, dict) else None
        if sp and _norm_path_for_compare(sp) in container_roots:
            return True
    return False


def resolve_thread_project(
    thread: dict,
    projects_by_id: dict[str, dict],
    env_path: str = "",
) -> tuple[str, str]:
    """Resolve `(canonical_project, raw_project)` for a bb thread.

    Priority:
      1. Concrete (non-container) bb projectId → bb project name, so remote
         checkouts and worktrees (e.g. `/home/.../projects/<proj>/_wt/...`)
         always resolve identically to local checkouts.
      2. Container bb projects (personal, Workspace Hub, or projects whose
         source path is in `bb.container_roots`) → subproject path via
         `bb_threads.project_for_thread`, with `bb.title_rules` applied at
         container roots (local or remote).
      3. Fallback when projectId is missing/unknown → `bb_threads.project_for_thread`.
    """
    path = env_path or thread.get("environmentPath") or ""
    base_path = _strip_worktree(path)
    raw_project = real_project_from_cwd(base_path) if base_path else ""
    title = thread.get("title") or ""

    pid = thread.get("projectId") or ""
    proj = projects_by_id.get(pid)
    proj_name = (proj.get("name") or "").strip() if proj else ""

    if proj and not _is_container_project(proj) and proj_name:
        return proj_name, raw_project

    # Container project or missing projectId.
    if proj and _is_container_project(proj):
        source_paths = {
            _norm_path_for_compare(s.get("path") or "")
            for s in (proj.get("sources") or [])
            if isinstance(s, dict) and s.get("path")
        }
        container_roots = {_norm_path_for_compare(str(r)) for r in TRACKER_CONFIG.bb_container_roots}
        norm_base = _norm_path_for_compare(base_path) if base_path else ""

        # Specific subproject directory inside a container (not the container root itself).
        if base_path and norm_base not in container_roots and norm_base not in source_paths:
            sub = bb_threads.project_for_thread(base_path, title)
            if sub and sub not in ("unknown", "?"):
                return sub, raw_project

        # Container root (local or remote) or no path: apply bb title_rules first.
        by_title = _match_title_rules(title)
        if by_title:
            return by_title, raw_project

        if proj.get("kind") == "personal" or "personal" in proj_name.lower():
            return "PERSONAL", raw_project
        if proj_name:
            return proj_name, raw_project

    if base_path:
        guessed = bb_threads.project_for_thread(base_path, title)
        if guessed and guessed not in ("unknown", "?"):
            return guessed, raw_project

    by_title = _match_title_rules(title)
    if by_title:
        return by_title, raw_project
    return proj_name or "unknown", raw_project


# ── turn state machine ────────────────────────────────────────────────────────
def _to_ms(value: object) -> int | None:
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _terminal_status(event_type: str, data: dict) -> str:
    explicit = data.get("status")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if "/" in event_type:
        return event_type.rsplit("/", 1)[-1]
    return "completed"


def apply_log_events(
    open_turn: OpenTurnState | None,
    events: list[dict],
    *,
    unclosed_cap_sec: float = UNCLOSED_TURN_CAP_SEC,
) -> tuple[list[dict], OpenTurnState | None, int]:
    """Process ordered raw bb thread events into completed turn records.

    Returns `(completed_turns, new_open_turn, max_seq)`.
    Each item in `completed_turns` is a dict:
      `{turn_key, start_seq, end_seq, start_ts, end_ts, status, closed, provider_thread_id}`.
    """
    completed: list[dict] = []
    cur = open_turn
    max_seq = 0
    cap_ms = int(unclosed_cap_sec * 1000)

    ordered = sorted(events, key=lambda e: int(e.get("seq") or 0))
    for ev in ordered:
        seq = int(ev.get("seq") or 0)
        if seq > max_seq:
            max_seq = seq
        ts_ms = _to_ms(ev.get("createdAt"))
        if ts_ms is None:
            continue
        etype = ev.get("type") or ""
        scope = ev.get("scope") if isinstance(ev.get("scope"), dict) else {}
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        turn_id = scope.get("turnId") or data.get("turnId") or ""
        prov_tid = data.get("providerThreadId") or ""

        if etype == "turn/started":
            # Previous turn never got a terminal event: close it conservatively.
            if cur is not None:
                end_ms = min(max(cur.start_ms, cur.last_event_ms), ts_ms, cur.start_ms + cap_ms)
                completed.append({
                    "turn_key": cur.turn_key,
                    "start_seq": cur.start_seq,
                    "end_seq": None,
                    "start_ts": cur.start_ms / 1000.0,
                    "end_ts": max(cur.start_ms, end_ms) / 1000.0,
                    "status": "unclosed",
                    "closed": 1,
                    "provider_thread_id": cur.provider_thread_id,
                })
            cur = OpenTurnState(
                turn_key=str(turn_id) if turn_id else f"seq:{seq}",
                start_seq=seq,
                start_ms=ts_ms,
                last_event_ms=ts_ms,
                provider_thread_id=str(prov_tid) if prov_tid else "",
            )
            continue

        if etype in TERMINAL_TURN_TYPES:
            if cur is None:
                continue
            # Match turnId if both carry one; ignore mismatched stray completion.
            if turn_id and cur.turn_key and not cur.turn_key.startswith("seq:") and str(turn_id) != cur.turn_key:
                continue
            end_ms = max(cur.start_ms, ts_ms)
            completed.append({
                "turn_key": cur.turn_key,
                "start_seq": cur.start_seq,
                "end_seq": seq,
                "start_ts": cur.start_ms / 1000.0,
                "end_ts": end_ms / 1000.0,
                "status": _terminal_status(etype, data),
                "closed": 1,
                "provider_thread_id": str(prov_tid) if prov_tid else cur.provider_thread_id,
            })
            cur = None
            continue

        # Intermediate event belonging to the currently open turn.
        if cur is not None:
            same_turn = (
                (turn_id and str(turn_id) == cur.turn_key)
                or (scope.get("kind") == "turn" and not turn_id)
                or (not turn_id and etype.startswith(("item/", "provider/")))
            )
            if same_turn:
                if ts_ms > cur.last_event_ms:
                    cur.last_event_ms = ts_ms
                if prov_tid and not cur.provider_thread_id:
                    cur.provider_thread_id = str(prov_tid)

    return completed, cur, max_seq


def _estimate_open_turn_end(
    open_turn: OpenTurnState,
    thread_status: str,
    now_ms: int,
) -> tuple[float, str]:
    cap_ms = int(UNCLOSED_TURN_CAP_SEC * 1000)
    grace_ms = int(OPEN_TURN_GRACE_SEC * 1000)
    last_ev = max(open_turn.start_ms, open_turn.last_event_ms)
    if thread_status == "active" and 0 <= now_ms - last_ev <= grace_ms:
        end_ms = min(now_ms, open_turn.start_ms + cap_ms)
        status = "open"
    else:
        end_ms = min(last_ev, open_turn.start_ms + cap_ms)
        status = "open" if thread_status == "active" else "unclosed"
    return max(open_turn.start_ms, end_ms) / 1000.0, status


# ── sync & query ──────────────────────────────────────────────────────────────
def _thread_overlaps_window(thread: dict, start_ms: int, end_ms: int) -> bool:
    created = _to_ms(thread.get("createdAt")) or 0
    updated = _to_ms(thread.get("updatedAt")) or created
    if created and created >= end_ms:
        return False
    # An active thread whose last event landed just before midnight can still
    # extend across `start_ms` via the open-turn grace/cap window.
    if thread.get("status") == "active":
        margin_ms = int(UNCLOSED_TURN_CAP_SEC * 1000)
        if updated and updated + margin_ms < start_ms:
            return False
        return bool(created or updated)
    if updated and updated < start_ms:
        return False
    return bool(created or updated)


def sync_window(
    start: datetime,
    end: datetime,
    *,
    now: datetime | None = None,
    db_path: Path | None = None,
) -> dict:
    """Incrementally sync bb threads overlapping `[start, end)` into SQLite."""
    stats = {
        "threads_total": 0,
        "threads_in_window": 0,
        "threads_fetched": 0,
        "threads_skipped_cached": 0,
        "threads_failed": 0,
        "turns_upserted": 0,
        "offline": False,
        "environment_failed": False,
    }
    if not bb_env.bb_cli():
        stats["offline"] = True
        return stats

    now_dt = now or datetime.now(timezone.utc)
    now_ms = int(now_dt.timestamp() * 1000)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)

    try:
        projects_by_id = _fetch_projects()
        machines = _fetch_machines()
        hosts_by_id = {m["id"]: (m.get("name") or m["id"]) for m in machines}
        local_host_id = _detect_local_host_id(machines)
        all_threads = _fetch_all_threads()
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"[bb_turns] WARN: bb unavailable ({exc}); using cached SQLite turns", file=sys.stderr)
        stats["offline"] = True
        return stats

    stats["threads_total"] = len(all_threads)
    candidates = [t for t in all_threads if _thread_overlaps_window(t, start_ms, end_ms)]
    stats["threads_in_window"] = len(candidates)

    # Only fetch environment list if any candidate thread lacks environmentPath.
    envs_by_id: dict[str, tuple[str, str]] = {}
    if any(not t.get("environmentPath") and t.get("environmentId") for t in candidates):
        try:
            envs_by_id = _fetch_environments()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            stats["environment_failed"] = True
            print(f"[bb_turns] WARN: environment list failed ({exc}); continuing with projectId", file=sys.stderr)

    con = _connect(db_path)
    try:
        existing_rows = {
            r[0]: r
            for r in con.execute(
                "SELECT thread_id, last_seq, last_synced_updated_at_ms, "
                "open_turn_id, open_turn_start_seq, open_turn_start_ms, "
                "open_turn_last_event_ms, open_turn_provider_thread_id "
                "FROM bb_threads"
            ).fetchall()
        }

        to_fetch: list[tuple[dict, str, str, str, str, int, OpenTurnState | None]] = []
        meta_only: list[tuple] = []

        for t in candidates:
            tid = t["id"]
            env_id = t.get("environmentId") or ""
            env_path = t.get("environmentPath") or ""
            host_id = t.get("environmentHostId") or ""
            if env_id and env_id in envs_by_id:
                e_path, e_host = envs_by_id[env_id]
                env_path = env_path or e_path
                host_id = host_id or e_host
            host_name = hosts_by_id.get(host_id, host_id)
            resolved_project, raw_project = resolve_thread_project(t, projects_by_id, env_path)
            proj_name = (projects_by_id.get(t.get("projectId") or "") or {}).get("name") or ""
            created_ms = _to_ms(t.get("createdAt")) or 0
            updated_ms = _to_ms(t.get("updatedAt")) or created_ms
            status = t.get("status") or ""

            prev = existing_rows.get(tid)
            last_seq = int(prev[1]) if prev else 0
            last_synced_upd = int(prev[2]) if prev else 0
            open_state = (
                OpenTurnState(
                    turn_key=prev[3],
                    start_seq=int(prev[4] or 0),
                    start_ms=int(prev[5] or 0),
                    last_event_ms=int(prev[6] or prev[5] or 0),
                    provider_thread_id=prev[7] or "",
                )
                if prev and prev[3]
                else None
            )

            needs_log = (
                prev is None
                or updated_ms > last_synced_upd
                or open_state is not None
                or status == "active"
            )
            if not needs_log:
                stats["threads_skipped_cached"] += 1
                meta_only.append((
                    t.get("projectId") or "", proj_name, resolved_project, raw_project,
                    env_id, env_path, host_id, host_name,
                    t.get("providerId") or "", t.get("title") or "",
                    t.get("parentThreadId") or "", status,
                    created_ms, updated_ms, tid, updated_ms,
                ))
                continue

            to_fetch.append((t, env_path, host_id, host_name, resolved_project, last_seq, open_state))
            # Store raw_project/proj_name on the dict copy or resolve again on commit
            t["_resolved_project"] = resolved_project
            t["_raw_project"] = raw_project
            t["_proj_name"] = proj_name

        def _worker(item):
            t, _env_path, _host_id, _host_name, _rproj, last_seq, _open_state = item
            try:
                evs = _fetch_thread_log_after(t["id"], last_seq)
                # Do not keep raw BB logs for the entire backfill in memory.
                return item, apply_log_events(_open_state, evs), None
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                return item, None, exc

        results = []
        if len(to_fetch) <= 1 or MAX_WORKERS <= 1:
            results = [_worker(item) for item in to_fetch]
        else:
            with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(to_fetch))) as pool:
                results = list(pool.map(_worker, to_fetch))

        if meta_only:
            con.executemany(
                "UPDATE bb_threads SET project_id=?, project_name=?, resolved_project=?, "
                "raw_project=?, environment_id=?, environment_path=?, host_id=?, host_name=?, "
                "provider_id=?, title=?, parent_thread_id=?, status=?, "
                "created_at_ms=?, updated_at_ms=? WHERE thread_id=? AND updated_at_ms <= ?",
                meta_only,
            )
            con.commit()

        now_unix = time.time()
        for item, parsed, exc in results:
            t, env_path, host_id, host_name, resolved_project, last_seq, _open_state = item
            tid = t["id"]
            if exc is not None:
                stats["threads_failed"] += 1
                print(f"[bb_turns] WARN: log fetch failed for {tid}: {exc}", file=sys.stderr)
                continue

            stats["threads_fetched"] += 1
            completed_turns, new_open, max_seq = parsed
            new_last_seq = max(last_seq, max_seq)
            created_ms = _to_ms(t.get("createdAt")) or 0
            updated_ms = _to_ms(t.get("updatedAt")) or created_ms
            status = t.get("status") or ""

            # Another sync may have progressed while this worker was fetching.
            # Keep each thread's turns and cursor atomic, never rewind the cursor.
            con.execute("BEGIN IMMEDIATE")
            current = con.execute(
                "SELECT last_seq, last_synced_updated_at_ms FROM bb_threads WHERE thread_id=?",
                (tid,),
            ).fetchone()
            if current and (current[0] > new_last_seq or current[1] > updated_ms):
                con.rollback()
                if current[0] < new_last_seq or current[1] < updated_ms:
                    stats["threads_failed"] += 1  # conflicting snapshots, retry later
                continue

            for turn in completed_turns:
                con.execute(
                    "INSERT INTO bb_turns("
                    "  thread_id, turn_key, start_seq, end_seq, start_ts, end_ts, "
                    "  status, closed, provider_thread_id"
                    ") VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(thread_id, turn_key) DO UPDATE SET "
                    "  end_seq=excluded.end_seq, start_ts=excluded.start_ts, "
                    "  end_ts=excluded.end_ts, status=excluded.status, "
                    "  closed=excluded.closed, provider_thread_id=excluded.provider_thread_id",
                    (
                        tid, turn["turn_key"], turn["start_seq"], turn["end_seq"],
                        turn["start_ts"], turn["end_ts"], turn["status"],
                        turn["closed"], turn["provider_thread_id"],
                    ),
                )
                stats["turns_upserted"] += 1

            if new_open is not None:
                est_end_ts, est_status = _estimate_open_turn_end(new_open, status, now_ms)
                con.execute(
                    "INSERT INTO bb_turns("
                    "  thread_id, turn_key, start_seq, end_seq, start_ts, end_ts, "
                    "  status, closed, provider_thread_id"
                    ") VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(thread_id, turn_key) DO UPDATE SET "
                    "  end_seq=NULL, start_ts=excluded.start_ts, end_ts=excluded.end_ts, "
                    "  status=excluded.status, closed=0, "
                    "  provider_thread_id=excluded.provider_thread_id",
                    (
                        tid, new_open.turn_key, new_open.start_seq, None,
                        new_open.start_ms / 1000.0, est_end_ts, est_status,
                        0, new_open.provider_thread_id,
                    ),
                )
                stats["turns_upserted"] += 1

            con.execute(
                "INSERT INTO bb_threads("
                "  thread_id, project_id, project_name, resolved_project, raw_project, "
                "  environment_id, environment_path, host_id, host_name, provider_id, "
                "  title, parent_thread_id, status, created_at_ms, updated_at_ms, "
                "  last_seq, last_synced_updated_at_ms, "
                "  open_turn_id, open_turn_start_seq, open_turn_start_ms, "
                "  open_turn_last_event_ms, open_turn_provider_thread_id, synced_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(thread_id) DO UPDATE SET "
                "  project_id=excluded.project_id, project_name=excluded.project_name, "
                "  resolved_project=excluded.resolved_project, raw_project=excluded.raw_project, "
                "  environment_id=excluded.environment_id, environment_path=excluded.environment_path, "
                "  host_id=excluded.host_id, host_name=excluded.host_name, "
                "  provider_id=excluded.provider_id, title=excluded.title, "
                "  parent_thread_id=excluded.parent_thread_id, status=excluded.status, "
                "  created_at_ms=excluded.created_at_ms, updated_at_ms=excluded.updated_at_ms, "
                "  last_seq=excluded.last_seq, "
                "  last_synced_updated_at_ms=excluded.last_synced_updated_at_ms, "
                "  open_turn_id=excluded.open_turn_id, "
                "  open_turn_start_seq=excluded.open_turn_start_seq, "
                "  open_turn_start_ms=excluded.open_turn_start_ms, "
                "  open_turn_last_event_ms=excluded.open_turn_last_event_ms, "
                "  open_turn_provider_thread_id=excluded.open_turn_provider_thread_id, "
                "  synced_at=excluded.synced_at",
                (
                    tid, t.get("projectId") or "", t.get("_proj_name") or "",
                    resolved_project, t.get("_raw_project") or "",
                    t.get("environmentId") or "", env_path, host_id, host_name,
                    t.get("providerId") or "", t.get("title") or "",
                    t.get("parentThreadId") or "", status, created_ms, updated_ms,
                    new_last_seq, updated_ms,
                    new_open.turn_key if new_open else None,
                    new_open.start_seq if new_open else None,
                    new_open.start_ms if new_open else None,
                    new_open.last_event_ms if new_open else None,
                    new_open.provider_thread_id if new_open else None,
                    now_unix,
                ),
            )

            con.commit()

        # Clear obsolete guesses as well as recording successful matches.
        con.execute(
            "INSERT INTO bb_meta(key, value) VALUES ('local_host_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (local_host_id,),
        )
        con.commit()
    finally:
        con.close()
    return stats


def _is_local_host(
    host_name: str,
    env_path: str,
    *,
    host_id: str = "",
    local_host_id: str = "",
) -> bool:
    """Return True if a bb turn ran on the current machine.

    Explicit host identity (host_id vs detected local_host_id, or host_name vs
    local hostname) always takes precedence over the home-path heuristic so two
    hosts sharing `/home/<user>` are never conflated.
    """
    if host_id:
        return host_id == local_host_id
    if host_name:
        local_short = socket.gethostname().split(".", 1)[0].lower()
        return host_name.split(".", 1)[0].lower() == local_short
    home_str = str(Path.home())
    if env_path and (env_path == home_str or env_path.startswith(home_str + "/")):
        return True
    return False


def events_for_day(
    day: datetime,
    *,
    sync: bool = True,
    require_sync: bool = False,
    now: datetime | None = None,
    db_path: Path | None = None,
) -> list[dict]:
    """Return Layer 2.5 AW events for all bb agent turns overlapping `day` (UTC)."""
    start = day.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end = start + timedelta(days=1)

    if require_sync and not sync:
        raise ValueError("bb sync required for final reports")
    if sync:
        stats = sync_window(start, end, now=now, db_path=db_path)
        if require_sync and (stats["offline"] or stats["threads_failed"] or stats.get("environment_failed")):
            raise RuntimeError(f"bb sync incomplete: offline={stats['offline']}, "
                               f"failed logs={stats['threads_failed']}, environments failed={stats.get('environment_failed', False)}")

    path = db_path or DB_PATH
    if not path.exists():
        return []

    con = sqlite3.connect(path)
    con.execute("PRAGMA query_only = 1")
    local_host_id = ""
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "bb_meta" in tables:
            row_meta = con.execute("SELECT value FROM bb_meta WHERE key = 'local_host_id'").fetchone()
            if row_meta:
                local_host_id = str(row_meta[0] or "")
        rows = con.execute(
            "SELECT t.thread_id, t.turn_key, t.start_ts, t.end_ts, t.status, "
            "       t.provider_thread_id, "
            "       th.resolved_project, th.raw_project, th.project_name, "
            "       th.provider_id, th.host_name, th.host_id, th.parent_thread_id, "
            "       th.environment_path, th.created_at_ms, t.closed "
            "FROM bb_turns t "
            "JOIN bb_threads th ON th.thread_id = t.thread_id "
            "WHERE t.end_ts > ? AND t.start_ts < ? "
            "ORDER BY t.start_ts, th.created_at_ms, t.thread_id",
            (start.timestamp(), end.timestamp()),
        ).fetchall()
    finally:
        con.close()

    day_start_ts = start.timestamp()
    day_end_ts = end.timestamp()
    out: list[dict] = []
    originals = set()
    for (
        thread_id, turn_key, s_ts, e_ts, status, provider_thread_id,
        resolved_project, raw_project, project_name,
        provider_id, host_name, host_id, parent_thread_id, env_path, created_ms, closed,
    ) in rows:
        # A new thread can inherit completed turns from an older thread. At equal
        # start times we visit older threads first. Match the uncut interval so
        # unrelated spans clipped at midnight cannot look identical.
        if closed and created_ms and provider_id and provider_thread_id and not turn_key.startswith("seq:"):
            identity = (provider_id, provider_thread_id, turn_key, s_ts, e_ts, status)
            if created_ms / 1000 <= s_ts:
                originals.add(identity)
            elif created_ms / 1000 > e_ts and identity in originals:
                continue
        clip_a = max(float(s_ts), day_start_ts)
        clip_b = min(float(e_ts), day_end_ts)
        dur = clip_b - clip_a
        if dur < MIN_TURN_SEC:
            continue
        is_worker = bool(parent_thread_id)
        host_label = host_name or host_id or "unknown"
        data = {
            "engine": provider_id or "bb",
            "project": resolved_project or "unknown",
            "raw_project": raw_project or "",
            "bb_project": project_name or "",
            "task_id": thread_id,
            "turn_id": turn_key,
            "host": host_label,
            "is_local_host": _is_local_host(
                host_name or "",
                env_path or "",
                host_id=host_id or "",
                local_host_id=local_host_id,
            ),
            "is_worker": is_worker,
            "thread_role": "worker" if is_worker else "root",
            "parent_thread_id": parent_thread_id or "",
            "status": status or "completed",
            "result": status or "completed",
            "source": "bb_turns",
        }
        if provider_thread_id:
            data["provider_thread_id"] = provider_thread_id
        out.append({
            "timestamp": iso(datetime.fromtimestamp(clip_a, tz=timezone.utc)),
            "duration": dur,
            "data": data,
        })
    return out


def show_stats(db_path: Path | None = None) -> None:
    path = db_path or DB_PATH
    if not path.exists():
        print(f"DB not found: {path}")
        return
    con = sqlite3.connect(path)
    con.execute("PRAGMA query_only = 1")
    try:
        n_threads = con.execute("SELECT COUNT(*) FROM bb_threads").fetchone()[0]
        n_turns = con.execute("SELECT COUNT(*) FROM bb_turns").fetchone()[0]
        n_open = con.execute("SELECT COUNT(*) FROM bb_turns WHERE closed = 0").fetchone()[0]
        earliest, latest = con.execute("SELECT MIN(start_ts), MAX(end_ts) FROM bb_turns").fetchone()
    finally:
        con.close()
    print(f"DB:       {path}")
    print(f"threads:  {n_threads}")
    print(f"turns:    {n_turns} (open/unclosed: {n_open})")
    if earliest and latest:
        print(f"period:   {iso(datetime.fromtimestamp(earliest, tz=timezone.utc))} -> "
              f"{iso(datetime.fromtimestamp(latest, tz=timezone.utc))}")


def main() -> None:
    p = argparse.ArgumentParser(description="Incremental collector for bb agent turns")
    p.add_argument("--date", help="YYYY-MM-DD (UTC)")
    p.add_argument("--yesterday", action="store_true")
    p.add_argument("--no-sync", action="store_true", help="Read cached SQLite turns without calling bb")
    p.add_argument("--stats", action="store_true", help="Show SQLite stats and exit")
    args = p.parse_args()

    if args.stats:
        show_stats()
        return

    now = datetime.now(timezone.utc)
    if args.date:
        day = datetime.fromisoformat(args.date).replace(tzinfo=timezone.utc)
    elif args.yesterday:
        day = now - timedelta(days=1)
    else:
        day = now

    events = events_for_day(day, sync=not args.no_sync, now=now)
    by_proj: dict[str, float] = {}
    for ev in events:
        proj = ev["data"]["project"]
        by_proj[proj] = by_proj.get(proj, 0.0) + ev["duration"]
    print(f"[bb_turns] {len(events)} turn events for {day.date().isoformat()}", file=sys.stderr)
    for proj, secs in sorted(by_proj.items(), key=lambda x: -x[1])[:25]:
        print(f"  {proj:<24s} {secs / 60:7.1f}m", file=sys.stderr)


if __name__ == "__main__":
    main()
