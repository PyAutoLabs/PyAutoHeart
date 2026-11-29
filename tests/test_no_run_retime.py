"""tests/test_no_run_retime.py — the weekly re-time of parked SLOW scripts (M2).

Fake repo names throughout (the tenant firewall): RepoT stands for the
workspace_test repo, RepoW and RepoG for two user workspaces. TODAY_ROWS are
the live census's 13 SLOW rows as of 2026-11-29, reasons verbatim except that
repo and library names are neutralised.
"""

from __future__ import annotations

import datetime
import io
import json

import pytest

from heart.checks import no_run_retime as nrr

TODAY_ROWS = [
    ("RepoG", "imaging/features/shapelets/modeling", "2026-07-14", "real-search JAX shapelet fit exceeds the 1800s mode=release cap (>30min); speedup tracked by the Profiling Agent (PyAutoHeart#72). Not a bug."),
    ("RepoW", "cluster/start_here", "2026-07-22", "hits the full 1800s mode=release cap in workspace-validation (PyAutoHeart run 29912642195). Script-specific, not a shard-wide problem: every other cluster script passes, the next-slowest being lenstool/modeling.py at 137.8s. Consistent with cluster scripts being known un-smoke-able (>500s even in TEST_MODE). Not yet profiled — SLOW-skipped to unblock the release; remove once the cost is found and fixed (RepoW#314)."),
    ("RepoW", "multi_galaxy/features/advanced/shapelets/modeling.py", "2026-10-08", "hit the 1800s mode=release cap in the 2026.10.7.1 release smoke job (PyAutoHands run 37653172766, run_smoke_tests 3.12 RepoW: TIMEOUT at 1805s; the other 41 listed scripts passed). Real-search JAX shapelet fit, the same cost as its autogalaxy sibling imaging/features/shapelets/modeling (SLOW-skipped in RepoG#131). Passes in ~15s under profile_smoke (PYAUTO_TEST_MODE=2), so the cost is the release-profile sampler, not a bug. Not yet profiled - SLOW-skipped to unblock the release; remove once the cost is found and fixed (RepoW#586)."),
    ("RepoW", "multi_galaxy/start_here", "2026-09-18", "blocked two consecutive release runs after RepoW#554 (2026-09-17) swapped it off the simulated `simple` dataset onto the real SDSS J1011+0143 ACS/WFC F814W frame. On the profile defaults it hit the 1800s mode=release cap (PyAutoHeart run 35319361459, \"1 timeout\"); with a per-script BUILD_SCRIPT_TIMEOUT of 3600s AND PYAUTO_SMALL_DATASETS lifted (#563, reverted here) the runner died at ~1478s on a shutdown signal (exit 143, PyAutoHeart run 35372831809) before either cap could fire — consistent with the uncapped real frame exhausting runner memory, though that is inferred, not measured. Not yet profiled - SLOW-skipped to unblock the release; remove once the cost is found and fixed (PyAutoMind draft/bug/RepoW/multi_galaxy_start_here_release_cost.md)."),
    ("RepoW", "weak/features/strong_lensing/a2744", "2026-07-22", "hits the full 1800s mode=release cap in workspace-validation (PyAutoHeart run 29912642195). Script-specific: its sibling weak/real_data/a2744.py passes in 8.9s and the next-slowest weak script is modeling.py at 23.6s, so the cost is in the strong_lensing feature path rather than the A2744 dataset itself. Not yet profiled — SLOW-skipped to unblock the release (RepoW#314)."),
    ("RepoT", "cluster/visualization", "2026-07-21", "per-plane critical-curve + caustic computation on the required full-extent 250x250 viz_grid (multi-plane marching squares) totals ~580s, over the 300s cap; same perf family as the modeling_visualization_jit scripts. Curves DO recover (plane-1 7 CC, plane-2 1 CC at full data) and the per-plane physics assertion passes — this is NOT the mislabelled \"#1280 zero_contour algorithmic regression\", which does not reproduce. profile_smoke.yaml unsets FAST_PLOTS/SMALL_DATASETS so it runs green in manual/full runs."),
    ("RepoT", "imaging/subhalo_recovery_evidence.py", "2026-07-31", "evidence-grid acceptance test of LibL#672 (156-point one-shot + 25-point iterative-to-convergence scan): ~1-2h by design; run by hand, results recorded on the issue. Deliberately a manual validation script, not a smoke/release entry - its 300s-scale sibling imaging/subhalo_recovery.py stays the automated gate."),
    ("RepoT", "imaging/visualization/modeling_visualization_jit", "2026-07-30", "re-measured: times out at the 300s cap; JIT + full visualization pipeline"),
    ("RepoT", "interferometer/visualization/modeling_visualization_jit", "2026-07-30", "historically >300s cap; local re-measurement OOM-killed (SIGKILL) at 132s - memory-heavy interferometer JIT"),
    ("RepoT", "misc/database/scrape/multi_analysis_jax", "2026-07-30", "re-measured: times out at the real 300s cap (full search, no test mode)"),
    ("RepoT", "misc/database/scrape/slam_general_jax", "2026-07-30", "re-measured: times out at the real 300s cap (full search, no test mode)"),
    ("RepoT", "misc/database/scrape/slam_multi_one_by_one_jax", "2026-07-30", "re-measured: times out at the real 300s cap (full search, no test mode)"),
    ("RepoT", "misc/database/scrape/slam_pix_jax", "2026-07-30", "re-measured: times out at the real 300s cap (full search, no test mode)"),
]

ELIGIBLE = {
    "misc/database/scrape/multi_analysis_jax.py",
    "misc/database/scrape/slam_general_jax.py",
    "misc/database/scrape/slam_multi_one_by_one_jax.py",
    "misc/database/scrape/slam_pix_jax.py",
    "imaging/visualization/modeling_visualization_jit.py",
    "cluster/visualization.py",
}

NOW = datetime.datetime(2026, 11, 29, 12, 0, tzinfo=datetime.timezone.utc)


def _rows():
    return [{"repo": repo, "entry": entry, "marker": "SLOW", "date": date,
             "reason": reason, "measured": False}
            for repo, entry, date, reason in TODAY_ROWS]


# --- eligibility on today's rows ---------------------------------------------

def test_today_rows_give_exactly_the_six_300s_cap_rows():
    plan = nrr.plan(_rows())
    assert [inc["workspace"] for inc in plan["include"]] == ["RepoT"]
    assert set(plan["include"][0]["scripts"]) == ELIGIBLE
    assert len(plan["include"][0]["scripts"]) == 6


def test_today_rows_exclude_the_release_cap_hours_and_oom_rows():
    skipped = {(s["repo"], s["entry"]): s["why"] for s in nrr.plan(_rows())["skipped"]}
    assert len(skipped) == 7
    # The five release-cap rows are every RepoW/RepoG row. One of them also
    # names exit 143, which the rule reports first.
    release = {k: why for k, why in skipped.items() if k[0] in ("RepoW", "RepoG")}
    assert len(release) == 5
    assert sum(why.startswith("release cap") for why in release.values()) == 4
    assert release[("RepoW", "multi_galaxy/start_here")] == "killed: exit 143"
    assert skipped[("RepoT", "imaging/subhalo_recovery_evidence.py")].startswith("hours-long")
    assert skipped[("RepoT", "interferometer/visualization/modeling_visualization_jit")
                   ].startswith("killed")


def test_needs_fix_and_permanent_rows_are_never_planned():
    rows = [{"repo": "RepoT", "entry": "a/b.py", "marker": "NEEDS_FIX", "reason": "x"},
            {"repo": "RepoT", "entry": "a/c.py", "marker": "permanent", "reason": ""}]
    assert nrr.plan(rows) == {"include": [], "skipped": []}


@pytest.mark.parametrize("reason, kind", [
    ("re-measured: times out at the real 300s cap", ""),
    ("~580s, over the 300s cap", ""),
    ("runner died on exit 143 at 1478s", "killed"),
    ("exited with exit code 137", "killed"),
    ("OOM-killed (SIGKILL) at 132s", "killed"),
    ("hit the release cap", "release cap"),
    ("took 45 minutes", "a run of"),
    ("BUILD_SCRIPT_TIMEOUT cap of 3600", "a run or cap of"),
    ("~1-2h by design", "hours-long"),
])
def test_skip_reason_mirrors_the_ral_words(reason, kind):
    why = nrr.skip_reason(reason)
    assert (why.startswith(kind) if kind else why == "")


# --- path resolution ---------------------------------------------------------

@pytest.mark.parametrize("entry, script", [
    ("misc/database/scrape/slam_pix_jax", "misc/database/scrape/slam_pix_jax.py"),
    ("imaging/subhalo_recovery_evidence.py", "imaging/subhalo_recovery_evidence.py"),
    ("scripts/imaging/x.py", "imaging/x.py"),
    ("visualization", None),            # no '/': a stem match anywhere
    ("imaging/*_jit", None),            # a glob
    ("imaging/visualization/", None),   # a directory
    ("notebooks/a/b.ipynb", None),      # a notebook
    ("", None),
])
def test_resolve_script(entry, script):
    assert nrr.resolve_script(entry) == script


def test_unresolvable_slow_entry_is_skipped_with_a_note():
    rows = [{"repo": "RepoT", "entry": "visualization", "marker": "SLOW",
             "reason": "times out at the 300s cap"}]
    plan = nrr.plan(rows)
    assert plan["include"] == []
    assert plan["skipped"] == [{"repo": "RepoT", "entry": "visualization",
                                "why": "unresolvable entry"}]


def _scripts(tmp_path, *paths):
    for rel in paths:
        f = tmp_path / "scripts" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    return tmp_path / "scripts"


def test_list_drops_scripts_not_on_disk(tmp_path, capsys):
    root = _scripts(tmp_path, "a/x.py")
    out = tmp_path / "list.txt"
    skips = tmp_path / "test-results" / "retime_skips.json"
    rc = nrr.main(["list", "--entries-json", json.dumps(["a/x", "a/gone.py"]),
                   "--scripts-root", str(root), "--out", str(out),
                   "--skips-out", str(skips)])
    assert rc == 0
    assert out.read_text() == "a/x.py\n"
    assert "a/gone.py not re-timed (script not on disk)" in capsys.readouterr().out
    assert json.loads(skips.read_text()) == {
        "schema": "no_run_retime_skips/1",
        "skips": [{"entry": "a/gone.py", "why": "script not on disk"}]}


def test_list_skips_an_entry_whose_substring_matches_several_scripts(tmp_path):
    """A pass of viz_jit.py must never vouch for viz_jit_extra.py, which the
    entry `imaging/viz_jit` also parks but the run would not measure."""
    root = _scripts(tmp_path, "imaging/viz_jit.py", "imaging/viz_jit_extra.py",
                    "imaging/other.py")
    present, skips = nrr.list_entries(["imaging/viz_jit", "imaging/other"], root)
    assert present == ["imaging/other.py"]
    assert skips == [{"entry": "imaging/viz_jit", "why": "entry matches 2 scripts"}]
    # Anchored with `.py`, the same entry names one script and runs.
    present, skips = nrr.list_entries(["imaging/viz_jit.py"], root)
    assert present == ["imaging/viz_jit.py"] and skips == []


def test_plan_include_carries_the_raw_entries_for_the_list_step():
    (inc,) = nrr.plan(_rows())["include"]
    assert "misc/database/scrape/slam_pix_jax" in inc["entries"]
    assert "cluster/visualization" in inc["entries"]
    assert len(inc["entries"]) == 6


def test_plan_cli_writes_github_outputs(tmp_path, capsys):
    census = tmp_path / "no_run_census.json"
    census.write_text(json.dumps({"rows": _rows()}))
    assert nrr.main(["plan", "--census", str(census)]) == 0
    out = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert out["any"] == "true"
    matrix = json.loads(out["matrix"])
    assert set(matrix["include"][0]["scripts"]) == ELIGIBLE


def test_plan_cli_with_nothing_eligible_says_any_false(tmp_path, capsys):
    census = tmp_path / "no_run_census.json"
    census.write_text(json.dumps({"rows": []}))
    nrr.main(["plan", "--census", str(census)])
    assert "any=false" in capsys.readouterr().out


# --- main-only artifact selection --------------------------------------------

def _art(art_id, name, branch, created, run_id=None, head_repo=1, base_repo=1):
    return {"id": art_id, "name": name, "expired": False, "created_at": created,
            "workflow_run": {"id": run_id or art_id, "head_branch": branch,
                             "head_repository_id": head_repo, "repository_id": base_repo}}


def test_select_is_main_only_and_newest_per_workspace(monkeypatch, capsys):
    listing = {"artifacts": [
        _art(1, "no-run-retime-RepoT", "main", "2026-11-22T03:00:00Z"),
        _art(2, "no-run-retime-RepoT", "main", "2026-11-29T03:00:00Z"),
        _art(3, "no-run-retime-RepoT", "feature", "2026-11-29T05:00:00Z"),
        _art(4, "no-run-retime-RepoT", "main", "2026-11-29T06:00:00Z",
             head_repo=9, base_repo=1),          # a fork's branch called main
        _art(5, "smoke-timings-3.12", "main", "2026-11-29T06:00:00Z"),
    ]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(listing)))
    assert nrr.main(["select"]) == 0
    assert capsys.readouterr().out.strip() == "2 no-run-retime-RepoT"


# --- reading and joining -----------------------------------------------------

def _dataset(entries, env_profile="profile_smoke.yaml"):
    return {"schema": "smoke_timings/1", "project": "RepoT", "directory": "scripts",
            "run_type": "script", "env_profile": env_profile, "python": "3.12",
            "ts": "2026-11-29T02:50:00", "entries": entries}


def _downloads(tmp_path, art_id, entries, **kw):
    d = tmp_path / "dl" / str(art_id)
    d.mkdir(parents=True)
    (d / "smoke_timings.json").write_text(json.dumps(_dataset(entries, **kw)))
    return tmp_path / "dl"


PASS = {"entry": "scripts/misc/database/scrape/slam_pix_jax.py", "kind": "script",
        "status": "passed", "seconds": 212.4, "cap_s": 300.0, "exit_code": 0}
TIMEOUT = {"entry": "scripts/cluster/visualization.py", "kind": "script",
           "status": "timeout", "seconds": 300.6, "cap_s": 300.0, "exit_code": None}


def test_read_measurements_from_the_newest_main_artifact(tmp_path):
    dl = _downloads(tmp_path, 2, [PASS, TIMEOUT])
    listing = {"artifacts": [_art(2, "no-run-retime-RepoT", "main",
                                  "2026-11-29T03:00:00Z", run_id=77)]}
    got = nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoT")
    by = {m["path"]: m for m in got}
    assert by[PASS["entry"]] == {
        "path": PASS["entry"], "cap_s": 300.0, "seconds": 212.4, "passed": True,
        "status": "passed", "exit_code": 0,
        "measured_at": "2026-11-29T03:00:00Z", "env_profile": "profile_smoke.yaml",
        "run_url": "https://github.com/OwnerX/Heart/actions/runs/77"}
    assert by[TIMEOUT["entry"]]["passed"] is False
    # Another workspace's artifact is not this repo's measurement.
    assert nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoW") == []


def test_read_measurements_ignores_a_branch_artifact(tmp_path):
    dl = _downloads(tmp_path, 3, [PASS])
    listing = {"artifacts": [_art(3, "no-run-retime-RepoT", "feature",
                                  "2026-11-29T03:00:00Z")]}
    assert nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoT") == []


def _m(path, passed=True, seconds=212.4, at="2026-11-29T03:00:00Z", cap_s=300.0):
    return {"path": path, "cap_s": cap_s, "seconds": seconds, "passed": passed,
            "measured_at": at, "env_profile": "profile_smoke.yaml", "run_url": "u"}


def test_join_attaches_a_fresh_pass_and_marks_measured_from_data():
    rows = [r for r in _rows() if r["entry"] == "misc/database/scrape/slam_pix_jax"]
    (row,) = nrr.join_rows(rows, [_m("scripts/misc/database/scrape/slam_pix_jax.py")], NOW)
    assert row["passed"] is True and row["seconds"] == 212.4
    assert row["cap_s"] == 300.0
    assert row["measured_at"] == "2026-11-29T03:00:00Z"
    assert row["env_profile"] == "profile_smoke.yaml" and row["run_url"] == "u"
    assert row["measured"] is True
    assert "retime" not in row


def test_join_records_a_timeout_as_passed_false_at_the_actual_cap():
    rows = [r for r in _rows() if r["entry"] == "cluster/visualization"]
    (row,) = nrr.join_rows(rows, [_m("scripts/cluster/visualization.py", passed=False,
                                     seconds=300.6)], NOW)
    assert row["passed"] is False
    assert row["cap_s"] == 300.0          # the cap applied, never the reason's figure


def test_join_drops_a_result_older_than_fourteen_days():
    rows = [r for r in _rows() if r["entry"] == "misc/database/scrape/slam_pix_jax"]
    old = _m("scripts/misc/database/scrape/slam_pix_jax.py", at="2026-11-14T11:00:00Z")
    edge = _m("scripts/misc/database/scrape/slam_pix_jax.py", at="2026-11-15T12:00:00Z")
    (stale,) = nrr.join_rows(rows, [old], NOW)
    assert "passed" not in stale and stale["measured"] is False
    (fresh,) = nrr.join_rows(rows, [edge], NOW)
    assert fresh["passed"] is True


def test_join_marks_every_excluded_row_skipped_with_its_why():
    joined = {r["entry"]: r for r in nrr.join_rows(_rows(), [], NOW)}
    skipped = {e: r["retime"] for e, r in joined.items() if "retime" in r}
    assert len(skipped) == 7
    assert all(v.startswith("skipped (") and v.endswith(")") for v in skipped.values())
    assert skipped["imaging/subhalo_recovery_evidence.py"].startswith("skipped (hours-long")
    # The six eligible rows carry no mark, and no fields without a result.
    for script in ELIGIBLE:
        row = joined[script[:-3]] if script[:-3] in joined else joined[script]
        assert "retime" not in row and "passed" not in row


def test_join_prefers_the_exact_script_over_a_looser_substring_hit():
    rows = [{"entry": "imaging/visualization/modeling_visualization_jit",
             "marker": "SLOW", "reason": "times out at the 300s cap", "measured": False}]
    looser = _m("scripts/imaging/visualization/modeling_visualization_jit_extra.py",
                passed=False, at="2026-11-29T04:00:00Z")
    exact = _m("scripts/imaging/visualization/modeling_visualization_jit.py")
    (row,) = nrr.join_rows(rows, [looser, exact], NOW)
    assert row["passed"] is True


def test_join_never_touches_needs_fix_rows():
    rows = [{"entry": "a/b.py", "marker": "NEEDS_FIX", "reason": "raises", "measured": False}]
    (row,) = nrr.join_rows(rows, [_m("scripts/a/b.py")], NOW)
    assert row == rows[0]


# --- review fixes: errors vs timeouts, run skips -------------------------------

IMPORT_ERROR = {"entry": "scripts/misc/database/scrape/slam_general_jax.py",
                "kind": "script", "status": "failed", "seconds": 0.02, "cap_s": 300.0,
                "exit_code": 2}


def test_read_measurements_tells_a_timeout_from_an_error(tmp_path):
    dl = _downloads(tmp_path, 2, [TIMEOUT, IMPORT_ERROR])
    listing = {"artifacts": [_art(2, "no-run-retime-RepoT", "main",
                                  "2026-11-29T03:00:00Z")]}
    by = {m["path"]: m for m in nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoT")}
    timeout, error = by[TIMEOUT["entry"]], by[IMPORT_ERROR["entry"]]
    assert (timeout["passed"], timeout["status"], timeout["exit_code"]) == (False, "timeout", None)
    assert (error["passed"], error["status"], error["exit_code"]) == (False, "failed", 2)


def test_join_puts_status_and_exit_code_on_the_row():
    rows = [r for r in _rows() if r["entry"] in ("misc/database/scrape/slam_general_jax",
                                                  "cluster/visualization")]
    err = dict(_m(IMPORT_ERROR["entry"], passed=False, seconds=0.02),
               status="failed", exit_code=2)
    tmo = dict(_m(TIMEOUT["entry"], passed=False, seconds=300.6),
               status="timeout", exit_code=None)
    by = {r["entry"]: r for r in nrr.join_rows(rows, [err, tmo], NOW)}
    error = by["misc/database/scrape/slam_general_jax"]
    timeout = by["cluster/visualization"]
    assert (error["passed"], error["status"], error["exit_code"]) == (False, "failed", 2)
    assert (timeout["passed"], timeout["status"], timeout["exit_code"]) == (False, "timeout", None)


def test_read_skips_from_the_main_artifact(tmp_path):
    d = tmp_path / "dl" / "2"
    d.mkdir(parents=True)
    (d / "retime_skips.json").write_text(json.dumps({
        "schema": "no_run_retime_skips/1",
        "skips": [{"entry": "imaging/viz_jit", "why": "entry matches 2 scripts"}]}))
    listing = {"artifacts": [_art(2, "no-run-retime-RepoT", "main", "2026-11-29T03:00:00Z"),
                             _art(3, "no-run-retime-RepoT", "feature", "2026-11-29T04:00:00Z")]}
    assert nrr.read_skips(listing, tmp_path / "dl", "RepoT") == [
        {"entry": "imaging/viz_jit", "why": "entry matches 2 scripts",
         "measured_at": "2026-11-29T03:00:00Z"}]


def test_join_marks_a_run_skip_and_never_attaches_a_sibling_result():
    rows = [{"entry": "imaging/viz_jit", "marker": "SLOW",
             "reason": "times out at the 300s cap", "measured": False}]
    sibling = _m("scripts/imaging/viz_jit_extra.py")
    skip = {"entry": "imaging/viz_jit", "why": "entry matches 2 scripts",
            "measured_at": "2026-11-29T03:00:00Z"}
    (row,) = nrr.join_rows(rows, [sibling], NOW, [skip])
    assert row["retime"] == "skipped (entry matches 2 scripts)"
    assert "passed" not in row and row["measured"] is False



def test_a_good_artifact_without_a_skips_file_still_joins(tmp_path):
    """Only runs that wrote a dataset upload, so the skips file rides good runs
    only; an artifact with a dataset and no skips file reads as no skips."""
    dl = _downloads(tmp_path, 2, [PASS])
    listing = {"artifacts": [_art(2, "no-run-retime-RepoT", "main", "2026-11-29T03:00:00Z")]}
    assert nrr.read_skips(listing, dl, "RepoT") == []
    meas = nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoT")
    rows = [r for r in _rows() if r["entry"] == "misc/database/scrape/slam_pix_jax"]
    (row,) = nrr.join_rows(rows, meas, NOW, nrr.read_skips(listing, dl, "RepoT"))
    assert row["passed"] is True and "retime" not in row


def test_a_zero_script_dataset_attaches_nothing(tmp_path):
    dl = _downloads(tmp_path, 2, [])
    listing = {"artifacts": [_art(2, "no-run-retime-RepoT", "main", "2026-11-29T03:00:00Z")]}
    assert nrr.read_measurements(listing, dl, "OwnerX/Heart", "RepoT") == []
