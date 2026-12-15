from datetime import datetime, timezone

import bb_threads
import tracker_layer1
import pytest


@pytest.fixture(autouse=True)
def _fixed_rules(monkeypatch):
    monkeypatch.setattr(bb_threads, "_rules_fingerprint", lambda: "r")

T = datetime(2026, 9, 29, 10, 0, tzinfo=timezone.utc)


def _with_map(monkeypatch, mapping):
    monkeypatch.setattr(bb_threads, "_MAP", mapping)


def test_bb_title_resolves_to_thread_project(monkeypatch):
    _with_map(monkeypatch, {"project-red codex": [["project-red", 1, 2]]})
    project, source, ambiguous, _ = tracker_layer1._resolve_attribution(
        {"app": "bb", "title": "PROJECT-RED CODEX"}, T, [], [])
    assert (project, source, ambiguous) == ("project-red", "bb_thread", False)


def test_same_title_picks_thread_alive_at_event_time(monkeypatch):
    ms = T.timestamp() * 1000
    _with_map(monkeypatch, {"n8n watchdog": [["project-green", ms - 10, ms + 10], ["project-blue", ms + 100, ms + 900]]})
    assert bb_threads.project_for_title("n8n watchdog", T) == ("project-green", False)
    assert bb_threads.project_for_title("n8n watchdog") == ("project-blue", True)


def test_worktree_path_folds_to_repo(monkeypatch):
    calls = {("environment", "list"): [{"id": "e1", "path": "/work/src/proj-a/.worktrees/fix/login"}],
             ("thread", "list"): [{"id": "t1", "title": "Fix", "environmentId": "e1", "createdAt": 1, "updatedAt": 2}]}
    monkeypatch.setattr(bb_threads, "_bb_cli", lambda: "bb")
    monkeypatch.setattr(bb_threads, "_bb_json", lambda cli, *a: calls.get(a[:2], []) if len(a) <= 4 and "--status" not in a and "--archived" not in a and "--include-hidden" not in a else [])
    monkeypatch.setattr(bb_threads, "real_project_from_cwd", lambda p: p.rsplit("/", 1)[-1])
    assert bb_threads._build_map() == {"fix": [["proj-a", 1, 2]]}


def test_bb_failure_keeps_stale_cache(monkeypatch, tmp_path):
    cache = tmp_path / "bb.json"
    cache.write_text('{"version": 3, "rules": "r", "built_at": 0, "map": {"x": [["proj-a", 1, 2]]}}')
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    def boom():
        raise RuntimeError("daemon down")
    monkeypatch.setattr(bb_threads, "_build_map", boom)
    assert bb_threads.title_map() == {"x": [["proj-a", 1, 2]]}


def test_unknown_bb_title_falls_back_to_application(monkeypatch):
    _with_map(monkeypatch, {})
    _project, source, _, _ = tracker_layer1._resolve_attribution({"app": "bb", "title": "bb"}, T, [], [])
    assert source != "bb_thread"


def test_build_map_skips_generic_titles_and_threads_without_path(monkeypatch):
    calls = {
        ("environment", "list"): [{"id": "e1", "path": "/work/src/proj-a"}],
        ("thread", "list"): [
            {"id": "t1", "title": "Fix login", "environmentId": "e1", "createdAt": 1, "updatedAt": 3},
            {"id": "t2", "title": "bb", "environmentId": "e1", "updatedAt": 4},
            {"id": "t3", "title": "No env", "environmentId": "e9", "updatedAt": 5},
        ],
    }
    monkeypatch.setattr(bb_threads, "_bb_cli", lambda: "bb")
    monkeypatch.setattr(bb_threads, "_bb_json", lambda cli, *a: calls.get(a[:2], []) if "--status" not in a and "--archived" not in a and "--include-hidden" not in a else [])
    monkeypatch.setattr(bb_threads, "real_project_from_cwd", lambda p: p.rsplit("/", 1)[-1])
    assert bb_threads._build_map() == {"fix login": [["proj-a", 1, 3]]}


def test_missing_cli_is_a_failure_not_an_empty_map(monkeypatch, tmp_path):
    cache = tmp_path / "bb.json"
    cache.write_text('{"version": 3, "rules": "r", "built_at": 0, "map": {"x": [["proj-a", 1, 2]]}}')
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    monkeypatch.setattr(bb_threads, "_bb_cli", lambda: None)
    assert bb_threads.title_map() == {"x": [["proj-a", 1, 2]]}
    assert "proj-a" in cache.read_text()


def test_old_cache_format_is_rebuilt(monkeypatch, tmp_path):
    cache = tmp_path / "bb.json"
    cache.write_text('{"built_at": 9999999999, "map": {"x": [["old", 5]]}}')
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    monkeypatch.setattr(bb_threads, "_build_map", lambda: {"x": [["new", 1, 2]]})
    assert bb_threads.title_map() == {"x": [["new", 1, 2]]}


def test_renamed_thread_keeps_old_title_after_refresh(monkeypatch, tmp_path):
    cache = tmp_path / "bb.json"
    cache.write_text('{"version": 3, "rules": "r", "built_at": 0, "map": {"old name": [["proj-a", 1, 2]], "same": [["old", 1, 2]]}}')
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    monkeypatch.setattr(bb_threads, "_build_map", lambda: {"new name": [["proj-a", 1, 3]], "same": [["new", 1, 3]]})
    m = bb_threads.title_map()
    assert m["old name"] == [["proj-a", 1, 2]]
    assert m["new name"] == [["proj-a", 1, 3]]
    assert sorted(m["same"]) == [["new", 1, 3], ["old", 1, 2]]


def test_reused_title_resolves_old_events_by_time(monkeypatch, tmp_path):
    ms = T.timestamp() * 1000
    cache = tmp_path / "bb.json"
    cache.write_text('{"version": 3, "rules": "r", "built_at": 0, "map": {"deploy": [["proj-a", %d, %d]]}}' % (ms - 100, ms + 100))
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    monkeypatch.setattr(bb_threads, "_build_map", lambda: {"deploy": [["proj-b", ms + 5000, ms + 9000]]})
    assert bb_threads.project_for_title("deploy", T) == ("proj-a", False)


def test_same_thread_entry_is_updated_not_duplicated():
    merged = bb_threads._merge_maps({"x": [["proj-a", 1, 2]]}, {"x": [["proj-a", 1, 5]]})
    assert merged == {"x": [["proj-a", 1, 5]]}


def test_container_root_thread_is_classified_by_title(monkeypatch):
    import dataclasses
    from pathlib import Path
    monkeypatch.setattr(bb_threads, "TRACKER_CONFIG", dataclasses.replace(
        bb_threads.TRACKER_CONFIG, bb_container_roots=[Path("/work/demo")],
        bb_title_rules={r"(?i)\bvpn\b": "network-tools"}))
    monkeypatch.setattr(bb_threads, "real_project_from_cwd", lambda p: p.rsplit("/", 1)[-1])
    assert bb_threads.project_for_thread("/work/demo", "Handoff: VPN Kimi") == "network-tools"
    assert bb_threads.project_for_thread("/work/demo", "Перевод") == "demo"
    # Inside a real project the path wins even if the title matches a rule.
    assert bb_threads.project_for_thread("/work/demo/project-red", "VPN check") == "project-red"


def test_container_root_matches_through_symlink(monkeypatch, tmp_path):
    import dataclasses
    root = tmp_path / "demo"
    root.mkdir()
    link = tmp_path / "link"
    link.symlink_to(root)
    monkeypatch.setattr(bb_threads, "TRACKER_CONFIG", dataclasses.replace(
        bb_threads.TRACKER_CONFIG, bb_container_roots=[root], bb_title_rules={r"(?i)vpn": "network-tools"}))
    assert bb_threads.project_for_thread(str(link) + "/", "VPN") == "network-tools"


def test_changed_rules_invalidate_cache(monkeypatch, tmp_path):
    cache = tmp_path / "bb.json"
    cache.write_text('{"version": 3, "rules": "old", "built_at": 9999999999, "map": {"x": [["demo", 1, 2]]}}')
    monkeypatch.setattr(bb_threads, "CACHE_FILE", cache)
    monkeypatch.setattr(bb_threads, "_MAP", None)
    monkeypatch.setattr(bb_threads, "_build_map", lambda: {"x": [["network-tools", 1, 3]]})
    assert bb_threads.title_map() == {"x": [["network-tools", 1, 3]]}
