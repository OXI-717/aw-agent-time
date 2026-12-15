"""Tests for scripts/bb_turns.py, Layer 2.5 deduplication, and aggregate rendering."""
from __future__ import annotations

import dataclasses
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import aggregate
import bb_threads
import bb_turns
import tracker_layer25


DAY = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)


def _ms(year: int, month: int, day: int, h: int, m: int, s: int = 0) -> int:
    return int(datetime(year, month, day, h, m, s, tzinfo=timezone.utc).timestamp() * 1000)


def _ev(seq: int, etype: str, ts_ms: int, turn_id: str | None = None, data: dict | None = None) -> dict:
    scope = {"kind": "turn", "turnId": turn_id} if turn_id else {"kind": "thread"}
    return {
        "id": f"evt_{seq}",
        "seq": seq,
        "type": etype,
        "createdAt": ts_ms,
        "scope": scope,
        "data": data or {},
    }


# ── turn state machine ───────────────────────────────────────────────────────

def test_apply_log_events_all_terminal_types():
    events = [
        _ev(1, "turn/started", _ms(2026, 12, 7, 10, 0), "t1", {"providerThreadId": "p1"}),
        _ev(2, "item/completed", _ms(2026, 12, 7, 10, 2), "t1"),
        _ev(3, "turn/completed", _ms(2026, 12, 7, 10, 5), "t1", {"status": "completed"}),
        _ev(4, "turn/started", _ms(2026, 12, 7, 10, 10), "t2"),
        _ev(5, "turn/failed", _ms(2026, 12, 7, 10, 13), "t2"),
        _ev(6, "turn/started", _ms(2026, 12, 7, 10, 20), "t3"),
        _ev(7, "turn/cancelled", _ms(2026, 12, 7, 10, 22), "t3"),
        _ev(8, "turn/started", _ms(2026, 12, 7, 10, 30), "t4"),
        _ev(9, "turn/stopped", _ms(2026, 12, 7, 10, 31), "t4"),
        _ev(10, "turn/started", _ms(2026, 12, 7, 10, 40), "t5"),
        _ev(11, "turn/interrupted", _ms(2026, 12, 7, 10, 44), "t5"),
    ]
    turns, open_turn, max_seq = bb_turns.apply_log_events(None, events)
    assert open_turn is None
    assert max_seq == 11
    assert [(t["turn_key"], t["status"], round(t["end_ts"] - t["start_ts"])) for t in turns] == [
        ("t1", "completed", 300),
        ("t2", "failed", 180),
        ("t3", "cancelled", 120),
        ("t4", "stopped", 60),
        ("t5", "interrupted", 240),
    ]
    assert turns[0]["provider_thread_id"] == "p1"


def test_apply_log_events_unclosed_turn_is_capped():
    events = [
        _ev(1, "turn/started", _ms(2026, 12, 7, 8, 0), "t1"),
        # Very late event 5 hours later without turn/completed
        _ev(2, "item/completed", _ms(2026, 12, 7, 13, 0), "t1"),
        _ev(3, "turn/started", _ms(2026, 12, 7, 14, 0), "t2"),
        _ev(4, "turn/completed", _ms(2026, 12, 7, 14, 5), "t2", {"status": "completed"}),
    ]
    turns, open_turn, _ = bb_turns.apply_log_events(None, events, unclosed_cap_sec=1800.0)
    assert open_turn is None
    assert len(turns) == 2
    assert turns[0]["status"] == "unclosed"
    assert turns[0]["end_ts"] - turns[0]["start_ts"] == pytest.approx(1800.0)
    assert turns[1]["end_ts"] - turns[1]["start_ts"] == pytest.approx(300.0)


def test_apply_log_events_incremental_resume_closes_open_turn():
    first_batch = [
        _ev(1, "turn/started", _ms(2026, 12, 7, 10, 0), "t1"),
        _ev(2, "item/completed", _ms(2026, 12, 7, 10, 3), "t1"),
    ]
    turns1, open1, seq1 = bb_turns.apply_log_events(None, first_batch)
    assert turns1 == []
    assert open1 is not None and open1.turn_key == "t1" and seq1 == 2

    second_batch = [
        _ev(3, "item/completed", _ms(2026, 12, 7, 10, 7), "t1"),
        _ev(4, "turn/completed", _ms(2026, 12, 7, 10, 10), "t1", {"status": "completed"}),
    ]
    turns2, open2, seq2 = bb_turns.apply_log_events(open1, second_batch)
    assert open2 is None
    assert seq2 == 4
    assert len(turns2) == 1
    assert turns2[0]["end_ts"] - turns2[0]["start_ts"] == pytest.approx(600.0)


# ── project resolution ───────────────────────────────────────────────────────

def test_resolve_project_concrete_bb_project_beats_remote_worktree_path():
    projects = {
        "proj_alpha": {
            "id": "proj_alpha",
            "kind": "standard",
            "name": "ProjAlpha",
            "sources": [
                {"path": "/work/local/alpha"},
                {"path": "/srv/remote/projects/proj-alpha"},
            ],
        },
    }
    thread = {
        "id": "thr_1",
        "projectId": "proj_alpha",
        "environmentPath": "/srv/remote/projects/proj-alpha/_wt/feat-999",
        "title": "Worker 999",
    }
    proj, raw = bb_turns.resolve_thread_project(thread, projects)
    assert proj == "ProjAlpha"
    assert raw == "proj-alpha"


def test_resolve_project_container_uses_subproject_and_title_rules(monkeypatch):
    monkeypatch.setattr(
        bb_turns,
        "TRACKER_CONFIG",
        dataclasses.replace(
            bb_turns.TRACKER_CONFIG,
            bb_container_roots=[Path("/work/container")],
            bb_title_rules={r"(?i)\bvpn\b": "vpn-tool"},
        ),
    )
    monkeypatch.setattr(
        bb_threads,
        "TRACKER_CONFIG",
        dataclasses.replace(
            bb_threads.TRACKER_CONFIG,
            bb_container_roots=[Path("/work/container")],
            bb_title_rules={r"(?i)\bvpn\b": "vpn-tool"},
        ),
    )
    projects = {
        "proj_c": {
            "id": "proj_c",
            "kind": "standard",
            "name": "Personal Container",
            "sources": [
                {"path": "/work/container"},
                {"path": "/srv/remote/projects/personal"},
            ],
        },
    }
    # Subproject checkout inside container
    proj_sub, _ = bb_turns.resolve_thread_project(
        {"projectId": "proj_c", "environmentPath": "/work/container/sub-app", "title": "VPN docs"},
        projects,
    )
    assert proj_sub == "sub-app"

    # Remote container root with matching title rule
    proj_rule, _ = bb_turns.resolve_thread_project(
        {"projectId": "proj_c", "environmentPath": "/srv/remote/projects/personal", "title": "Fix VPN"},
        projects,
    )
    assert proj_rule == "vpn-tool"

    # Remote container root without matching title rule → PERSONAL
    proj_root, _ = bb_turns.resolve_thread_project(
        {"projectId": "proj_c", "environmentPath": "/srv/remote/projects/personal", "title": "Random note"},
        projects,
    )
    assert proj_root == "PERSONAL"


# ── incremental sync & UTC day clipping ──────────────────────────────────────

def test_sync_window_incremental_cursor_and_midnight_clip(tmp_path, monkeypatch):
    db = tmp_path / "bb_turns.sqlite"
    projects = {
        "proj_a": {"id": "proj_a", "kind": "standard", "name": "ProjectA", "sources": []},
        "proj_b": {"id": "proj_b", "kind": "standard", "name": "ProjectB", "sources": []},
    }
    hosts = {"host_remote": "remote-linux", "host_local": "local-mac"}
    t_upd_1 = _ms(2026, 12, 7, 10, 5)
    t_upd_2 = _ms(2026, 12, 7, 12, 10)

    threads_state = [
        {
            "id": "thr_worker",
            "projectId": "proj_a",
            "environmentId": "env_1",
            "environmentPath": "/srv/remote/proj-a",
            "environmentHostId": "host_remote",
            "providerId": "acp-opencode-go",
            "title": "Worker task",
            "parentThreadId": "thr_root",
            "status": "idle",
            "createdAt": _ms(2026, 12, 6, 23, 50),
            "updatedAt": t_upd_1,
        },
        {
            "id": "thr_root",
            "projectId": "proj_b",
            "environmentId": "env_2",
            "environmentPath": "/work/local/proj-b",
            "environmentHostId": "host_local",
            "providerId": "acp-agy",
            "title": "Root session",
            "parentThreadId": None,
            "status": "active",
            "createdAt": _ms(2026, 12, 7, 10, 0),
            "updatedAt": t_upd_1,
        },
    ]

    log_calls: list[tuple[str, int]] = []
    logs = {
        "thr_worker": [
            # Spans midnight: 23:50 on Dec 6 → 00:20 on Dec 7 (20m inside Dec 7)
            _ev(1, "turn/started", _ms(2026, 12, 6, 23, 50), "w1"),
            _ev(2, "turn/completed", _ms(2026, 12, 7, 0, 20), "w1", {"status": "completed"}),
        ],
        "thr_root": [
            # Still open on first sync
            _ev(1, "turn/started", _ms(2026, 12, 7, 10, 0), "r1"),
            _ev(2, "item/completed", _ms(2026, 12, 7, 10, 5), "r1"),
        ],
    }

    def fake_log_after(tid: str, after_seq: int) -> list[dict]:
        # A cached sibling must not block other writers during BB network I/O.
        with sqlite3.connect(db, timeout=0.1) as writer:
            writer.execute("BEGIN IMMEDIATE")
        log_calls.append((tid, after_seq))
        return [e for e in logs[tid] if e["seq"] > after_seq]

    monkeypatch.setattr(bb_turns.bb_env, "bb_cli", lambda: "bb")
    monkeypatch.setattr(bb_turns, "_fetch_projects", lambda: projects)
    monkeypatch.setattr(bb_turns, "_fetch_machines", lambda: [dict(id=k, name=v) for k, v in hosts.items()])
    monkeypatch.setattr(bb_turns, "_fetch_all_threads", lambda: list(threads_state))
    monkeypatch.setattr(bb_turns, "_fetch_thread_log_after", fake_log_after)

    # First sync at 10:06 UTC
    evs1 = bb_turns.events_for_day(
        DAY, sync=True, now=datetime(2026, 12, 7, 10, 6, tzinfo=timezone.utc), db_path=db
    )
    assert sorted(log_calls) == [("thr_root", 0), ("thr_worker", 0)]
    by_tid = {e["data"]["task_id"]: e for e in evs1}
    assert by_tid["thr_worker"]["duration"] == pytest.approx(1200.0)  # clipped to 20m
    assert by_tid["thr_worker"]["data"]["is_worker"] is True
    assert by_tid["thr_worker"]["data"]["host"] == "remote-linux"
    assert by_tid["thr_worker"]["data"]["engine"] == "acp-opencode-go"
    assert by_tid["thr_worker"]["data"]["source"] == "bb_turns"
    # Active open turn extended to `now` (10:06 -> 360s)
    assert by_tid["thr_root"]["duration"] == pytest.approx(360.0)
    assert by_tid["thr_root"]["data"]["is_worker"] is False

    # Second sync: thr_worker unchanged (skipped!), thr_root completed at 10:15
    log_calls.clear()
    threads_state[1]["status"] = "idle"
    threads_state[1]["updatedAt"] = t_upd_2
    logs["thr_root"].append(
        _ev(3, "turn/completed", _ms(2026, 12, 7, 10, 15), "r1", {"status": "completed"})
    )
    evs2 = bb_turns.events_for_day(
        DAY, sync=True, now=datetime(2026, 12, 7, 12, 15, tzinfo=timezone.utc), db_path=db
    )
    # thr_worker must NOT be re-queried; thr_root queried with after_seq=2!
    assert log_calls == [("thr_root", 2)]
    by_tid2 = {e["data"]["task_id"]: e for e in evs2}
    assert by_tid2["thr_root"]["duration"] == pytest.approx(900.0)
    assert by_tid2["thr_root"]["data"]["status"] == "completed"


def test_offline_bb_falls_back_to_cached_sqlite(tmp_path, monkeypatch):
    db = tmp_path / "bb_turns.sqlite"
    con = bb_turns._connect(db)
    con.execute(
        "INSERT INTO bb_threads(thread_id, resolved_project, provider_id, host_name, parent_thread_id) "
        "VALUES ('thr_cached', 'ProjectA', 'codex', 'remote-linux', 'thr_parent')"
    )
    con.execute(
        "INSERT INTO bb_turns(thread_id, turn_key, start_seq, end_seq, start_ts, end_ts, status, closed) "
        "VALUES ('thr_cached', 't1', 1, 2, ?, ?, 'completed', 1)",
        (
            datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc).timestamp(),
            datetime(2026, 12, 7, 9, 10, tzinfo=timezone.utc).timestamp(),
        ),
    )
    con.commit()
    con.close()

    monkeypatch.setattr(bb_turns.bb_env, "bb_cli", lambda: "bb")
    monkeypatch.setattr(bb_turns, "_fetch_projects", lambda: (_ for _ in ()).throw(RuntimeError("down")))

    evs = bb_turns.events_for_day(DAY, sync=True, db_path=db)
    assert len(evs) == 1
    assert evs[0]["data"]["project"] == "ProjectA"
    assert evs[0]["duration"] == pytest.approx(600.0)


# ── deduplication in tracker_layer25 ─────────────────────────────────────────

def test_dedup_drops_overlapping_local_session_but_keeps_remote_unrelated():
    bb_events = [
        {
            "timestamp": "2026-12-07T11:10:00Z",
            "duration": 600.0,
            "data": {
                "project": "ProjectM",
                "raw_project": "mu",
                "bb_project": "ProjectM",
                "engine": "codex",
                "host": "local-mac",
                "is_local_host": True,
                "provider_thread_id": "uuid-1234",
                "source": "bb_turns",
            },
        },
        {
            "timestamp": "2026-12-07T15:00:00Z",
            "duration": 600.0,
            "data": {
                "project": "ProjectR",
                "raw_project": "proj-r",
                "bb_project": "ProjectR",
                "engine": "acp-opencode-go",
                "host": "remote-linux",
                "is_local_host": False,
                "source": "bb_turns",
            },
        },
    ]
    # Time and project overlap alone cannot establish the parent session.
    local_subagent = {
        "timestamp": "2026-12-07T11:12:00Z",
        "duration": 80.0,
        "data": {
            "project": "mu",
            "engine": "codex",
            "task_id": "rollout-x",
            "result": "subagent",
            "source": "session_index",
        },
    }
    assert not tracker_layer25._covered_by_bb_turns(local_subagent, bb_events)
    local_subagent["data"]["parent_thread_id"] = "other-session"
    assert not tracker_layer25._covered_by_bb_turns(local_subagent, bb_events)
    local_subagent["data"]["parent_thread_id"] = "uuid-1234"
    assert tracker_layer25._covered_by_bb_turns(local_subagent, bb_events)
    remote = dict(bb_events[0], data=dict(bb_events[0]["data"], is_local_host=False))
    assert not tracker_layer25._covered_by_bb_turns(local_subagent, [remote])

    # Concurrent standalone local Claude session overlapping short Codex bb turn → NOT covered
    concurrent_claude = {
        "timestamp": "2026-12-07T11:00:00Z",
        "duration": 3600.0,
        "data": {
            "project": "mu",
            "engine": "claude",
            "task_id": "standalone-claude-1",
            "result": "claude-code",
            "source": "session_index",
        },
    }
    assert tracker_layer25._covered_by_bb_turns(concurrent_claude, bb_events) is False

    # Exact provider_thread_id match → covered
    exact_uuid = {
        "timestamp": "2026-12-07T11:11:00Z",
        "duration": 100.0,
        "data": {"project": "other", "engine": "codex", "task_id": "rollout-2026-uuid-1234", "source": "session_index"},
    }
    assert tracker_layer25._covered_by_bb_turns(exact_uuid, bb_events) is True

    # Local standalone run during remote-host bb turn → NOT covered (different machine!)
    local_during_remote = {
        "timestamp": "2026-12-07T15:02:00Z",
        "duration": 200.0,
        "data": {"project": "proj-r", "engine": "codex", "task_id": "rollout-local", "source": "session_index"},
    }
    assert tracker_layer25._covered_by_bb_turns(local_during_remote, bb_events) is False

    # Subagent starting near turn end (11:19) and continuing past turn end (11:28) → NOT covered
    overflowing_subagent = {
        "timestamp": "2026-12-07T11:19:00Z",
        "duration": 540.0,
        "data": {
            "project": "mu",
            "engine": "codex",
            "task_id": "rollout-overflow",
            "parent_thread_id": "uuid-1234",
            "result": "subagent",
            "source": "session_index",
        },
    }
    assert tracker_layer25._covered_by_bb_turns(overflowing_subagent, bb_events) is False

    # Non-overlapping time on local host → NOT covered
    later_local = {
        "timestamp": "2026-12-07T18:00:00Z",
        "duration": 120.0,
        "data": {"project": "mu", "engine": "codex", "task_id": "rollout-late", "result": "subagent", "source": "session_index"},
    }
    assert tracker_layer25._covered_by_bb_turns(later_local, bb_events) is False


def test_is_local_host_honors_explicit_remote_hostname_over_matching_home_path(monkeypatch):
    monkeypatch.setattr(bb_turns.socket, "gethostname", lambda: "alice-laptop.local")
    home_path = str(Path.home() / "work/proj")
    # Explicit different remote hostname must NOT be treated as local even if home path matches.
    assert bb_turns._is_local_host("remote-server", home_path) is False
    # Matching hostname is local.
    assert bb_turns._is_local_host("alice-laptop", "/srv/other") is True
    # Explicit host_id vs local_host_id takes precedence even when bb machine name != OS hostname.
    assert bb_turns._is_local_host("workstation-alias", "/srv/other", host_id="h1", local_host_id="h1") is True
    assert bb_turns._is_local_host("remote-alias", home_path, host_id="h2", local_host_id="h1") is False
    # Home-path heuristic applies only when host identity is absent.
    assert bb_turns._is_local_host("", home_path) is True


def test_active_thread_just_before_midnight_stays_eligible_for_next_day():
    start_ms = _ms(2026, 12, 8, 0, 0)
    end_ms = _ms(2026, 12, 9, 0, 0)
    active_before_midnight = {
        "id": "thr_midnight",
        "status": "active",
        "createdAt": _ms(2026, 12, 7, 23, 50),
        "updatedAt": _ms(2026, 12, 7, 23, 58),
    }
    idle_before_midnight = {
        "id": "thr_idle",
        "status": "idle",
        "createdAt": _ms(2026, 12, 7, 23, 50),
        "updatedAt": _ms(2026, 12, 7, 23, 58),
    }
    assert bb_turns._thread_overlaps_window(active_before_midnight, start_ms, end_ms) is True
    assert bb_turns._thread_overlaps_window(idle_before_midnight, start_ms, end_ms) is False


# ── aggregate.py Layer 2.5 rendering ─────────────────────────────────────────

def test_aggregate_render_layer25_with_bb_turns_details():
    events = [
        {
            "timestamp": "2026-12-07T10:00:00Z",
            "duration": 3600.0,
            "data": {
                "project": "ProjAlpha",
                "engine": "acp-opencode-go",
                "host": "remote-linux",
                "task_id": "thr_1",
                "is_worker": True,
                "source": "bb_turns",
            },
        },
        {
            "timestamp": "2026-12-07T10:30:00Z",
            "duration": 1800.0,
            "data": {
                "project": "ProjAlpha",
                "engine": "codex",
                "host": "local-mac",
                "task_id": "thr_2",
                "is_worker": False,
                "source": "bb_turns",
            },
        },
        {
            "timestamp": "2026-12-07T11:00:00Z",
            "duration": 900.0,
            "data": {
                "project": "ProjBeta",
                "engine": "claude-code",
                "host": "remote-linux",
                "task_id": "thr_3",
                "is_worker": True,
                "source": "bb_turns",
            },
        },
    ]
    details = aggregate.summarise_autonomous_events(events)
    assert details["total_seconds"] == pytest.approx(6300.0)
    assert details["threads"] == 3
    assert details["turns"] == 3
    assert details["sources"] == {"bb_turns": 3}

    md = aggregate.render_markdown(
        DAY,
        states={},
        engagement={},
        autonomous={},
        autonomous_details=details,
    )
    assert "bb_turns" in md
    assert "**Всего времени агентов:** 1h45m" in md
    assert "**Тредов / ходов:** 3 / 3" in md
    assert "`remote-linux` 1h15m" in md
    assert "`local-mac` 30m" in md
    assert "| `ProjAlpha` | 1h30m | 2 | 2 | 1h00m / 30m |" in md
    assert "| `ProjBeta` | 15m | 1 | 1 | 15m / 0m |" in md


@pytest.mark.parametrize('stats', [dict(offline=True, threads_failed=0), dict(offline=False, threads_failed=1)])
def test_closed_day_fails_before_aw_replace(monkeypatch, tmp_path, stats):
    monkeypatch.setattr(bb_turns, 'DB_PATH', tmp_path / 'cache')
    monkeypatch.setattr(bb_turns, 'sync_window', lambda *a, **kw: stats)
    monkeypatch.setattr(tracker_layer25, 'iter_project_status_files', lambda: pytest.fail('must abort'))
    monkeypatch.setattr(tracker_layer25.sys, 'argv', ['tracker_layer25.py', '--date', '2026-01-01'])
    with pytest.raises(RuntimeError, match='bb sync'):
        tracker_layer25.main()


def test_two_macs_use_unique_hostname_or_override(monkeypatch):
    monkeypatch.delenv('BB_HOST_ID', raising=False)
    cfg = dataclasses.replace(bb_turns.TRACKER_CONFIG, bb_local_host_id='')
    monkeypatch.setattr(bb_turns, 'TRACKER_CONFIG', cfg)
    monkeypatch.setattr(bb_turns.sys, 'platform', 'darwin')
    monkeypatch.setattr(bb_turns.socket, 'gethostname', lambda: 'other.local')
    monkeypatch.setattr(bb_turns.subprocess, 'check_output', lambda *a, **kw: 'Laptop\n')
    machines = [dict(id=str(i), name=name, os={'family': 'macos'}, status='connected')
                for i, name in enumerate(['desktop', 'laptop.local'])]
    assert bb_turns._detect_local_host_id(machines) == '1'
    assert bb_turns._detect_local_host_id(machines[:1]) == ''
    machines[0]['name'] = 'laptop'
    assert bb_turns._detect_local_host_id(machines) == ''
    monkeypatch.setattr(bb_turns, 'TRACKER_CONFIG', dataclasses.replace(cfg, bb_local_host_id='0'))
    assert bb_turns._detect_local_host_id(machines) == '0'
    monkeypatch.setenv('BB_HOST_ID', '1')
    assert bb_turns._detect_local_host_id(machines) == '1'


def test_concurrent_sync_does_not_reopen_completed_turn(monkeypatch, tmp_path):
    db = tmp_path / 'cache.db'
    monkeypatch.setattr(bb_turns.bb_env, 'bb_cli', lambda: 'bb')
    monkeypatch.setattr(bb_turns, '_fetch_projects', dict)
    monkeypatch.setattr(bb_turns, '_fetch_machines', list)
    start = _ms(2026, 12, 7, 9, 0)
    thread = dict(id='t', createdAt=start, updatedAt=start, status='active')
    monkeypatch.setattr(bb_turns, '_fetch_all_threads', lambda: [thread.copy()])
    first = _ev(1, 'turn/started', start, 'a')
    last = _ev(2, 'turn/completed', start + 5000, 'a')

    def race(*args):
        thread.update(updatedAt=start + 5000, status='idle')
        monkeypatch.setattr(bb_turns, '_fetch_thread_log_after', lambda *args: [first, last])
        bb_turns.events_for_day(DAY, db_path=db, require_sync=True)
        return [first]

    monkeypatch.setattr(bb_turns, '_fetch_thread_log_after', race)
    events = bb_turns.events_for_day(DAY, db_path=db, require_sync=True)
    assert [ev['duration'] for ev in events] == [5]
    with sqlite3.connect(db) as reader:
        assert reader.execute('SELECT last_seq, open_turn_id FROM bb_threads').fetchone() == (2, None)


def test_local_only_config_can_close_without_bb(monkeypatch, tmp_path):
    from tracker_config import load_config

    path = tmp_path / 'config.toml'
    path.write_text('[bb]\nturns_enabled = false\n')
    monkeypatch.setattr(tracker_layer25, 'TRACKER_CONFIG', load_config(path))
    monkeypatch.setattr(bb_turns, 'events_for_day', lambda *a, **kw: pytest.fail('BB is disabled'))
    monkeypatch.setattr(tracker_layer25, 'iter_project_status_files', list)
    monkeypatch.setattr(tracker_layer25, 'events_from_global_pipelines', list)
    local = dict(timestamp='2026-12-07T10:00:00Z', duration=60, data={})
    monkeypatch.setattr(tracker_layer25, 'events_from_session_index', lambda *a: [local])
    assert tracker_layer25.collect_for_day(DAY) == [local]


def test_subagent_parent_from_indexed_session_metadata(tmp_path, monkeypatch):
    import json

    db = tmp_path / "index.sqlite"
    monkeypatch.setattr(tracker_layer25, "INDEX_DB_PATH", db)
    path = tmp_path / "rollout-child.jsonl"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE jsonl_files(path, engine, cwd_hint, session_source, autonomous)")
        con.execute("CREATE TABLE jsonl_spans(path, start_ts, end_ts)")
        con.execute("INSERT INTO jsonl_files VALUES (?, 'codex', '/work/demo', 'subagent', 1)", (str(path),))
        con.execute("INSERT INTO jsonl_spans VALUES (?, ?, ?)", (str(path), DAY.timestamp(), DAY.timestamp() + 90))

    def event():
        return tracker_layer25.events_from_session_index(DAY, DAY.replace(hour=1), [])[0]["data"]

    assert not event().get("parent_thread_id")
    for payload in ({"parent_thread_id": "parent"},
                    {"source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}}):
        path.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n")
        assert event()["parent_thread_id"] == "parent"


def test_inherited_turn_only_deduplicates_verified_original_before_day_clipping(tmp_path):
    db = tmp_path / "turns.sqlite"
    midnight = DAY.timestamp()
    with bb_turns._connect(db) as con:
        def add(thread, created, session="session", start=-60, key="turn", provider="codex"):
            con.execute(
                "INSERT INTO bb_threads(thread_id, created_at_ms, provider_id) VALUES (?, ?, ?)",
                (thread, int((midnight + created) * 1000), provider),
            )
            con.execute(
                "INSERT INTO bb_turns(thread_id, turn_key, start_seq, start_ts, end_ts, status, "
                "provider_thread_id) VALUES (?, ?, 1, ?, ?, 'completed', ?)",
                (thread, key, midnight + start, midnight + 60, session),
            )

        # A later thread can replay history before its own creation. Insert it first.
        add("copy", 120)
        add("original", -120)
        add("parallel", -90)
        add("different-start", 120, start=-30)
        add("different-session", 120, session="elsewhere")
        add("different-engine", 120, provider="other")
        add("different-turn", 120, key="other-turn")
        add("no-session", 120, session="")
        add("no-session-original", -120, session="")
        add("sequence-only", 120, key="seq:1")
        add("sequence-only-original", -120, key="seq:1")

    events = bb_turns.events_for_day(DAY, sync=False, db_path=db)
    assert {e["data"]["task_id"] for e in events} == {
        "original", "parallel", "different-start", "different-session", "different-engine",
        "different-turn", "no-session", "no-session-original", "sequence-only", "sequence-only-original",
    }
    assert all(e["duration"] == 60 for e in events)
