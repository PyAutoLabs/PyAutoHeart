"""heart/state.py — JSON cache I/O for Heart state.

Each tick produces a set of per-repo + global JSONs under
~/.pyauto-heart/. `aggregate()` reads them and emits a single
state.json snapshot. `load()` reads that snapshot for the status
renderer / `fix` command / external consumers.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "repos.yaml"

HEART_STATE_DIR = Path(
    os.environ.get("HEART_STATE_DIR")
    or str(Path.home() / ".pyauto-heart")
)
HEART_PER_REPO_DIR = HEART_STATE_DIR / "per-repo"
HEART_STATE_FILE = HEART_STATE_DIR / "state.json"


def _ensure_dirs() -> None:
    HEART_STATE_DIR.mkdir(parents=True, exist_ok=True)
    HEART_PER_REPO_DIR.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON to ``path`` atomically via tempfile + rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _read_json_or_default(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return default


def _configured_repos() -> set[str] | None:
    """Return the validated roster, or None when exclusion is not justified."""
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text())
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(config, dict) or not isinstance(config.get("repos"), dict):
        return None
    names: set[str] = set()
    for group, entries in config["repos"].items():
        if not isinstance(group, str) or not group.strip() or not isinstance(entries, list):
            return None
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                return None
            names.add(name)
    return names


def _token_push_sidecar() -> dict[str, Any]:
    from heart.checks import token_push

    return token_push.load()


def aggregate() -> dict[str, Any]:
    """Collapse per-repo JSON sidecars into one state.json snapshot."""
    _ensure_dirs()
    configured = _configured_repos()
    repos: dict[str, dict[str, Any]] = {}
    for entry in sorted(HEART_PER_REPO_DIR.glob("*.json")):
        # Filenames: <name>.<check_kind>.json. Group by repo name.
        # e.g. PyAutoFit.repo_state.json, PyAutoFit.ci_status.json, ...
        parts = entry.name.split(".")
        if len(parts) < 3 or parts[-1] != "json":
            continue
        name = parts[0]
        if configured is not None and name not in configured:
            continue
        check_kind = ".".join(parts[1:-1])
        data = _read_json_or_default(entry, {})
        repos.setdefault(name, {})[check_kind] = data

    snapshot = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "repos": repos,
        "worktree_drift": _read_json_or_default(HEART_STATE_DIR / "worktree_drift.json", {}),
        "script_timing": _read_json_or_default(HEART_STATE_DIR / "script_timing.json", {}),
        "import_time": _read_json_or_default(HEART_STATE_DIR / "import_time.json", {}),
        "unit_test_timing": _read_json_or_default(HEART_STATE_DIR / "unit_test_timing.json", {}),
        "profiling_drift": _read_json_or_default(HEART_STATE_DIR / "profiling_drift.json", {}),
        "test_run": _read_json_or_default(HEART_STATE_DIR / "test_run.json", {}),
        "ci_timing": _read_json_or_default(HEART_STATE_DIR / "ci_timing.json", {}),
        "smoke_timings": _read_json_or_default(HEART_STATE_DIR / "smoke_timings.json", {}),
        # The unit half of the CI speed surface (#206): per-test durations and
        # import seconds ingested from the libraries' own `unit-timings-<py>`
        # artifacts. The same check also writes the two legacy summaries read
        # above as `import_time` and `unit_test_timing`.
        "unit_timings": _read_json_or_default(HEART_STATE_DIR / "unit_timings.json", {}),
        # The libraries' CLI noise (M7c, heart/checks/cli_noise.py): Heart
        # re-keyed, legs merged, coverage explicit. Advisory: the board's
        # `performance.noise` block is built from it, never a Section.
        "cli_noise": _read_json_or_default(HEART_STATE_DIR / "cli_noise.json", {}),
        # The census of the COMMITTED timing record (timings/), written by
        # `heart.timings append` in the daily cloud job. A snapshot taken
        # before the record existed simply has no key, and the board renders
        # exactly as it did — the census adds a detail line, never a row.
        "timings_record": _read_json_or_default(HEART_STATE_DIR / "timings_record.json", {}),
        "no_run_census": _read_json_or_default(HEART_STATE_DIR / "no_run_census.json", {}),
        "workspace_testmode_timing": _read_json_or_default(HEART_STATE_DIR / "workspace_testmode_timing.json", {}),
        "version_skew": _read_json_or_default(HEART_STATE_DIR / "version_skew.json", {}),
        "version_skew_pypi": _read_json_or_default(HEART_STATE_DIR / "version_skew_pypi.json", {}),
        "manifest_drift": _read_json_or_default(HEART_STATE_DIR / "manifest_drift.json", {}),
        "required_workflow_drift": _read_json_or_default(HEART_STATE_DIR / "required_workflow_drift.json", {}),
        "verify_install": _read_json_or_default(HEART_STATE_DIR / "verify_install.json", {}),
        "url_check": _read_json_or_default(HEART_STATE_DIR / "url_check.json", {}),
        "validation_report": _read_json_or_default(HEART_STATE_DIR / "validation_report.json", {}),
        # Whether each rehearsed SHA is still an ancestor of its repo's main
        # (heart/checks/rehearsal_ancestry.py, M2.4): readiness keeps a
        # rehearsal fresh when main only moved FORWARD from what was built.
        "rehearsal_ancestry": _read_json_or_default(HEART_STATE_DIR / "rehearsal_ancestry.json", {}),
        # The release push-credential proof is COMMITTED (state/token_push.json,
        # written by token_push_check.yml), not a local cache: every checkout —
        # dev box, the cloud board, the nightly driver — reads the same file.
        "token_push": _token_push_sidecar(),
    }
    atomic_write_json(HEART_STATE_FILE, snapshot)
    return snapshot


def load() -> dict[str, Any] | None:
    """Return the aggregated state.json snapshot, or None if missing."""
    return _read_json_or_default(HEART_STATE_FILE, None)


def age_seconds() -> float | None:
    """Seconds since the last `state.json` was written, or None if missing."""
    if not HEART_STATE_FILE.is_file():
        return None
    mtime = HEART_STATE_FILE.stat().st_mtime
    return datetime.datetime.now().timestamp() - mtime
