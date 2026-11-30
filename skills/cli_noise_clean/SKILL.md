---
name: cli-noise-clean
description: Audit CLI output from tests and workspace scripts for warnings, stray prints, and library noise, then report fixes.
---

Audit CLI output across PyAuto repos for noise — warnings, stray print statements, verbose logging, and third-party library messages — then report what needs fixing.

A **PyAutoHeart** check — output-noise classification is part of the validation surface Heart owns. It reports; it does not apply the fixes itself.

## Usage

```
$cli-noise-clean                # full audit: pytest + workspace scripts
$cli-noise-clean pytest         # pytest collection + short run only
$cli-noise-clean scripts        # workspace scripts only
```

In Claude, invoke the same skill as `/cli_noise_clean`.

## Environment Variables

All workspace script runs use these to keep execution fast:

```bash
PYAUTO_TEST_MODE=2
PYAUTO_WORKSPACE_SMALL_DATASETS=1
PYAUTO_DISABLE_JAX=0            # JAX ON so we catch JAX-specific noise
```

## Steps

### 1. Determine audit scope

- **Default (no argument):** run both pytest and workspace script audits
- **`pytest`:** skip workspace scripts
- **`scripts`:** skip pytest

### 1b. Read the board baseline

The baseline is the published Heart board's `performance.noise` block (M7c), which CI rebuilds from every library's `cli_noise.json`. The URL is `heart.dashboard.PAGES_URL` + `board.json`, overridable with `HEART_PREV_BOARD_URL`, as `heart/checks/smoke_timings.sh` resolves it:

```bash
url="${HEART_PREV_BOARD_URL:-$(PYTHONPATH=<PyAutoHeart> python3 -c \
  "from heart.dashboard import PAGES_URL; print(PAGES_URL.rstrip('/') + '/board.json')")}"
curl -fsS --max-time 30 "$url" | python3 -c '
import json, sys
try: n = json.load(sys.stdin).get("performance", {}).get("noise")
except ValueError: sys.exit("board unreachable (no JSON fetched)")
if not isinstance(n, dict): sys.exit("board has no performance.noise block")
cov = n.get("coverage", {})
print("observed_at", n.get("observed_at"), "totals", n.get("totals"))
for r in n.get("rows", []):
    print("ROW", r["repo"], r.get("origin"), r.get("count"), r.get("warncls"), r.get("module"), r.get("msg"))
for m in cov.get("repos_missing", []): print("NOT COVERED", m["repo"], "-", m.get("reason"))
for e in cov.get("errors", []): print("PLUGIN ERROR", e)'
```

- Each `rows` entry (top `top_n` keys per repo, keyed by `key`) is a known noise source; `repos` gives each repo's totals and run links.
- A repo in `coverage.repos_missing` is **not covered**: no data was read for it. Report it as "not covered" with its reason, **never as clean**. The same goes for `coverage.errors` (the recorder itself failed).
- **If the board is unreachable or has no `performance.noise` block**, say so in the report ("board baseline unavailable: <reason> — fell back to a local run") and use the local audit below as the only source, diffing against `/tmp/cli_noise_baseline.txt` if it exists.
- The board covers library pytest runs only. Steps 2 and 3 still run locally to cover what the board does not, and to confirm board rows still reproduce.

### 2. Pytest noise audit

For each library repo (PyAutoNerves, PyAutoFit, PyAutoArray, PyAutoGalaxy, PyAutoLens):

```bash
cd <repo_path>
python -m pytest test_<pkg>/ -x -q --co 2>&1 | grep -v "^test_\|^<\|^$\|^=\|collected"
```

This captures noise emitted during **test collection** (import-time warnings, JAX init, SQLAlchemy mapper config). Then run a small subset of actual tests to catch runtime warnings:

```bash
python -m pytest test_<pkg>/ -x -q --tb=no -W all 2>&1 | head -100
```

Collect all warning/noise lines and deduplicate.

### 3. Workspace script noise audit

Run representative scripts from each workspace. These exercise real code paths (modeling, simulation, plotting) that unit tests may skip.

**Scripts to run:**

| Workspace | Scripts |
|-----------|---------|
| `autolens_workspace` | `imaging/simulators/start_here.py`, `imaging/modeling/start_here.py` |
| `autogalaxy_workspace` | `imaging/simulators/start_here.py`, `imaging/modeling/start_here.py` |
| `autofit_workspace` | `howtofit/chapter_1/tutorial_1_models.py` |

For each script:

```bash
cd <workspace_path>
PYAUTO_TEST_MODE=2 PYAUTO_WORKSPACE_SMALL_DATASETS=1 \
NUMBA_CACHE_DIR=/tmp/numba_cache MPLCONFIGDIR=/tmp/matplotlib \
  python <script> 2>&1 | grep -viE "^(result|model|log_likelihood|figure|saved)" | head -80
```

Capture stderr separately to isolate library warnings from expected stdout:

```bash
PYAUTO_TEST_MODE=2 PYAUTO_WORKSPACE_SMALL_DATASETS=1 \
NUMBA_CACHE_DIR=/tmp/numba_cache MPLCONFIGDIR=/tmp/matplotlib \
  python <script> 2>/tmp/cli_noise_stderr.txt 1>/tmp/cli_noise_stdout.txt
cat /tmp/cli_noise_stderr.txt
```

### 4. Classify noise

Group findings into categories:

| Category | Example | Fix |
|----------|---------|-----|
| **Third-party warnings** | JAX CUDA plugin, numpy deprecation | `filterwarnings` in `pyproject.toml` |
| **ORM/DB warnings** | SQLAlchemy relationship overlaps | Fix relationship definitions |
| **Stray print()** | VRAM profiling, aggregator output | Convert to `logger.debug()` or gate behind verbosity |
| **Verbose logging** | INFO-level autoarray messages | Set log level to WARNING in conftest.py |
| **Docstring warnings** | Badly formatted numpydoc | Fix the docstring |
| **JAX compilation** | Tracing/compilation messages during modeling | Filter or configure JAX logging level |

### 5. Report

Output a summary table:

```
CLI Noise Audit — <date>

Noise sources found: N

| # | Category        | Source                          | Message (truncated)              | Repo       | Fix                    |
|---|----------------|---------------------------------|----------------------------------|------------|------------------------|
| 1 | Third-party    | jax_plugins.xla_cuda12          | cuda_plugin_extension not found  | all        | pyproject filterwarning |
| 2 | ORM warning    | autofit/database/model/fit.py   | relationship will copy column    | PyAutoFit  | add overlaps param     |
| ...                                                                                                                         |

Baseline: board performance.noise observed <observed_at>   (or: board unavailable — local fallback)
New since baseline: M
Already on the board: K
Not covered (no data — NOT clean): <repo: reason>, ...
```

Diff the local findings against the board rows (match on repo + warning class + module + message) and highlight new entries. Every `repos_missing` repo goes on the "Not covered" line, never in the clean count.

### 6. Save a local fallback baseline

The board is the durable baseline; nothing needs saving for it. Only for the fallback path, save the current findings to `/tmp/cli_noise_baseline.txt` so a later run with no board access can still diff:

```bash
# Format: category|source|message_hash|repo
echo "<findings>" > /tmp/cli_noise_baseline.txt
```

## Notes

- This skill is **read-only** — it reports noise but does not fix it. The operator decides what to fix.
- JAX is intentionally left enabled (`PYAUTO_DISABLE_JAX=0`) because JAX-specific noise is a primary target.
- Modeling scripts with `PYAUTO_TEST_MODE=2` exit after the first likelihood evaluation, so they run in seconds but still exercise the full import + setup + first-iteration path.
- If a script hangs or takes more than 60 seconds, kill it and note the timeout in the report.
