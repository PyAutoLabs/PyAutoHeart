"""heart/checks/cli_noise.py — the libraries' CLI noise, read from main's CI (M7c).

M7a's pytest plugin (``heart/pytest_cli_noise.py``) writes
``test-results/cli_noise.json`` (schema ``cli_noise/1``) into every library's
``unit-timings-<py>`` artifact. This check reads those files out of the SAME
downloads ``unit_timings.sh`` already makes (main runs only, #382): no second
artifact listing, no second download.

Three modes, the unit_timings shape:

* **per-repo** (``--name/--group/--owner/--source``): the shell leg hands us
  one repo's artifacts listing plus its directory of extracted artifacts, and
  we write ``$HEART_STATE_DIR/cli_noise/<name>.<source>.json``. Deliberately
  NOT under ``per-repo/``: everything there is folded into the snapshot's
  ``repos`` and from there into ``board.json``'s ``fix_plan.evidence``, and a
  library's raw noise records are far too big for the published board.
* **aggregate** (``--aggregate``): fold every sidecar into the rollup at
  ``$HEART_STATE_DIR/cli_noise.json`` (schema ``cli_noise_rollup/1``).
* ``smoke`` legs (M7b, later): ``smoke_timings.sh`` calls the per-repo mode
  with ``--source smoke`` on its own downloads. A smoke artifact carries no
  ``cli_noise.json`` today, so that sidecar is written only when one does, and
  a workspace is never listed as missing.

Deliberate choices:

* **Heart re-keys every record.** The key the plugin wrote is never trusted:
  each record is re-keyed with Heart's CURRENT normaliser
  (``heart.cli_noise.noise_key``) from its raw example, under the repo name
  Heart polls. A normaliser fix (M7c's local-version and exponent nits) then
  merges yesterday's split keys at once, without waiting for every library to
  pick up a new plugin. Legs (Python versions) merge and counts sum.
* **Missing coverage never reads as "no noise".** A library whose newest main
  artifact predates M7a (no ``cli_noise.json``), whose listing or download
  failed, or that has no main artifact at all is listed in
  ``coverage.repos_missing`` with the reason. A plugin ``error`` is surfaced in
  ``coverage.errors``. A repo with zero records is in ``repos_read``, which is
  the one honest way to say "observed, and quiet".
* **Advisory.** The board block built from this (``dashboard._noise_block``)
  is not a Section: it never becomes a monitoring finding and readiness never
  reads it. M7d (Brain) consumes it.

Rollup schema (``cli_noise.json``)::

    {"schema": "cli_noise_rollup/1", "ts": "...",
     "repos": {"RepoA": {
         "legs": [{"source": "unit", "python": "3.12", "run_id": 7,
                   "run_url": "...", "head_sha": "abc", "head_branch": "main",
                   "at": "..."}],
         "total": 120, "distinct": 9, "first_party": 100, "third_party": 20,
         "keys": [{"key": "noise:RepoA:UserWarning:pkg.mod:msg <n>",
                   "warncls": "UserWarning", "module": "pkg.mod",
                   "msg": "msg <n>", "origin": "first_party",
                   "kind": "warning", "count": 60,
                   "by_leg": {"unit/3.12": 30, "unit/3.13": 30},
                   "raw_example": "msg 3", "first_nodeid": "tests/...",
                   "path": "..."}]}},          # path only for a <script>
     "coverage": {"repos_read": ["RepoA"],
                  "repos_missing": [{"repo": "RepoB", "reason": "..."}],
                  "legs_missing": [{"repo", "source", "python", "reason"}],
                  "errors": [{"repo", "source", "python", "error", "count"}]},
     "totals": {"repos": 1, "keys": 9, "count": 120,
                "first_party": 100, "third_party": 20}}
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

from heart import cli_noise as _cli_noise

HEART_HOME = Path(__file__).resolve().parents[2]
CONFIG_PATH = HEART_HOME / "config" / "repos.yaml"

SCHEMA = "cli_noise_rollup/1"
SIDECAR_SCHEMA = "cli_noise_sidecar/1"
LEG_SCHEMA = _cli_noise.SCHEMA
FILENAME = "cli_noise.json"
SIDECAR_DIRNAME = "cli_noise"
SOURCES = ("unit", "smoke")
# The group whose unit artifacts carry the plugin's file: the repos that MUST
# be covered, so one absent is listed, never silently dropped.
COVERED_GROUP = "libraries"

NO_FILE = "no cli_noise.json in the artifact (it predates the M7a recorder)"
NO_SIDECAR = "no unit-timings ingest ran for this repo"
NO_LEGS = "no main unit-timings artifact in the window"
MAX_REASON = 200
_RAW_MAX = 500  # the plugin's own RAW_MAX
# Keys per committed history line (timings/noise/<repo>.jsonl): the top N by
# count. The full set stays in state/cli_noise.json, never in git.
NOISE_HISTORY_TOP_N = 50


# --- one leg -----------------------------------------------------------------
def _as_count(value: Any) -> int:
    if isinstance(value, bool):
        return 1
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float):
        return max(int(value), 0)
    return 1


def _short(text: Any) -> str:
    return " ".join(str(text or "").split())[:MAX_REASON]


def read_leg(directory: Path | str | None) -> dict[str, Any]:
    """One extracted artifact → ``{found, records, error, errors, read_error}``.

    ``found`` is False when the artifact holds no ``cli_noise.json`` (an
    artifact older than M7a). ``read_error`` is set when one is there but can
    not be used (not JSON, not ``cli_noise/1``, no ``records`` list); then
    ``records`` is None, which is NOT the same as an empty list. ``error`` and
    ``errors`` are the plugin's own (its first error text, and how many).
    """
    out: dict[str, Any] = {"found": False, "records": None, "error": "",
                           "errors": 0, "read_error": ""}
    if not directory:
        return out
    paths = sorted(Path(directory).rglob(FILENAME))
    if not paths:
        return out
    out["found"] = True
    try:
        data = json.loads(paths[0].read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        out["read_error"] = f"{FILENAME} was not valid JSON"
        return out
    if not isinstance(data, dict):
        out["read_error"] = f"{FILENAME} was not an object"
        return out
    if data.get("error"):
        out["error"] = _short(data["error"])
        out["errors"] = _as_count(data.get("errors") if data.get("errors") is not None else 1)
    if str(data.get("schema") or "") != LEG_SCHEMA:
        out["read_error"] = f"not a {LEG_SCHEMA} dataset"
        return out
    records = data.get("records")
    if not isinstance(records, list):
        out["read_error"] = out["error"] or f"{FILENAME} carried no records"
        return out
    keep = ("warncls", "module", "msg", "raw_example", "count", "first_nodeid",
            "kind", "path")
    out["records"] = [{k: r[k] for k in keep if k in r}
                      for r in records if isinstance(r, dict)]
    out["python"] = str(data.get("python") or "")
    return out


# --- per-repo sidecar --------------------------------------------------------
def build_sidecar(name: str, group: str, owner: str, source: str,
                  legs: list[dict[str, Any]], ts: str, error: str = "",
                  notes: list[str] | None = None) -> dict[str, Any]:
    """One repo's noise sidecar from ``unit_timings.read_downloads`` legs.

    ``error`` is the listing failure: the sidecar then carries no legs, and
    the aggregate lists the repo as missing with that reason.
    """
    side: dict[str, Any] = {
        "schema": SIDECAR_SCHEMA, "name": name, "group": group, "owner": owner,
        "source": source, "ts": ts, "error": _short(error), "legs": [],
        "notes": [str(n) for n in (notes or []) if n],
    }
    if error:
        return side
    for leg in legs or []:
        if not isinstance(leg, dict):
            continue
        art = leg.get("artifact") if isinstance(leg.get("artifact"), dict) else {}
        run_id = art.get("run_id")
        out = {
            "python": str(art.get("python") or ""),
            "artifact": str(art.get("name") or ""),
            "run_id": run_id,
            "run_url": (f"https://github.com/{owner}/{name}/actions/runs/{run_id}"
                        if owner and name and run_id is not None else ""),
            "head_branch": str(art.get("head_branch") or ""),
            "head_sha": str(art.get("head_sha") or ""),
            "at": str(art.get("created_at") or ""),
            "error": _short(leg.get("error")),
            "found": False, "records": None,
            "plugin_error": "", "plugin_errors": 0,
        }
        if art.get("shards"):  # one part of a leg split over several machines
            out["shard"] = f"{art.get('shard')}of{art['shards']}"
        if not out["error"]:
            got = read_leg(leg.get("dir"))
            out["found"] = got["found"]
            out["records"] = got["records"]
            out["plugin_error"] = got["error"]
            out["plugin_errors"] = got["errors"]
            if not got["found"]:
                out["error"] = NO_FILE
            elif got["read_error"]:
                out["error"] = got["read_error"]
            out["python"] = out["python"] or str(got.get("python") or "")
        side["legs"].append(out)
    side["legs"].sort(key=lambda l: (l["python"], str(l["run_id"])))
    return side


# --- aggregate ---------------------------------------------------------------
def rekey(repo: str, record: dict[str, Any]) -> dict[str, Any]:
    """One plugin record under Heart's current key (the plugin's is ignored)."""
    warncls = str(record.get("warncls") or "Warning")
    module = str(record.get("module") or _cli_noise.SCRIPT)
    raw = record.get("raw_example")
    raw = raw if isinstance(raw, str) and raw.strip() else str(record.get("msg") or "")
    kind = str(record.get("kind") or ("log" if warncls.startswith("log.") else "warning"))
    out = {
        "key": _cli_noise.noise_key(repo, warncls, module, raw),
        "warncls": warncls, "module": module, "msg": _cli_noise.normalise(raw),
        "origin": _cli_noise.origin(module), "kind": kind,
        "count": _as_count(record.get("count")),
        "raw_example": raw.strip()[:_RAW_MAX],
        "first_nodeid": str(record.get("first_nodeid") or ""),
    }
    if record.get("path"):
        out["path"] = str(record["path"])
    return out


def _expected_repos(config_path: Path | str = CONFIG_PATH) -> list[str] | None:
    """The ``libraries`` group in config/repos.yaml, or None when unreadable."""
    try:
        import yaml

        cfg = yaml.safe_load(Path(config_path).read_text()) or {}
        entries = (cfg.get("repos") or {}).get(COVERED_GROUP) or []
        return sorted(str(e["name"]) for e in entries
                      if isinstance(e, dict) and e.get("name"))
    except Exception:
        return None


def aggregate(sidecars: list[dict[str, Any]], ts: str,
              expected: list[str] | None = None) -> dict[str, Any]:
    """Fold the sidecars into the ``cli_noise_rollup/1`` rollup.

    ``expected`` is the repos that must be covered (the libraries); one with
    no unit sidecar at all is listed in ``repos_missing``. A smoke-only repo
    is never "missing": smoke capture is optional until M7b.
    """
    repos: dict[str, dict[str, Any]] = {}
    read: set[str] = set()
    missing_reason: dict[str, str] = {}
    legs_missing: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_unit: set[str] = set()

    def _order(side: Any) -> tuple[str, str]:
        if not isinstance(side, dict):
            return ("", "")
        return (str(side.get("name") or ""), str(side.get("source") or ""))

    for side in sorted((s for s in sidecars or [] if isinstance(s, dict)), key=_order):
        repo = str(side.get("name") or "")
        source = str(side.get("source") or "unit")
        if not repo:
            continue
        if source == "unit":
            seen_unit.add(repo)
        if side.get("error"):
            if source == "unit":
                missing_reason.setdefault(repo, f"artifacts listing failed: {side['error']}")
            continue
        legs = [l for l in side.get("legs") or [] if isinstance(l, dict)]
        if not legs and source == "unit":
            notes = "; ".join(str(n) for n in side.get("notes") or [] if n)
            missing_reason.setdefault(repo, NO_LEGS + (f" ({notes})" if notes else ""))
            continue
        reasons: list[str] = []
        for leg in legs:
            python = str(leg.get("python") or "")
            label = f"{source}/{python or '?'}"
            if leg.get("plugin_error"):
                errors.append({"repo": repo, "source": source, "python": python,
                               "error": _short(leg["plugin_error"]),
                               "count": _as_count(leg.get("plugin_errors") or 1)})
            records = leg.get("records")
            if leg.get("error") or not isinstance(records, list):
                reason = _short(leg.get("error")) or NO_FILE
                if source == "unit" or leg.get("found"):
                    legs_missing.append({"repo": repo, "source": source,
                                         "python": python, "reason": reason})
                reasons.append(f"{label}: {reason}")
                continue
            read.add(repo)
            entry = repos.setdefault(repo, {"legs": [], "keys": {}})
            entry["legs"].append({
                "source": source, "python": python, "run_id": leg.get("run_id"),
                "run_url": str(leg.get("run_url") or ""),
                "head_sha": str(leg.get("head_sha") or ""),
                "head_branch": str(leg.get("head_branch") or ""),
                "at": str(leg.get("at") or ""),
                **({"shard": leg["shard"]} if leg.get("shard") else {}),
            })
            for record in records:
                if not isinstance(record, dict):
                    continue
                row = rekey(repo, record)
                have = entry["keys"].get(row["key"])
                if have is None:
                    row["by_leg"] = {label: row["count"]}
                    entry["keys"][row["key"]] = row
                else:
                    have["count"] += row["count"]
                    have["by_leg"][label] = have["by_leg"].get(label, 0) + row["count"]
        if reasons and repo not in read and source == "unit":
            missing_reason.setdefault(repo, "; ".join(reasons))

    for repo in expected or []:
        if repo not in seen_unit:
            missing_reason.setdefault(repo, NO_SIDECAR)

    out_repos: dict[str, Any] = {}
    totals = {"repos": 0, "keys": 0, "count": 0, "first_party": 0, "third_party": 0}
    for repo in sorted(repos):
        entry = repos[repo]
        keys = sorted(entry["keys"].values(), key=lambda r: (-r["count"], r["key"]))
        first = sum(r["count"] for r in keys if r["origin"] == "first_party")
        third = sum(r["count"] for r in keys if r["origin"] != "first_party")
        out_repos[repo] = {
            "legs": sorted(entry["legs"], key=lambda l: (l["source"], l["python"])),
            "total": first + third, "distinct": len(keys),
            "first_party": first, "third_party": third, "keys": keys,
        }
        totals["repos"] += 1
        totals["keys"] += len(keys)
        totals["count"] += first + third
        totals["first_party"] += first
        totals["third_party"] += third
    return {
        "schema": SCHEMA,
        "ts": ts,
        "repos": out_repos,
        "coverage": {
            "repos_read": sorted(read),
            "repos_missing": [{"repo": r, "reason": missing_reason[r]}
                              for r in sorted(missing_reason) if r not in read],
            "legs_missing": sorted(legs_missing, key=lambda l: (
                l["repo"], l["source"], l["python"])),
            "errors": errors,
        },
        "totals": totals,
    }


def history_line(repo: str, entry: dict[str, Any], today: str) -> dict[str, Any] | None:
    """One ``timings/noise/<repo>.jsonl`` line: this run's top ``{key: count}``.

    Only the ``NOISE_HISTORY_TOP_N`` keys with the highest counts are kept
    (ties broken by key), with ``totals`` (``keys``, ``records``,
    ``first_party``, ``third_party``) over ALL keys and ``omitted``, the
    number of keys left out. This file is committed forever; the full per-key
    detail lives in ``state/cli_noise.json`` and the board block, not in git.

    Identity is the sorted run ids of the legs read, so the same run re-read
    on a quiet day is not a second observation (``heart.timings.append_noise``
    also skips a line whose content matches the previous one). ``head_sha``
    and ``run_url`` are the newest leg's. A repo with no leg read gives no
    line: an absence of data is not an observation of zero noise.
    """
    legs = [l for l in (entry or {}).get("legs") or [] if isinstance(l, dict)]
    run_ids = sorted({str(l.get("run_id")) for l in legs if l.get("run_id") is not None})
    if not repo or not run_ids:
        return None
    newest = max(legs, key=lambda l: (str(l.get("at") or ""), str(l.get("run_id"))))
    rows = [r for r in entry.get("keys") or [] if isinstance(r, dict) and r.get("key")]
    counts: dict[str, int] = {}
    first = third = 0
    for r in rows:
        n = int(r.get("count") or 0)
        counts[str(r["key"])] = counts.get(str(r["key"]), 0) + n
        if r.get("origin") == "first_party":
            first += n
        else:
            third += n
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:NOISE_HISTORY_TOP_N]
    return {
        "date": today,
        "at": str(newest.get("at") or ""),
        "run_ids": run_ids,
        "run_url": str(newest.get("run_url") or ""),
        "head_sha": str(newest.get("head_sha") or ""),
        "head_branch": str(newest.get("head_branch") or ""),
        # With the shard, so that a read of some parts is not taken for all of them.
        "legs": sorted(f"{l.get('source') or 'unit'}/{l.get('python') or '?'}"
                       + (f"-{l['shard']}" if l.get("shard") else "") for l in legs),
        "keys": {k: v for k, v in sorted(top)},
        "totals": {"keys": len(counts), "records": first + third,
                   "first_party": first, "third_party": third},
        "omitted": len(counts) - len(top),
    }


# --- I/O ---------------------------------------------------------------------
def sidecar_dir() -> Path:
    from heart import state

    return state.HEART_STATE_DIR / SIDECAR_DIRNAME


def read_sidecars(directory: Path | str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    root = Path(directory)
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def summary_line(rollup: dict[str, Any]) -> str:
    totals = rollup.get("totals") or {}
    cov = rollup.get("coverage") or {}
    return (f"cli_noise: {totals.get('keys', 0)} keys, {totals.get('count', 0)} "
            f"records across {len(cov.get('repos_read') or [])} repos read; "
            f"{len(cov.get('repos_missing') or [])} missing, "
            f"{len(cov.get('errors') or [])} plugin errors")


def _write(path: Path, payload: dict[str, Any]) -> None:
    from heart import state

    state.atomic_write_json(path, payload)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heart.checks.cli_noise")
    ap.add_argument("--aggregate", action="store_true")
    ap.add_argument("--name", default="")
    ap.add_argument("--group", default="")
    ap.add_argument("--owner", default="")
    ap.add_argument("--source", default="unit", choices=SOURCES)
    ap.add_argument("--ts", default="")
    ap.add_argument("--listing", default="")
    ap.add_argument("--downloads", default="")
    ap.add_argument("--fetch-error", default="")
    ap.add_argument("--sidecar-dir", default="",
                    help="default: $HEART_STATE_DIR/cli_noise")
    ap.add_argument("--out", default="",
                    help="aggregate: the rollup path (default: "
                         "$HEART_STATE_DIR/cli_noise.json)")
    ns = ap.parse_args(argv)
    ts = ns.ts or datetime.datetime.now(datetime.timezone.utc).isoformat()
    directory = Path(ns.sidecar_dir) if ns.sidecar_dir else sidecar_dir()

    if ns.aggregate:
        from heart import state

        rollup = aggregate(read_sidecars(directory), ts, expected=_expected_repos())
        out = Path(ns.out) if ns.out else state.HEART_STATE_DIR / "cli_noise.json"
        _write(out, rollup)
        print(summary_line(rollup))
        return 0

    if not ns.name:
        ap.error("--name is required outside --aggregate mode")
    # The selector and the download pairing are unit_timings' and
    # smoke_timings', reused: one rule for which artifact is main's.
    if ns.source == "unit":
        from heart.checks.unit_timings import branch_notes, select_artifacts
    else:  # their defaults are the smoke-timings pattern, main only
        from heart.checks.smoke_timings import branch_notes, select_artifacts
    from heart.checks.unit_timings import read_downloads

    error = ns.fetch_error
    legs: list[dict[str, Any]] = []
    notes: list[str] = []
    if not error:
        try:
            listing = json.loads(Path(ns.listing).read_text())
        except (OSError, ValueError):
            error = "artifacts listing was not valid JSON"
        else:
            legs = read_downloads(select_artifacts(listing), ns.downloads or None)
            notes = branch_notes(listing)
    side = build_sidecar(ns.name, ns.group, ns.owner, ns.source, legs, ts,
                         error=error, notes=notes)
    path = directory / f"{ns.name}.{ns.source}.json"
    if ns.source == "smoke" and not any(l.get("found") for l in side["legs"]):
        # No smoke artifact carries the file (every one, until M7b): nothing
        # to say, and a stale sidecar from an earlier tick must not speak.
        try:
            path.unlink()
        except OSError:
            pass
        return 0
    _write(path, side)
    return 0


if __name__ == "__main__":
    sys.exit(main())
