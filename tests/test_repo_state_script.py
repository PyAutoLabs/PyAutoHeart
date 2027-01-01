"""tests/test_repo_state_script.py — a git read that failed is never "clean".

`repo_state.sh` read a failed `git status` as no dirty files, and a failed
`fetch` or `rev-list` as 0 behind. Both feed RED library gates, so an unread
checkout passed them. Driven on real throwaway repos with a `git` wrapper that
fails one subcommand.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from heart import dashboard, fix, monitoring, publish, readiness

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "heart" / "checks" / "repo_state.sh"
GIT = shutil.which("git")
NOW = datetime.datetime.now(datetime.timezone.utc)


def _git(cwd, *args):
    subprocess.run([GIT, "-C", str(cwd), "-c", "user.name=T", "-c", "user.email=t@example.org",
                    *args], check=True, capture_output=True)


@pytest.fixture
def check(tmp_path):
    """run(fail="status") -> (sidecar, printed line) for a clone level with origin."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "commit", "--allow-empty", "-qm", "base")
    subprocess.run([GIT, "clone", "-q", str(origin), str(clone)], check=True)
    (tmp_path / "state" / "per-repo").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def run(fail="none"):
        (bin_dir / "git").write_text(
            "#!/usr/bin/env bash\n"
            f'[[ "$1" == -C && "$2" == "{clone}" && "$3" == "{fail}" ]] && exit 128\n'
            f'exec {GIT} "$@"\n')
        (bin_dir / "git").chmod(0o755)
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; clone="$2"; heart_repo_path() { echo "$clone"; }; '
             "check_one_repo OwnerX/RepoA libraries", "repo_state", str(SCRIPT), str(clone)],
            capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
                 "HOME": str(tmp_path), "HEART_STATE_DIR": str(tmp_path / "state"),
                 "NO_COLOR": "1", "PYTHONPATH": str(ROOT)})
        assert proc.returncode == 0, proc.stderr
        side = tmp_path / "state" / "per-repo" / "RepoA.repo_state.json"
        return json.loads(side.read_text()), proc.stdout

    run.origin, run.clone = origin, clone
    return run


def test_a_clean_checkout_is_still_a_real_zero(check):
    side, line = check()
    assert (side["branch"], side["dirty_real"], side["behind"], side["ahead"]) == ("main", 0, 0, 0)
    assert "error" not in side and "UNREAD" not in line and "✓" in line


@pytest.mark.parametrize("fail, unread, known", [
    ("status", ["dirty_real", "dirty_files", "dirty_noise"], ["behind", "ahead"]),
    ("fetch", ["behind"], ["dirty_real", "ahead"]),
    ("rev-list", ["behind", "ahead"], ["dirty_real"]),
])
def test_a_failed_git_read_is_null_and_named_never_zero(check, tmp_path, fail, unread, known):
    side, line = check(fail)
    assert all(side[k] is None for k in unread) and all(side[k] == 0 for k in known)
    assert f"git {fail}" in side["error"] and "failed" in side["error"]
    assert str(tmp_path) not in side["error"]          # the sidecar is published
    assert "UNREAD" in line and "✓" not in line


def test_known_adverse_evidence_survives_a_failed_fetch(check):
    """Behind the last fetched ref is behind, whatever this fetch did."""
    _git(check.origin, "commit", "--allow-empty", "-qm", "next")
    _git(check.clone, "fetch", "-q", "origin")
    side, _ = check("fetch")
    assert side["behind"] == 1 and "git fetch failed" in side["error"]
    assert _verdict(_snapshot(side))["red_reasons"] == ["RepoA: 1 commit(s) behind origin"]


# --- no upstream configured ---------------------------------------------------
def test_main_without_an_upstream_is_compared_with_origin_main(check):
    """Really behind is RED, though it used to read 0 behind and green."""
    _git(check.clone, "branch", "--unset-upstream")
    side, line = check()
    assert (side["behind"], side["ahead"], side["upstream"]) == (0, 0, "origin/main")
    assert "error" not in side and "✓" in line
    for _ in range(2):
        _git(check.origin, "commit", "--allow-empty", "-qm", "next")
    side, line = check()
    assert side["behind"] == 2 and "error" not in side and "behind=2" in line
    assert _verdict(_snapshot(side))["red_reasons"] == ["RepoA: 2 commit(s) behind origin"]


def test_main_without_an_upstream_still_reports_a_failed_fetch(check):
    _git(check.clone, "branch", "--unset-upstream")
    side, line = check("fetch")
    assert side["behind"] is None and side["error"] == "git fetch failed" and "UNREAD" in line


def test_main_with_nothing_to_compare_with_is_unread(check):
    _git(check.clone, "remote", "remove", "origin")
    side, line = check()
    assert side["behind"] is None and side["ahead"] is None and "UNREAD" in line
    assert side["error"] == "no upstream and no origin/main to compare with; git fetch failed"
    assert "lib_behind:RepoA" in _verdict(_snapshot(side))["unobserved"]


def test_a_task_branch_without_an_upstream_is_reported_as_the_branch(check):
    """Nothing to be behind: no count, no failed read, and the branch is RED."""
    _git(check.clone, "checkout", "-q", "-b", "task", "--no-track")
    side, _ = check()
    assert side["behind"] is None and side["ahead"] is None and "error" not in side
    assert _verdict(_snapshot(side))["red_reasons"] == ["RepoA: on branch task (not main)"]


# --- consumers ---------------------------------------------------------------
def _snapshot(side):
    ts = NOW.isoformat()
    return {"ts": ts, "repos": {"RepoA": {
        "ci_status": {"group": "libraries", "conclusion": "success", "ts": ts},
        "open_prs": {"open_count": 0, "error": "", "ts": ts}, "repo_state": side}}}


def _verdict(snapshot):
    return readiness.compute(snapshot, libraries=["RepoA"], required_workflows={},
                             gated_workspaces=[])


@pytest.mark.parametrize("fail, gate", [
    ("status", "lib_dirty:RepoA"), ("fetch", "lib_behind:RepoA"), ("rev-list", "lib_behind:RepoA")])
def test_readiness_says_it_and_keeps_todays_verdict(check, fail, gate):
    clean, unread = _verdict(_snapshot(check()[0])), _verdict(_snapshot(check(fail)[0]))
    for key in ("verdict", "reasons", "score"):
        assert unread[key] == clean[key]
    assert gate in unread["unobserved"] and gate not in clean["unobserved"]
    assert [r for r in unread["na_reasons"] if "RepoA (git " + fail in r]
    assert clean["na_reasons"] == []


@pytest.mark.parametrize("fail", ["status", "fetch", "rev-list"])
def test_no_surface_shows_it_green(check, fail):
    snapshot = _snapshot(check(fail)[0])
    verdict = _verdict(snapshot)
    board = dashboard.build_board(snapshot, verdict, now=NOW)
    section = next(s for s in board.sections if s.key == "libraries")
    assert section.state == dashboard.UNOBS and "checkout state unread for 1" in section.summary
    checks = monitoring.assess(board, snapshot, now=NOW, families=[], repos=["RepoA"])["checks"]
    assert {c["status"] for c in checks if c["family"] == "repo_state"} == {"grey"}
    # The published copy the cloud board reads keeps the error too.
    published = publish.build_devbox_board(snapshot, verdict, now=NOW)
    assert published["repo_observations"]["RepoA"]["repo_state"]["error"]


def test_a_partial_read_keeps_the_findings_it_made(check):
    (check.clone / "new.py").write_text("x = 1\n")
    snapshot = _snapshot(check("fetch")[0])
    board = dashboard.build_board(snapshot, _verdict(snapshot), now=NOW)
    checks = monitoring.assess(board, snapshot, now=NOW, families=[], repos=["RepoA"])["checks"]
    assert "yellow" in {c["status"] for c in checks if c["subject"] == "RepoA:dirty_real"}
    assert next(s for s in board.sections if s.key == "libraries").state == dashboard.FAIL


def test_fix_dirty_does_not_call_an_unread_checkout_clean(check, monkeypatch, capsys):
    snapshot = _snapshot(check("status")[0])
    monkeypatch.setattr(fix.state, "load", lambda: snapshot)
    assert fix.fix_dirty("RepoA") == 2
    err = capsys.readouterr().err
    assert "unknown" in err and "no dirty files" not in err
