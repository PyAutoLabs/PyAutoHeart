"""heart/checks/no_run_retime.py — re-time the parked SLOW scripts (slice M2).

A ``# SLOW`` marker in a workspace's ``config/build/no_run.yaml`` is a claim
with a timestamp, and nothing ever re-checks it: a script parked in July as
"times out at the 300s cap" stays parked after the library got faster. This
module is the weekly re-check's logic. ``.github/workflows/no-run-retime.yml``
runs it in the cloud (one Python leg, never on the laptop); the daily census
(``no_run_census``) joins its results back onto the rows.

Three pieces, all pure except the small CLI shell at the bottom:

``plan``
    Which census rows to re-run. A SLOW row is eligible unless its reason says
    it is RAL-sized — a kill (OOM, SIGKILL, killed, exit 137/143), the release
    cap or mode, a run of 1800 s or more (30 min or more), or an hours-long run.
    These are PyAutoBrain's ``needs_ral_reason`` words plus one deliberate
    addition: exit 143 (SIGTERM, a runner shutdown) counts as a kill here,
    which Brain's rule does not. That is the conservative side — it can only
    skip more rows, never re-time a RAL-sized one. One unattended 300 s run
    cannot say anything about such a script, so re-running it would burn CI
    minutes and publish a timeout that reads like news. The census uses
    the same rule (:func:`skip_reason`) to mark such a row
    ``retime: "skipped (<why>)"``, so it never looks unmeasured by accident.
    An entry that does not name one script (no ``/``, a glob, a notebook, a
    directory) is skipped too, with ``unresolvable entry`` as the why.

``list``
    The resolved script paths of one workspace's eligible rows, relative to its
    ``scripts/`` directory, written as a PyAutoHands ``--list`` file. Run in
    the workflow after the checkout, so a script that no longer exists is
    dropped with a note rather than recorded as a failed run. An entry whose
    substring matches more than one script on disk is dropped too: a pass of
    one script must never vouch for siblings the run did not measure. Both
    kinds of drop are written to ``retime_skips.json`` (schema
    ``no_run_retime_skips/1``) beside the dataset, so the census can mark the
    row ``retime: "skipped (entry matches N scripts)"``.

``select`` / :func:`read_measurements` / :func:`join_rows`
    The census side. ``select`` reuses ``smoke_timings.select_artifacts``
    (main-only, newest per name, forks skipped; #382) on the
    ``no-run-retime-<workspace>`` artifact names. :func:`read_measurements`
    reads the ``smoke_timings/1`` dataset inside, and :func:`join_rows`
    attaches the result to the matching SLOW rows by the same substring rule
    PyAutoHands' ``should_skip`` uses.

Fields a joined row gains (only within :data:`FRESH_DAYS` of the census run)::

    cap_s        the cap the runner actually applied (data, from the dataset;
                 300 unless a profile override says otherwise) — never the
                 1800 s release cap a reason may mention
    seconds      the runner's own measurement (the time at the kill, for a
                 timeout)
    passed       True only for status "passed"; a timeout or an error is
                 passed: false, never a job failure
    status       the runner's status: "passed", "timeout" (killed at the cap)
                 or "failed" (an error before the cap) — so "still slow" and
                 "broken" are told apart
    exit_code    the script's exit code (null for a timeout: the process group
                 was killed)
    measured_at  when the measurement was uploaded (the artifact's created_at,
                 UTC)
    env_profile  the env profile the runner used (e.g. "profile_smoke.yaml")
    run_url      the no-run-retime workflow run that measured it

A row the rule excludes gains ``retime: "skipped (<why>)"`` instead.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

from heart.checks.smoke_timings import (
    TIMINGS_FILENAME,
    parse_timings,
    select_artifacts,
)

# The cap the weekly run applies (BUILD_SCRIPT_TIMEOUT in the workflow): the
# smoke cap. Used only when a dataset row carries no cap of its own.
RETIME_CAP_S = 300.0

# A measurement older than this is not attached: a two-week-old pass says
# nothing about today's library.
FRESH_DAYS = 14

ARTIFACT_PREFIX = "no-run-retime-"
SKIPS_FILENAME = "retime_skips.json"
SKIPS_SCHEMA = "no_run_retime_skips/1"
# The fields a joined measurement puts on a census row.
JOIN_FIELDS = ("cap_s", "seconds", "passed", "status", "exit_code", "measured_at",
               "env_profile", "run_url")
# Group 1 is the workspace, the "leg" select_artifacts keys on.
ARTIFACT_RE = re.compile(r"^no-run-retime-(.+)$")

SLOW = "SLOW"

# --- the exclusion rule (PyAutoBrain's needs_ral_reason words, plus exit 143) ---
KILL_RX = re.compile(
    r"\bOOM\b|SIGKILL|\bkilled\b|\bexit(?:s|ed)?(?:\s+code)?\s*(?:137|143)\b", re.I)
RELEASE_RX = re.compile(r"\brelease[\s-]+(?:cap|mode)\b|\bmode\s*=\s*release\b", re.I)
HOURS_RX = re.compile(r"(?<![\w.])\d+(?:\.\d+)?\s*(?:h|hrs?|hours?)\b", re.I)
SECONDS_RX = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)\b", re.I)
MINUTES_RX = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:m|mins?|minutes?)\b", re.I)
BARE_RX = re.compile(r"\b(?:timeout|cap)\s*(?:of|=|:)?\s*(\d+(?:\.\d+)?)(?![\w.])", re.I)
RAL_SECONDS = 1800
RAL_MINUTES = 30

UNRESOLVABLE = "unresolvable entry"


def skip_reason(reason: str) -> str:
    """Why a SLOW reason is RAL-sized (so not re-timed), or ``""``.

    A plain "times out at the 300s cap" is the smoke cap: re-timeable."""
    text = reason or ""
    m = KILL_RX.search(text)
    if m:
        return f"killed: {m.group(0)}"
    m = RELEASE_RX.search(text)
    if m:
        return f"release cap: {m.group(0)}"
    m = HOURS_RX.search(text)
    if m:
        return f"hours-long: {m.group(0).strip()}"
    mins = [float(x) for x in MINUTES_RX.findall(text)]
    if mins and max(mins) >= RAL_MINUTES:
        return f"a run of {max(mins):g} min"
    secs = [float(x) for x in SECONDS_RX.findall(text)]
    secs += [float(x) for x in BARE_RX.findall(text)]
    if secs and max(secs) >= RAL_SECONDS:
        return f"a run or cap of {max(secs):g} s"
    return ""


def resolve_script(entry: str) -> str | None:
    """The one script a no_run entry names, relative to ``scripts/``, or None.

    ``misc/a/b`` -> ``misc/a/b.py``; ``scripts/x/y.py`` -> ``x/y.py``. No ``/``
    (a stem match anywhere), a glob, a notebook or a directory names no single
    script, so it cannot be re-run alone."""
    entry = (entry or "").strip()
    if not entry or "/" not in entry or entry.endswith("/"):
        return None
    if any(ch in entry for ch in "*?[]") or entry.endswith(".ipynb"):
        return None
    if entry.startswith("scripts/"):
        entry = entry[len("scripts/"):]
    return entry if entry.endswith(".py") else entry + ".py"


def row_skip(row: dict[str, Any]) -> str:
    """Why a SLOW census row is not re-timed, or ``""`` (it is eligible)."""
    why = skip_reason(str(row.get("reason") or ""))
    if why:
        return why
    if resolve_script(str(row.get("entry") or "")) is None:
        return UNRESOLVABLE
    return ""


def plan(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The workflow matrix: one include per workspace with eligible rows.

    ``{"include": [{"workspace", "scripts": [path, ...], "entries": [...]}],
    "skipped": [...]}``;
    ``skipped`` lists every SLOW row left out, with its why."""
    by_ws: dict[str, list[str]] = {}
    entries_ws: dict[str, list[str]] = {}
    skipped: list[dict[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("marker") != SLOW:
            continue
        repo = str(row.get("repo") or "")
        if not repo:
            continue
        why = row_skip(row)
        if why:
            skipped.append({"repo": repo, "entry": str(row.get("entry") or ""),
                            "why": why})
            continue
        script = resolve_script(str(row.get("entry")))
        scripts = by_ws.setdefault(repo, [])
        if script not in scripts:
            scripts.append(script)
        entries_ws.setdefault(repo, []).append(str(row.get("entry")))
    return {
        "include": [{"workspace": ws, "scripts": sorted(by_ws[ws]),
                     "entries": sorted(set(entries_ws[ws]))}
                    for ws in sorted(by_ws)],
        "skipped": skipped,
    }


def list_entries(entries: list[str], scripts_root: Path | str
                 ) -> tuple[list[str], list[dict[str, str]]]:
    """(scripts to run, skips) for one workspace's eligible entries.

    A skip is ``{"entry", "why"}``: the resolved script is not on disk, or the
    entry's substring (``should_skip``'s rule, over ``scripts/<path>``) matches
    more than one script, so a pass could not say which one it vouches for."""
    root = Path(scripts_root)
    on_disk = sorted("scripts/" + p.relative_to(root).as_posix()
                     for p in root.rglob("*.py")) if root.is_dir() else []
    present: list[str] = []
    skips: list[dict[str, str]] = []
    for entry in entries or []:
        script = resolve_script(entry)
        if script is None:
            skips.append({"entry": entry, "why": UNRESOLVABLE})
            continue
        n = sum(1 for path in on_disk if _matches(entry, path))
        if n > 1:
            skips.append({"entry": entry, "why": f"entry matches {n} scripts"})
        elif not (root / script).is_file():
            skips.append({"entry": entry, "why": "script not on disk"})
        elif script not in present:
            present.append(script)
    return present, skips


# --- the census side ----------------------------------------------------------
def _parse_ts(text: str) -> datetime.datetime | None:
    if not text:
        return None
    try:
        ts = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=datetime.timezone.utc)


def read_measurements(listing: Any, downloads: Path | str, repo_slug: str,
                      workspace: str) -> list[dict[str, Any]]:
    """The newest main ``no-run-retime-<workspace>`` measurements.

    ``downloads/<artifact id>/`` holds the extracted artifact (the shell leg's
    layout, as in ``smoke_timings``). Every row is one script the runner
    actually started (a never-ran row has no seconds and is dropped)."""
    out: list[dict[str, Any]] = []
    for art in select_artifacts(listing, ARTIFACT_RE):
        if art["python"] != workspace:   # group 1 of ARTIFACT_RE is the workspace
            continue
        art_dir = Path(downloads) / str(art["id"])
        for path in sorted(art_dir.rglob(TIMINGS_FILENAME)) if art_dir.is_dir() else []:
            try:
                data, _err = parse_timings(path.read_text())
            except OSError:
                continue
            if not data:
                continue
            run_id = art.get("run_id")
            run_url = (f"https://github.com/{repo_slug}/actions/runs/{run_id}"
                       if repo_slug and run_id else "")
            for e in data["entries"]:
                if e["seconds"] is None:
                    continue
                out.append({
                    "path": e["entry"],
                    "cap_s": e["cap_s"] if e["cap_s"] is not None else RETIME_CAP_S,
                    "seconds": e["seconds"],
                    "passed": e["status"] == "passed",
                    # "timeout" (killed at the cap) vs "failed" (an error
                    # before it): the row must tell "still slow" from broken.
                    "status": e["status"] or "unknown",
                    "exit_code": e["exit_code"],
                    "measured_at": art.get("created_at") or data.get("ts") or "",
                    "env_profile": data.get("env_profile") or "unknown",
                    "run_url": run_url,
                })
    return out


def read_skips(listing: Any, downloads: Path | str, workspace: str
               ) -> list[dict[str, str]]:
    """The ``retime_skips.json`` drops of the newest main artifact, each with
    the artifact's ``measured_at`` so the 14-day rule applies to them too."""
    out: list[dict[str, str]] = []
    for art in select_artifacts(listing, ARTIFACT_RE):
        if art["python"] != workspace:
            continue
        art_dir = Path(downloads) / str(art["id"])
        for path in sorted(art_dir.rglob(SKIPS_FILENAME)) if art_dir.is_dir() else []:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("schema") != SKIPS_SCHEMA:
                continue
            for item in data.get("skips") or []:
                if isinstance(item, dict) and item.get("entry") and item.get("why"):
                    out.append({"entry": str(item["entry"]), "why": str(item["why"]),
                                "measured_at": str(art.get("created_at") or "")})
    return out


def _matches(entry: str, path: str) -> bool:
    """PyAutoHands' ``should_skip`` rule: a ``/`` entry is a substring of the
    path, a bare entry is the file's stem."""
    if "/" in entry:
        return entry in path
    return Path(path).stem == entry


def join_rows(rows: list[dict[str, Any]], measurements: list[dict[str, Any]],
              now: datetime.datetime | None = None,
              skips: list[dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """Attach fresh measurements to SLOW rows; mark the excluded ones.

    ``skips`` are the run's own drops (``read_skips``): such a row is marked
    ``retime: "skipped (<why>)"`` and gets no measurement, even if a sibling
    script's result would match its substring.

    Returns new row dicts (inputs untouched). A row with an attached retime is
    ``measured: True`` — the data says so, not a regex over the reason."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    horizon = now - datetime.timedelta(days=FRESH_DAYS)
    def _fresh(items):
        return [m for m in items or []
                if (ts := _parse_ts(str(m.get("measured_at") or ""))) and ts >= horizon]

    fresh = _fresh(measurements)
    run_skips = {s["entry"]: s["why"] for s in _fresh(skips)}
    out: list[dict[str, Any]] = []
    for row in rows or []:
        row = dict(row)
        if row.get("marker") == SLOW:
            why = row_skip(row) or run_skips.get(str(row.get("entry") or ""), "")
            if why:
                row["retime"] = f"skipped ({why})"
            else:
                entry = str(row.get("entry") or "")
                want = resolve_script(entry)
                hits = [m for m in fresh if _matches(entry, m["path"])]
                # The script the run was asked for wins over a looser substring
                # hit; among equals, the newest measurement.
                exact = [m for m in hits
                         if m["path"] == want or m["path"].endswith("/" + str(want))]
                pick = max(exact or hits, key=lambda m: str(m.get("measured_at")),
                           default=None)
                if pick is not None:
                    for key in JOIN_FIELDS:
                        row[key] = pick.get(key)
                    row["measured"] = True
        out.append(row)
    return out


# --- CLI ----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heart.checks.no_run_retime")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="census rollup -> workflow matrix")
    p.add_argument("--census", required=True, help="no_run_census.json rollup")

    lp = sub.add_parser("list", help="write one workspace's --list file")
    lp.add_argument("--entries-json", required=True,
                    help="JSON list of the workspace's eligible no_run entries")
    lp.add_argument("--scripts-root", required=True)
    lp.add_argument("--out", required=True)
    lp.add_argument("--skips-out", default="",
                    help=f"where to write {SKIPS_FILENAME} (rides the artifact)")

    sub.add_parser("select", help="artifact listing (stdin) -> 'id name' lines")
    ns = ap.parse_args(argv)

    if ns.cmd == "plan":
        try:
            rollup = json.loads(Path(ns.census).read_text())
        except (OSError, ValueError) as exc:
            print(f"census unreadable: {exc}", file=sys.stderr)
            rollup = {}
        result = plan((rollup or {}).get("rows") or [])
        for s in result["skipped"]:
            print(f"skip {s['repo']} {s['entry']}: {s['why']}", file=sys.stderr)
        matrix = {"include": result["include"]}
        print("matrix=" + json.dumps(matrix, separators=(",", ":")))
        print("any=" + ("true" if result["include"] else "false"))
        return 0

    if ns.cmd == "list":
        entries = json.loads(ns.entries_json)
        present, skips = list_entries(entries, ns.scripts_root)
        for s in skips:
            print(f"::warning::no-run retime: {s['entry']} not re-timed ({s['why']})")
        Path(ns.out).write_text("".join(f"{s}\n" for s in present))
        if ns.skips_out:
            Path(ns.skips_out).parent.mkdir(parents=True, exist_ok=True)
            Path(ns.skips_out).write_text(json.dumps(
                {"schema": SKIPS_SCHEMA, "skips": skips}, indent=2))
        print(f"{len(present)} script(s) to re-time")
        return 0

    # select
    try:
        listing = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        listing = {}
    for art in select_artifacts(listing, ARTIFACT_RE):
        print(f"{art['id']} {art['name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
