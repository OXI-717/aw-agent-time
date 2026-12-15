from datetime import datetime, timedelta, timezone

import aggregate
import tracker_meetings as tm

UTC = timezone.utc


def _t(h, m=0):
    return datetime(2026, 10, 13, h, m, tzinfo=UTC)


def test_krisp_duration_and_name(tmp_path, monkeypatch):
    f = tmp_path / "2026-10-13-13-04-Infra Sync.md"
    f.write_text("A | 00:00\nhi\nB | 46:35\nbye\n")
    (tmp_path / "2026-10-13-13-51-short.md").write_text("A | 00:00\nB | 02:22\n")
    (tmp_path / "notes.md").write_text("x")
    import dataclasses
    monkeypatch.setattr(tm, "TRACKER_CONFIG", dataclasses.replace(tm.TRACKER_CONFIG, meeting_krisp_dirs=[tmp_path]))
    calls = tm.krisp_calls(_t(0), _t(23, 59))
    assert len(calls) == 1 and calls[0]["title"] == "Infra Sync"
    assert calls[0]["end"] - calls[0]["start"] == timedelta(minutes=46, seconds=35)


def test_calendar_needs_call_app_and_labels_krisp(monkeypatch):
    monkeypatch.setattr(tm, "project_for", lambda text: "project-blue" if "{blue}" in text else "meetings")
    krisp = [{"start": _t(10, 4), "end": _t(10, 50), "title": "Sync", "source": "krisp"}]
    cal = [
        {"start": _t(10), "end": _t(10, 50), "title": "Team {blue}", "source": "calendar"},
        {"start": _t(12), "end": _t(12, 30), "title": "Plan only {blue}", "source": "calendar"},
        {"start": _t(13), "end": _t(13, 30), "title": "Zoom {blue}", "source": "calendar"},
    ]
    focus = [(_t(13, 2), _t(13, 25))]
    ev = tm.build(krisp, cal, focus)
    assert [(e["timestamp"][11:16], e["duration"] / 60, e["data"]["project"], e["data"]["source"]) for e in ev] == [
        ("10:04", 46.0, "project-blue", "krisp"),
        ("13:02", 23.0, "project-blue", "calendar+app"),
    ]


def test_calls_replace_overlapping_window_time():
    l1 = [(_t(10), _t(11), "telegram"), (_t(11), _t(12), "example-tools")]
    meetings = [(_t(10, 30), _t(11, 15), "project-blue")]
    out = sorted(aggregate._with_meetings(l1, meetings))
    assert out == [(_t(10), _t(10, 30), "telegram"), (_t(10, 30), _t(11, 15), "project-blue"),
                   (_t(11, 15), _t(12), "example-tools")]


def test_focus_gap_splits_and_krisp_minutes_are_not_recounted(monkeypatch):
    monkeypatch.setattr(tm, "project_for", lambda text: "p")
    cal = [{"start": _t(10), "end": _t(11), "title": "Call", "source": "calendar"}]
    focus = [(_t(10), _t(10, 4)), (_t(10, 50), _t(11))]           # 40-min gap: not one run
    krisp = [{"start": _t(10, 52), "end": _t(10, 58), "title": "rec", "source": "krisp"}]
    ev = tm.build(krisp, cal, focus)
    spans = [(e["timestamp"][11:16], e["duration"] / 60, e["data"]["source"]) for e in ev]
    assert spans == [("10:00", 4.0, "calendar+app"), ("10:50", 2.0, "calendar+app"),
                     ("10:52", 6.0, "krisp"), ("10:58", 2.0, "calendar+app")]


def test_overlapping_calls_are_not_double_counted(monkeypatch):
    monkeypatch.setattr(tm, "project_for", lambda text: text)
    krisp = [{"start": _t(10), "end": _t(11), "title": "a", "source": "krisp"},
             {"start": _t(10, 30), "end": _t(11, 30), "title": "b", "source": "krisp"}]
    ev = tm.build(krisp, [], [])
    assert sum(e["duration"] for e in ev) == 90 * 60


def test_calendar_failure_leaves_day_unchanged(monkeypatch):
    def boom(*_a):
        raise tm.CalendarUnavailable("demo: rc=2")
    monkeypatch.setattr(tm, "collect_for_day", boom)
    monkeypatch.setattr(tm, "replace_events_for_day", lambda *a: (_ for _ in ()).throw(AssertionError("must not write")))
    assert tm.run_for_day(_t(0), dry_run=False) == 1


def test_attribution_groups_exclude_meeting_minutes(monkeypatch):
    states = [{"timestamp": "2026-10-13T10:00:00Z", "duration": 3600,
               "data": {"state": "ACTIVE_EDIT", "attribution_source": "window"}}]
    meet = [{"timestamp": "2026-10-13T10:30:00Z", "duration": 3600, "data": {"project": "p"}}]
    monkeypatch.setattr(aggregate, "get_events", lambda bucket, *_a, **_k: meet if "meetings" in bucket else states)
    q = aggregate.summarise_attribution(_t(0))
    assert q["direct"] == 1800 and q["meeting"] == 3600 and q["wallclock"] == 5400


def test_threshold_counts_focus_not_bridged_gaps(monkeypatch):
    monkeypatch.setattr(tm, "project_for", lambda text: "p")
    cal = [{"start": _t(10), "end": _t(11), "title": "Call", "source": "calendar"}]
    focus = [(_t(10), _t(10, 1)), (_t(10, 6), _t(10, 7))]      # 2 min of focus, 5-min gap
    assert tm.build([], cal, focus) == []


def test_missing_krisp_dir_is_a_failure(tmp_path, monkeypatch):
    import dataclasses
    monkeypatch.setattr(tm, "TRACKER_CONFIG", dataclasses.replace(
        tm.TRACKER_CONFIG, meeting_krisp_dirs=[tmp_path / "not-mounted"]))
    import pytest
    with pytest.raises(tm.CalendarUnavailable):
        tm.krisp_calls(_t(0), _t(23))


def test_find_gws_discovers_nvm_binary_and_sets_path(tmp_path, monkeypatch):
    older = tmp_path / ".nvm/versions/node/v20.10.0/bin/gws"
    newer = tmp_path / ".nvm/versions/node/v24.4.1/bin/gws"
    for p in (older, newer):
        p.parent.mkdir(parents=True)
        p.write_text("#!/usr/bin/env node\n")
        p.chmod(0o755)
    monkeypatch.delenv("GWS_BIN", raising=False)
    monkeypatch.setattr(tm.shutil, "which", lambda _name: None)
    monkeypatch.setattr(tm.Path, "home", classmethod(lambda cls: tmp_path))
    is_file = tm.Path.is_file
    monkeypatch.setattr(tm.Path, "is_file", lambda p: p.is_relative_to(tmp_path) and is_file(p))
    assert tm._find_gws() == str(newer)

    seen = {}

    class DummyResult:
        returncode = 0
        stdout = '{"items": []}'

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["path"] = kwargs["env"]["PATH"]
        return DummyResult()

    monkeypatch.setattr(tm.subprocess, "run", fake_run)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert tm._gws_events(tmp_path / "profile", _t(0), _t(23)) == []
    assert seen["argv"][0] == str(newer)
    assert seen["path"].startswith(str(newer.parent) + ":")


def test_replace_events_for_day_skips_adjacent_day_boundary_clips(monkeypatch):
    import lib_aw

    deleted = []
    inserted = []
    # AW returns touching events from prev/next day clipped to duration=0 at midnight.
    existing = [
        {"id": 101, "timestamp": "2026-12-12T00:00:00Z", "duration": 0.0, "data": {}},
        {"id": 102, "timestamp": "2026-12-12T10:00:00Z", "duration": 600.0, "data": {}},
        {"id": 103, "timestamp": "2026-12-13T00:00:00Z", "duration": 0.0, "data": {}},
    ]
    monkeypatch.setattr(lib_aw, "get_events", lambda *_a, **_k: existing)
    monkeypatch.setattr(lib_aw, "_request", lambda method, path, **_k: deleted.append((method, path)))
    monkeypatch.setattr(lib_aw, "insert_events", lambda bucket, evs: inserted.extend(evs))

    lib_aw.replace_events_for_day("demo-states_test", datetime(2026, 12, 12, tzinfo=UTC), [{"timestamp": "2026-12-12T00:00:00Z", "duration": 86400.0, "data": {}}])
    assert deleted == [("DELETE", "/api/0/buckets/demo-states_test/events/102")]
    assert len(inserted) == 1


def test_replace_only_deletes_wholly_owned_intervals(monkeypatch):
    import lib_aw

    start = datetime(2026, 12, 12, tzinfo=UTC)
    end = start + timedelta(days=1)
    deleted = []

    def clipped(bucket, left, right):
        # AW clips both timestamp and duration to the query window.
        for i, (a, b) in enumerate([(-60, 120), (86390, 86430), (0, 86400)]):
            lo = max(left, start + timedelta(seconds=a))
            hi = min(right, start + timedelta(seconds=b))
            yield dict(id=i, timestamp=lo.isoformat(), duration=(hi - lo).total_seconds())

    monkeypatch.setattr(lib_aw, 'get_events', clipped)
    monkeypatch.setattr(lib_aw, '_request', lambda method, path: deleted.append(path))
    lib_aw.replace_events_for_day('demo', start, [])
    assert deleted == ['/api/0/buckets/demo/events/2']


def test_replace_propagates_aw_write_failure(monkeypatch):
    import lib_aw
    import pytest
    from urllib.error import URLError

    def unavailable(*args, **kwargs):
        raise URLError('offline')

    monkeypatch.setattr(lib_aw, 'get_events', lambda *args: [])
    monkeypatch.setattr(lib_aw, '_request', unavailable)
    with pytest.raises(URLError):
        lib_aw.replace_events_for_day('demo', _t(0), [{'duration': 60}])


def test_unreadable_recording_keeps_stored_day(monkeypatch, tmp_path):
    import dataclasses
    import pytest
    from pathlib import Path

    recording = tmp_path / "2026-10-13-13-04-Sync.md"
    recording.touch()
    monkeypatch.setattr(tm, "TRACKER_CONFIG", dataclasses.replace(
        tm.TRACKER_CONFIG, meeting_krisp_dirs=[tmp_path], meeting_calendar_profiles=[]))
    original = Path.open

    def read_error(path, *args, **kwargs):
        if path == recording:
            raise OSError("read failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_error)
    monkeypatch.setattr(tm, "call_app_focus", lambda *args: [])
    monkeypatch.setattr(tm, "ensure_bucket", lambda *args: pytest.fail("must not write"))
    assert tm.run_for_day(_t(0), dry_run=False) == 1
