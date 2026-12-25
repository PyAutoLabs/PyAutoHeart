"""tests/test_ci_timing_script.py — the shell leg's closed-PR plumbing.

`time_one_repo_ci` makes a second, best-effort `gh api` call for the repo's
recently closed PRs and hands it to the Python step as `--closed-prs`. Driven
like `test_ci_status_script.py`: source the script, call the one function, and
put a stub `gh` first on `PATH` so nothing here touches the network.

Generic repo names only (the tenant firewall): `gh` is stubbed, so the name is
never resolved.
"""

import datetime
import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from heart.checks import ci_timing as ct

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "heart" / "checks" / "ci_timing.sh"

RUNS = {"workflow_runs": [{
    "name": "Tests", "conclusion": "cancelled", "status": "completed",
    "event": "pull_request", "head_branch": "feat/regroup",
    "created_at": "2026-09-19T10:59:28Z", "run_started_at": "2026-09-19T10:59:30Z",
    "updated_at": "2026-09-19T11:06:13Z", "html_url": "https://github.invalid/run/a",
}]}
CLOSED = [{"head_ref": "feat/regroup", "closed_at": "2026-09-19T11:05:51Z"}]


def write_gh(bin_dir: Path, pulls_body: str) -> None:
    """A `gh` that answers the runs query and runs `pulls_body` for the PR one."""
    path = bin_dir / "gh"
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(f"""\
        case "$2" in
          */actions/runs*) cat <<'JSON'
        {json.dumps(RUNS)}
        JSON
          ;;
          */pulls*) {pulls_body} ;;
          *) exit 1 ;;
        esac
        """))
    path.chmod(0o755)


def run_one_repo(tmp_path: Path, bin_dir: Path, group: str = "libraries") -> dict:
    state = tmp_path / "state"
    (state / "per-repo").mkdir(parents=True)
    result = subprocess.run(
        ["bash", "-c",
         'source "$1" >/dev/null 2>&1; time_one_repo_ci "ExampleOrg/ExampleRepo" "$2"',
         "ci_timing", str(SCRIPT), group],
        capture_output=True, text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path),
             "HEART_STATE_DIR": str(state), "NO_COLOR": "1"},
    )
    assert result.returncode == 0, result.stderr
    return json.loads((state / "per-repo" / "ExampleRepo.ci_timing.json").read_text())


@pytest.fixture
def bin_dir(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    return d


def test_closed_prs_reach_the_python_step(tmp_path, bin_dir):
    write_gh(bin_dir, f"echo '{json.dumps(CLOSED)}'")
    side = run_one_repo(tmp_path, bin_dir)
    assert side["error"] == ""
    assert side["events"] == []
    assert side["workflows"]["Tests"]["abandoned"] == 1


def test_a_failed_closed_pr_fetch_degrades_to_todays_behaviour(tmp_path, bin_dir):
    write_gh(bin_dir, "echo 'HTTP 403' >&2; exit 1")
    side = run_one_repo(tmp_path, bin_dir)
    assert side["error"] == ""                      # not a fetch failure
    assert [e["kind"] for e in side["events"]] == ["suspect_cancelled"]
    assert side["workflows"]["Tests"]["abandoned"] == 0


def test_an_empty_closed_pr_fetch_degrades_to_todays_behaviour(tmp_path, bin_dir):
    write_gh(bin_dir, "true")
    side = run_one_repo(tmp_path, bin_dir)
    assert side["error"] == ""
    assert len(side["events"]) == 1


# --- job coverage: a green run whose matrix was skipped is not a fast gate -----

FULL_S = [300, 304, 314, 323, 324, 332, 351, 501, 606]
SKIPPED_S = [38, 43, 43, 50, 59, 105]
CHANGES = {"name": "smoke / changes", "conclusion": "success"}
FULL_JOBS = [CHANGES, {"name": "smoke / smoke (3.12)", "conclusion": "success"},
             {"name": "smoke / smoke (3.13)", "conclusion": "success"}]
SKIPPED_JOBS = [CHANGES, {"name": "smoke / smoke", "conclusion": "skipped"}]


def write_mixed_gh(tmp_path: Path, bin_dir: Path, durations: list[tuple[int, list]],
                   jobs_fail: bool = False) -> None:
    """A `gh` serving one success run per ``(seconds, jobs)`` and logging its calls."""
    start = datetime.datetime(2026, 10, 24, tzinfo=datetime.timezone.utc)
    data = tmp_path / "gh-data"
    data.mkdir()
    runs = []
    for i, (seconds, jobs) in enumerate(durations, start=1):
        began = start - datetime.timedelta(hours=i)
        stamp, ended = (t.isoformat().replace("+00:00", "Z")
                        for t in (began, began + datetime.timedelta(seconds=seconds)))
        runs.append({"id": i, "name": "Smoke Tests", "conclusion": "success",
                     "status": "completed", "event": "push", "head_branch": "main",
                     "created_at": stamp, "run_started_at": stamp, "updated_at": ended,
                     "html_url": f"https://github.invalid/run/{i}"})
        (data / f"{i}.json").write_text(json.dumps(
            {"run_id": str(i), "total": len(jobs), "jobs": jobs}))
    (data / "runs.json").write_text(json.dumps({"workflow_runs": runs}))
    path = bin_dir / "gh"
    path.write_text(textwrap.dedent(f"""\
        #!/usr/bin/env bash
        echo "$*" >>"{data}/calls"
        for arg in "$@"; do
          case "$arg" in
            */actions/runs/*/jobs*)
              {"exit 1" if jobs_fail else ""}
              id="${{arg#*/actions/runs/}}"; cat "{data}/${{id%%/*}}.json"; exit ;;
            */actions/runs*) cat "{data}/runs.json"; exit ;;
            */pulls*) echo '[]'; exit ;;
          esac
        done
        exit 1
        """))
    path.chmod(0o755)


def _gate(sidecar: dict, history: list) -> dict:
    (gate,) = [g for g in ct.aggregate([sidecar], {}, "2026-10-25", "T",
                                       record_history=history)["gates"]
               if g["workflow"] == "Smoke Tests"]
    return gate


def _mixed() -> list[tuple[int, list]]:
    """The 15 observed runs: 9 ran both matrix legs, 6 only the classifier."""
    return [(s, FULL_JOBS) for s in FULL_S] + [(s, SKIPPED_JOBS) for s in SKIPPED_S]


def test_a_mixed_window_times_only_the_runs_that_executed_the_matrix(tmp_path, bin_dir):
    """The false 4.83x: 15 green runs, 6 of which skipped the matrix, against a
    63 s baseline from days when the skipped runs were the majority."""
    write_mixed_gh(tmp_path, bin_dir, _mixed())
    side = run_one_repo(tmp_path, bin_dir, "howto")
    entry = side["workflows"]["Smoke Tests"]
    assert entry["median_s"] == 324.0                       # mixed: 304.0
    assert entry["runs_counted"] == 9
    gate = _gate(side, [{"date": "2026-10-24", "gates": {
        "ExampleRepo/Smoke Tests": {"p50_s": 63.0, "runs": 17}}}])
    assert gate["state"] == "unknown"                       # neither a 4.83x warn nor green
    assert gate["prompt"] is None and gate["baseline_s"] is None
    # the three oldest are past the read bound
    assert entry["coverage"] == {"full": 9, "partial": 0, "skipped": 3, "unknown": 3}


def test_job_reads_are_bounded_and_unread_runs_stay_unknown(tmp_path, bin_dir):
    write_mixed_gh(tmp_path, bin_dir, [(300, FULL_JOBS)] * 40)
    side = run_one_repo(tmp_path, bin_dir, "howto")
    calls = (tmp_path / "gh-data" / "calls").read_text().splitlines()
    n = ct.COVERAGE_RUNS_PER_WORKFLOW
    assert sum("/jobs" in c for c in calls) == n
    assert side["workflows"]["Smoke Tests"]["coverage"] == {
        "full": n, "partial": 0, "skipped": 0, "unknown": 40 - n}


def test_failed_job_reads_are_insufficient_evidence_not_a_fetch_error(tmp_path, bin_dir):
    write_mixed_gh(tmp_path, bin_dir, _mixed(), jobs_fail=True)
    side = run_one_repo(tmp_path, bin_dir, "howto")
    assert side["error"] == ""
    entry = side["workflows"]["Smoke Tests"]
    assert entry["median_s"] is None and entry["coverage"]["unknown"] == 15
    assert _gate(side, [])["state"] == "unknown"
