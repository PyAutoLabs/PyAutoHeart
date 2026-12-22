"""tests/test_heart_health_wiring.py — the daily cloud job stays wired.

The checks in `heart/checks/*.sh` are only observations if something runs them.
These tests parse heart-health.yml so a check silently dropped from the cloud
step — or a permission/token the artifact ingest needs going missing — fails
loudly here rather than as a board row that quietly stops updating.

PyYAML parses the bare `on:` key as boolean True, hence the `data[True]` reads
in the sibling wiring test; nothing here needs the triggers.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
CHECKS = Path(__file__).resolve().parent.parent / "heart" / "checks"


def _job():
    data = yaml.safe_load((WORKFLOWS / "heart-health.yml").read_text())
    return data, data["jobs"]["heart-health"]


def _cloud_step(job):
    for step in job["steps"]:
        if "Run cloud-safe checks" in step.get("name", ""):
            return step
    raise AssertionError("no cloud-safe checks step in heart-health.yml")


def test_the_cloud_step_runs_every_api_only_check():
    _, job = _job()
    body = _cloud_step(job)["run"]
    for script in ("ci_status.sh", "open_prs.sh", "ci_timing.sh",
                   "no_run_census.sh", "smoke_timings.sh"):
        assert f"bash heart/checks/{script}" in body
        assert (CHECKS / script).is_file()


def test_the_job_can_read_actions_artifacts():
    """The artifact list/download endpoints need `actions: read` — even for the
    repo's own artifacts, and the default grant does not include it."""
    data, _ = _job()
    assert data["permissions"]["actions"] == "read"


def test_the_cloud_step_uses_the_minted_app_token_without_fallback():
    """Cross-repo artifact downloads need a token with actions:read on THAT
    repo. The job mints an owner-wide read-only App token for it; there is no
    fallback to the repo-scoped token — a missing credential fails the job."""
    _, job = _job()
    mint = next(s for s in job["steps"] if s.get("id") == "app_token")
    assert mint["uses"].startswith("actions/create-github-app-token@")
    assert mint["with"]["permission-actions"] == "read"
    assert "repositories" not in mint["with"]
    token = _cloud_step(job)["env"]["GH_TOKEN"]
    assert token == "${{ steps.app_token.outputs.token }}"
    assert "||" not in token


def test_the_snapshot_folds_in_the_smoke_timings_rollup():
    """A rollup nothing aggregates is a file, not a board row."""
    state_py = (Path(__file__).resolve().parent.parent / "heart" / "state.py").read_text()
    assert '"smoke_timings": _read_json_or_default(' in state_py
    assert '"smoke_timings.json"' in state_py


# --- the permanent timing record is appended and committed -------------------

def _step_index(job, needle):
    for i, step in enumerate(job["steps"]):
        if needle in step.get("name", ""):
            return i
    raise AssertionError(f"no step named like {needle!r} in heart-health.yml")


def test_the_record_append_sits_between_the_checks_and_the_aggregate():
    """Ordering is the whole safety argument: the checks' aggregate passes have
    already read the record for their baselines (and neither can be fooled by
    today's own line), so appending here is safe — and it lets the render
    census a record that already includes today."""
    _, job = _job()
    checks = _step_index(job, "Run cloud-safe checks")
    append = _step_index(job, "Append today's observations to the timing record")
    aggregate = _step_index(job, "Aggregate snapshot + compute readiness verdict")
    assert checks < append < aggregate
    body = job["steps"][append]["run"]
    assert "python -m heart.timings append" in body
    assert '--ci-timing "$HEART_STATE_DIR/ci_timing.json"' in body
    assert '--smoke-timings "$HEART_STATE_DIR/smoke_timings.json"' in body


def test_the_verdict_is_recorded_after_readiness_and_before_every_render():
    """Before the render, so board.json's `first_seen` includes this reading;
    and a failed append is reported without stopping the board (#417)."""
    _, job = _job()
    readiness = _step_index(job, "compute readiness verdict")
    append = _step_index(job, "Append the verdict to its history")
    renders = [i for i, s in enumerate(job["steps"]) if "heart.dashboard" in s.get("run", "")]
    commit = _step_index(job, "timing record (own repo only")
    assert "readiness.run()" in job["steps"][readiness]["run"]
    assert readiness < append < min(renders) <= max(renders) < commit
    command, _, fallback = job["steps"][append]["run"].partition("||")
    assert "python -m heart.verdict_history append" in command
    assert fallback.strip().startswith('echo "::warning')


def test_only_heart_health_writes_the_verdict_history():
    writers = [p.name for p in WORKFLOWS.glob("*.yml") if "heart.verdict_history" in p.read_text()]
    assert writers == ["heart-health.yml"]


def test_the_commit_step_carries_the_record_beside_the_readme_block():
    """A record nothing commits is a tempfile, not a record."""
    _, job = _job()
    step = job["steps"][_step_index(job, "timing record (own repo only")]
    body = step["run"]
    assert "git add README.md timings/" in body
    assert 'git status --porcelain README.md timings/' in body
    assert "docs(heart): daily board block + timing record [skip ci]" in body


def test_the_two_checks_read_the_record_before_the_previous_board():
    """The published board is the fallback; the committed record is the source
    of truth — a Pages gap must not lose the history any more."""
    for script in ("ci_timing.sh", "smoke_timings.sh"):
        body = (CHECKS / script).read_text()
        assert '--record-dir "$HEART_HOME/timings"' in body


def test_the_snapshot_folds_in_the_record_census():
    state_py = (Path(__file__).resolve().parent.parent / "heart" / "state.py").read_text()
    assert '"timings_record": _read_json_or_default(' in state_py
    assert '"timings_record.json"' in state_py


# --- the unit-timings ingest is wired the same way (#206) --------------------

def test_the_cloud_step_runs_the_unit_timings_ingest():
    """The libraries' per-test artifact needs the same daily ingest the
    workspaces' per-script one gets, or the two board rows go back to sleep."""
    _, job = _job()
    assert "bash heart/checks/unit_timings.sh" in _cloud_step(job)["run"]
    assert (CHECKS / "unit_timings.sh").is_file()


def test_the_append_step_records_the_unit_slice():
    _, job = _job()
    body = job["steps"][_step_index(job, "Append today's observations")]["run"]
    assert '--unit-timings "$HEART_STATE_DIR/unit_timings.json"' in body


def test_unit_timings_reads_the_record_for_baselines_and_the_board_only_for_budgets():
    """The committed record is the ONLY drift baseline for this check. The
    previous board is passed solely as the absolute-budget hysteresis memory
    (heart/budgets.py, #378) and never moves a drift comparison."""
    from heart.checks import unit_timings as ut

    body = (CHECKS / "unit_timings.sh").read_text()
    assert '--record-dir "$HEART_HOME/timings"' in body
    assert '--prev-board "$prev"' in body
    side = {"name": "R", "error": "", "legs": [{
        "python": "3.12", "run_id": 7, "run_url": "u", "at": "2026-11-28T10:00:00Z",
        "error": "", "cache": {}, "suite": {}, "slowest": [{"nodeid": "t::a", "seconds": 9.0}],
        "import": None}]}
    board = {"performance": {"unit": {"tests": [
        {"repo": "R", "python": "3.12", "nodeid": "t::a", "seconds": 1.0, "run_id": 6}]}}}
    (with_board,) = ut.aggregate([side], "T", prev_board=board)["tests"]
    (without,) = ut.aggregate([side], "T")["tests"]
    assert with_board["state"] == without["state"] == "ok"
    assert with_board["prev_s"] is None and with_board["ratio"] is None


def test_the_snapshot_folds_in_the_unit_timings_rollup():
    state_py = (Path(__file__).resolve().parent.parent / "heart" / "state.py").read_text()
    assert '"unit_timings": _read_json_or_default(' in state_py
    assert '"unit_timings.json"' in state_py


def test_cloud_reads_validation_before_aggregation():
    _, job = _job()
    body = _cloud_step(job)['run']
    assert 'python -m heart.checks.test_run' in body
    assert 'python -m heart.checks.cloud_validation' in body
    assert _step_index(job, 'Run cloud-safe checks') < _step_index(job, 'Aggregate snapshot')


# --- event triggers refresh the feed (PyAutoHeart#340) ----------------------

def _triggers(name):
    # PyYAML parses the bare `on:` key as boolean True.
    return yaml.safe_load((WORKFLOWS / name).read_text())[True]


def test_the_daily_cron_stays_as_the_backstop():
    on = _triggers("heart-health.yml")
    assert on["schedule"] == [{"cron": "0 5 * * *"}]
    assert "workflow_dispatch" in on


def test_a_heart_refresh_dispatch_and_a_release_rehearsal_refresh_the_feed():
    on = _triggers("heart-health.yml")
    assert on["repository_dispatch"] == {"types": ["heart-refresh"]}
    assert on["workflow_run"]["workflows"] == ["Release Integrate"]
    assert on["workflow_run"]["types"] == ["completed"]
    # The watched workflow exists under that exact display name.
    names = {yaml.safe_load(p.read_text()).get("name") for p in WORKFLOWS.glob("*.yml")}
    assert "Release Integrate" in names


def test_bursts_of_events_coalesce_rather_than_cancel_a_publish():
    data, _ = _job()
    assert data["concurrency"]["cancel-in-progress"] is False


def test_library_ci_on_main_sends_the_heart_refresh_event():
    """The sender lives in the reusable library gate every library calls, so a
    library merge refreshes the feed with no edit in the library repos."""
    jobs = yaml.safe_load((WORKFLOWS / "lib-tests.yml").read_text())["jobs"]
    job = jobs["heart-refresh"]
    assert set(job["needs"]) == {"unittest", "unittest-nojax"}
    cond = job["if"]
    assert "always()" in cond
    assert "github.event_name == 'push'" in cond
    assert "github.ref == 'refs/heads/main'" in cond
    # Never reds the library's required check.
    assert job["continue-on-error"] is True
    mint = next(s for s in job["steps"] if s.get("id") == "app_token")
    assert mint["with"]["permission-contents"] == "write"
    send = job["steps"][-1]["run"]
    assert "/PyAutoHeart/dispatches" in send
    assert "event_type=heart-refresh" in send
    # The event type sent is the one heart-health.yml listens for.
    assert "heart-refresh" in _triggers("heart-health.yml")["repository_dispatch"]["types"]


# --- own-repo pushes go as the bot App (PyAutoHands#341) --------------------
#
# `main` is under the M2.2 ruleset. Its bypass can name the pyautolabs-bot App
# but never GitHub Actions, so a GITHUB_TOKEN push to main would be refused.

_PUSH_JOBS = {"heart-health.yml": "heart-health", "token_push_check.yml": "token-push"}


def _push_wiring(name, commit_needle):
    data = yaml.safe_load((WORKFLOWS / name).read_text())
    steps = data["jobs"][_PUSH_JOBS[name]]["steps"]
    mint_i = next(i for i, s in enumerate(steps) if s.get("id") == "push_token")
    commit_i = next(i for i, s in enumerate(steps) if commit_needle in s.get("name", ""))
    return data, steps, steps[mint_i], steps[commit_i], mint_i, commit_i


def _assert_bot_push(name, commit_needle):
    data, steps, mint, commit, mint_i, commit_i = _push_wiring(name, commit_needle)
    # GITHUB_TOKEN can no longer write, so a leftover push fails loudly.
    assert data["permissions"]["contents"] == "read"
    # No persisted GITHUB_TOKEN header to shadow the App credential.
    assert steps[0]["uses"].startswith("actions/checkout@")
    assert steps[0]["with"]["persist-credentials"] is False
    # A write token scoped to this repo alone, minted right before the push.
    assert mint["uses"].startswith("actions/create-github-app-token@v3")
    assert mint["with"]["repositories"] == "PyAutoHeart"
    assert mint["with"]["permission-contents"] == "write"
    assert mint["if"] == commit["if"]
    assert mint_i == commit_i - 1
    token = commit["env"]["GH_TOKEN"]
    assert token == "${{ steps.push_token.outputs.token }}"
    assert "||" not in token
    body = commit["run"]
    assert "gh auth setup-git" in body
    assert body.index("gh auth setup-git") < body.index("git push")
    assert "346909844+pyautolabs-bot[bot]@users.noreply.github.com" in body
    assert "github-actions[bot]" not in body
    assert "[skip ci]" in body


def test_the_board_commit_pushes_as_the_bot_app():
    _assert_bot_push("heart-health.yml", "timing record (own repo only")
    # The read-only owner-wide mint for the checks is untouched.
    _, job = _job()
    read = next(s for s in job["steps"] if s.get("id") == "app_token")
    assert read["with"]["permission-contents"] == "read"


def test_the_token_push_sidecar_pushes_as_the_bot_app():
    _assert_bot_push("token_push_check.yml", "Commit the sidecar")
    _, steps, _, commit, _, _ = _push_wiring("token_push_check.yml", "Commit the sidecar")
    assert "for attempt in 1 2 3" in commit["run"]
    assert commit["if"] == "github.event_name != 'pull_request'"


# --- the CLI-noise slice (M7c) -----------------------------------------------

def test_unit_timings_reads_cli_noise_from_its_own_downloads():
    """No second listing: the noise reader is handed unit_timings' listing and
    downloads, per repo (a listing failure included), and the rollup is
    folded after unit_timings' own aggregate."""
    body = (CHECKS / "unit_timings.sh").read_text()
    assert body.count('gh api "repos/') == 2   # the listing and the /zip, as before
    per_repo = body.split("rm -rf \"$downloads\"")[0]
    assert "python3 -m heart.checks.cli_noise" in per_repo
    assert '--listing "$listing" --downloads "$downloads"' in per_repo
    assert '--fetch-error "$fetch_error" --sidecar-dir' in body
    tail = body.split("check_unit_timings_all()")[1]
    assert tail.index("heart.checks.unit_timings") < tail.index("heart.checks.cli_noise")
    assert '--out "$HEART_STATE_DIR/cli_noise.json"' in tail


def test_smoke_timings_reads_cli_noise_without_a_new_listing_call():
    body = (CHECKS / "smoke_timings.sh").read_text()
    assert body.count('gh api "repos/') == 2
    assert "heart.checks.cli_noise" in body and "--source smoke" in body


def test_the_append_step_records_the_noise_history_and_the_commit_carries_it():
    _, job = _job()
    body = job["steps"][_step_index(job, "Append today's observations")]["run"]
    assert '--cli-noise "$HEART_STATE_DIR/cli_noise.json"' in body
    commit = job["steps"][_step_index(job, "timing record (own repo only")]["run"]
    assert "git add README.md timings/" in commit and "timings/noise/" in commit


def test_the_snapshot_folds_in_the_cli_noise_rollup():
    state_py = (Path(__file__).resolve().parent.parent / "heart" / "state.py").read_text()
    assert '"cli_noise": _read_json_or_default(HEART_STATE_DIR / "cli_noise.json", {})' in state_py
