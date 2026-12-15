#!/usr/bin/env python3
"""tracker_meetings.py — calls as human work time, attributed to projects.

During a call there is little keyboard/mouse input, so Layer 1 marks it AFK or
files the call app under "other". This layer restores it from evidence:

  Krisp       transcript files `YYYY-MM-DD-HH-MM-<title>.md` (local start time;
              duration = last `| MM:SS` timestamp) — the recording proves the call.
  Calendar    gws events (per configured profile). An event counts only when a
              call-app window (Zoom, Telemost, Signal…) was in focus during it —
              a scheduled meeting alone is a plan, not attendance. Calendar titles
              also label overlapping Krisp recordings.

Project = first `meetings.project_rules` regex matching the calendar + Krisp
titles; unmatched calls get project `meetings` (shown under other activity).

Bucket: `<prefix>-meetings_<host>`. aggregate.py merges these intervals into
Layer 1 so they count toward wall-clock and the portfolio.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lib_aw import HOSTNAME, TRACKER_CONFIG, bucket_name, ensure_bucket, get_events, iso, replace_events_for_day  # noqa: E402

OUTPUT_BUCKET = bucket_name("meetings")
OUTPUT_EVENT_TYPE = f"{TRACKER_CONFIG.event_type_prefix}.meeting"
UNMATCHED_PROJECT = "meetings"
KRISP_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(.*)\.md$")
KRISP_STAMP = re.compile(r"\|\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
# A Krisp recording shorter than this is a mis-start, not a call.
MIN_CALL = timedelta(minutes=3)
# Call-app focus inside a calendar event needed to count it as attended.
MIN_CALENDAR_EVIDENCE = timedelta(minutes=5)
# Short switches away from the call app (chat, notes) keep the call running.
FOCUS_GAP = timedelta(minutes=5)


def _krisp_duration(path: Path) -> timedelta | None:
    last = None
    try:
        with path.open(errors="ignore") as fh:
            for line in fh:
                m = KRISP_STAMP.search(line)
                if m:
                    a, b, c = m.groups()
                    last = (int(a), int(b), int(c)) if c else (0, int(a), int(b))
    except OSError as exc:
        raise CalendarUnavailable("cannot read Krisp recording") from exc
    return timedelta(hours=last[0], minutes=last[1], seconds=last[2]) if last else None


def krisp_calls(start: datetime, end: datetime) -> list[dict]:
    out = []
    for root in TRACKER_CONFIG.meeting_krisp_dirs:
        if not root.is_dir():
            # Dropbox not mounted/synced: a partial read must not replace a stored day.
            raise CalendarUnavailable(f"krisp dir unavailable: {root}")
        try:
            recordings = [p for p in root.iterdir() if p.suffix == ".md"]
        except OSError as exc:
            raise CalendarUnavailable("cannot list Krisp recordings") from exc
        for path in recordings:
            m = KRISP_NAME.match(path.name)
            if not m:
                continue
            y, mo, d, h, mi, title = m.groups()
            a = datetime(int(y), int(mo), int(d), int(h), int(mi)).astimezone()  # local time
            # The timestamp format can represent at most 99:59:59.
            if a >= end or a + timedelta(hours=100) <= start:
                continue
            dur = _krisp_duration(path)
            if dur is None or dur < MIN_CALL:
                continue
            b = a + dur
            if b <= start or a >= end:
                continue
            out.append({"start": a, "end": b, "title": title.strip(), "source": "krisp"})
    return out


class CalendarUnavailable(RuntimeError):
    """A configured source (calendar profile or Krisp dir) could not be read."""


def _version_key(path: Path) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", path.parent.parent.name)]
    return tuple(nums)


def _find_gws(home: Path | None = None) -> str:
    """Locate `gws` even under launchd's minimal PATH (nvm/volta/local installs)."""
    explicit = os.environ.get("GWS_BIN")
    if explicit and Path(explicit).is_file():
        return explicit
    on_path = shutil.which("gws")
    if on_path:
        return on_path
    root = home or Path.home()
    candidates: list[Path] = [
        Path("/opt/homebrew/bin/gws"),
        Path("/usr/local/bin/gws"),
        root / ".local/bin/gws",
        root / ".npm-global/bin/gws",
        root / ".volta/bin/gws",
        root / ".fnm/current/bin/gws",
        root / ".asdf/shims/gws",
    ]
    nvm_versions = root / ".nvm/versions/node"
    if nvm_versions.is_dir():
        nvm_bins = sorted(nvm_versions.glob("*/bin/gws"), key=_version_key, reverse=True)
        candidates.extend(nvm_bins)
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return "gws"


def _gws_events(profile: Path, start: datetime, end: datetime) -> list[dict]:
    params = {"calendarId": "primary", "timeMin": start.isoformat(), "timeMax": end.isoformat(),
              "singleEvents": True, "maxResults": 250}
    gws = _find_gws()
    env = dict(os.environ, GOOGLE_WORKSPACE_CLI_CONFIG_DIR=str(profile))
    gws_path = Path(gws)
    if gws_path.is_absolute():
        # `gws` uses `#!/usr/bin/env node`; keep its sibling `node` on PATH under launchd.
        env["PATH"] = f"{gws_path.parent}:{env.get('PATH', '/usr/bin:/bin')}"
    try:
        r = subprocess.run([gws, "calendar", "events", "list", "--params", json.dumps(params)],
                           capture_output=True, text=True, timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CalendarUnavailable(f"{profile.name}: {exc}") from exc
    text = r.stdout
    if r.returncode != 0 or "{" not in text:
        raise CalendarUnavailable(f"{profile.name}: rc={r.returncode}")
    try:
        items = json.loads(text[text.find("{"):]).get("items") or []
    except ValueError:
        raise CalendarUnavailable(f"{profile.name}: bad JSON")
    out = []
    for ev in items:
        s, e = (ev.get("start") or {}).get("dateTime"), (ev.get("end") or {}).get("dateTime")
        if not s or not e:
            continue  # all-day
        me = [a for a in ev.get("attendees") or [] if a.get("self")]
        if me and me[0].get("responseStatus") == "declined":
            continue
        out.append({"start": datetime.fromisoformat(s), "end": datetime.fromisoformat(e),
                    "title": (ev.get("summary") or "").strip(), "source": "calendar"})
    return out


def calendar_events(start: datetime, end: datetime) -> list[dict]:
    seen, out = set(), []
    for profile in TRACKER_CONFIG.meeting_calendar_profiles:
        for ev in _gws_events(profile, start, end):
            key = (ev["start"], ev["end"], ev["title"])
            if key not in seen:
                seen.add(key)
                out.append(ev)
    return out


def call_app_focus(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    apps = TRACKER_CONFIG.meeting_call_apps
    out = []
    for ev in get_events(f"aw-watcher-window_{HOSTNAME}", start, end):
        if (ev["data"].get("app") or "").strip().lower() in apps:
            a = datetime.fromisoformat(ev["timestamp"].replace("Z", "+00:00"))
            out.append((a, a + timedelta(seconds=float(ev.get("duration") or 0))))
    return out


def _overlap(a1, b1, a2, b2) -> timedelta:
    return max(timedelta(0), min(b1, b2) - max(a1, a2))


def _focus_runs(hits, gap: timedelta = FOCUS_GAP):
    """Merge call-app focus slices separated by short switches (≤ gap)."""
    runs = []
    for a, b in sorted(hits):
        if runs and a - runs[-1][1] <= gap:
            runs[-1][1] = max(runs[-1][1], b)
        else:
            runs.append([a, b])
    return [(a, b) for a, b in runs]


def _subtract(intervals, cuts):
    out = []
    for a, b in intervals:
        pieces = [(a, b)]
        for ca, cb in cuts:
            nxt = []
            for pa, pb in pieces:
                if cb <= pa or ca >= pb:
                    nxt.append((pa, pb))
                    continue
                if pa < ca:
                    nxt.append((pa, ca))
                if cb < pb:
                    nxt.append((cb, pb))
            pieces = nxt
        out.extend(p for p in pieces if p[1] > p[0])
    return out


def _no_overlap(calls):
    """One person attends one call at a time: a later call starts after the earlier one ends."""
    out = []
    for c in calls:
        if out and c["start"] < out[-1]["end"]:
            c = {**c, "start": out[-1]["end"]}
        if c["end"] > c["start"]:
            out.append(c)
    return out


def project_for(text: str) -> str:
    for pattern, project in TRACKER_CONFIG.meeting_project_rules.items():
        if re.search(pattern, text):
            return project
    return UNMATCHED_PROJECT


def build(krisp: list[dict], calendar: list[dict], focus: list[tuple[datetime, datetime]]) -> list[dict]:
    calls = []
    for k in krisp:
        best = max(calendar, key=lambda c: _overlap(k["start"], k["end"], c["start"], c["end"]), default=None)
        label = k["title"]
        if best and _overlap(k["start"], k["end"], best["start"], best["end"]) > timedelta(0):
            label = f"{best['title']} · {k['title']}"
        calls.append({**k, "label": label})
    for c in calendar:
        hits = [(max(a, c["start"]), min(b, c["end"])) for a, b in focus
                if _overlap(a, b, c["start"], c["end"]) > timedelta(0)]
        # The threshold counts actual focus, not the gaps that _focus_runs bridges.
        if sum((b - a for a, b in _focus_runs(hits, gap=timedelta(0))), timedelta(0)) < MIN_CALENDAR_EVIDENCE:
            continue
        runs = _focus_runs(hits)
        # Minutes already proven by a Krisp recording are not counted twice.
        for a, b in _subtract(runs, [(k["start"], k["end"]) for k in krisp]):
            calls.append({"start": a, "end": b, "title": c["title"], "label": c["title"], "source": "calendar+app"})
    calls = _no_overlap(sorted(calls, key=lambda c: c["start"]))
    return [{"timestamp": iso(c["start"].astimezone(timezone.utc)),
             "duration": (c["end"] - c["start"]).total_seconds(),
             "data": {"project": project_for(c["label"]), "source": c["source"], "title": c["label"][:200]}}
            for c in sorted(calls, key=lambda c: c["start"])]


def collect_for_day(day: datetime) -> list[dict]:
    start = day.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    # Calendar/Krisp near the UTC day edge: read a margin, clip after building.
    margin = timedelta(hours=6)
    events = build(krisp_calls(start - margin, end + margin), calendar_events(start - margin, end + margin),
                   call_app_focus(start - margin, end + margin))  # may raise CalendarUnavailable
    out = []
    for ev in events:
        a = datetime.fromisoformat(ev["timestamp"].replace("Z", "+00:00"))
        b = a + timedelta(seconds=ev["duration"])
        a, b = max(a, start), min(b, end)
        if b > a:
            out.append({**ev, "timestamp": iso(a), "duration": (b - a).total_seconds()})
    return out


def run_for_day(day: datetime, dry_run: bool) -> int:
    try:
        events = collect_for_day(day)
    except CalendarUnavailable as exc:
        # Do not replace the day: stored calls stay until a run with a readable calendar.
        print(f"[meetings] ERROR: source unavailable ({exc}); day left unchanged", file=sys.stderr)
        return 1
    total = sum(e["duration"] for e in events) / 60
    print(f"[meetings] {len(events)} calls, {total:.0f} min for {day.date().isoformat()}", file=sys.stderr)
    for e in events:
        print(f"  {e['timestamp'][11:16]} {e['duration']/60:5.0f}m {e['data']['project']:<20} {e['data']['source']}",
              file=sys.stderr)
    if dry_run:
        return 0
    ensure_bucket(OUTPUT_BUCKET, OUTPUT_EVENT_TYPE)
    replace_events_for_day(OUTPUT_BUCKET, day, events)
    return 0


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--today", action="store_true")
    p.add_argument("--yesterday", action="store_true")
    p.add_argument("--date", help="YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    now = datetime.now(timezone.utc)
    if args.date:
        day = datetime.fromisoformat(args.date).replace(tzinfo=timezone.utc)
    elif args.yesterday:
        day = now - timedelta(days=1)
    else:
        day = now
    sys.exit(run_for_day(day, args.dry_run))


if __name__ == "__main__":
    main()
