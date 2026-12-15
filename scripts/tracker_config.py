"""Configuration for the portable ActivityWatch tracker.

Public defaults are deliberately neutral. Put local/private overrides in
`config.toml` or point `AW_TRACKER_CONFIG` at another TOML file.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib  # Python 3.11 or newer is required.


REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class TrackerConfig:
    bucket_prefix: str
    event_type_prefix: str
    state_dir: Path
    index_db: Path
    task_runner_cache: Path
    claude_projects_dir: Path
    codex_sessions_dir: Path
    task_runner_global_dir: Path
    excluded_scan_roots: list[Path]
    log_dir: Path
    client_name: str
    categories_file: Path
    project_manifest: Path | None
    obsidian_folder: Path | None
    layer25_project_roots: list[Path]
    project_umbrellas: dict[str, str]
    portfolio_targets: dict[str, float]
    portfolio_groups: dict[str, str]
    launchd_label_prefix: str
    python: str
    aw_host: str
    meeting_krisp_dirs: list[Path] = field(default_factory=list)
    meeting_calendar_profiles: list[Path] = field(default_factory=list)
    meeting_call_apps: list[str] = field(default_factory=list)
    meeting_project_rules: dict[str, str] = field(default_factory=dict)
    bb_container_roots: list[Path] = field(default_factory=list)
    bb_turns_enabled: bool = True
    bb_local_host_id: str = ""
    bb_title_rules: dict[str, str] = field(default_factory=dict)


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _path(value: str | None, base: Path = REPO_ROOT) -> Path | None:
    if not value:
        return None
    expanded = Path(value).expanduser()
    return expanded if expanded.is_absolute() else base / expanded


def _str_env(name: str, current: str) -> str:
    return os.environ.get(name, current)


def load_config(config_path: str | Path | None = None) -> TrackerConfig:
    explicit = config_path is not None or bool(os.environ.get("AW_TRACKER_CONFIG"))
    if config_path is None:
        config_path = os.environ.get("AW_TRACKER_CONFIG") or None  # empty value = unset
    if config_path is None:
        # A checkout may keep its config in git under private/ instead of a root file.
        root, private = REPO_ROOT / "config.toml", REPO_ROOT / "private" / "config.toml"
        config_path = root if root.exists() or not private.exists() else private
    path = Path(config_path).expanduser().resolve()
    if explicit and not path.is_file():
        raise FileNotFoundError(f"Tracker configuration file not found: {path}")
    if not explicit and not path.exists():
        # Loud on purpose: running on defaults once silently broke the owner's
        # tracker for five days (wrong buckets, no reports).
        print(f"[tracker_config] WARNING: no config at {path}; using built-in defaults "
              "(copy config.example.toml to config.toml)", file=sys.stderr)
    data = _read_toml(path) if path.exists() else {}

    tracker = data.get("tracker") or {}
    paths = data.get("paths") or {}
    classification = data.get("classification") or {}
    launchd = data.get("launchd") or {}
    meetings = data.get("meetings") or {}
    bbcfg = data.get("bb") or {}

    bucket_prefix = str(tracker.get("bucket_prefix") or "aw-agent-time")
    client_name = str(tracker.get("client_name") or "aw-agent-time")
    categories_file = _path(paths.get("categories_file") or "categories.example.json", path.parent) or (REPO_ROOT / "categories.example.json")
    project_manifest = _path(paths.get("project_manifest"), path.parent)
    obsidian_folder = _path(paths.get("obsidian_folder"), path.parent)
    roots = [
        p for p in (_path(str(item), path.parent) for item in (paths.get("layer25_project_roots") or []))
        if p is not None
    ]

    bucket_prefix = _str_env("AW_TRACKER_BUCKET_PREFIX", bucket_prefix)
    client_name = _str_env("AW_TRACKER_CLIENT_NAME", client_name)
    env_categories = os.environ.get("AW_TRACKER_CATEGORIES_FILE")
    if env_categories:
        categories_file = _path(env_categories, path.parent)

    state_dir = _path(paths.get("state_dir") or "state", path.parent)
    assert state_dir is not None
    return TrackerConfig(
        event_type_prefix=str(tracker.get("event_type_prefix") or "aw-agent-time"),
        state_dir=state_dir,
        index_db=_path(paths.get("index_db"), path.parent) or state_dir / "jsonl_index.sqlite",
        task_runner_cache=_path(paths.get("task_runner_cache"), path.parent) or state_dir / "task_runner_projects.json",
        claude_projects_dir=_path(paths.get("claude_projects_dir") or "~/.claude/projects", path.parent),
        codex_sessions_dir=_path(paths.get("codex_sessions_dir") or "~/.codex/sessions", path.parent),
        task_runner_global_dir=_path(paths.get("task_runner_global_dir") or "~/.task-runner", path.parent),
        excluded_scan_roots=[_path(str(item), path.parent) for item in paths.get("excluded_scan_roots", [])],
        log_dir=_path(launchd.get("log_dir"), path.parent) or state_dir / "logs",
        bucket_prefix=bucket_prefix,
        client_name=client_name,
        categories_file=categories_file,
        project_manifest=project_manifest,
        obsidian_folder=obsidian_folder,
        layer25_project_roots=roots,
        project_umbrellas={str(k): str(v) for k, v in (classification.get("project_umbrellas") or {}).items()},
        portfolio_targets={str(k): float(v) for k, v in (classification.get("portfolio_targets") or {}).items()},
        portfolio_groups={str(k): str(v) for k, v in (classification.get("portfolio_groups") or {}).items()},
        launchd_label_prefix=str(launchd.get("label_prefix") or "com.example.aw-agent-time"),
        python=str(launchd.get("python") or os.environ.get("PYTHON", "python3")),
        aw_host=str(tracker.get("aw_host") or "http://localhost:5600").rstrip("/"),
        meeting_krisp_dirs=[p for p in (_path(str(i), path.parent) for i in meetings.get("krisp_dirs") or []) if p],
        meeting_calendar_profiles=[p for p in (_path(str(i), path.parent) for i in meetings.get("calendar_profiles") or []) if p],
        meeting_call_apps=[str(a).lower() for a in meetings.get("call_apps") or []],
        meeting_project_rules={str(k): str(v) for k, v in (meetings.get("project_rules") or {}).items()},
        bb_container_roots=[p for p in (_path(str(i), path.parent) for i in bbcfg.get("container_roots") or []) if p],
        bb_turns_enabled=bbcfg.get("turns_enabled", True) is not False,
        bb_local_host_id=str(bbcfg.get("local_host_id") or "").strip(),
        bb_title_rules={str(k): str(v) for k, v in (bbcfg.get("title_rules") or {}).items()},
    )


CONFIG = load_config()
