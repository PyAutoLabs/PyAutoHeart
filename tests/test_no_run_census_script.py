"""tests/test_no_run_census_script.py — the census shell leg's re-time fetch.

`no_run_census.sh` fetches the weekly re-time artifact (slice M2) for a repo
with SLOW rows. A failed listing or download must be recorded on the sidecar
(`retime_error`), so "fetch failed" never reads as "not re-timed yet". Driven
the way `test_smoke_timings_script.py` drives its helper: source the file,
call the one function, stub executables first on PATH.

Fake names throughout (the tenant firewall).
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "heart" / "checks" / "no_run_census.sh"

NO_RUN = ("scripts:\n"
          "  - imaging/scrape_jax   # SLOW 2026-07-30 - times out at the 300s cap\n")


def write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "state" / "per-repo").mkdir(parents=True)
    (tmp_path / "content.b64").write_text(base64.b64encode(NO_RUN.encode()).decode())
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (tmp_path / "listing.json").write_text(json.dumps({"artifacts": [
        {"id": 5, "name": "no-run-retime-RepoT", "expired": False, "created_at": at,
         "workflow_run": {"id": 99, "head_branch": "main",
                          "head_repository_id": 1, "repository_id": 1}}]}))
    (tmp_path / "dataset.json").write_text(json.dumps({
        "schema": "smoke_timings/1", "env_profile": "profile_smoke.yaml",
        "entries": [{"entry": "scripts/imaging/scrape_jax.py", "status": "failed",
                     "seconds": 0.02, "cap_s": 300.0, "exit_code": 2}]}))
    write_stub(bin_dir, "unzip", f"""
        dest=""
        while [ $# -gt 0 ]; do
          if [ "$1" = "-d" ]; then dest="$2"; shift; fi
          shift
        done
        mkdir -p "$dest"
        cp "{tmp_path}/dataset.json" "$dest/smoke_timings.json"
    """)
    return {
        "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HEART_STATE_DIR": str(tmp_path / "state"),
        "NO_COLOR": "1",
        "PYTHONPATH": str(ROOT),
        "GITHUB_REPOSITORY": "OwnerX/PyAutoHeart",
    }


def _gh(tmp_path, listing="ok", zip_="ok"):
    listing_cmd = (f'cat "{tmp_path}/listing.json"' if listing == "ok"
                   else 'echo "gh: HTTP 502" >&2; exit 1')
    zip_cmd = ("printf PK" if zip_ == "ok"
               else 'echo "gh: HTTP 403: Resource not accessible" >&2; exit 1')
    write_stub(tmp_path / "bin", "gh", f"""
        case "$*" in
          *"contents/config/build/no_run.yaml"*) cat "{tmp_path}/content.b64" ;;
          *"artifacts?name=no-run-retime-RepoT"*) {listing_cmd} ;;
          *"/artifacts/5/zip"*) {zip_cmd} ;;
          *) echo "unexpected gh call: $*" >&2; exit 1 ;;
        esac
    """)


def _census(env):
    proc = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null 2>&1; census_one_repo "$2" "$3"',
         "census_one_repo", str(SCRIPT), "OwnerX/RepoT", "workspaces_test"],
        capture_output=True, text=True, env={**os.environ, **env},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(
        (Path(env["HEART_STATE_DIR"]) / "per-repo" / "RepoT.no_run_census.json").read_text())


def test_a_fetched_retime_is_joined_with_its_status(env, tmp_path):
    _gh(tmp_path)
    side = _census(env)
    (row,) = side["rows"]
    assert (row["passed"], row["status"], row["exit_code"]) == (False, "failed", 2)
    assert row["run_url"] == "https://github.com/OwnerX/PyAutoHeart/actions/runs/99"
    assert "retime_error" not in side


def test_a_failed_listing_fetch_is_recorded_not_read_as_not_retimed(env, tmp_path):
    _gh(tmp_path, listing="fail")
    side = _census(env)
    assert "retime listing fetch failed" in side["retime_error"]
    assert "502" in side["retime_error"]
    assert "passed" not in side["rows"][0]


def test_a_failed_download_is_recorded(env, tmp_path):
    _gh(tmp_path, zip_="fail")
    side = _census(env)
    assert "download of no-run-retime-RepoT failed" in side["retime_error"]
    assert "403" in side["retime_error"]


def _census_with_unreadable_file(env, tmp_path, message):
    write_stub(tmp_path / "bin", "gh", f'echo "{message}" >&2; exit 1\n')
    return _census(env)


@pytest.mark.parametrize("message", [
    "gh: HTTP 502", "gh: Resource not accessible (HTTP 403)", "gh: command not found"])
def test_a_no_run_yaml_that_could_not_be_read_is_not_a_repo_without_one(env, tmp_path, message):
    side = _census_with_unreadable_file(env, tmp_path, message)
    assert side["present"] is False and message in side["error"]


def _census_with_404(env, tmp_path, repo_reply):
    write_stub(tmp_path / "bin", "gh", f"""
        case "$2" in
          repos/OwnerX/RepoT) {repo_reply} ;;
          *) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
        esac
    """)
    return _census(env)


def test_a_404_is_still_the_honest_repo_without_one(env, tmp_path):
    side = _census_with_404(env, tmp_path, "echo OwnerX/RepoT")
    assert side["present"] is False and "error" not in side


def test_a_404_from_a_repo_we_cannot_see_is_unread(env, tmp_path):
    side = _census_with_404(env, tmp_path, 'echo "gh: Not Found (HTTP 404)" >&2; exit 1')
    assert "repository itself could not be read" in side["error"]


def test_an_empty_reply_is_unread(env, tmp_path):
    write_stub(tmp_path / "bin", "gh", "exit 0\n")
    side = _census(env)
    assert side["present"] is False and "no content" in side["error"]


def test_an_unread_census_is_grey_on_the_board(env, tmp_path):
    from heart import dashboard
    from heart.checks import no_run_census as nrc

    side = _census_with_unreadable_file(env, tmp_path, "gh: HTTP 502")
    rollup = nrc.aggregate([side], "2026-06-01T00:00:00+00:00")
    assert rollup["errors"] == [{"repo": "RepoT", "error": side["error"]}]
    section = dashboard._no_run_section(rollup["totals"], rollup["rows"], rollup["repos"])
    assert section.state == dashboard.UNOBS and "1 unread" in section.summary
    assert section.details == ["no_run.yaml could not be read: RepoT"]
    assert "1 unread" in nrc.summary_line(rollup)


def test_an_unread_census_is_never_not_applicable_to_monitoring(env, tmp_path):
    """Only permanent rows reads "nothing to repair"; not with a file unread."""
    from heart import dashboard, monitoring
    from heart.checks import no_run_census as nrc

    now = datetime.datetime(2026, 6, 1, 0, 1, tzinfo=datetime.timezone.utc)
    ts = "2026-06-01T00:00:00+00:00"
    permanent = nrc.build_sidecar("RepoP", "workspaces_test", "scripts:\n  - a/b   # by design\n", ts)
    assert permanent["permanent"] == 1
    unread = _census_with_unreadable_file(env, tmp_path, "gh: HTTP 502")

    def coverage(*sides):
        snapshot = {"ts": ts, "repos": {}, "no_run_census": nrc.aggregate(list(sides), ts)}
        board = dashboard.build_board(snapshot, {"verdict": "green"}, now=now)
        checks = monitoring.assess(board, snapshot, now=now, families=["no_run_census"],
                                   repos=[])["checks"]
        return next(c for c in checks if c["id"] == "no_run_census:coverage")["status"]

    assert coverage(permanent) == "na"
    assert coverage(permanent, unread) == "grey"
