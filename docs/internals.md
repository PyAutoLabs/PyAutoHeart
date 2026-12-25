# PyAutoHeart — internals

Operational detail for working **inside** this repo: the check framework, the
tick budget, how to add a check, and the hard rules. What PyAutoHeart *is* and
the Brain/Heart/Build boundary live in [`AGENTS.md`](../AGENTS.md) — read that
first; read this only when changing Heart's own code.

## Hard rules

1. **Color coding everywhere**: green = passing, yellow = warning,
   red = failing. Use the `c_ok / c_warn / c_fail / c_info / c_meta`
   helpers in `heart/_color.sh` (bash) and `heart/heart_color.py`
   (Python). Honour `NO_COLOR` and `--no-color`.
2. **Never write outside `~/.pyauto-heart/`** in any check module.
   The daemon must be a pure observer; mutations belong in
   `pyauto-heart fix <topic>` which only EMITS context for a fresh
   Claude session.
3. **Polling must be cheap**. A full `tick` should complete in <30s
   total. If a check would take longer, run it less often (move to a
   v2 daily cron, not the watch loop).
4. **Lightweight test footprint**. Heart's own test suite runs on the
   standard library plus PyYAML only — no scientific/ML stack (numba,
   matplotlib, JAX, the PyAuto libraries). This keeps the suite fast and
   flake-free so it runs anywhere (CI, mobile, sandbox). It is a property of
   *Heart's* tests, not a claim about the projects Heart watches — Heart may
   perfectly well monitor non-JAX (or JAX-heavy) repos; that's their concern,
   not the suite's.
5. **State writes are atomic**. Use `heart.state.atomic_write_json` or
   the bash equivalent (`heart_write_json` in `_common.sh`). Concurrent
   ticks must not corrupt `state.json`.

## Reason ids and the verdict history

Every readiness verdict carries `reasons_detail`: one record per entry of
`reasons`, in the same order. It is additive. The verdict, score, penalties and
every older field are computed and worded as before.

| Field | Meaning |
|---|---|
| `id` | The gate key plus a stable subject, for example `ws_ci:autolens_workspace:Smoke Tests`. Two readings of one failure share it. It never contains a count, age, version, run number or the date of a reading. Unique within a verdict. |
| `key`, `severity`, `repo`, `workflow`, `text` | What the reason is, and the sentence shown everywhere else. |
| `run_url`, `evidence_ts`, `wheel_version` | Where the evidence came from. Empty when Heart does not know. |
| `failure_signature` | For a failed release validation, a hash of which scripts failed. Empty when the report lists none. |

An id names the reason, not its cause. `validation_failed:integrate` is the same
id whichever script broke. The reverse also happens: an id that lists several
things changes when the list does, so `validation_failed:install` becomes
`validation_failed:install,integrate` when a second stage fails, and
`install_not_ready:testpypi:B` becomes `...:B,F`. To follow one failure across
such a change, compare `key` and, for a release validation, `failure_signature`.

The verdict also carries `unobserved`: the RED ids Heart could not judge in this
reading, because a run is in progress, a query failed or a report is missing. An
entry covers every id that extends it, so `validation_failed` covers
`validation_failed:integrate`. It is not a reason and moves no verdict or score.
**A RED that disappears is over only if it is not in `unobserved`.** A new RED
gate must say when it cannot judge, with `cannot_judge` in `compute`.

File a new reason with `add` (or `add_stale`) inside `compute`, and name its
subject there. Do not rebuild an id from the sentence.

`timings/verdicts.jsonl` records when the verdict, the set of RED ids or a RED's
evidence changed, plus at least one line per UTC day. A line's `pending` lists
the REDs that were last seen RED and could not be judged since; one that clears
or fails again is recorded as a change. `heart-health.yml` is its
only writer, and `heart/verdict_history.py` holds the schema. A missing day means
nothing was observed, not that Heart was healthy.

`board.json` publishes `reasons_detail` with two more fields on each RED:
`first_seen`, the start of its current run in that log, and `first_seen_exact`. A
run ends only at a line that shows the RED healthy, so an unjudged or damaged
line, or a missing day, does not restart it. Any of those makes
`first_seen_exact` false, as does a RED that was already there on the log's first
line. Even an exact start is only as fine as the log: the failure began at some
point after the line before it, at most one UTC day earlier. `unobserved` is
published beside it. No other render carries either.

**This is cloud history.** The daily job has no working tree, so reasons only a
dev box can observe (a library on a branch, with uncommitted changes, or behind
origin) are not in the log and have an empty `first_seen`.

## Aggregated repository observations

`heart.state.aggregate()` includes cached per-repository sidecars only for
names in a valid current `config/repos.yaml` monitoring roster. Removing a
repository from that roster removes it from the current snapshot while
preserving every cache file. Global check evidence remains unchanged, and
configured repositories without sidecars remain without observations rather
than receiving fabricated passing evidence.

The roster must contain a `repos` mapping of named groups to lists of entries
with valid repository names. Explicit empty lists describe an empty roster.
Missing, unreadable or malformed configuration disables exclusion: all cached
observations remain visible, preserving adverse evidence until configuration
can be trusted.

## Dashboard consumer contract

Readiness emits additive `repository_reasons` with gate keys, plus a `penalties`
breakdown (count, weight, cap and deducted points). The dashboard projects these
into `sections[].entries`; `affects_release` comes from readiness, not a separate
dashboard policy. Legacy verdicts keep their original score and display an
unavailable breakdown until refreshed.

Brain board consumers forward `blockers[].prompt` and `command` verbatim.
Checkout-behind prompts now request a clean canonical-main fast-forward followed
by a tick; dirty/wrong-branch observations use `fix dirty`, rather than `/bug`.
CI failures retain their existing bug route. No new blocker severity is added.
`fix_plan`, `penalties`, `vantage`, `devbox_observed` and section entries are
additive; existing `stale_plan` and `performance` consumers need no migration.

`fix_plan.prompt` is a bounded summary (under 45,000 characters), suitable for
copying into an assistant. It preserves workflow constraints and references the
full `board.json` evidence. `fix_plan.evidence` holds the uncapped source
observations that used to be embedded in that prompt; consumers needing the
complete checklist must read it together with blockers and sections. Large
slices and omitted summary lines are explicitly identified. The shared browser
clipboard ceiling is 50,000 characters; larger requests are offered as complete
text downloads for attachment, never silently truncated.

Published dev-box entries use the existing path scrub on the complete entry,
including its evidence and prompt. Entries containing private local paths stay
local. Fresh observations retain their timestamp; expired observations remain
unobserved on the cloud board.

Timing cards are a pure presentation layer in `heart/timing_display.py`.
They expose seconds, comparison coverage and source separately; missing imports
and baseline-building observations never imply a passing comparison. Unit-test
comparisons select the latest distinct run strictly before each current
repo/Python leg's observation time, within the current epoch. The current run,
future runs and append order never substitute for prior evidence. Legacy
records with only a date establish prior days; unknown chronology and tests
absent from the selected prior run retain missing comparisons. Cache-state
compatibility still guards every comparison. Suite
legs stay separate (parallel wall-clocks are never summed); the three slowest
measured tests appear first, with remaining tests and legs under disclosures.
CI charts use dated daily medians with gaps for missing observations and an
equivalent text list. `performance` schema 1, its values and `gates[].spark`
remain unchanged for Brain and hygiene consumers. Plain section details retain
all measured rows; disclosures are HTML-only.

## Repo structure

```
bin/pyauto-heart                 # bash dispatcher
heart/                           # all logic, shell-first
  _color.sh, _common.sh
  daemon.sh, tick.sh             # the loop + one cycle
  state.py, status.py, fix.py    # Python side
  heart_color.py
  checks/                        # one file per check class
config/repos.yaml                # polled repo registry + thresholds
tests/                           # pytest
```

## Adding a new check

1. Create `heart/checks/<name>.{sh,py}` following the existing patterns.
2. Each check writes per-repo JSON sidecars to
   `$HEART_PER_REPO_DIR/<repo>.<check_kind>.json` OR a global file at
   `$HEART_STATE_DIR/<check_name>.json`.
3. Print a single colour-coded summary line to stdout (logged to the
   daemon log by `heart_log`).
4. Add a section to `heart/status.py:render` that surfaces the result.
5. Add tests in `tests/test_<name>.py` covering classification edges.
6. Wire into `heart/tick.sh` in the appropriate position.

## Running locally

```bash
pip install -e .[dev]
pytest tests/ -v
HEART_FORCE_COLOR=1 pyauto-heart tick     # one cycle, with colour
pyauto-heart status
```

## Codex / sandboxed runs

```bash
NUMBA_CACHE_DIR=/tmp/numba_cache MPLCONFIGDIR=/tmp/matplotlib \
  pytest tests/
```

The never-rewrite-history rules live in [`AGENTS.md`](../AGENTS.md) and apply
here as everywhere.

## Cloud validation evidence

The daily board runs the existing smoke-result reader and the read-only
`heart.checks.cloud_validation` collector before aggregation. The latter reads
only the newest main integration run and searches at most 20 main rehearsal
runs in the configured `release_evidence.rehearsal_repo`. It requires exact
version, run ID, attempt, producer SHA and chronology agreement. Missing or
expired rehearsal artifacts leave validation incomplete. Failed producers
remain adverse even when their report claims success; no older integration
pass is substituted. No build is dispatched.

The canonical validator receives the artifacts and their original producer
time (the earlier stage start), so a new cloud runner cannot rejuvenate an
old pass. Installation checks retain their own timestamps and source/index.
Readiness still checks release fidelity, current library SHAs and evidence age.
This bounded search is daily-only and does not add work to the fast local tick.

## Monitoring completeness

The dashboard's headline is `monitoring.score`; `verdict`, `score`, and
`penalties` retain their release-readiness meanings for existing consumers.
Release gating is unchanged. Badges label both assessments. The cockpit
`state.status` remains the release verdict (the development entry guard reads
it); its headline and items also report monitoring findings.

`heart.monitoring` owns the complete inventory: expected active check families,
all configured repositories (including organs and developer workspaces), raw
nested observations, and missing evidence. `monitoring.checks` includes passing
and explicitly inapplicable observations; `findings` includes every unresolved
one with a stable ID, source, timestamp, and remedy. Repair consumers must read
this full inventory, not the capped visual summaries or clipboard prompt.
`pyauto-brain health --scope dashboard` adopts this assessment. Release GREEN
alone cannot complete that loop.

Monitoring starts at 100. Each family deducts its worst unresolved status:
red 10, yellow 5, missing/expired evidence 2, with a total floor of zero.
Multiple projections of a family cannot multiply its penalty. A score of 100
requires fresh green evidence across all applicable checks. Permanent exclusions
are explicit N/A records. Missing comparisons, unfinished baselines and zero
measured tests are gaps; the retired workspace-testmode collector is not an
expected check (its replacement is smoke timings).

Observation age comes from the collector, never a new aggregation timestamp.
The monitoring freshness windows are two days for local/coverage checks, seven
days for timing evidence, and fourteen for installation/rehearsal evidence;
release-specific source and freshness rules still apply through readiness.
Old adverse results remain adverse. Undated results require a collector refresh.
Published local observations carry their full inventory and per-repository
checkout evidence. Private records retain their status and an opaque ID with a
local investigation action; private paths never travel to the public board.


### Published monitoring fallback

The dev-box publisher exports every observed monitoring family, including
manifest/workflow drift, URL checks and PyPI floors, even where the older board
has no section. Each family carries its complete public monitoring inventory
and original collector timestamp. Private findings remain unresolved placeholders.
Cloud observations take precedence for families the cloud actually measured;
otherwise published findings fill the gap. Missing or malformed inventories
remain unknown, and neither aggregate time nor publication time refreshes old
or undated evidence. This transport does not change release readiness.

## Test-workspace resource view

The dashboard CLI loads resources.json (or --resources), a generated public
Scientist catalogue, and displays explicit `tests` relationships against cached
repository CI observations. It never infers test ownership from suffixes or
changes readiness. Per-workflow outcomes, observed time and source revision are
shown when supplied; test-level counts/coverage are explicitly unavailable.
Evidence older than 24 hours is labelled outdated for this navigation view;
adverse conclusions remain visible. This display threshold is not a release gate.

Regenerate the catalogue offline using Scientist's `--catalogue --repos
<PathToMind>/repos.yaml` export, review it, then replace resources.json only after
successful validation. The same export feeds Broca. Relationships and identities
remain owned by Scientist and Mind; this file is a derived public snapshot, not a
hand-maintained registry. Missing catalogues do not affect readiness. Rendering
collects no new evidence, and opening a disclosure triggers no execution.

Resource CI is displayed only when available run URLs match the catalogue canonical GitHub repository. A reused local key, absent run provenance or foreign workflow URL cannot establish resource health; those rows show unavailable.

## Reusable smoke workflow: custom runners and skipped checks

The smoke-only PR path filter applies only to the default
`.github/scripts/run_smoke.py`. A non-default `runner` bypasses that filter:
pytest may depend on root Python modules, `tests/`, or packaging configuration.
The separate docs-only allowlist still applies. Unknown or unavailable diffs
continue to run the matrix. Existing callers need no new input.

Caller audit (2026-10-16): the pipeline's `tests.yml` supplies
`.github/scripts/run_tests.py` to both unit and slow jobs; both inherit the fix.
`autolens_workspace_test` and `autogalaxy_workspace_test` supply
`.github/scripts/retime.py` in their dispatch-only `retime.yml`; dispatch was
already outside the PR filter. Default workspace smoke callers retain their
existing filter. These are the custom-runner callers found in the organisation
code search; live adoption is checked separately from this source audit.

A skipped required job on a PR is **not green test evidence**, even if GitHub
allows merging. Review the job conclusion and why it skipped. Heart's main-head
CI rollup likewise requires explicit success; a synthetic classifier regression
is not a substitute for observing the pipeline's unit/slow jobs on a live PR.

## Local smoke installer paths

`heart.smoke` resolves the dependency chain through the shared repository resolver
before running a workspace's `smoke_install.sh`. A temporary directory exposes
those checkouts under their flat repository names, so the workspace-owned script
keeps its existing CI contract on both flat and grouped local layouts. The links
are removed on success or failure; original checkouts are never relocated.
Missing chain directories fail explicitly. Legacy workspaces without an installer
use resolved absolute paths for local packages and optional extras.
The existing environment fingerprint/preflight remains authoritative: a failed
rebuild cannot publish a successful environment marker or silently use old state.
