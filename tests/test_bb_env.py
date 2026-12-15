import json

import bb_env


def test_inside_thread_uses_given_env(monkeypatch):
    monkeypatch.setenv("BB_SERVER_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    argv, env = bb_env.bb_command("thread", "list")
    assert argv == ["/x/bb", "thread", "list"] and env["BB_SERVER_URL"] == "http://127.0.0.1:1"


def test_outside_thread_discovers_proxy_and_caches(monkeypatch, tmp_path):
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    monkeypatch.setattr(bb_env, "CACHE", tmp_path / "c.json")
    monkeypatch.setattr(bb_env, "BB_HOME", tmp_path)
    (tmp_path / "host-daemon-port").write_text("38888")
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: 7)
    monkeypatch.setattr(bb_env, "_daemon_node_dir", lambda pid: "/n/bin")
    monkeypatch.setattr(bb_env, "_loopback_ports", lambda pid: [38888, 40000, 51221])
    monkeypatch.setattr(bb_env, "_works", lambda cli, env: env.get("BB_SERVER_URL", "").endswith(":51221"))
    _argv, env = bb_env.bb_command("thread", "list")
    assert env["BB_SERVER_URL"] == "http://127.0.0.1:51221"
    assert env["PATH"].startswith("/n/bin:")
    assert json.loads((tmp_path / "c.json").read_text())["server_url"] == "http://127.0.0.1:51221"


def test_stale_cache_is_rediscovered(monkeypatch, tmp_path):
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"cli": "/x/bb", "server_url": "http://127.0.0.1:1", "pid": 7, "checked_at": 0}))
    monkeypatch.setattr(bb_env, "CACHE", cache)
    monkeypatch.setattr(bb_env, "BB_HOME", tmp_path)
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: 7)
    monkeypatch.setattr(bb_env, "_daemon_node_dir", lambda pid: None)
    monkeypatch.setattr(bb_env, "_loopback_ports", lambda pid: [2])
    monkeypatch.setattr(bb_env, "_works", lambda cli, env: env.get("BB_SERVER_URL", "").endswith(":2"))
    _argv, env = bb_env.bb_command("x")
    assert env["BB_SERVER_URL"] == "http://127.0.0.1:2"


def test_unreachable_raises(monkeypatch, tmp_path):
    import pytest
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    monkeypatch.setattr(bb_env, "CACHE", tmp_path / "c.json")
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: None)
    with pytest.raises(RuntimeError):
        bb_env.bb_command("x")


def test_daemon_restart_invalidates_fresh_cache(monkeypatch, tmp_path):
    import time
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"cli": "/x/bb", "server_url": "http://127.0.0.1:1", "pid": 6,
                                 "checked_at": time.time()}))
    monkeypatch.setattr(bb_env, "CACHE", cache)
    monkeypatch.setattr(bb_env, "BB_HOME", tmp_path)
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: 7)
    monkeypatch.setattr(bb_env, "_daemon_node_dir", lambda pid: None)
    monkeypatch.setattr(bb_env, "_loopback_ports", lambda pid: [2])
    monkeypatch.setattr(bb_env, "_works", lambda cli, env: env.get("BB_SERVER_URL", "").endswith(":2"))
    _argv, env = bb_env.bb_command("x")
    assert env["BB_SERVER_URL"] == "http://127.0.0.1:2"
    assert json.loads(cache.read_text())["pid"] == 7


def test_successful_recheck_refreshes_timestamp(monkeypatch, tmp_path):
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"cli": "/x/bb", "server_url": "http://127.0.0.1:5", "pid": 7, "checked_at": 0}))
    monkeypatch.setattr(bb_env, "CACHE", cache)
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: 7)
    monkeypatch.setattr(bb_env, "_works", lambda cli, env: True)
    bb_env.bb_command("x")
    assert json.loads(cache.read_text())["checked_at"] > 0


def test_local_server_without_daemon(monkeypatch, tmp_path):
    monkeypatch.delenv("BB_SERVER_URL", raising=False)
    monkeypatch.setattr(bb_env, "CACHE", tmp_path / "c.json")
    monkeypatch.setattr(bb_env, "bb_cli", lambda: "/x/bb")
    monkeypatch.setattr(bb_env, "_daemon_pid", lambda: None)
    monkeypatch.setattr(bb_env, "_works", lambda cli, env: "BB_SERVER_URL" not in env)
    argv, env = bb_env.bb_command("thread", "list")
    assert argv == ["/x/bb", "thread", "list"]
    assert "BB_SERVER_URL" not in env
    assert not bb_env.CACHE.exists()
