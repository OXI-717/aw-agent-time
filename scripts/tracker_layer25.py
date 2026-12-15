#!/usr/bin/env python3
"""tracker_layer25.py — agent machine runtime (bb turns + autonomous sessions).

Sources:
  bb_turns (bb_turns.py)              — incremental SQLite index of real agent
      turn intervals (`turn/started` → terminal turn event) across all bb hosts
      and providers (`acp-*`, `codex`, `claude-code`, etc.).
  session index (jsonl_indexer.py)    — activity spans of local sessions
      classified as autonomous (`codex exec`, Codex subagents, `.task-runner/worktrees/`).
  ~/.task-runner/pipelines/*/state.json + run.log         (optional enrichment)
  <project>/.task-runner/status.json                       (optional enrichment)

Deduplication:
  - Local `session_index` / task-runner events already represented by an
    overlapping local `bb_turns` event (or matching `provider_thread_id`) are
    skipped so local agents run through bb are never counted twice.
  - Worktree sessions are taken from task-runner when its state exists (task ids,
    results) and from the session index otherwise, never from both.

Each turn/task becomes one AW event in bucket `<prefix>-autonomous_<host>`.

This layer is INDEPENDENT of user wall-clock — it represents parallel machine
agent runtime. Do NOT add this to Layer 1 totals.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).parent))
import bb_turns
from lib_aw import (
    INDEX_DB_PATH,
    TASK_RUNNER_CACHE_PATH,
    TRACKER_CONFIG,
    bucket_name,
    ensure_bucket,
    iso,
    real_project_from_cwd,
    replace_events_for_day,
)

OUTPUT_BUCKET = bucket_name("autonomous")
OUTPUT_EVENT_TYPE = f"{TRACKER_CONFIG.event_type_prefix}.autonomous"

HOME = Path.home()
GLOBAL_TR = TRACKER_CONFIG.task_runner_global_dir
# Discovery is the slow step (scanning configured project roots). Cache the list of
# project dirs with task-runner state and refresh only every hour.
CACHE_FILE = TASK_RUNNER_CACHE_PATH
CACHE_TTL_SEC = 3600


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def _project_from_path(p: Path) -> str:
    """`<project>/.task-runner/...` → project basename."""
    parts = p.parts
    try:
        i = parts.index(".task-runner")
    except ValueError:
        return "unknown"
    return parts[i - 1] if i > 0 else "unknown"


# ── per-project status.json reader ────────────────────────────────────────────
def _discover_status_files_fs() -> list[str]:
    """Slow path — actually walk filesystem with `find`. Called only on cache miss."""
    roots = TRACKER_CONFIG.layer25_project_roots
    existing = [str(r) for r in roots if r.exists()]
    if not existing:
        return []
    import subprocess
    exclusions = []
    for excluded in TRACKER_CONFIG.excluded_scan_roots:
        exclusions.extend(["-path", str(excluded), "-prune", "-o"])
    cmd = [
        "find", *existing,
        "-maxdepth", "6",
        *exclusions,
        "(", "-name", "node_modules", "-o", "-name", ".venv", "-o", "-name", "venv",
             "-o", "-name", ".git", "-o", "-name", "__pycache__", ")", "-prune",
        "-o",
        "-path", "*/.task-runner/status.json", "-not", "-path", "*/.task-runner/worktrees/*",
        "-print",
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=30).decode()
    except subprocess.TimeoutExpired:
        # Visible warning — silent fallback would hide missing task-runner data in reports.
        print("[layer25] WARN: find timed out (30s); task-runner data may be incomplete this run.",
              file=sys.stderr)
        return []
    except subprocess.CalledProcessError as e:
        print(f"[layer25] find failed: {e}", file=sys.stderr)
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def iter_project_status_files() -> Iterator[Path]:
    """Yield <project>/.task-runner/status.json paths.

    Cached: the filesystem walk runs at most once per CACHE_TTL_SEC. Existing
    cached paths are validated cheaply (just os.path.exists) on every call.
    """
    import time

    paths: list[str] | None = None
    now = time.time()
    scan_config = {
        "roots": [str(p) for p in TRACKER_CONFIG.layer25_project_roots],
        "excluded": [str(p) for p in TRACKER_CONFIG.excluded_scan_roots],
    }
    if CACHE_FILE.exists():
        try:
            doc = json.loads(CACHE_FILE.read_text())
            if doc.get("scan_config") == scan_config and now - doc.get("scanned_at", 0) < CACHE_TTL_SEC:
                paths = doc.get("paths") or []
        except Exception:
            pass

    if paths is None:
        paths = _discover_status_files_fs()
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps({"scanned_at": now, "paths": paths, "scan_config": scan_config}))

    for p in paths:
        # Cheap existence check — if user deleted a project, skip silently.
        if Path(p).exists():
            yield Path(p)


def events_from_status_json(path: Path) -> list[dict]:
    """Parse a status.json and yield AW events for completed/running tasks."""
    project = _project_from_path(path)
    try:
        data = json.loads(path.read_text())
    except Exception as e:
        print(f"[layer25] skip {path}: {e}", file=sys.stderr)
        return []

    tasks = data.get("tasks") or {}
    out: list[dict] = []
    for task_id, task in tasks.items():
        if not isinstance(task, dict):
            continue
        start = _parse_iso(task.get("launched_at"))
        end = _parse_iso(task.get("completed_at"))
        if not start:
            continue
        # If still running (no completed_at) — use file's mtime as a snapshot
        if not end:
            end = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        dur = (end - start).total_seconds()
        if dur < 1:
            continue
        out.append({
            "timestamp": iso(start),
            "duration": dur,
            "data": {
                "engine": task.get("engine") or "unknown",
                "project": project,
                "task_id": task_id,
                "status": task.get("status") or "?",
                "result": task.get("result") or "?",
                "pid": task.get("pid"),
                "source": "project_status",
            },
        })
    return out


# ── global pipeline reader ────────────────────────────────────────────────────
def _events_from_run_log(pdir: Path, project: str, engine: str, pipeline_id: str) -> list[dict]:
    """Per-task events from run.log JSONL (Python runner engine, v5+).

    Pairs `headless_launched` / `headless_complete` records by task_id in order
    (a task may relaunch on retry). A launch without a matching complete
    (crash/kill) is bounded by the run.log mtime.
    """
    log_file = pdir / "run.log"
    if not log_file.exists():
        return []
    launches: dict[str, list[dict]] = {}
    completes: dict[str, list[dict]] = {}
    for line in log_file.read_text().splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        ev = rec.get("event")
        if ev == "headless_launched":
            launches.setdefault(rec.get("task_id") or "?", []).append(rec)
        elif ev == "headless_complete":
            completes.setdefault(rec.get("task_id") or "?", []).append(rec)
        elif ev == "worktree_created" and project == "unknown":
            # Old dirs without state.json: derive project from worktree path
            # (".../<project>/.task-runner/worktrees/<task>").
            guess = _project_from_path(Path(rec.get("path") or ""))
            if guess != "unknown":
                project = guess

    log_mtime = datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc)
    out: list[dict] = []
    for task_id, launched in launches.items():
        done = completes.get(task_id, [])
        for i, rec in enumerate(launched):
            start = _parse_iso(rec.get("timestamp"))
            if not start:
                continue
            if i < len(done):
                dur = float(done[i].get("duration_seconds") or 0)
                exit_code = done[i].get("exit_code")
            else:
                # crashed / killed / still running — bound by log mtime
                dur = (log_mtime - start).total_seconds()
                exit_code = None
            if dur < 1:
                continue
            out.append({
                "timestamp": iso(start),
                "duration": dur,
                "data": {
                    "engine": rec.get("engine") or engine,
                    "project": project,
                    "task_id": task_id,
                    "status": "done" if exit_code == 0 else ("failed" if exit_code is not None else "interrupted"),
                    "result": str(exit_code) if exit_code is not None else "?",
                    "pid": rec.get("pid"),
                    "pipeline_id": pipeline_id,
                    "source": "run_log",
                },
            })
    return out


def _iter_pipeline_dirs() -> Iterator[Path]:
    """Yield pipeline dirs from both live `pipelines/` and `pipelines-archive/`.

    Pipeline cleanup MOVES finished pipeline dirs into
    `pipelines-archive/` instead of deleting them, so history survives there.
    The archive also holds manually-created container dirs (e.g.
    `manual-2026-07-16-project-a/tr-*`) — walk one nesting level deep and treat any
    dir holding state.json or run.log as a pipeline dir.
    """
    live = GLOBAL_TR / "pipelines"
    if live.exists():
        for pdir in live.iterdir():
            if pdir.is_dir():
                yield pdir
    archive = GLOBAL_TR / "pipelines-archive"
    if not archive.exists():
        return
    for entry in archive.iterdir():
        if not entry.is_dir():
            continue
        if (entry / "state.json").exists() or (entry / "run.log").exists():
            yield entry
            continue
        for sub in entry.iterdir():
            if sub.is_dir() and ((sub / "state.json").exists() or (sub / "run.log").exists()):
                yield sub


def events_from_global_pipelines() -> list[dict]:
    out: list[dict] = []
    for pdir in _iter_pipeline_dirs():
        state: dict = {}
        state_file = pdir / "state.json"
        if state_file.exists():
            try:
                state = json.loads(state_file.read_text())
            except Exception:
                pass
        pipeline_id = state.get("pipeline_id") or pdir.name
        repo = state.get("repo") or "unknown"
        # bash engine (≤2026-06) wrote created_ts/updated_ts + options.engine;
        # Python runner (v5+) writes started_at/finished_at + top-level engine.
        created = _parse_iso(state.get("created_ts") or state.get("started_at"))
        updated = _parse_iso(state.get("updated_ts") or state.get("finished_at"))
        engine = state.get("options", {}).get("engine") or state.get("engine") or "unknown"
        # project guess: basename of repo path or "owner/repo" slug
        proj = Path(repo).name if repo and repo != "unknown" else "unknown"

        # Preferred: per-task granularity from run.log (python engine).
        task_events = _events_from_run_log(pdir, proj, engine, pipeline_id)
        if task_events:
            out.extend(task_events)
            continue

        # Fallback: one coarse event per pipeline (bash-era state.json without
        # run.log task records; per-task granularity came from status.json then).
        if not created:
            continue
        end = updated or datetime.fromtimestamp(state_file.stat().st_mtime, tz=timezone.utc)
        dur = (end - created).total_seconds()
        # A hung pipeline (no finished_at, mtime hours later) inflates runtime:
        # cap by its own deadline — the orchestrator wouldn't run longer anyway.
        if not updated and state.get("deadline_minutes"):
            dur = min(dur, float(state["deadline_minutes"]) * 60)
        if dur < 1:
            continue
        out.append({
            "timestamp": iso(created),
            "duration": dur,
            "data": {
                "engine": engine,
                "project": proj,
                "task_id": "<pipeline>",
                "status": state.get("status") or "?",
                "result": state.get("mode") or "?",
                "pipeline_id": pipeline_id,
                "repo": repo,
                "source": "global_pipeline",
            },
        })
    return out


# ── session index reader ──────────────────────────────────────────────────────
def _worktree_task(cwd: str) -> str:
    """`.../.task-runner/worktrees/<task>/...` → `<task>`."""
    tail = cwd.split("/.task-runner/worktrees/", 1)[1]
    return tail.split("/", 1)[0]


def _covered_by_task_runner(cwd: str, a: float, b: float, tr_events: list[dict]) -> bool:
    """True when a task-runner event of this worktree task (or its whole pipeline) overlaps the span."""
    task = _worktree_task(cwd)
    project = cwd.split("/.task-runner/worktrees/", 1)[0].rsplit("/", 1)[-1]
    for ev in tr_events:
        # Coarse pipeline events (no per-task run.log) cover every task of the project.
        ev_task, ev_project = ev["data"].get("task_id"), ev["data"].get("project")
        if ev_task == task:
            if ev_project not in (project, "unknown"):
                continue
        elif ev_task != "<pipeline>" or ev_project != project:
            continue
        t = _parse_iso(ev["timestamp"])
        if not t:
            continue
        ea = t.timestamp()
        if ea + ev["duration"] >= a and ea <= b:
            return True
    return False


def _codex_parent(path: str) -> str:
    """Read only the header. Missing evidence must preserve the indexed span."""
    try:
        with Path(path).open("rb") as stream:
            header = json.loads(stream.readline(1024 * 1024))
        if not isinstance(header, dict) or header.get("type") != "session_meta":
            return ""
        payload = header["payload"]
        parent = payload.get("parent_thread_id")
        if not parent:
            parent = payload["source"]["subagent"]["thread_spawn"]["parent_thread_id"]
        return parent.strip() if isinstance(parent, str) else ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""


def events_from_session_index(start: datetime, end: datetime, tr_events: list[dict]) -> list[dict]:
    """Autonomous sessions from the local session index, one event per activity span.

    A worktree session already represented by an overlapping task-runner event of
    the same task is skipped, so it is not counted twice.
    """
    if not INDEX_DB_PATH.exists():
        print(f"[layer25] index DB not found: {INDEX_DB_PATH} — run jsonl_indexer.py", file=sys.stderr)
        return []
    con = sqlite3.connect(INDEX_DB_PATH)
    con.execute("PRAGMA query_only = 1")
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "jsonl_spans" not in tables:
        con.close()
        print("[layer25] index schema is stale — run jsonl_indexer.py", file=sys.stderr)
        return []
    rows = con.execute(
        "SELECT s.path, s.start_ts, s.end_ts, f.engine, f.cwd_hint, f.session_source "
        "FROM jsonl_spans s JOIN jsonl_files f ON f.path = s.path "
        # `unverified` is the indexer's fail-closed sentinel for sessions without
        # metadata: excluded from human time, but not evidence of autonomy either.
        "WHERE f.autonomous = 1 AND COALESCE(f.session_source, '') != 'unverified' "
        # Events last at least 60 s, so a single-record span near midnight still
        # reaches into the next day.
        "AND MAX(s.end_ts, s.start_ts + 60) >= ? AND s.start_ts < ?",
        (start.timestamp(), end.timestamp()),
    ).fetchall()
    con.close()
    out: list[dict] = []
    parents: dict[str, str] = {}
    for path, a, b, engine, cwd, source in rows:
        # A span of a single record still means the agent did something.
        dur = max(b - a, 60.0)
        b = a + dur
        cwd = cwd or ""
        norm = cwd.replace("\\", "/")
        if "/.task-runner/worktrees/" in norm and _covered_by_task_runner(norm, a, b, tr_events):
            continue
        if engine == "codex" and source == "subagent" and path not in parents:
            parents[path] = _codex_parent(path)
        out.append({
            "timestamp": iso(datetime.fromtimestamp(a, tz=timezone.utc)),
            "duration": dur,
            "data": {
                "engine": engine,
                "project": real_project_from_cwd(cwd) if cwd else engine,
                "task_id": Path(path).stem,
                "status": "?",
                "result": source or "?",
                "source": "session_index",
                **({"parent_thread_id": parents[path]} if parents.get(path) else {}),
            },
        })
    return out


# ── deduplication against bb_turns ────────────────────────────────────────────
_DEDUP_TOLERANCE_SEC = 5.0


def _project_keys(data: dict) -> set[str]:
    keys: set[str] = set()
    for field in ("project", "raw_project", "bb_project"):
        val = (data.get(field) or "").strip().lower()
        if val and val not in ("unknown", "?"):
            keys.add(val)
    return keys


def _engine_family(engine: str) -> str:
    low = (engine or "").strip().lower()
    if low in ("claude", "claude-code"):
        return "claude"
    if low.startswith("codex"):
        return "codex"
    return low


def _covered_by_bb_turns(ev: dict, bb_events: list[dict]) -> bool:
    """True when a local task-runner / session_index event is already covered by bb_turns.

    Requires session/task identity (never drops concurrent standalone work solely
    because of project + time overlap):
      1) Exact provider_thread_id match (e.g. Codex rollout UUID or Claude session UUID
         matches the bb turn's `providerThreadId`), or
      2) Matching local Codex `subagent` span contained within a local-host Codex bb turn
         in the same project with a verified parent session.
    """
    if not bb_events:
        return False
    t = _parse_iso(ev.get("timestamp"))
    if not t:
        return False
    ev_a = t.timestamp()
    ev_dur = float(ev.get("duration") or 0)
    ev_b = ev_a + ev_dur
    ev_data = ev.get("data") or {}
    ev_task = str(ev_data.get("task_id") or "").strip()
    ev_engine = _engine_family(ev_data.get("engine") or "")
    ev_keys = _project_keys(ev_data)
    is_codex_subagent = (
        ev_data.get("source") == "session_index"
        and ev_data.get("result") == "subagent"
        and ev_engine == "codex"
    )

    for bb_ev in bb_events:
        bb_data = bb_ev.get("data") or {}
        bt = _parse_iso(bb_ev.get("timestamp"))
        if not bt:
            continue
        bb_a = bt.timestamp()
        bb_dur = float(bb_ev.get("duration") or 0)
        bb_b = bb_a + bb_dur

        # 1. Exact session identity via provider_thread_id.
        prov_tid = str(bb_data.get("provider_thread_id") or "").strip()
        if prov_tid and ev_task and (ev_task == prov_tid or ev_task.endswith(prov_tid)):
            if bb_b + _DEDUP_TOLERANCE_SEC >= ev_a and bb_a - _DEDUP_TOLERANCE_SEC <= ev_b:
                return True

        # 2. Local Codex subagent contained inside a local-host Codex bb turn of the same project.
        if not is_codex_subagent:
            continue
        if not prov_tid or ev_data.get("parent_thread_id") != prov_tid:
            continue
        if bb_data.get("is_local_host") is not True:
            continue
        if _engine_family(bb_data.get("engine") or "") != "codex":
            continue
        if not ev_keys or not (ev_keys & _project_keys(bb_data)):
            continue
        # Require interval containment (ev_a..ev_b inside bb_a..bb_b). Minimum-length
        # 60s spans from a single JSONL record only need their start inside the turn.
        if bb_a - _DEDUP_TOLERANCE_SEC <= ev_a <= bb_b + _DEDUP_TOLERANCE_SEC:
            if ev_b <= bb_b + _DEDUP_TOLERANCE_SEC or ev_dur <= 60.0 + 1e-6:
                return True
    return False


# ── filtering by day ──────────────────────────────────────────────────────────
def _within(ev: dict, start: datetime, end: datetime) -> bool:
    t = _parse_iso(ev["timestamp"])
    if not t:
        return False
    ev_end = t + timedelta(seconds=ev["duration"])
    return not (ev_end < start or t >= end)


def _clip_to_day(events: list[dict], start: datetime, end: datetime) -> list[dict]:
    filtered: list[dict] = []
    for ev in events:
        t = _parse_iso(ev["timestamp"])
        if not t:
            continue
        ev_end = t + timedelta(seconds=ev["duration"])
        if ev_end < start or t >= end:
            continue
        clip_start = max(t, start)
        clip_end = min(ev_end, end)
        clipped = dict(ev)
        clipped["timestamp"] = iso(clip_start)
        clipped["duration"] = (clip_end - clip_start).total_seconds()
        if clipped["duration"] < 1:
            continue
        filtered.append(clipped)
    return filtered


def collect_for_day(
    day: datetime,
    *,
    include_bb: bool = True,
    sync_bb: bool = True,
) -> list[dict]:
    start = day.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end = start + timedelta(days=1)

    bb_events: list[dict] = []
    if include_bb and TRACKER_CONFIG.bb_turns_enabled:
        require_sync = sync_bb and end <= datetime.now(timezone.utc)
        try:
            turns = bb_turns.events_for_day(day, sync=sync_bb, require_sync=require_sync)
            bb_events = _clip_to_day(turns, start, end)
        except Exception as exc:
            if require_sync:
                raise
            print(f"[layer25] WARN: bb_turns failed ({exc}); falling back to local sources", file=sys.stderr)

    local_events: list[dict] = []
    for path in iter_project_status_files():
        local_events.extend(events_from_status_json(path))
    local_events.extend(events_from_global_pipelines())
    local_events.extend(events_from_session_index(start, end, local_events))

    # Filter local events to target day first, then drop those already covered by bb_turns.
    clipped_local = _clip_to_day(local_events, start, end)
    deduped_local = [ev for ev in clipped_local if not _covered_by_bb_turns(ev, bb_events)]
    if bb_events and len(clipped_local) != len(deduped_local):
        skipped = len(clipped_local) - len(deduped_local)
        print(f"[layer25] deduped {skipped} local event(s) already covered by bb_turns", file=sys.stderr)

    return bb_events + deduped_local


# ── CLI ──────────────────────────────────────────────────────────────────────
def run_for_day(day: datetime, dry_run: bool, *, include_bb: bool = True, sync_bb: bool = True) -> None:
    events = collect_for_day(day, include_bb=include_bb, sync_bb=sync_bb)
    total_secs = sum(ev["duration"] for ev in events)
    sources: dict[str, int] = {}
    by_proj: dict[str, dict] = {}
    by_host: dict[str, float] = {}
    by_eng: dict[str, float] = {}
    for ev in events:
        data = ev["data"]
        src = data.get("source") or "unknown"
        sources[src] = sources.get(src, 0) + 1
        proj = data.get("project") or "unknown"
        eng = data.get("engine") or "unknown"
        host = data.get("host") or "local"
        dur = float(ev["duration"])
        by_host[host] = by_host.get(host, 0.0) + dur
        by_eng[eng] = by_eng.get(eng, 0.0) + dur
        rec = by_proj.setdefault(proj, {"secs": 0.0, "turns": 0, "threads": set(), "workers": 0.0, "root": 0.0})
        rec["secs"] += dur
        rec["turns"] += 1
        if data.get("task_id"):
            rec["threads"].add(data["task_id"])
        if data.get("is_worker"):
            rec["workers"] += dur
        else:
            rec["root"] += dur

    src_summary = ", ".join(f"{k}={v}" for k, v in sorted(sources.items()))
    print(
        f"[layer25] {len(events)} events ({total_secs/3600:.2f}h) for {day.date().isoformat()}"
        + (f" [{src_summary}]" if src_summary else ""),
        file=sys.stderr,
    )
    if by_host:
        hosts_str = ", ".join(f"{h}={s/60:.1f}m" for h, s in sorted(by_host.items(), key=lambda x: -x[1]))
        print(f"  hosts:   {hosts_str}", file=sys.stderr)
    if by_eng:
        eng_str = ", ".join(f"{e}={s/60:.1f}m" for e, s in sorted(by_eng.items(), key=lambda x: -x[1])[:8])
        print(f"  engines: {eng_str}", file=sys.stderr)
    for proj, rec in sorted(by_proj.items(), key=lambda x: -x[1]["secs"])[:25]:
        print(
            f"  {proj:<24s} {rec['secs']/60:7.1f}m  "
            f"threads={len(rec['threads']):<4d} turns={rec['turns']:<4d} "
            f"(worker={rec['workers']/60:.1f}m root={rec['root']/60:.1f}m)",
            file=sys.stderr,
        )

    if dry_run:
        print("[layer25] DRY RUN — not writing", file=sys.stderr)
        return
    ensure_bucket(OUTPUT_BUCKET, OUTPUT_EVENT_TYPE)
    replace_events_for_day(OUTPUT_BUCKET, day, events)
    print(f"[layer25] wrote {len(events)} events to {OUTPUT_BUCKET}", file=sys.stderr)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--today", action="store_true")
    p.add_argument("--yesterday", action="store_true")
    p.add_argument("--date", help="YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-bb", action="store_true", help="skip bb_turns source")
    p.add_argument("--no-bb-sync", action="store_true", help="use cached bb_turns SQLite without calling bb CLI")
    args = p.parse_args()

    now = datetime.now(timezone.utc)
    if args.date:
        day = datetime.fromisoformat(args.date).replace(tzinfo=timezone.utc)
    elif args.yesterday:
        day = now - timedelta(days=1)
    else:
        day = now
    run_for_day(day, args.dry_run, include_bb=not args.no_bb, sync_bb=not args.no_bb_sync)


if __name__ == "__main__":
    main()
