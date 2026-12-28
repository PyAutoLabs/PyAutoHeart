"""heart/checks/smoke_timings.py — per-script CI timings (the fine-grained speed leg).

``ci_timing`` measures the *gates* — how long a whole workflow keeps a
contributor waiting. That number moves for a reason, and until now the reason
was only recoverable by hand-scraping a job log before it expired: which script
inside the smoke suite got slower, which one hit its kill timer. The runners
already write that data (``smoke_timings.json``, the ``smoke_timings/1``
dataset the shared result collector emits) and the PR gate already uploads
it as an artifact. This check *ingests* it: one row per script per repo per python
leg, standing on the ⏱ board beside the workflow-level gates.

Two modes, same module (the ci_timing shape):

* **per-repo** (``--name/--group/--owner``) — the bash entry point hands us one
  repo's artifacts listing plus a directory of already-extracted artifacts, and
  we write ``$HEART_PER_REPO_DIR/<name>.smoke_timings.json``.
* **aggregate** (``--aggregate``) — read every sidecar plus the *previously
  published* ``board.json`` and write the global rollup at
  ``$HEART_STATE_DIR/smoke_timings.json``: per-repo/per-leg totals, every timed
  row, run-to-run slowdowns, TIMEOUT events, and the errors.

There is also a **--plan** mode: the shell leg needs to know *which* artifact
ids to download before it can download them, and the selection rule lives here
in Python rather than being re-derived in `jq`.

Deliberate choices, each one a recorded lesson:

* **Only the PR gate's artifact name is ingested.** ``ARTIFACT_RE`` matches
  ``smoke-timings-<major>.<minor>`` — the per-python-version legs of the smoke
  gate. The WEEKLY sweep publishes ``smoke-timings-{scripts,notebooks}-<project>-<dir>``
  from a ~50-leg matrix; that is a different channel with a different cadence
  and a different name shape, and it is deliberately NOT ingested here. Mixing
  the two would compare a weekly full run against a PR smoke run and call the
  difference a slowdown.
* **Newest non-expired artifact per name.** One row per python leg, from the
  most recent run that still has a downloadable artifact. An expired artifact
  is not data — GitHub deletes the blob and keeps the metadata.
* **Main-only, with no fallback.** Only ``main``-branch runs are selected,
  before "newest" is chosen: these rows are main's baseline, and M3a's
  over-budget rows feed Brain's maintenance findings (M3b), so a PR, feature
  or release leg must never stand in. A leg the listing shows only on other
  branches gives no row and a ``notes`` line (``no main run in the artifact
  window``) in the sidecar — visible, never silently absent.
* **A split leg is one leg.** A workspace may split its gate over several
  machines (``.github/smoke_shards``), which gives one artifact per part. A leg
  is read only from a run which uploaded every part, and ``build_sidecar`` joins
  the parts, so every consumer sees one leg per python version as before. A
  newer run with a part missing (still running, or stopped before its first
  report) is passed over with a ``notes`` line.
* **``seconds: null`` is never zero.** The producer emits ``null`` for an entry
  that never ran (skipped, or listed-but-missing). Counting those as 0 s would
  put fabricated rows into a dataset whose whole purpose is timing, so a null
  entry is carried as a row of the leg but never counted as ``timed`` and never
  summed into ``total_s``.
* **Drift needs BOTH gates**, as in ci_timing: ``warn`` only when this run is
  ≥ ``slow_factor`` × the previous observation AND ≥ ``min_delta_s`` slower.
  The numbers differ from ci_timing's on purpose (scripts are seconds, not
  minutes) and live in ``config/repos.yaml``, never here.
* **A run is never compared against itself.** The previous observation is
  self-carried through the published board, so a re-render on the same day sees
  the same run's rows. Every row carries its ``run_id``; a previous row from
  the SAME run yields ``ok`` with no ratio rather than a reassuring 1.0×.
* **The previous observation comes from the committed record first.**
  ``timings/scripts/<repo>.jsonl`` (see ``heart/timings.py``) is durable and
  keyed by ``(python, run_id)``; the published board is the same artifact this
  render produces, so a Pages gap loses it. The board stays as the fallback,
  and the ``performance.scripts.rows`` block is written either way.
* **Drift is never classified across two known but different cache states.**
  The smoke workflow restores a JAX compile cache, a numba function cache and
  the simulated datasets, and writes ``cache_state.json`` beside the timings
  dataset in the same artifact. A cold run against a hot baseline is a
  recompile and a hot run against a cold one is the cache landing; neither is a
  change anybody made, so both yield ``ok`` with no ratio. An ``unknown`` on
  either side — every artifact older than the sidecar — compares exactly as it
  always did.

  The sidecar carries one section per cache (``jax``, ``numba``, ``datasets``),
  each ``{"hit", "exact", "restored_key", "size_mb_before/after",
  "entries_before/after"}``, plus the ``epoch`` salt those keys were built
  with and ``setup_s`` — the seconds from job start to the first script, i.e.
  this gate's FIXED overhead (checkout, dependency-chain clone, python setup,
  install), measured by the workflow's two mark steps and differenced by its
  recorder. It rides here rather than in the timings dataset because it is a
  property of the leg, not of any script in it, and because it is the number
  the cache work is judged on. ``null``/absent is ``None``, never 0. ``jax`` and ``datasets`` have been written on every run since the
  sidecar existed, so a MISSING section of either is a miss; ``numba`` was
  added later, so a missing ``numba`` section is ``unknown`` — an older
  emitter, not a run that restored nothing. Which cache a comparison turns on
  is the consumer's business: the script rows compare on ``jax`` alone
  (``classify_drift``'s ``prev_cache_key``), the unit rows on jax and numba
  combined (``heart.timings.unit_cache_state``).
* **Drift is advisory.** Rows are ``ok`` or ``warn``, never ``fail``; only
  TIMEOUT entries are hard rows. The readiness verdict is untouched — this is
  a dashboard leg, not a gate.
* **A failed fetch is not a quiet repo.** ``--fetch-error`` records the reason
  and writes NO legs; a leg whose download or parse failed keeps its provenance
  with its own ``error`` and no entries. "We could not ask" must never render
  as "all quiet", and one leg's 403 must never lose the other leg's data.

Per-repo sidecar schema (``<name>.smoke_timings.json``)::

    {
      "name": "RepoA", "group": "workspaces", "owner": "OwnerX",
      "error": "",                       # non-empty => the listing fetch failed
      "ts": "...",
      "legs": [
        {"python": "3.12", "artifact_id": 42, "run_id": 7,
         "run_url": "https://github.com/OwnerX/RepoA/actions/runs/7",
         "head_branch": "main", "head_sha": "abc...",
         "at": "2026-09-01T10:00:00Z",   # the artifact's created_at
         "env_profile": "smoke", "error": "",
         "cache": {"jax": "hit", "datasets": "miss", "numba": "hit",
                   "epoch": "1"},
         "entries": [{"entry": "imaging/x.py", "kind": "script",
                      "status": "passed", "seconds": 12.5, "cap_s": 600.0,
                      "exit_code": 0}],
         "counts": {"passed": 1, "failed": 0, "skipped": 0, "timeout": 0,
                    "timed": 1},
         "total_s": 12.5}
      ],
      "notes": ["smoke-timings-3.11: no main run in the artifact window"]
    }

Global rollup schema (``smoke_timings.json``)::

    {"ts",
     "repos":  [{repo, python, run_id, run_url, head_branch, head_sha,
                 env_profile, cache, at, entries, timed, total_s, error,
                 slowest: [...]}],
     "rows":   [{repo, python, entry, kind, status, seconds, cap_s, exit_code,
                 run_id, run_url, prev_s, prev_run_id, cache_jax,
                 prev_cache_jax, ratio, delta_s, state, prompt}],
     "slowed": [...], "events": [...], "errors": [{repo, error}],
     "notes": {repo: ["smoke-timings-3.11: no main run in the artifact window"]},
     "thresholds": {...}}

``rows`` is the block the NEXT render reads back as its previous observation
(through ``performance.scripts.rows`` on the published board), which is why
every row carries its ``run_id`` and ``run_url``.

Every actionable row — a slowed script, a TIMEOUT — carries its own
ready-to-paste prompt string. The producer writes the prompt; the renderer
never re-derives it.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

from heart.checks.ci_timing import read_prev_board  # reused, never duplicated

HEART_HOME = Path(__file__).resolve().parents[2]
CONFIG_PATH = HEART_HOME / "config" / "repos.yaml"

# The PR gate's per-python-version artifact, and ONLY that one. The weekly
# sweep's `smoke-timings-{scripts,notebooks}-<project>-<directory>` names are a
# different channel (different cadence, different matrix) and never match.
# A workspace which splits its gate over several machines uploads one artifact
# per part and leg, `smoke-timings-3.12-shard1of3`.
ARTIFACT_RE = re.compile(
    r"^smoke-timings-(\d+\.\d+)(?:-shard(?P<shard>\d+)of(?P<shards>\d+))?$"
)

TIMINGS_FILENAME = "smoke_timings.json"
TIMINGS_SCHEMA = "smoke_timings/1"

# The cache-state sidecar BOTH reusable workflows write beside their timings
# dataset and upload in the same artifact: whether this leg ran with a restored
# JAX compile cache, a restored numba function cache and (in the smoke gate) a
# restored dataset tree, or cold. A run that recompiled everything is not a
# slower run, it is a differently-conditioned one. The schema string is
# unchanged by the numba section: it is purely additive, and an older sidecar
# without it stays readable.
CACHE_STATE_FILENAME = "cache_state.json"
CACHE_STATE_SCHEMA = "cache_state/1"

# What every consumer sees when no sidecar rode along: not "miss", which would
# be a claim, but "unknown", which is the honest absence. Older artifacts
# predate the sidecar entirely and must keep comparing exactly as they did.
UNKNOWN_CACHE_STATE = "unknown"
CACHE_STATES = ("hit", "miss")

# Statuses the producer emits; counted per leg so the coverage behind a total
# stays visible next to it.
TRACKED_STATUSES = ("passed", "failed", "skipped", "timeout")

# Fallback when config/repos.yaml is unreadable; kept in sync with the YAML.
DEFAULT_SMOKE_TIMINGS_THRESHOLDS = {
    "slow_factor": 2.0,
    "min_delta_s": 5,
    "top_n": 5,
}

NO_DATASET_ERROR = f"no {TIMINGS_FILENAME} in artifact"

# Timing rows describe `main` and nothing else (see `select_artifacts`).
MAIN_BRANCH = "main"
# The sidecar note for a leg the listing shows only on other branches.
NO_MAIN_RUN_NOTE = "no main run in the artifact window"


# --- config ------------------------------------------------------------------
def _load_config(config_path: Path | str = CONFIG_PATH) -> dict[str, Any]:
    try:
        import yaml

        cfg = yaml.safe_load(Path(config_path).read_text()) or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def load_thresholds(config_path: Path | str = CONFIG_PATH) -> dict[str, float]:
    """Return the ``thresholds.smoke_timings`` block, defaulted key by key."""
    out = dict(DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    block = (_load_config(config_path).get("thresholds") or {}).get("smoke_timings") or {}
    if isinstance(block, dict):
        for key in out:
            if isinstance(block.get(key), (int, float)) and not isinstance(
                block.get(key), bool
            ):
                out[key] = block[key]
    return out


# --- pure helpers ------------------------------------------------------------
def _as_float(value: Any) -> float | None:
    """A float, or None. ``bool`` is not a number here, and neither is junk."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    num = _as_float(value)
    return int(num) if num is not None else None


def _listing_rows(listing: Any) -> list[Any]:
    """The raw artifact objects of a listing: the REST object or a bare list."""
    if isinstance(listing, dict):
        raw = listing.get("artifacts") or []
    elif isinstance(listing, list):
        raw = listing
    else:
        raw = []
    return raw if isinstance(raw, list) else []


def select_artifacts(
    listing: Any, pattern: re.Pattern[str] = ARTIFACT_RE,
    branch: str | None = MAIN_BRANCH,
) -> list[dict[str, Any]]:
    """The newest non-expired ``smoke-timings-<py>`` artifact per python leg,
    among ``branch`` (``main``) runs ONLY.

    Main-only because these rows are the baseline of a ``main`` budget: M3a's
    over-budget rows feed Brain's maintenance findings (M3b), and a PR or
    feature-branch leg would put a branch's timing on main's ledger. Every
    other branch's artifact is skipped BEFORE "newest per leg" is chosen, so a
    newer PR run never displaces an older ``main`` one. There is no fallback:
    a leg with no ``main`` artifact in the listing gives no row at all, and
    ``legs_without_branch`` names it so the sidecar can say so. A run from a
    fork (``head_repository_id`` and ``repository_id`` both present and
    different) is skipped too: a fork's branch called ``main`` is not main.
    ``branch=None``
    is the any-branch selection ``legs_without_branch`` compares against.

    Accepts the REST ``{"artifacts": [...]}`` object the shell leg fetches and
    a bare list. Anything that is not an artifact object — a 404 body, a string,
    a null — is skipped rather than raised over; this runs unattended.

    No URL is composed here: the selector is pure and knows nothing about a
    GitHub host. ``build_sidecar`` owns ``run_url``, because it is the thing
    that knows the owner and the repo name.

    ``pattern`` is the artifact-name rule, defaulting to this check's own. The
    selection LOGIC — newest, non-expired, one per named leg, group 1 is the
    python version — is identical for every per-leg timings artifact, so
    ``unit_timings`` passes its own ``unit-timings-<py>`` regex here rather than
    growing a second copy of it that could drift.

    A leg split over several machines gives one row per part, all of the newest
    run which has every part; those rows also carry ``shard`` and ``shards``.
    """
    rows: list[dict[str, Any]] = []
    for run in _legs(listing, pattern, branch).values():
        complete = [parts for parts in run if len(parts) == _shards_of(parts)]
        if complete:
            rows.extend(max(complete, key=_newest).values())
    return sorted(rows, key=lambda row: row["name"])


def _shards_of(parts: dict[int, dict[str, Any]]) -> int:
    return next(iter(parts.values())).get("shards", 1)


def _newest(parts: dict[int, dict[str, Any]]) -> str:
    return max(row["created_at"] for row in parts.values())


def _leg_name(row: dict[str, Any]) -> str:
    """The artifact name without its shard: one name per python leg."""
    return row["name"].split("-shard")[0]


def _legs(
    listing: Any, pattern: re.Pattern[str], branch: str | None,
) -> dict[str, list[dict[int, dict[str, Any]]]]:
    """``{leg name: [{part: row}, ...]}``, one dict of parts per run of a leg.

    A leg which is not split has one part. Of two artifacts for the same part of
    the same run (a re-run), the newest is kept.
    """
    runs: dict[str, dict[tuple[Any, int], dict[int, dict[str, Any]]]] = {}
    for art in _listing_rows(listing):
        if not isinstance(art, dict):
            continue
        name = str(art.get("name") or "")
        match = pattern.match(name)
        if not match:
            continue
        if art.get("expired"):
            # The metadata outlives the blob; an expired artifact is not data.
            continue
        art_id = _as_int(art.get("id"))
        if art_id is None:
            continue
        run = art.get("workflow_run")
        run = run if isinstance(run, dict) else {}
        if branch is not None and str(run.get("head_branch") or "") != branch:
            # Main-only: a PR / feature / release leg is not main's timing.
            continue
        head_repo = _as_int(run.get("head_repository_id"))
        base_repo = _as_int(run.get("repository_id"))
        if (branch is not None and head_repo is not None
                and base_repo is not None and head_repo != base_repo):
            # A fork PR whose branch is called `main` is still not main.
            continue
        row = {
            "id": art_id,
            "name": name,
            "python": match.group(1),
            "run_id": _as_int(run.get("id")),
            "head_branch": str(run.get("head_branch") or ""),
            "head_sha": str(run.get("head_sha") or ""),
            "created_at": str(art.get("created_at") or ""),
        }
        groups = match.groupdict()
        if groups.get("shards"):
            row["shard"], row["shards"] = int(groups["shard"]), int(groups["shards"])
        parts = runs.setdefault(_leg_name(row), {}).setdefault(
            (row["run_id"], row.get("shards", 1)), {})
        current = parts.get(row.get("shard", 1))
        if current is None or row["created_at"] > current["created_at"]:
            parts[row.get("shard", 1)] = row
    return {leg: list(by_run.values()) for leg, by_run in runs.items()}


def legs_without_branch(
    listing: Any, pattern: re.Pattern[str] = ARTIFACT_RE,
    branch: str = MAIN_BRANCH,
) -> list[str]:
    """Artifact names the listing holds ONLY on branches other than ``branch``.

    ``select_artifacts`` drops such a leg silently, by design (no fallback to
    another branch). This names it, so the sidecar can carry a
    ``no main run in the artifact window`` note and a leg that vanished from
    ``main``'s view never renders as a leg that was never there.
    """
    return sorted(set(_legs(listing, pattern, None)) - set(_legs(listing, pattern, branch)))


def incomplete_runs(
    listing: Any, pattern: re.Pattern[str] = ARTIFACT_RE,
    branch: str = MAIN_BRANCH,
) -> list[str]:
    """One line for each split leg whose newest run lacks a part and is not read."""
    notes = []
    for leg, runs in sorted(_legs(listing, pattern, branch).items()):
        parts = max(runs, key=_newest)
        shards = _shards_of(parts)
        missing = [str(i) for i in range(1, shards + 1) if i not in parts]
        if missing:
            run_id = next(iter(parts.values()))["run_id"]
            notes.append(f"{leg}: run {run_id} not read, no part "
                         f"{', '.join(missing)} of {shards}")
    return notes


def branch_notes(
    listing: Any, pattern: re.Pattern[str] = ARTIFACT_RE,
    branch: str = MAIN_BRANCH,
) -> list[str]:
    """The sidecar ``notes``: the legs of ``legs_without_branch`` and ``incomplete_runs``."""
    return [f"{name}: {NO_MAIN_RUN_NOTE}"
            for name in legs_without_branch(listing, pattern, branch)
            ] + incomplete_runs(listing, pattern, branch)


def parse_timings(text: str) -> tuple[dict[str, Any] | None, str]:
    """One ``smoke_timings.json`` → (dataset, "") or (None, reason).

    The dataset's entries are normalised to exactly the six keys this check
    stores, with every type coerced defensively: the file is written by another
    organ on a runner we do not control, and a surprising value must degrade to
    ``None`` rather than raise out of an unattended check.
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None, f"{TIMINGS_FILENAME} was not valid JSON"
    if not isinstance(data, dict):
        return None, f"{TIMINGS_FILENAME} was not an object"
    if str(data.get("schema") or "") != TIMINGS_SCHEMA:
        return None, f"not a {TIMINGS_SCHEMA} dataset"
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        return None, "entries was not a list"

    entries: list[dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        entry = str(item.get("entry") or "")
        if not entry:
            continue
        entries.append(
            {
                "entry": entry,
                "kind": str(item.get("kind") or ""),
                "status": str(item.get("status") or ""),
                # NEVER 0.0 for a missing measurement: null means "never ran".
                "seconds": _as_float(item.get("seconds")),
                "cap_s": _as_float(item.get("cap_s")),
                "exit_code": _as_int(item.get("exit_code")),
            }
        )
    return (
        {
            "schema": TIMINGS_SCHEMA,
            "project": str(data.get("project") or ""),
            "directory": str(data.get("directory") or ""),
            "run_type": str(data.get("run_type") or ""),
            "env_profile": str(data.get("env_profile") or ""),
            "python": str(data.get("python") or ""),
            "ts": str(data.get("ts") or ""),
            "entries": entries,
        },
        "",
    )


def _setup_seconds(value: Any) -> float | None:
    """A sidecar's ``setup_s`` as a float, or ``None`` for every other reading.

    Written by another organ on a runner we do not control, so the same
    defensive shape as everything else here: a bool, a string, a NaN, a
    negative difference or an absent field are all "we do not know how long
    this leg spent getting ready", which is exactly what ``None`` says.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return seconds if seconds >= 0 else None


def parse_cache_state(text: str) -> tuple[dict[str, Any] | None, str]:
    """One ``cache_state.json`` → (state, "") or (None, reason).

    The same defensive shape as ``parse_timings``: the file is written by
    another organ on a runner we do not control, so a surprising value degrades
    to a miss rather than raising out of an unattended check. A section is a
    ``hit`` exactly when it says so — an absent or malformed ``jax`` or
    ``datasets`` section is a miss, because the workflows have written both on
    every run since the sidecar existed and their absence is not evidence that
    anything was restored.

    ``numba`` is the exception, and deliberately so: it was added to the
    schema later, so a sidecar without it is an OLDER EMITTER rather than a run
    that restored nothing, and the honest reading of its absence is
    ``unknown``. Reading it as a miss would date-stamp every pre-numba artifact
    as cold and quietly suppress the drift comparisons those legs can still
    make.

    ``setup_s`` follows the same additive rule and the same honesty: a float
    when the emitter measured the gate's fixed overhead, ``None`` when it did
    not (an older emitter, a mark step that could not write) or when the value
    is not a finite non-negative number. Never 0 — a gate with no fixed cost is
    not a thing that happens, so a fabricated zero would be a claim.
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None, f"{CACHE_STATE_FILENAME} was not valid JSON"
    if not isinstance(data, dict):
        return None, f"{CACHE_STATE_FILENAME} was not an object"
    if str(data.get("schema") or "") != CACHE_STATE_SCHEMA:
        return None, f"not a {CACHE_STATE_SCHEMA} sidecar"

    def _section(key: str) -> tuple[str, str]:
        block = data.get(key)
        block = block if isinstance(block, dict) else {}
        return ("hit" if block.get("hit") else "miss",
                str(block.get("restored_key") or ""))

    jax_state, jax_key = _section("jax")
    ds_state, ds_key = _section("datasets")
    numba_block = data.get("numba")
    if isinstance(numba_block, dict):
        numba_state = "hit" if numba_block.get("hit") else "miss"
        numba_key = str(numba_block.get("restored_key") or "")
    else:
        # Additive section, absent from every sidecar written before it: not a
        # miss, which would be a claim about a cache the emitter never had.
        numba_state, numba_key = UNKNOWN_CACHE_STATE, ""
    return (
        {
            "jax": jax_state,
            "datasets": ds_state,
            "numba": numba_state,
            "setup_s": _setup_seconds(data.get("setup_s")),
            # The manual salt in force. A bump means every key changed at once,
            # so a miss on both sides is expected rather than a finding.
            "epoch": str(data.get("epoch") or ""),
            "jax_restored_key": jax_key,
            "datasets_restored_key": ds_key,
            "numba_restored_key": numba_key,
        },
        "",
    )


def cache_view(cache: Any) -> dict[str, Any]:
    """A cache state normalised to the five keys every consumer carries.

    Anything that is not one of the two known states reads ``unknown``: a leg
    from before the sidecar existed, a truncated file, a future schema, a
    ``numba`` section the emitter did not write. The epoch rides along because
    a comparison across an epoch bump is comparing two different worlds, and
    the reader needs to be able to see that.

    ``datasets`` is carried for every leg including the libraries', whose
    workflow has no dataset cache at all: it is the sidecar's own reading, and
    the unit consumers simply do not read that key (see
    ``heart.timings.unit_cache_state``).

    ``setup_s`` rides the same block for the same reason the states do — it is
    a property of the leg, taken at the same moment, by the same emitter — and
    is ``None`` wherever it is absent or unreadable. It is the only non-string
    value here, so a consumer that renders this block reads it by name.
    """
    src = cache if isinstance(cache, dict) else {}

    def _state(key: str) -> str:
        value = str(src.get(key) or "")
        return value if value in CACHE_STATES else UNKNOWN_CACHE_STATE

    return {"jax": _state("jax"), "datasets": _state("datasets"),
            "numba": _state("numba"), "epoch": str(src.get("epoch") or ""),
            "setup_s": _setup_seconds(src.get("setup_s"))}


def read_cache_state(directory: Path | str) -> dict[str, Any]:
    """The first parseable ``cache_state.json`` under one extracted artifact.

    Sorted path order, first file that parses wins — the same rule the timings
    datasets merge under, so an artifact carrying several report dirs resolves
    deterministically. No sidecar at all is ``unknown``, never a miss.
    """
    for path in sorted(Path(directory).rglob(CACHE_STATE_FILENAME)):
        try:
            text = path.read_text()
        except OSError:
            continue
        state, err = parse_cache_state(text)
        if state is None or err:
            continue
        return cache_view(state)
    return cache_view(None)


def read_downloaded_leg(directory: Path | str) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Every ``smoke_timings.json`` under one extracted artifact → (entries, error, meta).

    An artifact may hold more than one dataset (a report dir per project, the
    glob in the upload step catches them all). They are merged on the entry
    path, first file in sorted path order winning, exactly as the producer's own
    ``merge_timings`` merges legs — the script and notebook legs contribute
    disjoint paths, so both survive.

    A directory with no dataset and a directory whose datasets are all
    unreadable get the SAME honest error: what we have is no usable dataset
    either way, and the leg keeps its provenance so the board can say which run
    it could not read.

    ``meta["cache"]`` is the leg's cache state, read from the ``cache_state.json``
    sidecar the workflow uploads in the same artifact — ``unknown`` on both
    sides when no sidecar rode along, which is every artifact older than it.
    """
    root = Path(directory)
    entries: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    for path in sorted(root.rglob(TIMINGS_FILENAME)):
        try:
            text = path.read_text()
        except OSError:
            continue
        data, err = parse_timings(text)
        if data is None or err:
            continue
        if not meta:
            meta = {
                "env_profile": data.get("env_profile", ""),
                "python": data.get("python", ""),
                "ts": data.get("ts", ""),
            }
        for entry in data["entries"]:
            entries.setdefault(entry["entry"], entry)
    if not entries and not meta:
        return [], NO_DATASET_ERROR, {}
    meta["cache"] = read_cache_state(root)
    return [entries[key] for key in sorted(entries)], "", meta


def leg_counts(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-status counts + ``timed`` + ``total_s`` for one leg's entries.

    ``timed`` counts entries whose ``seconds`` is a number — the coverage
    behind ``total_s``. A ``null`` duration is not a zero-second run, so it is
    in neither.
    """
    counts: dict[str, Any] = {k: 0 for k in TRACKED_STATUSES}
    counts["timed"] = 0
    total = 0.0
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "")
        if status in counts and status != "timed":
            counts[status] += 1
        seconds = entry.get("seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            counts["timed"] += 1
            total += float(seconds)
    counts["total_s"] = round(total, 1)
    return counts


# --- prompts (written by the producer; never re-derived by a renderer) -------
def timeout_prompt(repo: str, entry: str, cap_s: Any, run_url: str) -> str:
    """The self-contained Use the bug skill. prompt a TIMEOUT row copies."""
    cap = _as_float(cap_s)
    cap_text = str(int(round(cap))) if cap is not None else "?"
    return (
        f"Use the bug skill. kill timer: {repo} {entry} TIMEOUT ({cap_text}s) on {run_url} "
        f"— stack tail in the run log"
    )


def slow_prompt(repo: str, entry: str, prev_s: Any, now_s: Any,
                prev_run_url: str, run_url: str) -> str:
    """The self-contained Use the bug skill. prompt a slowed script copies."""
    prev = _as_float(prev_s) or 0.0
    now = _as_float(now_s) or 0.0
    return (
        f"Use the bug skill. slow script: {repo} {entry} {int(round(prev))}s → {int(round(now))}s "
        f"between runs {prev_run_url} → {run_url}"
    )


# --- per-repo sidecar --------------------------------------------------------
def _join_parts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The sidecar legs of one run's parts of a split leg, as one leg.

    A part which could not be read gives the whole leg its error and no entries:
    the record keeps the first reading of a run, so a leg with scripts missing
    would stay in it. A cache counts as a hit only if every part restored it,
    and ``setup_s`` is the slowest part's.
    """
    out = dict(parts[0])
    out["at"] = max(part["at"] for part in parts)
    out["error"] = "; ".join(part["error"] for part in parts if part["error"])
    out["env_profile"] = next((p["env_profile"] for p in parts if p["env_profile"]), "")

    entries = {entry["entry"]: entry for part in parts for entry in part["entries"]}
    out["entries"] = [] if out["error"] else [entries[key] for key in sorted(entries)]
    out["counts"] = leg_counts(out["entries"])
    out["total_s"] = out["counts"].pop("total_s")

    caches = [part["cache"] for part in parts]
    out["cache"] = dict(caches[0])
    for key in ("jax", "datasets", "numba"):
        states = {cache[key] for cache in caches}
        out["cache"][key] = next(
            state for state in ("miss", UNKNOWN_CACHE_STATE, "hit") if state in states)
    out["cache"]["setup_s"] = max(
        (cache["setup_s"] for cache in caches if cache["setup_s"] is not None), default=None)
    return out


def build_sidecar(
    name: str,
    group: str,
    owner: str,
    legs: list[dict[str, Any]],
    ts: str,
    error: str = "",
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Construct one repo's smoke_timings sidecar.

    ``legs`` is what the shell leg produced: one entry per selected artifact,
    ``{"artifact": <select_artifacts row>, "dir": <extracted dir or None>,
    "error": <download error or "">}``.

    ``error`` is the reason the artifacts listing could not be fetched. When
    set the sidecar carries NO legs at all: a dead query must never render as a
    repo with no slow scripts. A single leg that failed to download keeps its
    provenance (run, python, url) with its own ``error`` and no entries — one
    leg's 403 must not lose the other leg.

    ``notes`` are the legs the listing shows only on non-``main`` branches
    (``branch_notes``): such a leg gives no row (timings are main-only, with no
    fallback), and the note keeps it visible rather than silently absent.
    """
    if error:
        return {
            "name": name, "group": group, "owner": owner, "error": error,
            "ts": ts, "legs": [], "notes": [],
        }

    out_legs: list[dict[str, Any]] = []
    parts_of: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for leg in legs or []:
        if not isinstance(leg, dict):
            continue
        art = leg.get("artifact")
        art = art if isinstance(art, dict) else {}
        run_id = art.get("run_id")
        run_url = (
            f"https://github.com/{owner}/{name}/actions/runs/{run_id}"
            if owner and name and run_id is not None
            else ""
        )
        leg_error = str(leg.get("error") or "")
        entries: list[dict[str, Any]] = []
        meta: dict[str, Any] = {}
        if not leg_error:
            directory = leg.get("dir")
            if directory:
                entries, leg_error, meta = read_downloaded_leg(directory)
            else:
                leg_error = "artifact was not downloaded"
        counts = leg_counts(entries)
        total_s = counts.pop("total_s")
        out_legs.append(
            {
                "python": str(art.get("python") or meta.get("python") or ""),
                "artifact_id": art.get("id"),
                "run_id": run_id,
                "run_url": run_url,
                "head_branch": str(art.get("head_branch") or ""),
                "head_sha": str(art.get("head_sha") or ""),
                "at": str(art.get("created_at") or ""),
                "env_profile": meta.get("env_profile", ""),
                # Whether this leg ran hot or cold. A leg we could not read has
                # no cache state either — "unknown", not a fabricated miss.
                "cache": cache_view(meta.get("cache")),
                "error": leg_error,
                "entries": entries,
                "counts": counts,
                "total_s": total_s,
            }
        )
        if art.get("shards"):
            parts_of.setdefault((out_legs[-1]["python"], run_id), []).append(out_legs.pop())
    out_legs.extend(_join_parts(parts) for parts in parts_of.values())
    out_legs.sort(key=lambda leg: (str(leg.get("python") or ""), str(leg.get("artifact_id") or "")))
    return {
        "name": name, "group": group, "owner": owner, "error": "",
        "ts": ts, "legs": out_legs,
        "notes": [str(note) for note in (notes or []) if note],
    }


# --- aggregate ---------------------------------------------------------------
def prev_rows_of(prev_board: Any) -> dict[tuple[str, str, str], dict[str, Any]]:
    """``performance.scripts.rows`` out of a previously published board.json.

    Keyed by (repo, python, entry) — the identity of a script row across runs.
    Anything unexpected (a 404 page, an older board with no scripts block, a
    rows list of nulls) degrades to no previous observation: a publish gap
    costs a comparison, never a render.

    The row is carried WHOLE, so ``cache_jax`` reaches ``classify_drift`` with
    it on this fallback path exactly as it does on the committed-record path.
    """
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    if not isinstance(prev_board, dict):
        return out
    perf = prev_board.get("performance")
    if not isinstance(perf, dict):
        return out
    scripts = perf.get("scripts")
    if not isinstance(scripts, dict):
        return out
    rows = scripts.get("rows")
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("repo") or ""),
            str(row.get("python") or ""),
            str(row.get("entry") or ""),
        )
        if all(key):
            out[key] = row
    return out


def classify_drift(
    seconds: Any,
    prev_row: Any,
    thresholds: dict[str, float],
    run_id: Any = None,
    cache: Any = None,
    prev_cache_key: str = "cache_jax",
) -> tuple[str, float | None, float | None]:
    """(state, ratio, delta_s) — ``warn`` needs BOTH gates, else ``ok``.

    ``("ok", None, None)`` when either side is missing, or when the previous
    observation came from the SAME run: the previous board is re-read on every
    render, so a second render of the same day sees the same run's rows, and
    comparing a run against itself would report a reassuring 1.0× that means
    nothing. Never ``fail`` — a slowed script is advisory by construction.

    ``cache`` is THIS run's cache state (``"hit"``/``"miss"``/``"unknown"``)
    and is compared against the previous row's, read under ``prev_cache_key``.
    Two KNOWN and DIFFERENT states are not a comparison: a cold run against a
    hot baseline is a recompile, and a hot run against a cold one is the cache
    landing. Neither is a change anybody made, and reporting either as drift
    would cry wolf on exactly the runs where the cache is doing its job. An
    unknown on either side compares as it always did — every artifact older
    than the sidecar.

    ``prev_cache_key`` exists because the two callers turn on different
    states and must say so in the row rather than in a comment. A script row's
    baseline records the JAX cache alone under ``cache_jax`` (the default,
    unchanged); a unit row's records jax and numba COMBINED under
    ``cache_state``, and calling that field ``cache_jax`` would name it after
    half of what it means. One parameter is the smaller honest change: the
    alternative — writing the combined state into a field called ``cache_jax``
    — would make every reader of the record wrong.
    """
    now = _as_float(seconds)
    if not isinstance(prev_row, dict):
        return "ok", None, None
    prev = _as_float(prev_row.get("seconds"))
    if now is None or prev is None or now <= 0 or prev <= 0:
        return "ok", None, None
    prev_run = prev_row.get("run_id")
    if run_id is not None and prev_run is not None and prev_run == run_id:
        return "ok", None, None
    now_cache = str(cache or "")
    prev_cache = str(prev_row.get(prev_cache_key) or "")
    if (now_cache in CACHE_STATES and prev_cache in CACHE_STATES
            and now_cache != prev_cache):
        return "ok", None, None
    ratio = round(now / prev, 2)
    delta = round(now - prev, 1)
    if (ratio >= float(thresholds.get("slow_factor", 2.0))
            and delta >= float(thresholds.get("min_delta_s", 5))):
        return "warn", ratio, delta
    return "ok", ratio, delta


def aggregate(
    sidecars: list[dict[str, Any]],
    prev_board: Any,
    ts: str,
    thresholds: dict[str, float] | None = None,
    record_prev_rows: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    budgets: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fold the per-repo sidecars + the previous observation into the rollup.

    ``record_prev_rows`` is the COMMITTED record (``timings/scripts/``, via
    ``heart.timings.previous_script_rows``) in the same
    ``(repo, python, entry) -> row`` shape ``prev_rows_of`` returns, and is
    preferred whenever it is non-empty. The published board stays as the
    fallback: it is the same artifact this render produces, so a Pages gap
    costs the comparison, while the record does not.

    Every row also carries its stable ``id`` and its absolute ``budget``
    record (``heart.budgets``), judged on this run's seconds. The hysteresis
    memory is ALWAYS the previous board's budget state, whichever source the
    drift baseline came from: the committed record carries no budget state.
    """
    from heart import budgets as _budgets

    thr = dict(thresholds or DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    bud = _budgets.validate(None) if budgets is None else budgets
    prev_budget = _budgets.prev_states_of(prev_board)
    today = str(ts or "")[:10]
    prev_rows = dict(record_prev_rows) if record_prev_rows else prev_rows_of(prev_board)
    top_n = int(thr.get("top_n", 5) or 5)

    repos: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    notes: dict[str, list[str]] = {}

    def _name_of(side: Any) -> str:
        return str(side.get("name") or "") if isinstance(side, dict) else ""

    for side in sorted(sidecars or [], key=_name_of):
        if not isinstance(side, dict):
            continue
        repo = str(side.get("name") or "")
        side_notes = [str(n) for n in (side.get("notes") or [])
                      if n] if isinstance(side.get("notes"), list) else []
        if side_notes:
            # e.g. "no main run in the artifact window": visible in Heart state.
            notes[repo] = side_notes
        if side.get("error"):
            errors.append({"repo": repo, "error": str(side["error"])})
            continue
        legs = side.get("legs")
        if not isinstance(legs, list):
            continue
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            python = str(leg.get("python") or "")
            run_id = leg.get("run_id")
            run_url = str(leg.get("run_url") or "")
            at = str(leg.get("at") or "")
            leg_error = str(leg.get("error") or "")
            leg_cache = cache_view(leg.get("cache"))
            if leg_error:
                # Provenance survives: which run we could not read, and why.
                errors.append({"repo": repo, "error": f"{python or '?'}: {leg_error}"})
            entries = [e for e in (leg.get("entries") or []) if isinstance(e, dict)]

            leg_rows: list[dict[str, Any]] = []
            for entry in entries:
                name = str(entry.get("entry") or "")
                status = str(entry.get("status") or "")
                seconds = _as_float(entry.get("seconds"))
                cap_s = _as_float(entry.get("cap_s"))
                if status == "timeout":
                    # Timed or not: a killed script is a hard row either way.
                    events.append({
                        "kind": "timeout",
                        "repo": repo,
                        "python": python,
                        "entry": name,
                        "cap_s": cap_s,
                        "run_url": run_url,
                        "at": at,
                        "prompt": timeout_prompt(repo, name, cap_s, run_url),
                    })
                if seconds is None:
                    # `null` means the entry never ran. Not a zero-second row.
                    continue
                prev_row = prev_rows.get((repo, python, name))
                state, ratio, delta = classify_drift(
                    seconds, prev_row, thr, run_id=run_id,
                    cache=leg_cache["jax"],
                )
                prev_s = _as_float((prev_row or {}).get("seconds"))
                prev_run_id = (prev_row or {}).get("run_id")
                prev_run_url = str((prev_row or {}).get("run_url") or "")
                rid = _budgets.row_id("script", repo, name, python)
                leg_rows.append({
                    "id": rid,
                    "at": at,
                    "repo": repo,
                    "python": python,
                    "entry": name,
                    "kind": str(entry.get("kind") or ""),
                    "status": status,
                    "seconds": seconds,
                    "cap_s": cap_s,
                    "exit_code": _as_int(entry.get("exit_code")),
                    "run_id": run_id,
                    "run_url": run_url,
                    "prev_s": prev_s,
                    "prev_run_id": prev_run_id,
                    # Both sides of the cache comparison ride the row, so the
                    # next render reads back the state its baseline was
                    # measured under instead of re-deriving it.
                    "cache_jax": leg_cache["jax"],
                    "prev_cache_jax": str((prev_row or {}).get("cache_jax")
                                          or UNKNOWN_CACHE_STATE),
                    "ratio": ratio,
                    "delta_s": delta,
                    "state": state,
                    "prompt": (slow_prompt(repo, name, prev_s, seconds,
                                           prev_run_url, run_url)
                               if state == "warn" else None),
                    "budget": _budgets.assess(rid, "script", seconds,
                                              prev_budget.get(rid), bud, today,
                                              measured_at=at),
                })

            counts = leg.get("counts") if isinstance(leg.get("counts"), dict) else {}
            timed = _as_int(counts.get("timed"))
            repos.append({
                "repo": repo,
                "python": python,
                "run_id": run_id,
                "run_url": run_url,
                "head_branch": str(leg.get("head_branch") or ""),
                # Provenance the committed record stores per observation: which
                # commit was measured, and under which environment profile.
                "head_sha": str(leg.get("head_sha") or ""),
                "env_profile": str(leg.get("env_profile") or ""),
                "cache": leg_cache,
                "at": at,
                "entries": len(entries),
                "timed": timed if timed is not None else len(leg_rows),
                "total_s": _as_float(leg.get("total_s")) or 0.0,
                "error": leg_error,
                "slowest": sorted(leg_rows, key=lambda r: r["seconds"], reverse=True)[:top_n],
            })
            rows.extend(leg_rows)

    repos.sort(key=lambda r: (str(r.get("repo") or ""), str(r.get("python") or "")))
    rows.sort(key=lambda r: (str(r.get("repo") or ""), str(r.get("python") or ""),
                             str(r.get("entry") or "")))
    return {
        "ts": ts,
        "repos": repos,
        "rows": rows,
        "slowed": [r for r in rows if r.get("state") == "warn"],
        "events": events,
        "errors": errors,
        # Per-repo sidecar notes (a leg with no main run in the artifact
        # window), keyed by repo; only repos that have any.
        "notes": notes,
        "thresholds": thr,
        "budgets": bud,
        # The previous board's over_budget items, whole: the dashboard carries
        # them for a kind whose producer rollup is missing today.
        "budget_prev_over": _budgets.prev_over_items(prev_board),
        # Previously over-budget scripts with no timed row today (an untimed
        # entry or a vanished leg): the bounded carry.
        "budget_carried": _budgets.carry_absent(
            prev_board, "script", {r["id"] for r in rows}, bud),
    }


def read_sidecars(per_repo_dir: Path) -> list[dict[str, Any]]:
    """Every ``*.smoke_timings.json`` sidecar under ``per_repo_dir`` (I/O)."""
    out: list[dict[str, Any]] = []
    for path in sorted(Path(per_repo_dir).glob("*.smoke_timings.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def read_downloads(
    artifacts: list[dict[str, Any]], downloads_dir: Path | str | None
) -> list[dict[str, Any]]:
    """Pair each selected artifact with its extracted dir (or its error).

    The shell leg writes ``<downloads>/<id>/`` for a download that worked and
    ``<downloads>/<id>.error`` (one line of text) for one that did not, so a
    403 on one python leg still leaves the other leg's data intact.
    """
    legs: list[dict[str, Any]] = []
    root = Path(downloads_dir) if downloads_dir else None
    for art in artifacts:
        directory = None
        error = ""
        if root is None:
            error = "no downloads directory"
        else:
            err_file = root / f"{art['id']}.error"
            art_dir = root / str(art["id"])
            if err_file.is_file():
                try:
                    error = " ".join(err_file.read_text().split())[:200]
                except OSError:  # pragma: no cover - unreadable marker file
                    error = ""
                error = error or "artifact download failed"
            elif art_dir.is_dir():
                directory = art_dir
            else:
                error = "artifact download failed"
        legs.append({"artifact": art, "dir": directory, "error": error})
    return legs


# --- summary lines -----------------------------------------------------------
def repo_summary_line(sidecar: dict[str, Any]) -> str:
    """Coloured one-line per-repo summary for the daemon log."""
    from heart.heart_color import (
        c_info, c_meta, c_ok, c_warn, glyph_ok, glyph_warn,
    )

    name = sidecar.get("name", "?")
    if sidecar.get("error"):
        return (f"{glyph_warn()} {c_info(name)} {c_warn('smoke_timings UNAVAILABLE')} "
                f"{c_meta(str(sidecar['error']))}")
    legs = [leg for leg in (sidecar.get("legs") or []) if isinstance(leg, dict)]
    timed = sum(_as_int((leg.get("counts") or {}).get("timed")) or 0 for leg in legs)
    broken = [leg for leg in legs if leg.get("error")]
    if broken:
        return (f"{glyph_warn()} {c_info(name)} "
                f"{c_warn(f'{len(broken)} leg(s) unavailable')} "
                f"{c_meta(f'{timed} script(s) timed')}")
    return (f"{glyph_ok()} {c_info(name)} {c_ok(f'{timed} script(s) timed')} "
            f"{c_meta(f'{len(legs)} leg(s)')}")


def summary_line(rollup: dict[str, Any]) -> str:
    """Coloured one-line summary of the global rollup."""
    from heart.heart_color import (
        c_info, c_meta, c_ok, c_warn, glyph_ok, glyph_warn,
    )

    rows = rollup.get("rows") or []
    repos = {str(r.get("repo") or "") for r in (rollup.get("repos") or [])
             if isinstance(r, dict)}
    slowed = len(rollup.get("slowed") or [])
    events = len(rollup.get("events") or [])
    errors = len(rollup.get("errors") or [])
    body = (f"{len(rows)} scripts timed across {len(repos)} repos, "
            f"{slowed} slowed, {events} timeouts")
    if errors:
        body += f", {errors} unavailable"
    legs = len(rollup.get("repos") or [])
    glyph = glyph_warn() if (slowed or events or errors) else glyph_ok()
    tint = c_warn if (slowed or events or errors) else c_ok
    return (f"{glyph} {c_info('smoke_timings:')} {tint(body)} "
            f"{c_meta(f'({legs} leg(s))')}")


# --- I/O shell ---------------------------------------------------------------
def _write(out_path: Path, payload: dict[str, Any]) -> None:
    sys.path.insert(0, str(HEART_HOME))
    from heart import state

    state.atomic_write_json(out_path, payload)


def _read_listing(path: str) -> tuple[Any, str]:
    """The artifacts listing file → (payload, error)."""
    try:
        return json.loads(Path(path).read_text()), ""
    except (OSError, ValueError):
        return None, "artifacts listing was not valid JSON"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heart.checks.smoke_timings")
    ap.add_argument("--plan", action="store_true",
                    help="read an artifacts listing on stdin and print the "
                         "'<id> <name>' lines the shell leg should download")
    ap.add_argument("--aggregate", action="store_true",
                    help="fold the per-repo sidecars into the global rollup")
    ap.add_argument("--name", default="")
    ap.add_argument("--group", default="")
    ap.add_argument("--owner", default="")
    ap.add_argument("--ts", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--listing", default="",
                    help="file holding the artifacts listing JSON (per-repo mode)")
    ap.add_argument("--downloads", default="",
                    help="dir holding <artifact id>/ extractions and "
                         "<artifact id>.error markers (per-repo mode)")
    ap.add_argument("--prev-board", default="",
                    help="previously published board.json (aggregate mode); "
                         "missing/unreadable => no comparison, never an error")
    ap.add_argument("--per-repo-dir", default="",
                    help="where the sidecars live (default: $HEART_STATE_DIR/per-repo)")
    ap.add_argument("--record-dir", default="",
                    help="the committed timing record (default: HEART_HOME/timings); "
                         "its scripts/ files are the preferred previous "
                         "observation, the previous board.json only the fallback")
    ap.add_argument("--fetch-error", default="",
                    help="reason the artifacts listing fetch failed; recorded "
                         "instead of a bogus quiet repo")
    ns = ap.parse_args(argv)

    if ns.plan:
        try:
            listing: Any = json.load(sys.stdin)
        except (json.JSONDecodeError, ValueError):
            # Nothing to download, and nothing to say: the per-repo call reads
            # the same listing file and records the failure honestly there.
            return 0
        for art in select_artifacts(listing):
            print(f"{art['id']} {art['name']}")
        return 0

    if not ns.out:
        ap.error("--out is required outside --plan mode")
    ts = ns.ts or datetime.datetime.now(datetime.timezone.utc).isoformat()

    if ns.aggregate:
        sys.path.insert(0, str(HEART_HOME))
        from heart import state as _state
        from heart import timings as _timings

        per_repo = Path(ns.per_repo_dir) if ns.per_repo_dir else _state.HEART_PER_REPO_DIR
        record_dir = Path(ns.record_dir) if ns.record_dir else _timings.TIMINGS_DIR
        # compare within the current epoch only — a boundary in
        # timings/epochs.jsonl is where the world changed (a rebuild, a runner
        # change), and a baseline from before it is not a baseline.
        epochs = _timings.read_epochs(record_dir / "epochs.jsonl")
        since = ((_timings.current_epoch(epochs) or {}).get("date") or "")
        from heart import budgets as _budgets
        rollup = aggregate(
            read_sidecars(per_repo), read_prev_board(ns.prev_board), ts,
            load_thresholds(),
            record_prev_rows=_timings.previous_script_rows(
                record_dir / "scripts", since=since
            ),
            # Raises on a malformed `budgets:` block: fail loudly.
            budgets=_budgets.load_budgets(CONFIG_PATH),
        )
        _write(Path(ns.out), rollup)
        print(summary_line(rollup))
        return 0

    if not ns.name or not ns.group:
        ap.error("--name and --group are required outside --aggregate mode")

    error = ns.fetch_error
    legs: list[dict[str, Any]] = []
    notes: list[str] = []
    if not error:
        listing, listing_error = _read_listing(ns.listing)
        error = listing_error
        if not error:
            legs = read_downloads(select_artifacts(listing), ns.downloads or None)
            notes = branch_notes(listing)

    sidecar = build_sidecar(ns.name, ns.group, ns.owner, legs, ts, error=error,
                            notes=notes)
    _write(Path(ns.out), sidecar)
    print(repo_summary_line(sidecar))
    return 0


if __name__ == "__main__":
    sys.exit(main())
