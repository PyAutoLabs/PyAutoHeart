"""tests/test_no_run_census.py — the NO_RUN marker census.

Fake repo names throughout (the tenant firewall). The parser is line-based on
purpose; the two traps it exists to survive — markers living in `#` comments,
and a bare `- off` entry parsing as a YAML boolean — are asserted directly.
"""

from __future__ import annotations

import datetime as _dt
import json

from heart.checks import no_run_census as nrc

SAMPLE = """\
# Scripts the release run does not execute.
scripts:
  - imaging/slow_measured.py   # SLOW 2026-07-14 - takes 233.7s, over the 300s cap
  - imaging/slow_capped.py     # SLOW 2026-07-14 - flakes at the 1800s cap
  - imaging/slow_undated.py    # SLOW - never timed
  - imaging/broken.py          # NEEDS_FIX 2026-07-14 - raises on the new API
  - imaging/broken_undated.py  # NEEDS_FIX - fails on import
  - off
  - generated/plot_maker.py
  - "quoted/entry.py"
"""


def _rows(text=SAMPLE, repo="RepoA"):
    return {r["entry"]: r for r in nrc.parse_no_run(text, repo)}


# --- tiers -------------------------------------------------------------------

def test_parses_all_three_tiers():
    rows = _rows()
    assert rows["imaging/slow_measured.py"]["marker"] == "SLOW"
    assert rows["imaging/slow_measured.py"]["date"] == "2026-07-14"
    assert rows["imaging/broken.py"]["marker"] == "NEEDS_FIX"
    assert rows["generated/plot_maker.py"]["marker"] == "permanent"
    assert rows["generated/plot_maker.py"]["prompt"] is None


def test_undated_markers_keep_their_tier():
    rows = _rows()
    assert rows["imaging/slow_undated.py"]["marker"] == "SLOW"
    assert rows["imaging/slow_undated.py"]["date"] == ""
    assert rows["imaging/broken_undated.py"]["marker"] == "NEEDS_FIX"
    assert rows["imaging/broken_undated.py"]["reason"] == "fails on import"


def test_bare_off_entry_is_a_permanent_path_not_a_boolean():
    """The recorded crash: `- off` is a YAML boolean, and `should_skip` died on
    it. Line-based parsing sees the five-letter path it actually is."""
    rows = _rows()
    assert "off" in rows
    assert rows["off"]["marker"] == "permanent"
    assert rows["off"]["entry"] == "off"


def test_quoted_entries_are_unquoted():
    assert "quoted/entry.py" in _rows()


def test_section_keys_and_comment_lines_are_not_entries():
    rows = _rows()
    assert "scripts:" not in rows
    assert not any(e.startswith("#") for e in rows)


# --- the measured heuristic ---------------------------------------------------

def test_a_real_seconds_figure_is_a_measurement():
    assert nrc.is_measured("takes 233.7s, over the 300s cap") is True
    assert nrc.is_measured("ran in 45 s locally") is True


def test_a_bare_cap_mention_is_not_a_measurement():
    """"flakes at the 1800s cap" names the LIMIT the script hit, not its
    runtime — exactly the unmeasured claim this census exists to surface."""
    assert nrc.is_measured("flakes at the 1800s cap") is False
    assert nrc.is_measured("over the 300 s cap") is False
    assert nrc.is_measured("too slow") is False


def test_measured_flag_lands_on_the_row():
    rows = _rows()
    assert rows["imaging/slow_measured.py"]["measured"] is True
    assert rows["imaging/slow_capped.py"]["measured"] is False
    assert rows["imaging/slow_undated.py"]["measured"] is False


# --- prompts (verbatim; the producer writes them, no renderer re-derives) -----

def test_unmeasured_slow_prompt_is_exact():
    assert _rows()["imaging/slow_capped.py"]["prompt"] == (
        "Use the bug skill. no_run: RepoA imaging/slow_capped.py SLOW since 2026-07-14 with no "
        "measurement — retime against the real cap, then fix it or delete the marker"
    )


def test_undated_unmeasured_slow_says_unknown_date():
    assert _rows()["imaging/slow_undated.py"]["prompt"] == (
        "Use the bug skill. no_run: RepoA imaging/slow_undated.py SLOW since unknown date with no "
        "measurement — retime against the real cap, then fix it or delete the marker"
    )


def test_measured_slow_prompt_is_exact():
    assert _rows()["imaging/slow_measured.py"]["prompt"] == (
        "Use the bug skill. no_run: RepoA imaging/slow_measured.py SLOW since 2026-07-14 — "
        "takes 233.7s, over the 300s cap"
    )


def test_needs_fix_prompt_is_exact():
    assert _rows()["imaging/broken.py"]["prompt"] == (
        "Use the bug skill. no_run: RepoA imaging/broken.py NEEDS_FIX since 2026-07-14 — "
        "raises on the new API. Reproduce before fixing: stale markers have "
        "evaporated before"
    )


def test_needs_fix_undated_prompt_says_unknown_date():
    assert "NEEDS_FIX since unknown date" in _rows()["imaging/broken_undated.py"]["prompt"]


def test_long_reasons_are_truncated():
    long_reason = "x" * 300
    row = nrc.parse_no_run(f"  - a.py  # NEEDS_FIX 2026-07-14 - {long_reason}", "RepoA")[0]
    assert row["reason"] == long_reason           # the row keeps the whole thing
    assert ("x" * 121) not in row["prompt"]       # the prompt is bounded


# --- sidecars -----------------------------------------------------------------

def test_sidecar_counts_every_tier():
    side = nrc.build_sidecar("RepoA", "workspaces", SAMPLE, "T")
    assert side["present"] is True
    assert side["slow"] == 3
    assert side["unmeasured_slow"] == 2
    assert side["needs_fix"] == 2
    assert side["permanent"] == 3            # off, generated/plot_maker.py, quoted
    assert side["ts"] == "T"


def test_missing_file_is_present_false_not_an_error():
    """One workspace_test repo genuinely has no no_run.yaml. That is honest
    data; an empty census would read as "nothing skipped here"."""
    side = nrc.build_sidecar("RepoB", "workspaces_test", "", "T", present=False)
    assert side["present"] is False
    assert side["rows"] == []
    assert side["slow"] == side["needs_fix"] == side["permanent"] == 0


def test_empty_but_present_file_is_a_clean_census():
    side = nrc.build_sidecar("RepoC", "workspaces", "scripts:\n", "T")
    assert side["present"] is True and side["rows"] == []


# --- aggregate ----------------------------------------------------------------

def _agg():
    a = nrc.build_sidecar("RepoA", "workspaces", SAMPLE, "T")
    b = nrc.build_sidecar("RepoB", "workspaces_test", "", "T", present=False)
    c = nrc.build_sidecar(
        "RepoC", "howto",
        "  - slow/one.py  # SLOW 2026-08-01 - 91.2s measured\n"
        "  - fine/two.py\n", "T")
    return nrc.aggregate([a, b, c], "T")


def test_aggregate_totals():
    roll = _agg()
    assert roll["totals"] == {"slow": 4, "needs_fix": 2, "permanent": 4,
                              "unmeasured_slow": 2, "repos": 3, "repos_present": 2}


def test_aggregate_repo_summaries_include_the_absent_repo():
    roll = _agg()
    by_repo = {r["repo"]: r for r in roll["repos"]}
    assert by_repo["RepoB"]["present"] is False
    assert by_repo["RepoC"]["slow"] == 1


def test_aggregate_rows_are_worst_first_and_actionable_only():
    roll = _agg()
    markers = [(r["marker"], r["measured"]) for r in roll["rows"]]
    # unmeasured SLOW, then NEEDS_FIX, then measured SLOW; permanent never.
    assert markers == [("SLOW", False), ("SLOW", False),
                       ("NEEDS_FIX", False), ("NEEDS_FIX", False),
                       ("SLOW", True), ("SLOW", True)]
    assert all(r["prompt"] for r in roll["rows"])
    assert all(r["repo"] for r in roll["rows"])


def test_summary_lines(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    roll = _agg()
    line = nrc.summary_line(roll)
    assert "4 SLOW (2 unmeasured) / 2 NEEDS_FIX / 4 permanent" in line
    assert "across 2 workspaces" in line
    absent = nrc.repo_summary_line({"name": "RepoB", "present": False})
    assert "no no_run.yaml" in absent


# --- main wiring --------------------------------------------------------------

def test_main_writes_sidecar_then_aggregates(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(SAMPLE))
    rc = nrc.main(["--name", "RepoA", "--group", "workspaces", "--ts", "T",
                   "--out", str(per_repo / "RepoA.no_run_census.json")])
    assert rc == 0
    side = json.loads((per_repo / "RepoA.no_run_census.json").read_text())
    assert side["unmeasured_slow"] == 2

    out = tmp_path / "no_run_census.json"
    rc = nrc.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                   "--out", str(out)])
    assert rc == 0
    roll = json.loads(out.read_text())
    assert roll["totals"]["slow"] == 3
    assert "SLOW" in capsys.readouterr().out


def test_main_missing_writes_present_false(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    out = tmp_path / "RepoB.no_run_census.json"
    rc = nrc.main(["--name", "RepoB", "--group", "workspaces_test", "--ts", "T",
                   "--missing", "--out", str(out)])
    assert rc == 0
    assert json.loads(out.read_text())["present"] is False
    assert "no no_run.yaml" in capsys.readouterr().out


# --- the weekly re-time join (slice M2) ----------------------------------------

RETIME_SAMPLE = """\
scripts:
  - imaging/scrape_jax         # SLOW 2026-07-30 - re-measured: times out at the real 300s cap
  - imaging/viz_jit            # SLOW 2026-07-30 - times out at the 300s cap
  - imaging/release_heavy.py   # SLOW 2026-07-14 - exceeds the 1800s mode=release cap
  - imaging/oom_jit            # SLOW 2026-07-30 - local re-measurement OOM-killed (SIGKILL) at 132s
  - imaging/broken.py          # NEEDS_FIX 2026-07-14 - raises on the new API
"""
NOW = _dt.datetime(2026, 11, 29, 12, 0, tzinfo=_dt.timezone.utc)


def _meas(path, passed=True, seconds=212.4, at="2026-11-29T03:00:00Z"):
    return {"path": path, "cap_s": 300.0, "seconds": seconds, "passed": passed,
            "measured_at": at, "env_profile": "profile_smoke.yaml",
            "run_url": "https://github.com/OwnerX/Heart/actions/runs/77"}


def _retimed(measurements, now=NOW):
    side = nrc.build_sidecar("RepoT", "workspaces_test", RETIME_SAMPLE, "T",
                             measurements=measurements, now=now)
    return side, {r["entry"]: r for r in side["rows"]}


def test_sidecar_attaches_a_fresh_retime_and_counts_it_measured():
    side, rows = _retimed([_meas("scripts/imaging/scrape_jax.py"),
                           _meas("scripts/imaging/viz_jit.py", passed=False, seconds=300.4)])
    row = rows["imaging/scrape_jax"]
    assert (row["cap_s"], row["seconds"], row["passed"]) == (300.0, 212.4, True)
    assert row["measured_at"] == "2026-11-29T03:00:00Z"
    assert row["env_profile"] == "profile_smoke.yaml"
    assert row["run_url"].endswith("/runs/77")
    # measured comes from the data, although the reason names only the cap.
    assert row["measured"] is True
    assert rows["imaging/viz_jit"]["passed"] is False      # a timeout is a result
    assert rows["imaging/viz_jit"]["measured"] is True
    assert side["unmeasured_slow"] == 0
    # The prompt agrees with the data-driven measured flag.
    assert "with no measurement" not in row["prompt"]


def test_sidecar_without_a_retime_keeps_the_regex_measured_flag():
    side, rows = _retimed([])
    assert rows["imaging/scrape_jax"]["measured"] is False
    assert "passed" not in rows["imaging/scrape_jax"]
    assert side["unmeasured_slow"] == 2


def test_sidecar_ignores_a_retime_older_than_fourteen_days():
    side, rows = _retimed([_meas("scripts/imaging/scrape_jax.py",
                                 at="2026-11-10T03:00:00Z")])
    assert "passed" not in rows["imaging/scrape_jax"]
    assert rows["imaging/scrape_jax"]["measured"] is False


def test_sidecar_marks_ral_sized_slow_rows_skipped():
    _side, rows = _retimed([_meas("scripts/imaging/release_heavy.py")])
    assert rows["imaging/release_heavy.py"]["retime"].startswith("skipped (release cap")
    assert "passed" not in rows["imaging/release_heavy.py"]   # never attached
    assert rows["imaging/oom_jit"]["retime"].startswith("skipped (killed")
    assert "retime" not in rows["imaging/scrape_jax"]
    assert "retime" not in rows["imaging/broken.py"]          # NEEDS_FIX: untouched


def test_rollup_rows_carry_the_retime_fields_and_skip_marks():
    side, _rows_ = _retimed([_meas("scripts/imaging/scrape_jax.py")])
    roll = nrc.aggregate([side], "T")
    by = {r["entry"]: r for r in roll["rows"]}
    assert by["imaging/scrape_jax"]["passed"] is True
    assert by["imaging/scrape_jax"]["cap_s"] == 300.0
    assert by["imaging/release_heavy.py"]["retime"].startswith("skipped (")


def _artifact(art_id, branch, created, run_id):
    return {"id": art_id, "name": "no-run-retime-RepoT", "expired": False,
            "created_at": created,
            "workflow_run": {"id": run_id, "head_branch": branch,
                             "head_repository_id": 1, "repository_id": 1}}


def test_main_joins_only_the_main_artifact(tmp_path, monkeypatch):
    """A newer feature-branch retime never displaces main's (#382's rule)."""
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    today = _dt.datetime.now(_dt.timezone.utc)
    main_at = (today - _dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    branch_at = (today - _dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    listing = tmp_path / "listing.json"
    listing.write_text(json.dumps({"artifacts": [
        _artifact(11, "main", main_at, 501), _artifact(12, "feature", branch_at, 502)]}))
    dl = tmp_path / "dl"
    for art_id, status in ((11, "passed"), (12, "timeout")):
        (dl / str(art_id)).mkdir(parents=True)
        (dl / str(art_id) / "smoke_timings.json").write_text(json.dumps({
            "schema": "smoke_timings/1", "env_profile": "profile_smoke.yaml",
            "entries": [{"entry": "scripts/imaging/scrape_jax.py", "status": status,
                         "seconds": 200.0 if status == "passed" else 300.2,
                         "cap_s": 300.0}]}))
    out = tmp_path / "RepoT.no_run_census.json"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(RETIME_SAMPLE))
    rc = nrc.main(["--name", "RepoT", "--group", "workspaces_test", "--ts", "T",
                   "--retime-listing", str(listing), "--retime-downloads", str(dl),
                   "--retime-repo", "OwnerX/Heart", "--out", str(out)])
    assert rc == 0
    rows = {r["entry"]: r for r in json.loads(out.read_text())["rows"]}
    row = rows["imaging/scrape_jax"]
    assert row["passed"] is True and row["seconds"] == 200.0
    assert row["run_url"] == "https://github.com/OwnerX/Heart/actions/runs/501"


# --- review fixes: status on the row, run skips, fetch errors ------------------

def test_sidecar_row_carries_status_and_exit_code():
    err = dict(_meas("scripts/imaging/scrape_jax.py", passed=False, seconds=0.02),
               status="failed", exit_code=2)
    tmo = dict(_meas("scripts/imaging/viz_jit.py", passed=False, seconds=300.4),
               status="timeout", exit_code=None)
    _side, rows = _retimed([err, tmo])
    assert (rows["imaging/scrape_jax"]["status"], rows["imaging/scrape_jax"]["exit_code"]) \
        == ("failed", 2)
    assert (rows["imaging/viz_jit"]["status"], rows["imaging/viz_jit"]["exit_code"]) \
        == ("timeout", None)


def _main_retime(tmp_path, monkeypatch, extra, files=None):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    out = tmp_path / "RepoT.no_run_census.json"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(RETIME_SAMPLE))
    assert nrc.main(["--name", "RepoT", "--group", "workspaces_test", "--ts", "T",
                     *extra, "--out", str(out)]) == 0
    return json.loads(out.read_text())


def test_main_marks_rows_the_run_itself_skipped(tmp_path, monkeypatch):
    at = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    listing = tmp_path / "listing.json"
    listing.write_text(json.dumps({"artifacts": [_artifact(11, "main", at, 501)]}))
    (tmp_path / "dl" / "11").mkdir(parents=True)
    (tmp_path / "dl" / "11" / "retime_skips.json").write_text(json.dumps({
        "schema": "no_run_retime_skips/1",
        "skips": [{"entry": "imaging/viz_jit", "why": "entry matches 2 scripts"}]}))
    side = _main_retime(tmp_path, monkeypatch, [
        "--retime-listing", str(listing), "--retime-downloads", str(tmp_path / "dl")])
    rows = {r["entry"]: r for r in side["rows"]}
    assert rows["imaging/viz_jit"]["retime"] == "skipped (entry matches 2 scripts)"


def test_main_records_a_retime_fetch_error_on_the_sidecar(tmp_path, monkeypatch):
    err = tmp_path / "retime_error"
    err.write_text("retime listing fetch failed: gh: HTTP 502\n")
    side = _main_retime(tmp_path, monkeypatch, ["--retime-error-file", str(err)])
    assert side["retime_error"] == "retime listing fetch failed: gh: HTTP 502"
    roll = nrc.aggregate([side], "T")
    assert roll["repos"][0]["retime_error"].startswith("retime listing fetch failed")


def test_a_clean_sidecar_has_no_retime_error_key():
    side = nrc.build_sidecar("RepoT", "workspaces_test", RETIME_SAMPLE, "T")
    assert "retime_error" not in side
    assert "retime_error" not in nrc.aggregate([side], "T")["repos"][0]



def test_rollup_reports_a_retime_fetch_error_as_a_grey_monitoring_finding():
    from types import SimpleNamespace

    from heart import monitoring

    side = nrc.build_sidecar("RepoT", "workspaces_test", RETIME_SAMPLE, "2026-11-29T12:00:00+00:00",
                             retime_error="retime listing fetch failed: gh: HTTP 502")
    roll = nrc.aggregate([side], "2026-11-29T12:00:00+00:00")
    assert roll["errors"] == [{"repo": "RepoT",
                               "error": "retime listing fetch failed: gh: HTTP 502"}]
    board = SimpleNamespace(ts=roll["ts"], sections=[], verdict="green", blockers=[])
    m = monitoring.assess(board, {"no_run_census": roll}, now=NOW,
                          families=["no_run_census"], repos=[])
    grey = [f for f in m["findings"] if f["family"] == "no_run_census"
            and f["status"] == "grey" and "retime listing fetch failed" in f["summary"]]
    assert len(grey) == 1 and grey[0]["subject"] == "RepoT"


def test_a_clean_rollup_has_no_errors_key():
    side = nrc.build_sidecar("RepoT", "workspaces_test", RETIME_SAMPLE, "T")
    assert "errors" not in nrc.aggregate([side], "T")
