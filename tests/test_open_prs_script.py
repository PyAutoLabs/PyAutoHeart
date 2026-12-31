"""tests/test_open_prs_script.py — "could not read the PRs" is never "0 open".

`open_prs.sh` used to end its read with `|| echo '[]'`, so a refused `gh` call
was written as `open_count: 0` and shown as a green tick on every repo. Driven
the way `test_no_run_census_script.py` drives its script: source it, call the
one function, stub `gh` first on PATH. The consumers are then run on the
sidecar the script really wrote.

Fake names throughout (the tenant firewall).
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from heart import dashboard, monitoring, readiness

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "heart" / "checks" / "open_prs.sh"
NOW = datetime.datetime.now(datetime.timezone.utc)


def _pull(number, days_old):
    at = (NOW - datetime.timedelta(days=days_old, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"number": number, "title": f"it's PR {number}", "user": {"login": "someone"},
            "created_at": at, "updated_at": at, "body": "'''quotes'''"}


def _check(tmp_path, gh_body):
    """Run the check for one repo against a stub `gh`; (sidecar, printed line)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(gh_body))
    gh.chmod(0o755)
    (tmp_path / "state" / "per-repo").mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null 2>&1; check_one_repo_prs "$2" "$3"',
         "check_one_repo_prs", str(SCRIPT), "OwnerX/RepoA", "libraries"],
        capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
             "HOME": str(tmp_path), "HEART_STATE_DIR": str(tmp_path / "state"),
             "NO_COLOR": "1", "PYTHONPATH": str(ROOT)})
    assert proc.returncode == 0, proc.stderr
    side = tmp_path / "state" / "per-repo" / "RepoA.open_prs.json"
    return json.loads(side.read_text()), proc.stdout


def _refused(tmp_path):
    return _check(tmp_path, 'echo "gh: HTTP 403: not enabled for this session" >&2; exit 1')


# --- the read ----------------------------------------------------------------
@pytest.mark.parametrize("gh_body, reason", [
    ('echo "gh: HTTP 403: not enabled" >&2; exit 1', "403"),
    ("exit 1", "gh api exited 1"),
    ("exit 0", "empty"),
    ("echo '{\"message\": \"Bad credentials\"}'", "not a list"),
    ("echo '<html>proxy</html>'", "not valid JSON"),
    # The first page came back, the second did not: a partial list is no count.
    ("echo '[{\"number\": 1}]'; echo 'gh: HTTP 502' >&2; exit 1", "502"),
])
def test_a_read_that_failed_is_unavailable_never_zero(tmp_path, gh_body, reason):
    side, line = _check(tmp_path, gh_body)
    assert side["open_count"] is None and side["max_age_days"] is None
    assert side["status"] == "unavailable" and reason in side["error"]
    assert side["prs"] == [] and side["ts"]
    assert "PRs UNAVAILABLE" in line and "0 open" not in line and "✓" not in line


def test_a_repo_with_no_open_prs_is_still_a_real_zero(tmp_path):
    side, line = _check(tmp_path, "echo '[]'")
    assert (side["open_count"], side["max_age_days"], side["error"]) == (0, 0, "")
    assert "0 open" in line


def test_every_page_is_counted_in_the_shape_consumers_read(tmp_path):
    """REST, all pages: `gh pr list` needs GraphQL and stopped at 30."""
    first = json.dumps([_pull(n, 1) for n in range(1, 101)])
    (tmp_path / "p1").write_text(first)
    (tmp_path / "p2").write_text(json.dumps([_pull(101, 9)]))
    side, line = _check(tmp_path, f"""
        [[ "$1" == api && "$*" == *--paginate* ]] || exit 1
        [[ "$*" == *"repos/OwnerX/RepoA/pulls?state=open"* ]] || exit 1
        cat "{tmp_path}/p1" "{tmp_path}/p2"
    """)
    assert (side["open_count"], side["max_age_days"]) == (101, 9)
    assert set(side["prs"][0]) == {"number", "title", "author", "createdAt", "updatedAt"}
    assert side["prs"][0]["author"] == {"login": "someone"}
    assert "101 open" in line and "oldest 9d" in line


# --- its consumers -----------------------------------------------------------
def _snapshot(open_prs):
    ts = NOW.isoformat()
    return {"ts": ts, "repos": {"RepoA": {
        "ci_status": {"name": "RepoA", "group": "libraries", "conclusion": "success", "ts": ts},
        "repo_state": {"group": "libraries", "branch": "main", "behind": 0, "dirty_real": 0,
                       "ahead": 0, "ts": ts},
        "open_prs": open_prs}}}


def _verdict(snapshot):
    return readiness.compute(snapshot, libraries=["RepoA"], required_workflows={},
                             gated_workspaces=[])


def test_the_board_shows_an_unread_repo_grey(tmp_path):
    side, _ = _refused(tmp_path)
    snapshot = _snapshot(side)
    board = dashboard.build_board(snapshot, _verdict(snapshot), now=NOW)
    section = next(s for s in board.sections if s.key == "libraries")
    assert section.state == dashboard.UNOBS
    assert "nominal" not in section.summary and "open PRs unread for 1" in section.summary
    (entry,) = [e for e in section.entries if e["source"] == "GitHub PRs"]
    assert entry["state"] == dashboard.UNOBS and "403" in entry["evidence"]
    assert not entry["affects_release"]
    for fmt, text in (("term", "open PRs unavailable"), ("html", "open PRs unavailable"),
                      ("md", "open PRs unread for 1")):
        assert text in dashboard.render(snapshot, _verdict(snapshot), {}, fmt=fmt, now=NOW)


def test_the_other_repositories_row_says_why_it_is_grey(tmp_path):
    side, _ = _refused(tmp_path)
    snapshot = _snapshot(side)
    snapshot["repos"]["RepoA"]["ci_status"]["group"] = "organism"
    snapshot["repos"]["RepoA"]["repo_state"]["group"] = "organism"
    board = dashboard.build_board(snapshot, _verdict(snapshot), now=NOW)
    section = next(s for s in board.sections if s.key == "other_repositories")
    assert section.state == dashboard.UNOBS
    assert section.summary == "1 repos, open PRs unread for 1"


def test_a_failed_read_never_hides_a_worse_state(tmp_path):
    side, _ = _refused(tmp_path)
    snapshot = _snapshot(side)
    snapshot["repos"]["RepoA"]["repo_state"]["behind"] = 2
    board = dashboard.build_board(snapshot, _verdict(snapshot), now=NOW)
    assert next(s for s in board.sections if s.key == "libraries").state == dashboard.FAIL


def test_monitoring_has_no_green_check_for_an_unread_repo(tmp_path):
    side, _ = _refused(tmp_path)
    snapshot = _snapshot(side)
    board = dashboard.build_board(snapshot, _verdict(snapshot), now=NOW)
    result = monitoring.assess(board, snapshot, now=NOW, families=[], repos=["RepoA"])
    statuses = {c["status"] for c in result["checks"] if c["family"] == "open_prs"}
    assert statuses == {"grey"} and not result["complete"]


def test_readiness_says_the_prs_were_not_read_and_moves_no_tier(tmp_path):
    """Said, not gated: the verdict is the one an empty list gives today."""
    side, _ = _refused(tmp_path)
    unread, zero = _verdict(_snapshot(side)), _verdict(_snapshot({"open_count": 0}))
    assert (unread["verdict"], unread["reasons"], unread["score"]) == (
        zero["verdict"], zero["reasons"], zero["score"])
    assert [r for r in unread["na_reasons"] if "open PRs could not be read" in r and "RepoA" in r]
    assert zero["na_reasons"] == []


# --- the [heart-health] issue channel ----------------------------------------
def _workflow_steps():
    job = yaml.safe_load((ROOT / ".github/workflows/heart-health.yml").read_text())["jobs"]
    return {s.get("name"): s for s in job["heart-health"]["steps"]}


CI_OK = {"conclusion": "success", "error": ""}
NO_PRS = {"open_count": 0, "max_age_days": 0, "error": ""}


def _classify(tmp_path, repos):
    """Run the workflow step over ``{repo: {kind: sidecar}}``, all of them polled."""
    per_repo = tmp_path / "state" / "per-repo"
    per_repo.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "repos.yaml").write_text(yaml.safe_dump(
        {"repos": {"groupA": [{"owner": "OwnerX", "name": n} for n in repos]}}))
    for old in (*per_repo.iterdir(), tmp_path / "out"):
        old.unlink(missing_ok=True)
    for name, kinds in repos.items():
        for kind, body in kinds.items():
            (per_repo / f"{name}.{kind}.json").write_text(json.dumps({**body, "name": name}))
    script = _workflow_steps()["Classify results (alerting channel)"]["run"]
    body = tmp_path / "body.md"
    out = tmp_path / "out"
    proc = subprocess.run(
        ["bash", "-c", script.replace("/tmp/heart_health_body.md", str(body))],
        capture_output=True, text=True, cwd=tmp_path,
        env={**os.environ, "HEART_STATE_DIR": str(tmp_path / "state"), "GITHUB_OUTPUT": str(out)})
    assert proc.returncode == 0, proc.stderr
    return out.read_text().strip(), body.read_text()


def test_unread_repos_do_not_report_all_green_or_close_the_issue(tmp_path):
    side, _ = _refused(tmp_path)
    status, body = _classify(tmp_path, {
        "RepoA": {"ci_status": CI_OK, "open_prs": side},
        "RepoB": {"ci_status": {"conclusion": "", "status": "unavailable", "error": "HTTP 502"},
                  "open_prs": NO_PRS}})
    assert status == "status=unread"
    assert "All cloud checks green" not in body
    assert "RepoA: open PRs could not be read" in body and "RepoB: CI could not be read" in body
    steps = _workflow_steps()
    assert steps["Close [heart-health] issue when clean"]["if"].endswith("== 'green'")
    assert "unread" not in steps["Open or update [heart-health] tracking issue"]["if"]
    assert "!=" not in steps["Open or update [heart-health] tracking issue"]["if"]


@pytest.mark.parametrize("kinds, said", [
    ({}, "CI could not be read (the check left no record)"),
    ({"ci_status": CI_OK}, "open PRs could not be read (the check left no record)"),
    ({"open_prs": NO_PRS}, "CI could not be read (the check left no record)"),
])
def test_a_polled_repo_with_no_record_is_unread_not_green(tmp_path, kinds, said):
    status, body = _classify(tmp_path, {
        "RepoA": kinds, "RepoB": {"ci_status": CI_OK, "open_prs": NO_PRS}})
    assert status == "status=unread" and f"RepoA: {said}" in body


@pytest.mark.parametrize("ci, expected", [
    ({"conclusion": "", "status": "in_progress", "error": ""}, "unread"),
    ({"conclusion": "", "status": "queued", "error": ""}, "unread"),
    ({"conclusion": "", "status": "", "error": ""}, "green"),       # no runs on main
])
def test_unfinished_ci_is_neither_green_nor_red(tmp_path, ci, expected):
    status, body = _classify(tmp_path, {"RepoA": {"ci_status": ci, "open_prs": NO_PRS}})
    assert status == f"status={expected}"
    assert ("RepoA: CI has no conclusion yet" in body) == (expected == "unread")


def test_a_truncated_record_is_unread(tmp_path):
    good = {"ci_status": CI_OK, "open_prs": NO_PRS}
    assert _classify(tmp_path, {"RepoA": good})[0] == "status=green"
    script = _workflow_steps()["Classify results (alerting channel)"]["run"]
    (tmp_path / "state" / "per-repo" / "RepoA.open_prs.json").write_text('{"open_c')
    out = tmp_path / "out2"
    subprocess.run(["bash", "-c", script.replace("/tmp/heart_health_body.md", str(tmp_path / "b"))],
                   check=True, capture_output=True, cwd=tmp_path,
                   env={**os.environ, "HEART_STATE_DIR": str(tmp_path / "state"),
                        "GITHUB_OUTPUT": str(out)})
    assert out.read_text().strip() == "status=unread"


def test_the_classifier_reads_the_polled_roster_of_this_repo():
    """The step's roster is the one `load_repos_yaml` polls: names, unique."""
    groups = yaml.safe_load((ROOT / "config" / "repos.yaml").read_text())["repos"]
    names = [e["name"] for group in groups.values() for e in group]
    assert names and len(names) == len(set(names))


def test_the_classifier_still_reports_green_and_red(tmp_path):
    zero, _ = _check(tmp_path, "echo '[]'")
    assert _classify(tmp_path, {"RepoB": {"ci_status": CI_OK, "open_prs": zero}})[0] == "status=green"
    old = {**zero, "open_count": 1, "max_age_days": 31}
    # A real finding outranks a gap elsewhere, and the gap is still listed.
    status, body = _classify(tmp_path, {
        "RepoA": {}, "RepoB": {"ci_status": CI_OK, "open_prs": old}})
    assert status == "status=red" and "## ⚪ Not known" in body
