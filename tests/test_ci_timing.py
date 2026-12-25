"""tests/test_ci_timing.py — CI wall-clock timing, drift, and hang events.

Fake repo/workflow names throughout (the tenant firewall): instance facts live
in `config/repos.yaml`, which is the declared surface, never in test data.
"""

from __future__ import annotations

import datetime
import itertools
import json

from heart.checks import ci_timing as ct

REPO = "RepoA"
ACTIONS = "https://github.invalid/OwnerX/RepoA/actions"
COHORT = "2:aaaaaaaaaaaa"      # one job set: these days are like for like
_IDS = itertools.count(1)


def _run(
    workflow="Gate One",
    conclusion="success",
    *,
    created="2026-08-20T09:00:00Z",
    started="2026-08-20T09:00:00Z",
    updated="2026-08-20T09:10:00Z",
    event="push",
    branch="main",
    url="https://github.invalid/run/1",
    status="completed",
):
    """A run in the REST /actions/runs shape."""
    return {
        "id": next(_IDS), "name": workflow, "display_title": "some commit subject",
        "conclusion": conclusion, "status": status, "event": event,
        "head_branch": branch, "created_at": created, "run_started_at": started,
        "updated_at": updated, "html_url": url,
    }


def _full(payload):
    """Job evidence saying every run of ``payload`` executed the same work."""
    return {str(r["id"]): [("test", "success")] for r in payload["workflow_runs"]}


def _cfg(tmp_path, extra: str = "") -> str:
    cfg = tmp_path / "repos.yaml"
    cfg.write_text(
        "required_workflows:\n"
        "  workspaces: ['Gate One', 'Gate Two']\n"
        "  libraries: ['Gate One']\n"
        "thresholds:\n"
        "  ci_timing:\n"
        "    yellow_factor: 1.5\n"
        "    min_delta_s: 120\n"
        "    history_cap: 30\n"
        + extra
    )
    return str(cfg)


# --- duration comes from run_started_at, never created_at -------------------

def test_duration_uses_run_started_at_not_created_at():
    """The re-attempt trap: a re-run keeps its ORIGINAL created_at, so
    created_at arithmetic reports multi-day durations for a ten-minute run."""
    reattempt = _run(
        created="2026-08-18T09:00:00Z",      # two days earlier — the trap
        started="2026-08-20T09:00:00Z",
        updated="2026-08-20T09:10:00Z",
    )
    assert ct.duration_s(ct.normalize_runs([reattempt])[0]) == 600.0


def test_reattempted_run_does_not_distort_the_median(tmp_path):
    payload = {"workflow_runs": [
        _run(updated="2026-08-20T09:10:00Z"),                     # 600s
        _run(created="2026-08-18T09:00:00Z",                      # re-attempt
             updated="2026-08-20T09:10:00Z", url="https://github.invalid/run/2"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), run_jobs=_full(payload))
    wf = side["workflows"]["Gate One"]
    assert wf["median_s"] == 600.0
    assert wf["max_s"] == 600.0          # never the multi-day created_at figure


def test_an_updated_at_rewritten_months_later_is_not_a_duration(tmp_path):
    """GitHub touches `updated_at` on runs ~3.5 months after they complete.
    Those runs must not enter the median, the PR median or the max."""
    touched = _run(started="2026-09-08T02:00:03Z", updated="2026-12-23T06:33:23Z",
                   event="pull_request", url="https://github.invalid/run/2")
    assert ct.duration_s(ct.normalize_runs([touched])[0]) is None

    payload = {"workflow_runs": [_run(), touched, touched]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), run_jobs=_full(payload))
    gate = side["workflows"]["Gate One"]
    assert (gate["median_s"], gate["max_s"], gate["runs_counted"]) == (600.0, 600.0, 1)
    assert gate["pr_median_s"] is None

    # Every run in the window touched: the gate is unmeasured, never slowed.
    payload = {"workflow_runs": [touched]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), run_jobs=_full(payload))
    history = [{"date": "2026-12-22", "gates": {"RepoA/Gate One": {"p50_s": 190.0}}}]
    gate = ct.aggregate([side], {}, "2026-12-23", "T", record_history=history)["gates"][0]
    assert gate["median_s"] is None and gate["state"] != "warn"


def test_a_long_release_run_is_still_timed():
    run = _run(started="2026-08-20T09:00:00Z", updated="2026-08-20T16:00:00Z")
    assert ct.duration_s(ct.normalize_runs([run])[0]) == 7 * 3600.0


def test_run_without_run_started_at_is_skipped():
    assert ct.duration_s({"run_started_at": "", "updated_at": "2026-08-20T09:10:00Z"}) is None


# --- medians over success runs only -----------------------------------------

def test_medians_are_success_only_and_split_by_event(tmp_path):
    payload = {"workflow_runs": [
        _run(updated="2026-08-20T09:10:00Z"),                                   # 600s push
        _run(updated="2026-08-20T09:05:00Z", event="pull_request", branch="f1"),  # 300s PR
        _run(updated="2026-08-20T09:15:00Z", event="pull_request", branch="f2"),  # 900s PR
        # A failure stops early; pooling it would make the gate look faster the
        # more it breaks.
        _run("Gate One", "failure", updated="2026-08-20T09:00:30Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), run_jobs=_full(payload))
    wf = side["workflows"]["Gate One"]
    assert wf["median_s"] == 600.0          # 300, 600, 900
    assert wf["pr_median_s"] == 600.0       # 300, 900
    assert wf["runs_counted"] == 3
    assert wf["conclusions"] == {"success": 3, "failure": 1, "cancelled": 0,
                                 "timed_out": 0}
    assert wf["actions_url"] == "https://github.com/OwnerX/RepoA/actions"


def test_queue_seconds_floor_at_zero():
    # A clock-skewed payload where the run "started" before it was created must
    # not produce a negative queue delay.
    assert ct.queue_s({"created_at": "2026-08-20T09:00:00Z",
                       "run_started_at": "2026-08-20T08:59:50Z"}) == 0.0
    assert ct.queue_s({"created_at": "2026-08-20T09:00:00Z",
                       "run_started_at": "2026-08-20T09:00:30Z"}) == 30.0


def test_queue_median_recorded(tmp_path):
    payload = {"workflow_runs": [
        _run(created="2026-08-20T08:59:00Z", started="2026-08-20T09:00:00Z",
             updated="2026-08-20T09:10:00Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), run_jobs=_full(payload))
    assert side["workflows"]["Gate One"]["queue_median_s"] == 60.0


# --- cancelled disambiguation ------------------------------------------------

def test_cancelled_pr_run_with_newer_same_branch_run_is_superseded(tmp_path):
    payload = {"workflow_runs": [
        _run("Gate One", "cancelled", event="pull_request", branch="feat/x",
             created="2026-08-20T09:00:00Z", updated="2026-08-20T09:01:00Z"),
        _run("Gate One", "success", event="pull_request", branch="feat/x",
             created="2026-08-20T09:30:00Z", started="2026-08-20T09:30:00Z",
             updated="2026-08-20T09:40:00Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    assert side["events"] == []                                   # benign
    assert side["workflows"]["Gate One"]["superseded"] == 1
    assert side["workflows"]["Gate One"]["conclusions"]["cancelled"] == 1


def test_cancelled_main_run_whose_successor_came_long_after_it_ended_is_suspect(tmp_path):
    """A newer run created ten minutes AFTER the cancelled one had already
    ended cannot be what cancelled it: a real kill, still an event."""
    payload = {"workflow_runs": [
        _run("Gate One", "cancelled", branch="main",
             created="2026-08-20T09:00:00Z", updated="2026-08-20T09:50:00Z"),
        _run("Gate One", "success", branch="main",
             created="2026-08-20T10:00:00Z", started="2026-08-20T10:00:00Z",
             updated="2026-08-20T10:10:00Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    (event,) = side["events"]
    assert event["kind"] == "suspect_cancelled"
    assert side["workflows"]["Gate One"]["superseded"] == 0


def test_superseded_main_push_burst_is_benign(tmp_path):
    """Modelled on a library Tests burst, 2026-10-17 20:01: four main pushes in
    seventeen seconds; the concurrency group cancelled the middle two the
    moment the next push's run was created (1 s before each cancelled run's
    recorded end). Benign supersession, not kill-timer events."""
    payload = {"workflow_runs": [
        _run("Gate One", "success", branch="main",
             created="2026-10-17T20:01:19Z", started="2026-10-17T20:01:19Z",
             updated="2026-10-17T20:16:22Z", url="https://github.invalid/run/4"),
        _run("Gate One", "cancelled", branch="main",
             created="2026-10-17T20:01:13Z", started="2026-10-17T20:01:13Z",
             updated="2026-10-17T20:01:20Z", url="https://github.invalid/run/3"),
        _run("Gate One", "cancelled", branch="main",
             created="2026-10-17T20:01:07Z", started="2026-10-17T20:01:07Z",
             updated="2026-10-17T20:01:14Z", url="https://github.invalid/run/2"),
        _run("Gate One", "success", branch="main",
             created="2026-10-17T20:01:02Z", started="2026-10-17T20:01:02Z",
             updated="2026-10-17T20:08:40Z", url="https://github.invalid/run/1"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    assert side["events"] == []
    assert side["workflows"]["Gate One"]["superseded"] == 2
    assert side["workflows"]["Gate One"]["conclusions"]["cancelled"] == 2


def test_superseded_main_run_counts_an_in_flight_successor(tmp_path):
    """The run that cancelled a main push is often still running when Heart
    looks; it has no conclusion yet but still proves the supersession."""
    payload = {"workflow_runs": [
        _run("Gate One", "", status="in_progress", branch="main",
             created="2026-10-17T20:01:19Z", started="2026-10-17T20:01:19Z",
             updated="2026-10-17T20:05:00Z"),
        _run("Gate One", "cancelled", branch="main",
             created="2026-10-17T20:01:13Z", started="2026-10-17T20:01:13Z",
             updated="2026-10-17T20:01:20Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    assert side["events"] == []
    assert side["workflows"]["Gate One"]["superseded"] == 1


def test_successor_within_the_slack_after_end_is_superseded():
    """Stamp granularity/ordering slack: a successor created just after the
    recorded end still counts; one minutes later does not."""
    cancelled = ct.normalize_runs([_run(
        "Gate One", "cancelled", branch="main",
        created="2026-10-17T20:00:00Z", updated="2026-10-17T20:01:00Z")])[0]
    def successor(created):
        return ct.normalize_runs([_run("Gate One", "success", branch="main",
                                       created=created)])[0]
    end = datetime.datetime(2026, 10, 17, 20, 1, tzinfo=datetime.timezone.utc)
    inside = (end + datetime.timedelta(seconds=ct.SUPERSEDE_SLACK_S - 1)
              ).isoformat().replace("+00:00", "Z")
    assert ct.classify_cancelled(cancelled, [cancelled, successor(inside)]) == "superseded"
    assert ct.classify_cancelled(
        cancelled, [cancelled, successor("2026-10-17T20:05:00Z")]) == "suspect"


def test_lone_cancelled_main_run_is_suspect(tmp_path):
    """No successor at all on main: a real kill or hang, an event."""
    payload = {"workflow_runs": [
        _run("Gate One", "cancelled", branch="main",
             created="2026-10-17T20:00:00Z", started="2026-10-17T20:00:00Z",
             updated="2026-10-17T20:45:00Z", url="https://github.invalid/run/5"),
        _run("Gate One", "success", branch="main",
             created="2026-10-17T19:00:00Z", started="2026-10-17T19:00:00Z",
             updated="2026-10-17T19:10:00Z"),
        # a newer run on ANOTHER branch, or of ANOTHER workflow, proves nothing
        _run("Gate One", "success", branch="feat/z",
             created="2026-10-17T20:10:00Z", started="2026-10-17T20:10:00Z",
             updated="2026-10-17T20:20:00Z"),
        _run("Gate Two", "success", branch="main",
             created="2026-10-17T20:10:00Z", started="2026-10-17T20:10:00Z",
             updated="2026-10-17T20:20:00Z"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    (event,) = side["events"]
    assert event["kind"] == "suspect_cancelled"
    assert event["run_url"] == "https://github.invalid/run/5"
    assert side["workflows"]["Gate One"]["superseded"] == 0


def test_cancelled_pr_run_with_no_successor_is_suspect(tmp_path):
    payload = {"workflow_runs": [
        _run("Gate One", "cancelled", event="pull_request", branch="feat/y",
             created="2026-08-20T09:00:00Z", updated="2026-08-20T09:55:00Z",
             url="https://github.invalid/run/77"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    (event,) = side["events"]
    assert event["kind"] == "suspect_cancelled"
    assert event["run_url"] == "https://github.invalid/run/77"
    assert event["prompt"] == (
        "Use the bug skill. kill timer: RepoA Gate One suspect_cancelled after 3300s on feat/y "
        "— https://github.invalid/run/77"
    )


def test_timed_out_is_always_an_event_with_its_prompt(tmp_path):
    payload = {"workflow_runs": [
        _run("Gate One", "timed_out", branch="main",
             started="2026-08-20T09:00:00Z", updated="2026-08-20T14:00:00Z",
             url="https://github.invalid/run/9"),
    ]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    (event,) = side["events"]
    assert event["kind"] == "timed_out"
    assert event["duration_s"] == 18000.0
    assert event["head_branch"] == "main"
    assert event["at"] == "2026-08-20T09:00:00Z"
    assert event["prompt"] == (
        "Use the bug skill. kill timer: RepoA Gate One timed_out after 18000s on main "
        "— https://github.invalid/run/9"
    )


# --- tracked workflow selection ---------------------------------------------

def test_extra_workflows_are_timed_beyond_the_required_set(tmp_path):
    cfg = _cfg(tmp_path,
               "performance:\n"
               "  extra_workflows:\n"
               "    - repo: RepoA\n"
               "      workflow: 'Nightly Thing'\n"
               "    - repo: RepoB\n"
               "      workflow: 'Other Thing'\n")
    assert ct.tracked_workflows("RepoA", "libraries", cfg) == ["Gate One", "Nightly Thing"]
    assert ct.tracked_workflows("RepoB", "libraries", cfg) == ["Gate One", "Other Thing"]
    assert ct.tracked_workflows("RepoA", "workspaces", cfg) == [
        "Gate One", "Gate Two", "Nightly Thing"]


def test_untracked_workflows_are_ignored(tmp_path):
    payload = {"workflow_runs": [_run("Some Other Workflow", "success")]}
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path))
    assert list(side["workflows"]) == ["Gate One"]
    assert side["workflows"]["Gate One"]["runs_counted"] == 0
    assert side["workflows"]["Gate One"]["median_s"] is None


# --- fetch errors ------------------------------------------------------------

def test_fetch_error_sidecar_records_the_reason_and_no_quiet(tmp_path):
    """"We could not ask" must never render as "all quiet"."""
    side = ct.build_sidecar(REPO, "libraries", "OwnerX",
                            {"workflow_runs": [_run()]}, "T",
                            config_path=_cfg(tmp_path), error="gh api exited 1")
    assert side["error"] == "gh api exited 1"
    assert side["workflows"] == {}
    assert side["events"] == []


def test_aggregate_reports_errored_repos(tmp_path):
    roll = ct.aggregate(
        [{"name": "RepoA", "error": "boom", "workflows": {}, "events": []}],
        {}, "2026-08-24", "T", ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert roll["errors"] == [{"repo": "RepoA", "error": "boom"}]
    assert roll["gates"] == []


# --- aggregate: drift needs BOTH gates ---------------------------------------

def _sidecar(median, workflow="Gate One", repo="RepoA"):
    return {
        "name": repo, "group": "libraries", "owner": "OwnerX", "error": "",
        "workflows": {workflow: {
            "median_s": median, "pr_median_s": median, "queue_median_s": 5.0,
            "max_s": median, "runs_counted": 6, "window_from": "2026-08-17T00:00:00Z",
            "conclusions": {"success": 6, "failure": 0, "cancelled": 0, "timed_out": 0},
            "superseded": 0, "cohort": COHORT, "actions_url": ACTIONS,
        }},
        "events": [],
    }


def _prev(history):
    return {"performance": {"history": history}}


def _hist(date, p50, key="RepoA/Gate One", runs=6):
    return {"date": date, "gates": {key: {"p50_s": p50, "runs": runs, "cohort": COHORT}}}


def test_drift_needs_ratio_and_absolute_delta():
    thr = {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30}
    # Both gates cleared: 600 -> 1200 is 2.0x and +600s.
    assert ct.classify_drift(1200.0, 600.0, thr)[0] == "warn"
    # Ratio alone (a fast gate jittering): 4.0x but only +30s.
    assert ct.classify_drift(40.0, 10.0, thr)[0] == "ok"
    # Absolute alone (a slow gate creeping): +300s but only 1.15x.
    assert ct.classify_drift(2300.0, 2000.0, thr)[0] == "ok"
    # No baseline at all → never a warn.
    assert ct.classify_drift(1200.0, None, thr)[0] == "ok"


def test_aggregate_flags_a_slowed_gate_with_its_prompt():
    prev = _prev([_hist("2026-08-22", 600.0), _hist("2026-08-23", 600.0)])
    roll = ct.aggregate([_sidecar(1200.0)], prev, "2026-08-24", "T",
                        {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30})
    (gate,) = roll["gates"]
    assert gate["state"] == "warn"
    assert gate["baseline_s"] == 600.0
    assert gate["prompt"] == (
        "Use the bug skill. smoke gate RepoA: Gate One median wall-clock rose 600s → 1200s "
        f"vs its recent history — {ACTIONS}"
    )


def test_aggregate_ok_gate_carries_no_prompt():
    prev = _prev([_hist("2026-08-23", 600.0)])
    roll = ct.aggregate([_sidecar(620.0)], prev, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    (gate,) = roll["gates"]
    assert gate["state"] == "ok"
    assert gate["prompt"] is None


def test_gates_are_never_fail_only_advisory():
    prev = _prev([_hist("2026-08-23", 10.0)])
    roll = ct.aggregate([_sidecar(9000.0)], prev, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert {g["state"] for g in roll["gates"]} <= {"ok", "warn"}


# --- aggregate: history roll-forward -----------------------------------------

def test_history_rolls_forward_and_replaces_todays_entry():
    prev = _prev([_hist("2026-08-23", 600.0), _hist("2026-08-24", 111.0)])
    roll = ct.aggregate([_sidecar(650.0)], prev, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    dates = [e["date"] for e in roll["history"]]
    assert dates == ["2026-08-23", "2026-08-24"]           # one entry per date
    assert roll["history"][-1]["gates"]["RepoA/Gate One"]["p50_s"] == 650.0
    # ...and the prior day is preserved verbatim.
    assert roll["history"][0]["gates"]["RepoA/Gate One"]["p50_s"] == 600.0


def test_history_re_render_is_idempotent():
    prev = _prev([_hist("2026-08-23", 600.0)])
    once = ct.aggregate([_sidecar(650.0)], prev, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    twice = ct.aggregate([_sidecar(650.0)], {"performance": once}, "2026-08-24", "T",
                         ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert once["history"] == twice["history"]


def test_history_cap_is_honoured():
    prev = _prev([_hist(f"2026-07-{d:02d}", 600.0) for d in range(1, 31)])
    roll = ct.aggregate([_sidecar(600.0)], prev, "2026-08-24", "T",
                        {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 5})
    assert len(roll["history"]) == 5
    assert roll["history"][-1]["date"] == "2026-08-24"


def test_missing_or_corrupt_prev_board_means_no_history():
    for prev in (None, {}, "not a board", {"performance": "nope"},
                 {"performance": {"history": "nope"}}):
        roll = ct.aggregate([_sidecar(600.0)], prev, "2026-08-24", "T",
                            ct.DEFAULT_CI_TIMING_THRESHOLDS)
        assert [e["date"] for e in roll["history"]] == ["2026-08-24"]
        # no baseline → never a warn, and never a green either
        assert roll["gates"][0]["state"] == "unknown"


def test_history_baseline_ignores_todays_entry():
    history = [_hist("2026-08-23", 600.0), _hist("2026-08-24", 5000.0)]
    assert ct.history_baseline(history, "RepoA/Gate One", "2026-08-24") == 600.0


def test_read_prev_board_degrades_on_bad_json(tmp_path):
    bad = tmp_path / "board.json"
    bad.write_text("<html>404</html>")
    assert ct.read_prev_board(bad) == {}
    assert ct.read_prev_board(tmp_path / "absent.json") == {}
    assert ct.read_prev_board("") == {}


# --- aggregate: events + summary ---------------------------------------------

def test_aggregate_concatenates_events_with_repo_context():
    side = _sidecar(600.0)
    side["events"] = [{"kind": "timed_out", "workflow": "Gate One",
                       "run_url": "u", "duration_s": 900.0, "head_branch": "main",
                       "at": "t", "prompt": "Use the bug skill. kill timer: RepoA ..."}]
    roll = ct.aggregate([side], {}, "2026-08-24", "T", ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert roll["events"][0]["repo"] == "RepoA"
    assert roll["events"][0]["prompt"].startswith("Use the bug skill. kill timer:")


def test_summary_line_counts_gates_slowdowns_and_events(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    prev = _prev([_hist("2026-08-23", 600.0)])
    side = _sidecar(1200.0)
    side["events"] = [{"kind": "timed_out", "workflow": "Gate One", "run_url": "u",
                       "duration_s": 1.0, "head_branch": "main", "at": "t",
                       "prompt": "p"}]
    roll = ct.aggregate([side], prev, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    line = ct.summary_line(roll)
    assert "1 gates timed, 1 slowed, 1 hang events" in line


def test_repo_summary_line_flags_unavailable(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    line = ct.repo_summary_line({"name": "RepoA", "error": "gh api exited 1",
                                 "workflows": {}, "events": []})
    assert "UNAVAILABLE" in line


# --- normalize / robustness ---------------------------------------------------

def test_normalize_keeps_pull_request_runs_and_every_branch():
    """ci_status filters to main; this check must NOT — the PR gate is the point."""
    payload = {"workflow_runs": [
        _run(event="pull_request", branch="feat/x"),
        _run(event="push", branch="main"),
    ]}
    assert len(ct.normalize_runs(payload)) == 2


def test_normalize_handles_garbage():
    assert ct.normalize_runs(None) == []
    assert ct.normalize_runs({}) == []
    assert ct.normalize_runs({"workflow_runs": [None, "x"]}) == []


def test_thresholds_load_from_config(tmp_path):
    thr = ct.load_thresholds(_cfg(tmp_path))
    assert thr == {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30}
    assert ct.load_thresholds(tmp_path / "absent.yaml") == ct.DEFAULT_CI_TIMING_THRESHOLDS


def test_real_config_declares_the_ci_timing_thresholds():
    """The shipped policy file must carry the block the check reads."""
    thr = ct.load_thresholds()
    assert thr["yellow_factor"] >= 1.0 and thr["min_delta_s"] >= 1
    assert thr["history_cap"] >= 2


# --- main wiring --------------------------------------------------------------

def test_main_writes_sidecar_then_aggregates(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    run = _run("Tests", "success", updated="2026-08-20T09:10:00Z")
    payload = json.dumps({"workflow_runs": [run]})
    jobs = tmp_path / "jobs.jsonl"
    jobs.write_text(json.dumps({"run_id": str(run["id"]), "total": 1, "jobs": [
        {"name": "unittest / unittest (3.12)", "conclusion": "success"}]}) + "\n")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(payload))
    rc = ct.main(["--name", "LibA", "--group", "libraries", "--owner", "OwnerX",
                  "--ts", "T", "--run-jobs", str(jobs),
                  "--out", str(per_repo / "LibA.ci_timing.json")])
    assert rc == 0
    side = json.loads((per_repo / "LibA.ci_timing.json").read_text())
    # Uses the real config/repos.yaml: libraries gate on "Tests".
    assert side["workflows"]["Tests"]["median_s"] == 600.0

    out = tmp_path / "ci_timing.json"
    # An EMPTY record dir keeps this hermetic: without it the call reads the
    # repo's live timings/gates.jsonl as its history (#208).
    rc = ct.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                  "--today", "2026-08-24", "--record-dir", str(tmp_path / "empty-record"),
                  "--out", str(out)])
    assert rc == 0
    roll = json.loads(out.read_text())
    assert roll["gates"][0]["repo"] == "LibA"
    assert roll["history"][-1]["date"] == "2026-08-24"
    assert "gates timed" in capsys.readouterr().out


def test_main_records_fetch_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    out = tmp_path / "RepoA.ci_timing.json"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    rc = ct.main(["--name", "RepoA", "--group", "libraries", "--ts", "T",
                  "--out", str(out), "--fetch-error", "gh api exited 1"])
    assert rc == 0
    side = json.loads(out.read_text())
    assert side["error"] == "gh api exited 1" and side["workflows"] == {}
    assert "UNAVAILABLE" in capsys.readouterr().out


def test_main_treats_unparseable_stdin_as_fetch_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    out = tmp_path / "RepoA.ci_timing.json"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("not json at all"))
    rc = ct.main(["--name", "RepoA", "--group", "libraries", "--ts", "T",
                  "--out", str(out)])
    assert rc == 0
    assert json.loads(out.read_text())["error"]
    capsys.readouterr()


# --- the committed record is the history source; the board is the fallback ---
#
# The published board.json is the same artifact this render produces, so a Pages
# gap loses it and nothing can recompute it. `timings/gates.jsonl` is the
# durable copy (see heart/timings.py) and it wins whenever it has anything.

def _record_history(p50):
    return [{"date": "2026-08-23", "gates": {f"{REPO}/Gate One":
                                             {"p50_s": p50, "runs": 9, "cohort": COHORT}}}]


def _prev_board_history(p50):
    return {"performance": {"history": [
        {"date": "2026-08-23", "gates": {f"{REPO}/Gate One":
                                         {"p50_s": p50, "runs": 9, "cohort": COHORT}}},
    ]}}


def _one_gate_sidecar(median_s):
    return {
        "name": REPO, "group": "workspaces", "owner": "OwnerX", "error": "",
        "ts": "T",
        "workflows": {"Gate One": {
            "median_s": median_s, "pr_median_s": None, "queue_median_s": None,
            "max_s": median_s, "runs_counted": 5, "window_from": "",
            "conclusions": {"success": 5}, "superseded": 0, "cohort": COHORT,
            "actions_url": ACTIONS,
        }},
        "events": [],
    }


def test_aggregate_prefers_the_committed_record_over_the_previous_board():
    thr = {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30}
    roll = ct.aggregate(
        [_one_gate_sidecar(900.0)],
        # The board would say the gate has always taken 900s — no drift.
        _prev_board_history(900.0), "2026-08-24", "T", thr,
        # The record says it took 300s yesterday — the drift is real.
        record_history=_record_history(300.0),
    )
    (gate,) = roll["gates"]
    assert gate["baseline_s"] == 300.0 and gate["state"] == "warn"


def test_aggregate_falls_back_to_the_previous_board_when_the_record_is_empty():
    thr = {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30}
    for record in (None, []):
        roll = ct.aggregate([_one_gate_sidecar(900.0)], _prev_board_history(300.0),
                            "2026-08-24", "T", thr, record_history=record)
        (gate,) = roll["gates"]
        assert gate["baseline_s"] == 300.0 and gate["state"] == "warn"


def test_the_rolled_forward_history_keeps_its_shape_whichever_source_was_used():
    """board.json's `performance.history` is the fallback cache AND the Brain
    board's sparkline input — the record must not change what it looks like."""
    thr = {"yellow_factor": 1.5, "min_delta_s": 120, "history_cap": 30}
    roll = ct.aggregate([_one_gate_sidecar(900.0)], {}, "2026-08-24", "T", thr,
                        record_history=_record_history(300.0))
    assert [h["date"] for h in roll["history"]] == ["2026-08-23", "2026-08-24"]
    assert roll["history"][-1]["gates"][f"{REPO}/Gate One"] == {
        "p50_s": 900.0, "runs": 5, "cohort": COHORT,
    }


def test_main_aggregate_reads_the_record_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    (per_repo / f"{REPO}.ci_timing.json").write_text(json.dumps(_one_gate_sidecar(900.0)))

    record = tmp_path / "timings"
    record.mkdir()
    (record / "gates.jsonl").write_text(json.dumps(_record_history(300.0)[0]) + "\n")

    out = tmp_path / "ci_timing.json"
    assert ct.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                    "--today", "2026-08-24", "--record-dir", str(record),
                    "--out", str(out)]) == 0
    (gate,) = json.loads(out.read_text())["gates"]
    assert gate["baseline_s"] == 300.0 and gate["state"] == "warn"
    capsys.readouterr()


def test_main_aggregate_compares_only_inside_the_current_epoch(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """#208: a boundary in timings/epochs.jsonl is where the world changed, and
    a p50 measured before it is not a baseline for one measured after it — the
    record lines dated before the boundary are simply invisible here."""
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    (per_repo / f"{REPO}.ci_timing.json").write_text(json.dumps(_one_gate_sidecar(900.0)))

    record = tmp_path / "timings"
    record.mkdir()
    (record / "epochs.jsonl").write_text(json.dumps({
        "date": "2026-09-05", "label": "legacy",
        "note": "the reference round before the rebuild",
    }) + "\n")
    # A fast gate before the boundary; a slow one after it. Taken together the
    # median baseline would be 450s and this run would read as a 2x regression.
    (record / "gates.jsonl").write_text("".join(
        json.dumps({"date": date,
                    "gates": {f"{REPO}/Gate One": {"p50_s": p50, "runs": 9,
                                                  "cohort": COHORT}}}) + "\n"
        for date, p50 in (("2026-09-03", 100.0), ("2026-09-05", 800.0))))

    out = tmp_path / "ci_timing.json"
    assert ct.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                    "--today", "2026-09-06", "--record-dir", str(record),
                    "--out", str(out)]) == 0
    roll = json.loads(out.read_text())
    (gate,) = roll["gates"]
    assert gate["baseline_s"] == 800.0 and gate["state"] == "ok"
    # ...and the pre-boundary day is not in the rolled-forward history either.
    assert [h["date"] for h in roll["history"]] == ["2026-09-05", "2026-09-06"]
    capsys.readouterr()


# --- a PR run cancelled because its PR closed is `abandoned`, not a suspect ---
#
# Closing a PR cancels its in-flight runs with no successor, and GitHub empties
# a run's `pull_requests` once the PR is closed, so closure comes from the
# repo's closed-PR feed (`--closed-prs`).

def _closed(branch, closed_at):
    return {"head_ref": branch, "closed_at": closed_at}


def _abandoned_payload():
    """Modelled on two workspace-test smoke PR runs, 2026-09-19: each was
    cancelled ~20 s after its PR closed unmerged, with no successor run."""
    return {"workflow_runs": [
        _run("Gate One", "cancelled", event="pull_request", branch="feat/regroup",
             created="2026-09-19T10:59:28Z", started="2026-09-19T10:59:30Z",
             updated="2026-09-19T11:06:13Z", url="https://github.invalid/run/a"),
        _run("Gate Two", "cancelled", event="pull_request", branch="feat/regroup",
             created="2026-09-19T10:59:26Z", started="2026-09-19T10:59:28Z",
             updated="2026-09-19T11:06:08Z", url="https://github.invalid/run/b"),
    ]}


def test_pr_runs_cancelled_by_their_pr_closing_are_abandoned(tmp_path):
    closed = [_closed("feat/regroup", "2026-09-19T11:05:51Z")]
    side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(), "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    assert side["events"] == []
    for workflow in ("Gate One", "Gate Two"):
        entry = side["workflows"][workflow]
        assert entry["abandoned"] == 1
        assert entry["superseded"] == 0
        assert entry["conclusions"]["cancelled"] == 1


def test_the_raw_rest_pulls_shape_is_accepted_too(tmp_path):
    closed = [{"head": {"ref": "feat/regroup"}, "closed_at": "2026-09-19T11:05:47Z"}]
    side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(), "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    assert side["events"] == []


def test_pr_cancel_with_its_pr_still_open_stays_suspect(tmp_path):
    """No closure in the feed (the PR is open): nobody's design, an event."""
    closed = [_closed("feat/other", "2026-09-19T11:05:51Z")]
    side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(), "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    assert [e["kind"] for e in side["events"]] == ["suspect_cancelled"] * 2
    assert side["workflows"]["Gate One"]["abandoned"] == 0


def test_pr_closed_ten_minutes_after_the_cancel_stays_suspect(tmp_path):
    closed = [_closed("feat/regroup", "2026-09-19T11:16:13Z")]
    side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(), "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    assert len(side["events"]) == 2
    assert side["workflows"]["Gate One"]["abandoned"] == 0


def test_a_closure_from_before_the_run_was_created_does_not_count(tmp_path):
    """An older PR on a reused branch name cannot have cancelled a later run."""
    closed = [_closed("feat/regroup", "2026-09-19T10:00:00Z")]
    side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(), "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    assert len(side["events"]) == 2


def test_closure_within_the_slack_after_the_end_counts_and_beyond_does_not():
    run = ct.normalize_runs([_run(
        "Gate One", "cancelled", event="pull_request", branch="feat/x",
        created="2026-10-17T20:00:00Z", updated="2026-10-17T20:01:00Z")])[0]
    end = datetime.datetime(2026, 10, 17, 20, 1, tzinfo=datetime.timezone.utc)
    inside = (end + datetime.timedelta(seconds=ct.SUPERSEDE_SLACK_S)
              ).isoformat().replace("+00:00", "Z")
    outside = (end + datetime.timedelta(seconds=ct.SUPERSEDE_SLACK_S + 1)
               ).isoformat().replace("+00:00", "Z")
    assert ct.classify_cancelled(run, [run], [_closed("feat/x", inside)]) == "abandoned"
    assert ct.classify_cancelled(run, [run], [_closed("feat/x", outside)]) == "suspect"


def test_missing_or_empty_closed_pr_feed_keeps_todays_behaviour(tmp_path):
    for feed in (None, [], {}, "garbage", [None, {"head_ref": "feat/regroup"}]):
        side = ct.build_sidecar(REPO, "workspaces", "OwnerX", _abandoned_payload(),
                                "T", config_path=_cfg(tmp_path), closed_prs=feed)
        assert [e["kind"] for e in side["events"]] == ["suspect_cancelled"] * 2
        assert side["workflows"]["Gate One"]["abandoned"] == 0


def test_main_push_cancel_never_uses_the_abandoned_rule(tmp_path):
    payload = {"workflow_runs": [
        _run("Gate One", "cancelled", event="push", branch="main",
             created="2026-09-19T10:59:28Z", started="2026-09-19T10:59:30Z",
             updated="2026-09-19T11:06:13Z"),
    ]}
    closed = [_closed("main", "2026-09-19T11:05:51Z")]
    side = ct.build_sidecar(REPO, "libraries", "OwnerX", payload, "T",
                            config_path=_cfg(tmp_path), closed_prs=closed)
    (event,) = side["events"]
    assert event["kind"] == "suspect_cancelled"
    assert side["workflows"]["Gate One"]["abandoned"] == 0


def test_superseded_wins_over_abandoned():
    """A run with both a successor and a later closure counts once, as superseded."""
    run, successor = ct.normalize_runs([
        _run("Gate One", "cancelled", event="pull_request", branch="feat/x",
             created="2026-10-17T20:00:00Z", updated="2026-10-17T20:01:00Z"),
        _run("Gate One", "success", event="pull_request", branch="feat/x",
             created="2026-10-17T20:00:59Z"),
    ])
    assert ct.classify_cancelled(
        run, [run, successor], [_closed("feat/x", "2026-10-17T20:00:30Z")]
    ) == "superseded"


def test_aggregate_carries_the_abandoned_count():
    side = _sidecar(600.0)
    side["workflows"]["Gate One"]["abandoned"] = 2
    roll = ct.aggregate([side], {}, "2026-08-24", "T", ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert roll["gates"][0]["abandoned"] == 2
    # an older sidecar without the key reads as zero
    roll = ct.aggregate([_sidecar(600.0)], {}, "2026-08-24", "T",
                        ct.DEFAULT_CI_TIMING_THRESHOLDS)
    assert roll["gates"][0]["abandoned"] == 0


def test_main_reads_the_closed_pr_file_and_degrades_without_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    payload = json.dumps({"workflow_runs": [
        _run("Tests", "cancelled", event="pull_request", branch="feat/regroup",
             created="2026-09-19T10:59:28Z", started="2026-09-19T10:59:30Z",
             updated="2026-09-19T11:06:13Z"),
    ]})
    feed = tmp_path / "closed.json"
    feed.write_text(json.dumps([_closed("feat/regroup", "2026-09-19T11:05:51Z")]))
    out = tmp_path / "LibA.ci_timing.json"
    for closed_arg, n_events in ((str(feed), 0), ("", 1),
                                 (str(tmp_path / "missing.json"), 1)):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(payload))
        rc = ct.main(["--name", "LibA", "--group", "libraries", "--owner", "OwnerX",
                      "--ts", "T", "--closed-prs", closed_arg, "--out", str(out)])
        assert rc == 0
        side = json.loads(out.read_text())
        assert side["error"] == ""
        assert len(side["events"]) == n_events
    capsys.readouterr()


# --- absolute budgets (heart/budgets.py, #378) --------------------------------
def test_aggregate_gates_carry_a_stable_id_and_a_budget_record():
    from heart import budgets

    bud = budgets.validate({"gate_s": 480})
    roll = ct.aggregate([_sidecar(900.0), _sidecar(100.0, workflow="Gate Two")],
                        {}, "2026-11-28", "T", budgets=bud)
    slow, quick = roll["gates"]
    assert slow["id"] == "gate:RepoA/Gate One"
    assert slow["budget"] == {"state": "over_budget", "budget_s": 480.0, "leave_s": 384.0,
                              "measured_s": 900.0, "last_measured_at": "2026-11-28",
                              "since": "2026-11-28"}
    assert quick["budget"]["state"] == "within"
    assert slow["state"] == "unknown"  # the drift state is untouched: no history yet
    assert roll["budgets"] == bud


def test_aggregate_gate_in_the_band_keeps_the_previous_boards_state():
    prev = {"performance": {"over_budget": [
        {"id": "gate:RepoA/Gate One", "since": "2026-11-20"}]}}
    (gate,) = ct.aggregate([_sidecar(450.0)], prev, "2026-11-28", "T")["gates"]
    assert gate["budget"]["state"] == "over_budget"
    assert gate["budget"]["since"] == "2026-11-20"


# --- job coverage: only runs that executed the same jobs are compared ---------

SUPPORT_CFG = "performance:\n  support_jobs:\n    'Gate One': [classify]\n"
CLASSIFY = ("call / classify", "success")
LEG_A, LEG_B = ("call / work (3.12)", "success"), ("call / work (3.13)", "success")
FULL = [CLASSIFY, LEG_A, LEG_B]
SKIPPED = [CLASSIFY, ("call / work", "skipped")]
PARTIAL = [CLASSIFY, LEG_A, ("call / work (3.13)", "skipped")]


def _window(tmp_path, *timed):
    """The Gate One entry for ``(seconds, jobs or None)`` runs, newest first."""
    start = datetime.datetime(2026, 8, 20, tzinfo=datetime.timezone.utc)
    runs, jobs = [], {}
    for i, (seconds, names) in enumerate(timed):
        began = start - datetime.timedelta(hours=i)
        ended = began + datetime.timedelta(seconds=seconds)
        run = _run(created=began.isoformat(), started=began.isoformat(),
                   updated=ended.isoformat())
        runs.append(run)
        if names is not None:
            jobs[str(run["id"])] = names
    return ct.build_sidecar(REPO, "libraries", "OwnerX", {"workflow_runs": runs}, "T",
                            config_path=_cfg(tmp_path, SUPPORT_CFG), run_jobs=jobs)


def _judge(side, history=()):
    (gate,) = ct.aggregate([side], {}, "2026-08-24", "T",
                           ct.DEFAULT_CI_TIMING_THRESHOLDS,
                           record_history=list(history))["gates"]
    return gate


def _day(date, side, p50=None):
    """The history line a day that measured ``side`` would have left."""
    entry = side["workflows"]["Gate One"]
    return {"date": date, "gates": {f"{REPO}/Gate One": {
        "p50_s": p50 or entry["median_s"], "runs": 9, "cohort": entry["cohort"]}}}


def test_the_observed_mix_is_timed_on_its_nine_full_runs(tmp_path):
    full = [(s, FULL) for s in (300, 304, 314, 323, 324, 332, 351, 501, 606)]
    skipped = [(s, SKIPPED) for s in (38, 43, 43, 50, 59, 105)]
    mixed = [r for pair in itertools.zip_longest(full, skipped) for r in pair if r]
    side = _window(tmp_path, *mixed)
    entry = side["workflows"]["Gate One"]
    assert entry["median_s"] == 324.0 and entry["runs_counted"] == 9
    assert entry["coverage"] == {"full": 9, "partial": 0, "skipped": 6, "unknown": 0}
    assert entry["conclusions"]["success"] == 15            # the raw mix stays visible
    # a baseline from before coverage was read is not comparable, at any value
    old = {"date": "2026-08-23", "gates": {f"{REPO}/Gate One": {"p50_s": 63.0, "runs": 17}}}
    gate = _judge(side, [old])
    assert gate["state"] == "unknown" and gate["ratio"] is None
    assert "no recorded day with the same job coverage" in gate["reason"]
    # ...and it neither shifts nor resets the comparable days beside it
    gate = _judge(side, [old, _day("2026-08-22", side, 320.0)])
    assert gate["baseline_s"] == 320.0 and gate["state"] == "ok" and "reason" not in gate


def test_an_all_skipped_window_is_insufficient_evidence(tmp_path):
    history = [_day("2026-08-23", _window(tmp_path, (300, FULL)))]
    side = _window(tmp_path, (40, SKIPPED), (50, SKIPPED))
    entry = side["workflows"]["Gate One"]
    assert entry["median_s"] is None and entry["cohort"] == ""
    gate = _judge(side, history)
    assert gate["state"] == "unknown"
    assert "(2 skipped)" in gate["reason"]


def test_missing_job_evidence_is_unknown_and_never_timed(tmp_path):
    side = _window(tmp_path, (300, None), (310, None))
    assert side["workflows"]["Gate One"]["median_s"] is None
    assert _judge(side)["state"] == "unknown"
    # one unread run beside read ones only leaves the sample
    entry = _window(tmp_path, (9000, None), (300, FULL))["workflows"]["Gate One"]
    assert entry["median_s"] == 300.0
    assert entry["coverage"] == {"full": 1, "partial": 0, "skipped": 0, "unknown": 1}


def test_a_partial_matrix_is_not_pooled_with_full_runs(tmp_path):
    entry = _window(tmp_path, (150, PARTIAL), (300, FULL), (160, [CLASSIFY, LEG_A]),
                    (310, FULL))["workflows"]["Gate One"]
    assert entry["median_s"] == 305.0
    assert entry["coverage"] == {"full": 2, "partial": 2, "skipped": 0, "unknown": 0}


def test_a_changed_matrix_starts_a_new_comparison(tmp_path):
    before = _window(tmp_path, (300, FULL))
    after = _window(tmp_path, (900, [CLASSIFY, LEG_A]), (300, FULL))
    assert after["workflows"]["Gate One"]["median_s"] == 900.0   # the gate as it is now
    assert _judge(after, [_day("2026-08-23", before)])["state"] == "unknown"


def test_a_job_switched_off_for_the_repo_is_not_missing_work(tmp_path):
    jobs = [LEG_A, ("call / extra", "skipped")]
    entry = _window(tmp_path, (300, jobs), (320, jobs))["workflows"]["Gate One"]
    assert entry["coverage"]["full"] == 2 and entry["median_s"] == 310.0


def test_a_true_slowdown_of_full_runs_still_warns(tmp_path):
    history = [_day("2026-08-23", _window(tmp_path, (300, FULL)))]
    slow = _window(tmp_path, (700, FULL), (40, SKIPPED), (720, FULL))
    gate = _judge(slow, history)
    assert (gate["state"], gate["baseline_s"], gate["median_s"]) == ("warn", 300.0, 710.0)
    assert "300s → 710s" in gate["prompt"]
    # equivalent work inside the thresholds stays ok
    assert _judge(_window(tmp_path, (400, FULL)), history)["state"] == "ok"


def test_only_complete_job_lists_are_evidence():
    page = {"run_id": "1", "total": 2, "jobs": [{"name": "a", "conclusion": "success"}]}
    second = {**page, "jobs": [{"name": "b", "conclusion": "skipped"}]}
    lines = [json.dumps(page), json.dumps(second),                       # two pages
             json.dumps({**page, "run_id": "2"}),                        # a page missing
             json.dumps({"run_id": "3", "total": 1,
                         "jobs": [{"name": "a", "conclusion": None}]}),  # not concluded
             json.dumps({"run_id": "4", "total": 0, "jobs": []}), "not json"]
    assert ct.parse_run_jobs("\n".join(lines)) == {
        "1": [("a", "success"), ("b", "skipped")]}


def test_the_board_never_shows_unknown_coverage_as_green(tmp_path):
    from heart import dashboard, monitoring

    rollup = ct.aggregate([_window(tmp_path, (40, SKIPPED))], {}, "2026-08-24",
                          "2026-08-24T05:00:00+00:00")
    sections = []
    block = dashboard._performance_sections({"ci_timing": rollup}, sections)
    (section,) = sections
    assert section.state == dashboard.INFO
    assert "1 without comparable evidence" in section.summary
    assert "insufficient evidence" in section.timing_html
    assert block["gates"][0]["state"] == "unknown"
    assert monitoring.status(block["gates"][0]["state"]) == "grey"
    assert monitoring.status(section.state) == "grey"
