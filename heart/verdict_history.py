"""heart/verdict_history.py — when the published verdict changed, and why.

The verdict is recomputed on every run and only the newest one is published, so
"how long has this been RED?" had no answer. This module keeps the answer in a
small committed log beside the timing record, under the same rules as
``heart/timings.py``: lines are only ever added, a damaged line costs that line
and not the file, and ``heart-health.yml`` is the only writer.

``timings/verdicts.jsonl``, one line per recorded reading::

    {"ts": "2026-12-22T05:03:00+00:00", "kind": "transition",
     "verdict": "red", "score": 60,
     "red": [{"id": "validation_failed:integrate",
              "text": "release validation FAILED (stage integrate)",
              "run_url": "https://ci.invalid/runs/7",
              "failure_signature": "0f3a..."}],
     "yellow": ["open_pr:RepoA"], "stale": ["token_push_unknown"],
     "unobserved": ["token_push_refused", "ws_ci:RepoB:Smoke Tests"],
     "pending": ["ws_ci:RepoB:Smoke Tests"]}

``unobserved`` is what Heart could not judge in that reading: a run in progress,
a failed query, a missing report. An entry also covers every id that extends it
(``token_push_refused`` covers ``token_push_refused:bot``). ``pending`` is the
REDs that were last seen RED and that this reading could not judge. They are
neither still failing nor fixed, as far as anyone knows.

A reading is recorded when it differs from the last line in its verdict, its set
of RED ids, a RED's evidence (``run_url`` or ``failure_signature``) or its
pending set: that is a ``transition``. A reading that differs in none of them is
recorded only when it is the first of its UTC day, as ``daily``. The first line
of the log is a ``transition``, because there was nothing to compare it with. A
change in the yellow, stale or unobserved ids alone is not a transition.

How to read it:

* ``ts`` is the snapshot's own time, when the evidence was gathered. It is not
  the time the line was written.
* **A gap means unobserved, not healthy.** Every day the job runs leaves at
  least one line, so a missing day means no reading was published: the job did
  not run, or its commit was refused. The verdict in between is unknown.
* **A RED is over only at a line where its id is in none of ``red``,
  ``pending`` and ``unobserved``.** Leaving ``red`` is not enough: a rerun in
  progress takes it off that list too.
* An id can also end because the failure changed: ``validation_failed:install``
  becomes ``validation_failed:install,integrate`` when a second stage fails.
* This is what the **cloud job** saw. It has no working tree, so reasons only a
  dev box can observe (a library on a branch, with uncommitted changes, or
  behind origin) never appear as RED here; they are always unobserved.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from heart.timings import TIMINGS_DIR, _dump

VERDICTS_FILE = TIMINGS_DIR / "verdicts.jsonl"

TRANSITION = "transition"
DAILY = "daily"


# --- reading -----------------------------------------------------------------
def _utc(ts: Any) -> datetime.datetime | None:
    try:
        t = datetime.datetime.fromisoformat(str(ts))
        return (t.replace(tzinfo=datetime.timezone.utc) if t.tzinfo is None
                else t.astimezone(datetime.timezone.utc))
    except (ValueError, OverflowError):  # overflow: year 1 or 9999 with an offset
        return None


def _in_future(t: datetime.datetime) -> bool:
    """Over a day ahead of the clock: a wrong stamp, not an observation."""
    return t - datetime.datetime.now(datetime.timezone.utc) > datetime.timedelta(days=1)


def _parse(line: bytes) -> dict[str, Any] | None:
    """One log line, or None when it is not a complete, possible row."""
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):  # ValueError includes undecodable bytes
        return None
    if not isinstance(row, dict) or not row.get("verdict"):
        return None
    ts = _utc(row.get("ts"))
    if ts is None or _in_future(ts):
        return None
    red = row.get("red")
    if not isinstance(red, list) or not all(isinstance(r, dict) and r.get("id") for r in red):
        return None
    # Without these two lists an unjudged RED would read as a fixed one.
    for name in ("unobserved", "pending"):
        ids = row.get(name)
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return None
    return row


def read(path: Path | str = VERDICTS_FILE) -> list[dict[str, Any] | None]:
    """The log, oldest first, with ``None`` where a line is damaged.

    The hole is kept because it matters: a RED run that spans one may have been
    broken there (see ``first_seen``). A missing or unreadable file is ``[]``.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    return [_parse(line) for line in data.splitlines() if line.strip()]


def _last(rows: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    return next((row for row in reversed(rows) if row is not None), None)


def _red_evidence(row: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {str(r["id"]): (str(r.get("run_url") or ""), str(r.get("failure_signature") or ""))
            for r in row["red"]}


def covers(entry: str, reason_id: str) -> bool:
    """Does this ``unobserved`` entry include that reason id? Itself, an id with
    a longer subject, or one with a collision suffix (``~``)."""
    return reason_id == entry or reason_id.startswith((entry + ":", entry + "~"))


def _unjudged(row: dict[str, Any], reason_id: str) -> bool:
    return (reason_id in row["pending"]
            or any(covers(entry, reason_id) for entry in row["unobserved"]))


def _days_apart(earlier: Any, later: Any) -> int:
    a, b = _utc(earlier), _utc(later)
    return (b.date() - a.date()).days if a and b else 2  # unknown: not adjacent


def first_seen(
    rows: list[dict[str, Any] | None], reason_id: str, now: Any = None
) -> dict[str, Any]:
    """When this RED's current run in the log began, given that it is RED at
    ``now`` (default: the newest line's time).

    ``{"first_seen": ts, "first_seen_exact": bool}``. Going back from the newest
    line, the run ends only at a line that shows the id healthy: not RED and not
    unjudged. A line that could not judge it, a damaged line and a day with no
    line do not end the run, because none of them shows a recovery.

    ``first_seen_exact`` is True only when the start and everything since are
    known: the line just before the start shows the id healthy on the same or
    the previous UTC day, and from there to ``now`` there is no unjudged line,
    no damaged line and no whole day without one. It is exact to the recorded
    lines: the failure began after the line before, at most a UTC day earlier,
    and an unjudged reading while nothing was RED may not have left a line.
    ``first_seen`` is ``""`` when
    the current run is not in the log (a dev-box-only reason, or a reading that
    was never recorded).
    """
    start = ""
    exact = True
    later = now
    for row in reversed(rows):
        if row is None:
            exact = False
            continue
        if later is not None and _days_apart(row["ts"], later) > 1:
            exact = False
        later = row["ts"]
        if reason_id in _red_evidence(row):
            start = str(row["ts"])
        elif _unjudged(row, reason_id):
            exact = False
        else:
            break
    else:
        exact = False  # already RED on the first line
    return {"first_seen": start, "first_seen_exact": bool(start) and exact}


def with_first_seen(
    details: list[Any], rows: list[dict[str, Any] | None], now: Any = None
) -> list[Any]:
    """``reasons_detail`` with ``first_seen`` added to each RED. The log keeps no
    evidence for yellow and stale reasons, so they are returned as they came, as
    is anything that is not a record."""
    return [{**d, **first_seen(rows, str(d.get("id")), now)}
            if isinstance(d, dict) and d.get("severity") == "red" else d for d in details]


# --- writing -----------------------------------------------------------------
def next_row(
    rows: list[dict[str, Any] | None], verdict: dict[str, Any]
) -> dict[str, Any] | None:
    """The line this verdict adds to the log, or None when it adds nothing.

    Raises ``ValueError`` for a verdict that cannot be placed in the log: no
    possible time, no reason ids, or older than the last line."""
    now = _utc(verdict.get("ts"))
    details, unobserved = verdict.get("reasons_detail"), verdict.get("unobserved")
    if (now is None or not verdict.get("verdict")
            or not isinstance(details, list) or not isinstance(unobserved, list)):
        raise ValueError("the verdict has no time, no colour or no reason ids")
    if _in_future(now):
        raise ValueError(f"the verdict is dated in the future ({verdict['ts']})")

    def tier(severity: str) -> list[dict[str, Any]]:
        return sorted((d for d in details if d["severity"] == severity), key=lambda d: d["id"])

    row = {
        "ts": str(verdict["ts"]),
        "kind": TRANSITION,
        "verdict": verdict["verdict"],
        "score": verdict.get("score"),
        "red": [{k: d.get(k) or "" for k in ("id", "text", "run_url", "failure_signature")}
                for d in tier("red")],
        "yellow": [d["id"] for d in tier("yellow")],
        "stale": [d["id"] for d in tier("stale")],
        "unobserved": sorted(unobserved),
        "pending": [],
    }
    last = _last(rows)
    if last is None:
        return row
    row["pending"] = sorted(
        rid for rid in {*_red_evidence(last), *last["pending"]} - set(_red_evidence(row))
        if any(covers(entry, rid) for entry in unobserved))
    then = _utc(last["ts"])
    if now == then:
        return None
    if now < then:
        raise ValueError(f"the verdict ({verdict['ts']}) is older than the last line ({last['ts']})")
    if (row["verdict"] != last["verdict"] or _red_evidence(row) != _red_evidence(last)
            or row["pending"] != sorted(last["pending"])):
        return row
    return {**row, "kind": DAILY} if now.date() != then.date() else None


def append(verdict: dict[str, Any], path: Path | str = VERDICTS_FILE) -> dict[str, Any] | None:
    """Record ``verdict`` if it adds anything; returns the line, or None.

    The file is replaced in one step with its old bytes, unchanged, plus the new
    line, so a killed job leaves either the old log or the new one. A last line
    cut short by an earlier crash is closed off first, so it cannot swallow the
    new one. An unreadable file raises: it must not be replaced by a new log."""
    p = Path(path)
    try:
        old = p.read_bytes()
    except FileNotFoundError:
        old = b""
    row = next_row([_parse(line) for line in old.splitlines() if line.strip()], verdict)
    if row is None:
        return None
    if old and not old.endswith(b"\n"):
        old += b"\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    # Removed on any failure: the job commits everything in this directory.
    fd, tmp = tempfile.mkstemp(prefix=".verdicts.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(old + _dump(row).encode("utf-8") + b"\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heart.verdict_history")
    sub = ap.add_subparsers(dest="command", required=True)
    ap_append = sub.add_parser("append", help="record the persisted verdict, if it adds anything")
    ap_append.add_argument("--file", default=str(VERDICTS_FILE), help="the log (default: %(default)s)")
    ns = ap.parse_args(argv)

    from heart import readiness, state

    try:
        verdict = json.loads(readiness.RELEASE_READY_FILE.read_text())
        # compute() stamps a snapshot that has no time with the current one, and
        # a failed readiness run leaves an older verdict behind. Neither is an
        # observation of this snapshot.
        observed = (state.load() or {}).get("ts")
        if not observed or verdict.get("ts") != observed:
            raise ValueError("the persisted verdict is not this snapshot's")
        row = append(verdict, ns.file)
    except Exception as exc:  # noqa: BLE001 — reported, and the exit code says so
        print(f"verdict history: NOT recorded — {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if row is None:
        print(f"verdict history: no change ({verdict['verdict']})")
    else:
        print(f"verdict history: +1 {row['kind']} ({row['verdict']}, {len(row['red'])} red)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
