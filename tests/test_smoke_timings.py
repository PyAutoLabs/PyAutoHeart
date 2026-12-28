"""tests/test_smoke_timings.py — per-script CI timings: selection, parse, drift.

Fake repo/owner/entry names throughout (the tenant firewall): instance facts
live in `config/repos.yaml`, which is the declared surface, never in test data.
"""

from __future__ import annotations

import json

from heart.checks import smoke_timings as smt

REPO = "RepoA"
OWNER = "OwnerX"
RUN_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/7"
PREV_RUN_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/6"


def _artifact(name="smoke-timings-3.12", *, id_=11, created="2026-09-01T10:00:00Z",
              expired=False, run_id=7, branch="main", sha="abc123"):
    """One row of the REST /actions/artifacts payload."""
    return {
        "id": id_, "name": name, "expired": expired, "created_at": created,
        "archive_download_url": "https://ci.invalid/artifacts/%s/zip" % id_,
        "workflow_run": {"id": run_id, "head_branch": branch, "head_sha": sha},
    }


def _selected(**kw):
    """The SELECTED artifact dict (what the shell leg hands build_sidecar)."""
    (picked,) = smt.select_artifacts([_artifact(**kw)])
    return picked


def _dataset(entries, *, schema="smoke_timings/1", python="3.12", profile="smoke"):
    return json.dumps({
        "schema": schema, "project": "ProjA", "directory": "imaging",
        "run_type": "scripts", "env_profile": profile, "python": python,
        "ts": "2026-09-01T09:55:00Z", "entries": entries,
        "legs": [{"project": "ProjA", "directory": "imaging"}],
    })


def _entry(entry="imaging/x.py", *, status="passed", seconds=12.0, cap=600.0,
           exit_code=0, kind="script"):
    return {"entry": entry, "kind": kind, "status": status, "seconds": seconds,
            "cap_s": cap, "exit_code": exit_code}


def _extracted(tmp_path, entries, *, sub="art", filename="smoke_timings.json", **kw):
    """An extracted-artifact directory holding one dataset file."""
    d = tmp_path / sub
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(_dataset(entries, **kw))
    return d


def _cfg(tmp_path, factor=2.0, delta=5, top_n=5) -> str:
    cfg = tmp_path / "repos.yaml"
    cfg.write_text(
        "thresholds:\n"
        "  smoke_timings:\n"
        f"    slow_factor: {factor}\n"
        f"    min_delta_s: {delta}\n"
        f"    top_n: {top_n}\n"
    )
    return str(cfg)


# --- artifact selection: the PR gate's legs, newest, non-expired -------------

def test_selection_keeps_the_newest_artifact_per_python_leg():
    listing = {"artifacts": [
        _artifact(id_=1, created="2026-08-30T10:00:00Z", run_id=5),
        _artifact(id_=2, created="2026-09-01T10:00:00Z", run_id=7),
        _artifact("smoke-timings-3.11", id_=3, created="2026-09-01T10:00:00Z", run_id=7),
    ]}
    picked = smt.select_artifacts(listing)
    assert [a["python"] for a in picked] == ["3.11", "3.12"]
    by_py = {a["python"]: a for a in picked}
    assert by_py["3.12"]["id"] == 2 and by_py["3.12"]["run_id"] == 7
    assert by_py["3.12"]["head_branch"] == "main"
    # The selector is pure: no URL host is composed here.
    assert all("run_url" not in a for a in picked)


def test_selection_skips_expired_artifacts():
    listing = {"artifacts": [
        _artifact(id_=1, created="2026-09-02T10:00:00Z", expired=True),
        _artifact(id_=2, created="2026-09-01T10:00:00Z"),
    ]}
    # The newest one's blob is gone; metadata is not data.
    assert [a["id"] for a in smt.select_artifacts(listing)] == [2]


def test_selection_ignores_the_weekly_and_foreign_artifact_names():
    """The weekly sweep is a different channel with a different cadence."""
    listing = {"artifacts": [
        _artifact("smoke-timings-scripts-ProjA-imaging", id_=1),
        _artifact("smoke-timings-notebooks-ProjA-imaging", id_=2),
        _artifact("results-ProjA-imaging", id_=3),
        _artifact("smoke-timings-3.12", id_=4),
    ]}
    assert [a["id"] for a in smt.select_artifacts(listing)] == [4]


def test_selection_is_main_only_a_newer_pr_leg_never_displaces_main():
    """#381: timing rows describe main. A newer PR / feature run of the same
    leg is skipped BEFORE "newest" is chosen, so the older main run wins."""
    listing = {"artifacts": [
        _artifact(id_=1, created="2026-09-01T10:00:00Z", run_id=5, branch="main"),
        _artifact(id_=2, created="2026-09-03T10:00:00Z", run_id=8,
                  branch="feature/x"),
        _artifact(id_=3, created="2026-09-04T10:00:00Z", run_id=9,
                  branch="release/2026.11.1"),
    ]}
    (picked,) = smt.select_artifacts(listing)
    assert picked["id"] == 1 and picked["head_branch"] == "main"
    assert smt.branch_notes(listing) == []


def test_a_fork_branch_called_main_is_not_main():
    """A fork PR's head_branch is the bare ref "main"; the repository ids
    differ, so the newer fork artifact is skipped and the real main wins."""
    real = _artifact(id_=1, created="2026-09-01T10:00:00Z", run_id=5)
    real["workflow_run"].update(repository_id=100, head_repository_id=100)
    fork = _artifact(id_=2, created="2026-09-03T10:00:00Z", run_id=8)
    fork["workflow_run"].update(repository_id=100, head_repository_id=999)
    (picked,) = smt.select_artifacts([real, fork])
    assert picked["id"] == 1


def test_a_leg_seen_only_off_main_gives_no_row_and_a_sidecar_note(
        tmp_path, monkeypatch, capsys):
    """No silent fallback: the 3.11 leg ran only on a PR branch, so it gives no
    row — and the sidecar says so rather than the leg just vanishing."""
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    arts = [
        _artifact(id_=11, created="2026-09-01T10:00:00Z", branch="main"),
        _artifact("smoke-timings-3.11", id_=12, created="2026-09-02T10:00:00Z",
                  branch="claude/some-pr"),
    ]
    assert [a["id"] for a in smt.select_artifacts(arts)] == [11]
    assert smt.branch_notes(arts) == [
        "smoke-timings-3.11: no main run in the artifact window"]

    listing = tmp_path / "listing.json"
    listing.write_text(json.dumps({"artifacts": arts}))
    downloads = tmp_path / "downloads"
    _extracted(downloads, [_entry("imaging/x.py", seconds=30.0)], sub="11")
    _extracted(downloads, [_entry("imaging/x.py", seconds=99.0)], sub="12",
               python="3.11")
    out = tmp_path / f"{REPO}.smoke_timings.json"
    assert smt.main(["--name", REPO, "--group", "workspaces", "--owner", OWNER,
                     "--ts", "T", "--listing", str(listing),
                     "--downloads", str(downloads), "--out", str(out)]) == 0
    side = json.loads(out.read_text())
    assert [leg["python"] for leg in side["legs"]] == ["3.12"]
    assert side["notes"] == [
        "smoke-timings-3.11: no main run in the artifact window"]
    capsys.readouterr()


def test_plan_downloads_only_main_artifacts(monkeypatch, capsys):
    listing = {"artifacts": [_artifact(id_=1, branch="feature/x")]}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(listing)))
    assert smt.main(["--plan"]) == 0
    assert capsys.readouterr().out == ""


def test_selection_accepts_a_bare_list_and_tolerates_garbage():
    assert [a["id"] for a in smt.select_artifacts([_artifact()])] == [11]
    assert smt.select_artifacts(None) == []
    assert smt.select_artifacts("nope") == []
    assert smt.select_artifacts({"artifacts": "nope"}) == []
    assert smt.select_artifacts({"artifacts": [None, "x", {}]}) == []
    assert smt.select_artifacts({"artifacts": [_artifact(id_=None)]}) == []


# --- parsing the smoke_timings/1 dataset ------------------------------------

def test_parse_rejects_a_foreign_schema_and_a_non_list_entries():
    data, err = smt.parse_timings(_dataset([_entry()], schema="smoke_timings/2"))
    assert data is None and "smoke_timings/1" in err
    data, err = smt.parse_timings(json.dumps({"schema": "smoke_timings/1",
                                              "entries": {"a": 1}}))
    assert data is None and err == "entries was not a list"
    data, err = smt.parse_timings("not json at all")
    assert data is None and "not valid JSON" in err
    data, err = smt.parse_timings("[]")
    assert data is None and err


def test_parse_normalises_entries_to_exactly_six_keys():
    data, err = smt.parse_timings(_dataset([
        dict(_entry(), extra="ignored", seconds="12.5", exit_code="1"),
    ]))
    assert err == ""
    (row,) = data["entries"]
    assert set(row) == {"entry", "kind", "status", "seconds", "cap_s", "exit_code"}
    assert row["seconds"] == 12.5 and row["exit_code"] == 1


def test_null_seconds_stay_null_and_are_never_counted_as_timed():
    """A skipped entry never ran: 0 s would be a fabricated measurement."""
    data, _ = smt.parse_timings(_dataset([
        _entry("imaging/skip.py", status="skipped", seconds=None, cap=None,
               exit_code=None),
        _entry("imaging/x.py", seconds=12.0),
    ]))
    by_entry = {e["entry"]: e for e in data["entries"]}
    assert by_entry["imaging/skip.py"]["seconds"] is None
    counts = smt.leg_counts(data["entries"])
    assert counts["timed"] == 1 and counts["skipped"] == 1
    assert counts["total_s"] == 12.0


# --- reading one extracted artifact -----------------------------------------

def test_several_dataset_files_merge_on_the_entry_path(tmp_path):
    root = tmp_path / "art"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir(parents=True)
    (root / "a" / "smoke_timings.json").write_text(
        _dataset([_entry("imaging/x.py", seconds=1.0)], profile="first"))
    (root / "b" / "smoke_timings.json").write_text(
        _dataset([_entry("imaging/x.py", seconds=99.0),
                  _entry("imaging/y.py", seconds=2.0)]))
    entries, err, meta = smt.read_downloaded_leg(root)
    assert err == ""
    assert [e["entry"] for e in entries] == ["imaging/x.py", "imaging/y.py"]
    # first file in sorted path order wins the shared path
    assert entries[0]["seconds"] == 1.0
    assert meta["env_profile"] == "first" and meta["python"] == "3.12"


def test_an_artifact_with_no_usable_dataset_is_an_honest_error(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert smt.read_downloaded_leg(empty) == ([], smt.NO_DATASET_ERROR, {})
    bad = _extracted(tmp_path, [_entry()], sub="bad", schema="smoke_timings/0")
    entries, err, meta = smt.read_downloaded_leg(bad)
    assert entries == [] and err == smt.NO_DATASET_ERROR and meta == {}


def test_a_dataset_with_no_entries_is_measured_not_absent(tmp_path):
    """"Observed, nothing there" must stay distinguishable from "absent"."""
    entries, err, meta = smt.read_downloaded_leg(_extracted(tmp_path, []))
    assert entries == [] and err == "" and meta["python"] == "3.12"


# --- the per-repo sidecar ----------------------------------------------------

def test_sidecar_with_a_repo_level_error_carries_no_legs():
    side = smt.build_sidecar(REPO, "workspaces", OWNER, [], "T",
                             error="gh api exited 1")
    assert side["error"] == "gh api exited 1" and side["legs"] == []


def test_sidecar_leg_carries_provenance_counts_and_the_run_url(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=12.0),
        _entry("imaging/skip.py", status="skipped", seconds=None),
    ]), "error": ""}]
    (leg,) = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")["legs"]
    assert leg["python"] == "3.12" and leg["artifact_id"] == 11
    assert leg["run_id"] == 7 and leg["run_url"] == RUN_URL
    assert leg["head_branch"] == "main" and leg["head_sha"] == "abc123"
    assert leg["at"] == "2026-09-01T10:00:00Z" and leg["env_profile"] == "smoke"
    assert leg["counts"] == {"passed": 1, "failed": 0, "skipped": 1,
                             "timeout": 0, "timed": 1}
    assert leg["total_s"] == 12.0 and "total_s" not in leg["counts"]


def test_a_failed_leg_keeps_its_provenance_and_loses_no_sibling(tmp_path):
    """One leg's 403 must not cost the repo its other leg."""
    good = _selected(name="smoke-timings-3.11", id_=1, run_id=7)
    bad = _selected(name="smoke-timings-3.12", id_=2, run_id=7)
    legs = [
        {"artifact": good, "dir": _extracted(tmp_path, [_entry(seconds=3.0)]),
         "error": ""},
        {"artifact": bad, "dir": None, "error": "HTTP 403: Resource not accessible"},
    ]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    by_py = {leg["python"]: leg for leg in side["legs"]}
    assert by_py["3.11"]["entries"] and by_py["3.11"]["error"] == ""
    assert by_py["3.12"]["entries"] == []
    assert "403" in by_py["3.12"]["error"]
    assert by_py["3.12"]["run_url"] == RUN_URL      # provenance survives


def test_read_downloads_pairs_artifacts_with_dirs_and_error_markers(tmp_path):
    arts = smt.select_artifacts([_artifact(id_=1), _artifact("smoke-timings-3.11", id_=2)])
    (tmp_path / "1").mkdir()
    (tmp_path / "2.error").write_text("HTTP 403: Resource not accessible\nby integration\n")
    legs = {leg["artifact"]["id"]: leg for leg in smt.read_downloads(arts, tmp_path)}
    assert legs[1]["dir"] == tmp_path / "1" and legs[1]["error"] == ""
    assert legs[2]["dir"] is None and legs[2]["error"].startswith("HTTP 403")


# --- events, drift, and the prompts they carry ------------------------------

def test_a_timeout_becomes_an_event_with_its_own_prompt(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/slow.py", status="timeout", seconds=None, cap=600.0,
               exit_code=None),
    ]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate([side], {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    (event,) = roll["events"]
    assert event["kind"] == "timeout" and event["entry"] == "imaging/slow.py"
    assert event["run_url"] == RUN_URL and event["cap_s"] == 600.0
    assert event["prompt"] == (
        f"Use the bug skill. kill timer: {REPO} imaging/slow.py TIMEOUT (600s) on {RUN_URL} "
        f"— stack tail in the run log"
    )
    # A killed entry has no duration, so it is an event and NOT a timed row.
    assert roll["rows"] == []


def test_a_timeout_without_a_cap_still_prompts():
    assert smt.timeout_prompt(REPO, "imaging/x.py", None, RUN_URL).startswith(
        f"Use the bug skill. kill timer: {REPO} imaging/x.py TIMEOUT (?s) on ")


def _prev_board(rows):
    return {"performance": {"scripts": {"rows": rows}}}


def _prev_row(seconds=10.0, run_id=6, entry="imaging/x.py", python="3.12"):
    return {"repo": REPO, "python": python, "entry": entry, "seconds": seconds,
            "run_id": run_id, "run_url": PREV_RUN_URL}


def test_drift_needs_both_the_ratio_and_the_absolute_floor():
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    # 3x but only +2s — jitter on a fast script, not a regression.
    assert smt.classify_drift(3.0, _prev_row(1.0), thr, run_id=7)[0] == "ok"
    # +40s but only 1.4x — big, but that is what a long script's noise looks like.
    assert smt.classify_drift(140.0, _prev_row(100.0), thr, run_id=7)[0] == "ok"
    state, ratio, delta = smt.classify_drift(30.0, _prev_row(10.0), thr, run_id=7)
    assert (state, ratio, delta) == ("warn", 3.0, 20.0)


def test_drift_is_ok_when_either_side_is_missing():
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    assert smt.classify_drift(None, _prev_row(), thr) == ("ok", None, None)
    assert smt.classify_drift(30.0, None, thr) == ("ok", None, None)
    assert smt.classify_drift(30.0, {"seconds": None}, thr) == ("ok", None, None)


def test_a_run_is_never_compared_against_itself():
    """The previous board is re-read on every render — a second render of the
    same run must not report a reassuring 1.0x, or anything at all."""
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    assert smt.classify_drift(30.0, _prev_row(10.0, run_id=7), thr, run_id=7) == (
        "ok", None, None)


def test_prev_rows_are_keyed_by_repo_python_and_entry():
    rows = smt.prev_rows_of(_prev_board([_prev_row(), _prev_row(python="3.11")]))
    assert set(rows) == {(REPO, "3.12", "imaging/x.py"), (REPO, "3.11", "imaging/x.py")}


def test_malformed_prev_boards_mean_no_comparison():
    for board in (None, "nope", {}, {"performance": "nope"},
                  {"performance": {"scripts": "nope"}},
                  {"performance": {"scripts": {"rows": "nope"}}},
                  {"performance": {"scripts": {"rows": [None, "x", {}]}}}):
        assert smt.prev_rows_of(board) == {}


def test_aggregate_flags_a_slowed_row_with_its_prompt(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=30.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate([side], _prev_board([_prev_row(10.0)]), "T",
                         {"slow_factor": 2.0, "min_delta_s": 5, "top_n": 5})
    (row,) = roll["rows"]
    assert row["state"] == "warn" and row["ratio"] == 3.0 and row["delta_s"] == 20.0
    assert row["prev_s"] == 10.0 and row["prev_run_id"] == 6
    assert row["run_id"] == 7 and row["run_url"] == RUN_URL
    assert row["prompt"] == (
        f"Use the bug skill. slow script: {REPO} imaging/x.py 10s → 30s between runs "
        f"{PREV_RUN_URL} → {RUN_URL}"
    )
    assert roll["slowed"] == [row]
    assert roll["thresholds"]["slow_factor"] == 2.0


def test_aggregate_repo_row_carries_coverage_and_the_slowest_entries(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/a.py", seconds=1.0),
        _entry("imaging/b.py", seconds=30.0),
        _entry("imaging/c.py", seconds=10.0),
        _entry("imaging/d.py", status="skipped", seconds=None),
    ]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate([side], {}, "T", {"slow_factor": 2.0, "min_delta_s": 5,
                                           "top_n": 2})
    (repo_row,) = roll["repos"]
    assert repo_row["entries"] == 4 and repo_row["timed"] == 3
    assert repo_row["total_s"] == 41.0 and repo_row["python"] == "3.12"
    assert [s["entry"] for s in repo_row["slowest"]] == ["imaging/b.py", "imaging/c.py"]


def test_aggregate_errors_carry_both_repo_and_leg_level_failures(tmp_path):
    dead = smt.build_sidecar("RepoB", "workspaces", OWNER, [], "T",
                             error="gh api exited 1")
    partial = smt.build_sidecar(REPO, "workspaces", OWNER, [
        {"artifact": _selected(), "dir": None, "error": "HTTP 403"},
    ], "T")
    roll = smt.aggregate([dead, partial], {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert {"repo": "RepoB", "error": "gh api exited 1"} in roll["errors"]
    assert {"repo": REPO, "error": "3.12: HTTP 403"} in roll["errors"]
    # ...and the dead repo contributes no rows that could read as "all quiet".
    assert roll["rows"] == [] and roll["repos"][0]["error"] == "HTTP 403"


def test_aggregate_ordering_is_stable(tmp_path):
    def side(repo, python, entries, art_id):
        art = _selected(name=f"smoke-timings-{python}", id_=art_id)
        return smt.build_sidecar(repo, "workspaces", OWNER, [
            {"artifact": art, "dir": _extracted(tmp_path, entries,
                                                sub=f"{repo}-{python}"),
             "error": ""}], "T")

    b = side("RepoB", "3.12", [_entry("imaging/z.py", seconds=1.0)], 1)
    a = side(REPO, "3.12", [_entry("imaging/b.py", seconds=1.0),
                            _entry("imaging/a.py", seconds=2.0)], 2)
    a11 = side(REPO, "3.11", [_entry("imaging/a.py", seconds=3.0)], 3)
    roll = smt.aggregate([b, a, a11], {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert [(r["repo"], r["python"]) for r in roll["repos"]] == [
        (REPO, "3.11"), (REPO, "3.12"), ("RepoB", "3.12")]
    assert [(r["repo"], r["python"], r["entry"]) for r in roll["rows"]] == [
        (REPO, "3.11", "imaging/a.py"),
        (REPO, "3.12", "imaging/a.py"),
        (REPO, "3.12", "imaging/b.py"),
        ("RepoB", "3.12", "imaging/z.py"),
    ]


def test_aggregate_survives_garbage_sidecars():
    roll = smt.aggregate([None, "nope", {}, {"name": REPO, "legs": "nope"},
                          {"name": REPO, "legs": [None, {"entries": "nope"}]}],
                         {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert roll["rows"] == [] and roll["events"] == []


# --- thresholds --------------------------------------------------------------

def test_thresholds_load_from_config(tmp_path):
    assert smt.load_thresholds(_cfg(tmp_path, 3.0, 9, 2)) == {
        "slow_factor": 3.0, "min_delta_s": 9, "top_n": 2}
    assert (smt.load_thresholds(tmp_path / "absent.yaml")
            == smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)


def test_real_config_declares_the_smoke_timings_thresholds():
    """The shipped policy file must carry the block the check reads."""
    thr = smt.load_thresholds()
    assert thr["slow_factor"] >= 1.0 and thr["min_delta_s"] >= 1
    assert thr["top_n"] >= 1


# --- main wiring -------------------------------------------------------------

def test_plan_prints_the_ids_to_download(monkeypatch, capsys):
    listing = json.dumps({"artifacts": [
        _artifact(id_=1), _artifact("smoke-timings-3.11", id_=2),
        _artifact("smoke-timings-scripts-ProjA-imaging", id_=3),
    ]})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(listing))
    assert smt.main(["--plan"]) == 0
    assert capsys.readouterr().out.split("\n")[:2] == [
        "2 smoke-timings-3.11", "1 smoke-timings-3.12"]


def test_plan_says_nothing_on_garbage(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("not json"))
    assert smt.main(["--plan"]) == 0
    assert capsys.readouterr().out == ""


def test_main_writes_sidecar_then_aggregates(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    listing = tmp_path / "listing.json"
    listing.write_text(json.dumps({"artifacts": [_artifact()]}))
    downloads = tmp_path / "downloads"
    _extracted(downloads, [_entry("imaging/x.py", seconds=30.0)], sub="11")

    out = per_repo / f"{REPO}.smoke_timings.json"
    assert smt.main(["--name", REPO, "--group", "workspaces", "--owner", OWNER,
                     "--ts", "T", "--listing", str(listing),
                     "--downloads", str(downloads), "--out", str(out)]) == 0
    side = json.loads(out.read_text())
    assert side["legs"][0]["counts"]["timed"] == 1
    assert "script(s) timed" in capsys.readouterr().out

    prev = tmp_path / "board.json"
    prev.write_text(json.dumps(_prev_board([_prev_row(10.0)])))
    roll_path = tmp_path / "smoke_timings.json"
    # An EMPTY record dir, so the test exercises the previous-board fallback it
    # was written for. Without it the call falls through to the repo's live
    # timings/ (#208: the first daily record commit landed and this test went
    # red on main — a test-isolation hole, not a regression).
    assert smt.main(["--aggregate", "--per-repo-dir", str(per_repo),
                     "--prev-board", str(prev), "--ts", "T",
                     "--record-dir", str(tmp_path / "empty-record"),
                     "--out", str(roll_path)]) == 0
    roll = json.loads(roll_path.read_text())
    assert roll["rows"][0]["repo"] == REPO and roll["rows"][0]["state"] == "warn"
    assert "scripts timed across 1 repos" in capsys.readouterr().out


def test_sidecar_notes_reach_the_rollup_keyed_by_repo():
    """#381: the smoke aggregate carries each sidecar's notes, keyed by repo."""
    note = "smoke-timings-3.11: no main run in the artifact window"
    noted = smt.build_sidecar(REPO, "workspaces", OWNER, [], "T", notes=[note])
    quiet = smt.build_sidecar("RepoB", "workspaces", OWNER, [], "T")
    roll = smt.aggregate([noted, quiet], {}, "T",
                         smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert roll["notes"] == {REPO: [note]}


def test_main_records_a_fetch_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    out = tmp_path / f"{REPO}.smoke_timings.json"
    assert smt.main(["--name", REPO, "--group", "workspaces", "--ts", "T",
                     "--out", str(out), "--fetch-error", "gh api exited 1"]) == 0
    side = json.loads(out.read_text())
    assert side["error"] == "gh api exited 1" and side["legs"] == []
    assert "UNAVAILABLE" in capsys.readouterr().out


def test_main_treats_an_unparseable_listing_as_a_fetch_error(tmp_path, monkeypatch,
                                                             capsys):
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    listing = tmp_path / "listing.json"
    listing.write_text("<html>404</html>")
    out = tmp_path / f"{REPO}.smoke_timings.json"
    assert smt.main(["--name", REPO, "--group", "workspaces", "--ts", "T",
                     "--listing", str(listing), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["error"] == "artifacts listing was not valid JSON"
    capsys.readouterr()


def test_summary_lines_are_honest_about_unavailability(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    dead = smt.build_sidecar(REPO, "workspaces", OWNER, [], "T", error="boom")
    assert "UNAVAILABLE" in smt.repo_summary_line(dead)
    roll = smt.aggregate([dead], {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert "1 unavailable" in smt.summary_line(roll)


# --- the committed record is the previous observation; the board is fallback --
#
# The published board.json is the same artifact this render produces, so a Pages
# gap loses it. `timings/scripts/<repo>.jsonl` is the durable copy (see
# heart/timings.py) and it wins whenever it has anything.

def _record_rows(seconds, run_id=6):
    return {(REPO, "3.12", "imaging/x.py"): {
        "seconds": seconds, "run_id": run_id, "run_url": PREV_RUN_URL,
        "status": "passed", "cap_s": 600.0,
    }}


def test_aggregate_prefers_the_committed_record_over_the_previous_board(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=30.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate(
        [side],
        # The board would say the script always took 30s — no drift.
        _prev_board([_prev_row(30.0)]), "T",
        {"slow_factor": 2.0, "min_delta_s": 5, "top_n": 5},
        # The record says it took 10s last run — the drift is real.
        record_prev_rows=_record_rows(10.0),
    )
    (row,) = roll["rows"]
    assert row["state"] == "warn" and row["prev_s"] == 10.0 and row["ratio"] == 3.0


def test_aggregate_falls_back_to_the_previous_board_when_the_record_is_empty(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=30.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    for record in (None, {}):
        roll = smt.aggregate([side], _prev_board([_prev_row(10.0)]), "T",
                             {"slow_factor": 2.0, "min_delta_s": 5, "top_n": 5},
                             record_prev_rows=record)
        (row,) = roll["rows"]
        assert row["state"] == "warn" and row["prev_s"] == 10.0


def test_the_repo_rows_carry_the_provenance_the_record_stores(tmp_path):
    """head_sha + env_profile: which commit was measured, under which profile.
    The sidecar leg has held both since phase 1; the rollup now passes them on
    so `timings/scripts/<repo>.jsonl` can record them."""
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=12.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    assert side["legs"][0]["head_sha"] == "abc123"
    assert side["legs"][0]["env_profile"] == "smoke"
    (repo_row,) = smt.aggregate([side], {}, "T",
                                smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)["repos"]
    assert repo_row["head_sha"] == "abc123"
    assert repo_row["env_profile"] == "smoke"
    assert repo_row["head_branch"] == "main"


def test_main_aggregate_reads_the_record_directory(tmp_path, monkeypatch, capsys):
    import json as _json

    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=30.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    (per_repo / f"{REPO}.smoke_timings.json").write_text(_json.dumps(side))

    scripts = tmp_path / "timings" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / f"{REPO}.jsonl").write_text(_json.dumps({
        "date": "2026-09-04", "at": "", "python": "3.12", "run_id": 6,
        "run_url": PREV_RUN_URL, "head_branch": "main", "head_sha": "",
        "env_profile": "smoke", "entries": {"imaging/x.py": [10.0, "passed", 600.0]},
    }) + "\n")

    out = tmp_path / "smoke_timings.json"
    assert smt.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                     "--record-dir", str(tmp_path / "timings"),
                     "--out", str(out)]) == 0
    (row,) = _json.loads(out.read_text())["rows"]
    assert row["state"] == "warn" and row["prev_s"] == 10.0 and row["prev_run_id"] == 6
    capsys.readouterr()


def test_main_aggregate_compares_only_inside_the_current_epoch(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """#208: a script's seconds recorded before a boundary in
    timings/epochs.jsonl measured a different world — the 3.12 leg here was
    last recorded before the rebuild, so it has no baseline at all rather than
    a stale one, while the 3.13 leg is compared against its post-boundary
    observation."""
    import json as _json

    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    per_repo = tmp_path / "per-repo"
    per_repo.mkdir()
    legs = [
        {"artifact": _selected(name="smoke-timings-3.12", id_=11),
         "dir": _extracted(tmp_path, [_entry("imaging/x.py", seconds=30.0)],
                           sub="a12", python="3.12"),
         "error": ""},
        {"artifact": _selected(name="smoke-timings-3.13", id_=12),
         "dir": _extracted(tmp_path, [_entry("imaging/x.py", seconds=30.0)],
                           sub="a13", python="3.13"),
         "error": ""},
    ]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    (per_repo / f"{REPO}.smoke_timings.json").write_text(_json.dumps(side))

    record = tmp_path / "timings"
    (record / "scripts").mkdir(parents=True)
    (record / "epochs.jsonl").write_text(_json.dumps({
        "date": "2026-09-05", "label": "legacy",
        "note": "the reference round before the rebuild",
    }) + "\n")

    def _line(date, python, run_id, seconds):
        return {"date": date, "at": "", "python": python, "run_id": run_id,
                "run_url": PREV_RUN_URL, "head_branch": "main", "head_sha": "",
                "env_profile": "smoke",
                "entries": {"imaging/x.py": [seconds, "passed", 600.0]}}

    (record / "scripts" / f"{REPO}.jsonl").write_text("".join(
        _json.dumps(line) + "\n" for line in (
            _line("2026-09-03", "3.12", 5, 10.0),     # before the boundary
            _line("2026-09-05", "3.13", 6, 28.0),     # after it
        )))

    out = tmp_path / "smoke_timings.json"
    assert smt.main(["--aggregate", "--per-repo-dir", str(per_repo), "--ts", "T",
                     "--record-dir", str(record), "--out", str(out)]) == 0
    rows = {r["python"]: r for r in _json.loads(out.read_text())["rows"]}
    # 30s against a pre-boundary 10s would have read as a 3x regression.
    assert rows["3.12"]["prev_s"] is None and rows["3.12"]["state"] == "ok"
    assert rows["3.13"]["prev_s"] == 28.0 and rows["3.13"]["prev_run_id"] == 6
    capsys.readouterr()


# --- the cache-state sidecar (hot or cold) ----------------------------------
# The smoke workflow restores a JAX compile cache, a numba function cache and
# the simulated datasets between runs and writes `cache_state.json` beside the
# timings dataset; the libraries' workflow writes the same sidecar with the jax
# and numba sections only. A run that recompiled everything is not a slower
# run, it is a differently conditioned one, and the comparison has to be able
# to tell them apart.

# Sentinel for "the emitter did not write this key at all", which is a
# different thing from having written null.
_ABSENT = object()


def _cache_state(*, jax_hit=True, ds_hit=False, numba_hit=True, epoch="1",
                 schema="cache_state/1", jax_key="pyauto-jax-...-e1-",
                 setup_s=104):
    return json.dumps({
        "schema": schema,
        "epoch": epoch,
        "jax": {"path": "/w/.pyauto_jax_cache", "restored_key":
                jax_key if jax_hit else "", "hit": jax_hit, "exact": False,
                "size_mb_before": 40, "size_mb_after": 55,
                "entries_before": 120, "entries_after": 180},
        "datasets": {"path": "workspace/dataset", "restored_key":
                     "pyauto-datasets-...-" if ds_hit else "", "hit": ds_hit,
                     "exact": False, "size_mb_before": 0, "size_mb_after": 90,
                     "entries_before": 0, "entries_after": 12},
        "numba": {"path": "/w/.numba_cache", "restored_key":
                  "pyauto-numba-...-" if numba_hit else "", "hit": numba_hit,
                  "exact": False, "size_mb_before": 3, "size_mb_after": 9,
                  "entries_before": 30, "entries_after": 61},
        # The gate's fixed overhead, measured by the workflow's two mark steps.
        **({} if setup_s is _ABSENT else {"setup_s": setup_s}),
    })


def _cache_state_without_setup(**kw):
    """A sidecar from the emitter that predates the setup_s field."""
    return _cache_state(setup_s=_ABSENT, **kw)


def _cache_state_without_numba(**kw):
    """A sidecar from the emitter that predates the numba cache."""
    payload = json.loads(_cache_state(**kw))
    payload.pop("numba")
    return json.dumps(payload)


def _with_cache(directory, **kw):
    """Drop a cache_state.json beside an already-extracted dataset."""
    (directory / smt.CACHE_STATE_FILENAME).write_text(_cache_state(**kw))
    return directory


def test_cache_state_parses_hit_and_miss_per_section():
    state, err = smt.parse_cache_state(
        _cache_state(jax_hit=True, ds_hit=False, numba_hit=True))
    assert err == ""
    assert state["jax"] == "hit" and state["datasets"] == "miss"
    assert state["numba"] == "hit"
    assert state["epoch"] == "1"
    assert state["jax_restored_key"].startswith("pyauto-jax-")
    assert state["datasets_restored_key"] == ""
    assert state["numba_restored_key"].startswith("pyauto-numba-")

    cold, err = smt.parse_cache_state(_cache_state(numba_hit=False))
    assert err == "" and cold["numba"] == "miss"
    assert cold["numba_restored_key"] == ""


def test_cache_state_rejects_a_foreign_or_broken_sidecar():
    """Written by another organ on a runner we do not control: a surprise
    degrades to no state, never to an exception out of an unattended check."""
    for text in ("{", "[]", '"nope"', _cache_state(schema="cache_state/0")):
        state, err = smt.parse_cache_state(text)
        assert state is None and err


def test_a_missing_section_is_a_miss_not_a_hit():
    """Both workflows have written `jax` and `datasets` on every run since the
    sidecar existed, so an absent one is not evidence that anything was
    restored."""
    state, err = smt.parse_cache_state(json.dumps({"schema": "cache_state/1"}))
    assert err == "" and state["jax"] == "miss" and state["datasets"] == "miss"


def test_a_missing_numba_section_is_unknown_not_a_miss():
    """`numba` is ADDITIVE to the schema. A sidecar without it is an older
    EMITTER, not a run that restored nothing — reading it as a miss would
    date-stamp every earlier artifact cold and suppress its comparisons."""
    state, err = smt.parse_cache_state(_cache_state_without_numba(jax_hit=True))
    assert err == ""
    # The two original sections are untouched by the addition.
    assert state["jax"] == "hit" and state["datasets"] == "miss"
    assert state["numba"] == "unknown"
    assert state["numba_restored_key"] == ""
    # A section that is present but not an object is no section at all.
    payload = json.loads(_cache_state())
    payload["numba"] = "yes"
    state, err = smt.parse_cache_state(json.dumps(payload))
    assert err == "" and state["numba"] == "unknown"


def test_the_cache_view_carries_the_numba_state_beside_the_other_two():
    view = smt.cache_view({"jax": "hit", "datasets": "miss", "numba": "miss",
                           "epoch": "1"})
    assert view == {"jax": "hit", "datasets": "miss", "numba": "miss",
                    "epoch": "1", "setup_s": None}
    # Anything that is not one of the two known states reads unknown, numba
    # included — and no sidecar at all is unknown on every side.
    assert smt.cache_view({"jax": "hit", "numba": "warm"})["numba"] == "unknown"
    assert smt.cache_view(None) == {"jax": "unknown", "datasets": "unknown",
                                    "numba": "unknown", "epoch": "",
                                    "setup_s": None}


def test_the_sidecar_carries_the_gates_fixed_overhead():
    """`setup_s` is job start -> first script: checkout, chain clone, python
    setup, install. It is the number the cache work is judged on, so it rides
    the sidecar rather than being scraped out of the Actions UI by hand."""
    state, err = smt.parse_cache_state(_cache_state(setup_s=104))
    assert err == "" and state["setup_s"] == 104.0
    assert smt.cache_view(state)["setup_s"] == 104.0
    # A leg that spent no measurable time is a real reading, not an absence.
    state, _ = smt.parse_cache_state(_cache_state(setup_s=0))
    assert state["setup_s"] == 0.0


def test_a_sidecar_without_setup_s_is_none_never_a_zero():
    """Additive like `numba` was: a sidecar without the field is an OLDER
    EMITTER, and a gate that spent no time getting ready is not a thing that
    happens — so its absence must not render as a measurement of 0 s."""
    state, err = smt.parse_cache_state(_cache_state_without_setup())
    assert err == "" and state["setup_s"] is None
    assert smt.cache_view(state)["setup_s"] is None
    # The cache states of that older sidecar are read exactly as before.
    assert state["jax"] == "hit" and state["numba"] == "hit"


def test_an_unreadable_setup_s_is_none_rather_than_an_exception():
    """Written by another organ on a runner we do not control: every surprise
    degrades to the honest unknown."""
    for value in (None, "104", True, -5, float("nan"), float("inf"), {}):
        state, err = smt.parse_cache_state(_cache_state(setup_s=value))
        assert err == "", value
        assert state["setup_s"] is None, value
    assert smt.cache_view({"setup_s": "104"})["setup_s"] is None
    assert smt.cache_view(None)["setup_s"] is None


def test_a_leg_carries_its_cache_state_when_the_sidecar_rode_along(tmp_path):
    directory = _with_cache(_extracted(tmp_path, [_entry()]))
    entries, err, meta = smt.read_downloaded_leg(directory)
    assert err == "" and entries
    assert meta["cache"] == {"jax": "hit", "datasets": "miss",
                             "numba": "hit", "epoch": "1", "setup_s": 104.0}


def test_a_leg_without_the_sidecar_is_unknown_never_a_miss(tmp_path):
    """Every artifact older than the sidecar. "We do not know" must stay
    distinguishable from "nothing was restored"."""
    entries, err, meta = smt.read_downloaded_leg(_extracted(tmp_path, [_entry()]))
    assert err == "" and meta["cache"] == {"jax": "unknown",
                                           "datasets": "unknown",
                                           "numba": "unknown", "epoch": "",
                                           "setup_s": None}


def test_an_unparseable_sidecar_reads_unknown_and_loses_no_timings(tmp_path):
    directory = _extracted(tmp_path, [_entry()])
    (directory / smt.CACHE_STATE_FILENAME).write_text("{ not json")
    entries, err, meta = smt.read_downloaded_leg(directory)
    assert entries and err == "" and meta["cache"]["jax"] == "unknown"


def test_the_sidecar_leg_and_the_rollup_carry_the_cache_state(tmp_path):
    legs = [{"artifact": _selected(),
             "dir": _with_cache(_extracted(tmp_path, [_entry(seconds=12.0)])),
             "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    (leg,) = side["legs"]
    assert leg["cache"] == {"jax": "hit", "datasets": "miss",
                            "numba": "hit", "epoch": "1", "setup_s": 104.0}

    roll = smt.aggregate([side], {}, "T", smt.DEFAULT_SMOKE_TIMINGS_THRESHOLDS)
    assert roll["repos"][0]["cache"] == leg["cache"]
    (row,) = roll["rows"]
    assert row["cache_jax"] == "hit" and row["prev_cache_jax"] == "unknown"


def test_a_failed_leg_has_no_cache_state_either(tmp_path):
    side = smt.build_sidecar(REPO, "workspaces", OWNER, [
        {"artifact": _selected(), "dir": None, "error": "HTTP 403"},
    ], "T")
    (leg,) = side["legs"]
    assert leg["cache"] == {"jax": "unknown", "datasets": "unknown",
                            "numba": "unknown", "epoch": "", "setup_s": None}


def test_drift_is_never_classified_across_two_known_cache_states():
    """A cold run against a hot baseline is a recompile; a hot run against a
    cold one is the cache landing. Neither is a change anybody made."""
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    hot = dict(_prev_row(10.0), cache_jax="hit")
    assert smt.classify_drift(30.0, hot, thr, run_id=7, cache="miss") == (
        "ok", None, None)
    cold = dict(_prev_row(30.0), cache_jax="miss")
    assert smt.classify_drift(10.0, cold, thr, run_id=7, cache="hit") == (
        "ok", None, None)


def test_drift_is_classified_normally_for_equal_or_unknown_cache_states():
    """Two cold runs are comparable, and an unknown on either side compares
    exactly as it did before the sidecar existed."""
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    same = dict(_prev_row(10.0), cache_jax="miss")
    assert smt.classify_drift(30.0, same, thr, run_id=7, cache="miss")[0] == "warn"
    unknown_prev = dict(_prev_row(10.0), cache_jax="unknown")
    assert smt.classify_drift(30.0, unknown_prev, thr, run_id=7, cache="hit")[0] == "warn"
    assert smt.classify_drift(30.0, _prev_row(10.0), thr, run_id=7,
                              cache="hit")[0] == "warn"
    assert smt.classify_drift(30.0, dict(_prev_row(10.0), cache_jax="hit"),
                              thr, run_id=7)[0] == "warn"


def test_the_drift_rule_can_be_told_which_field_the_baseline_keeps_it_in():
    """The scripts rows compare on the JAX cache alone (`cache_jax`, the
    default); the unit rows compare on jax and numba COMBINED and keep that
    under `cache_state`, because calling a combined state `cache_jax` would
    name it after half of what it means."""
    thr = {"slow_factor": 2.0, "min_delta_s": 5}
    unit_prev = dict(_prev_row(10.0), cache_state="hit")
    assert smt.classify_drift(30.0, unit_prev, thr, run_id=7, cache="miss",
                              prev_cache_key="cache_state") == ("ok", None, None)
    # Read under the DEFAULT key that row does not carry, the same pair
    # compares normally — which is the point of naming the field explicitly.
    assert smt.classify_drift(30.0, unit_prev, thr, run_id=7,
                              cache="miss")[0] == "warn"
    # Equal states compare normally under either name.
    same = dict(_prev_row(10.0), cache_state="miss")
    assert smt.classify_drift(30.0, same, thr, run_id=7, cache="miss",
                              prev_cache_key="cache_state")[0] == "warn"


def test_the_board_fallback_carries_the_cache_state_through(tmp_path):
    """The published board is the other source of a previous row, so the state
    a baseline was measured under has to survive that path too."""
    rows = smt.prev_rows_of(_prev_board([dict(_prev_row(), cache_jax="hit")]))
    assert rows[(REPO, "3.12", "imaging/x.py")]["cache_jax"] == "hit"

    legs = [{"artifact": _selected(),
             "dir": _with_cache(_extracted(tmp_path, [_entry(seconds=30.0)]),
                                jax_hit=False),
             "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate([side], _prev_board([dict(_prev_row(10.0), cache_jax="hit")]),
                         "T", {"slow_factor": 2.0, "min_delta_s": 5, "top_n": 5})
    (row,) = roll["rows"]
    # 10s → 30s is a 3x, and it is not reported: the baseline ran hot.
    assert row["cache_jax"] == "miss" and row["prev_cache_jax"] == "hit"
    assert row["state"] == "ok" and row["ratio"] is None
    assert roll["slowed"] == []


# --- a leg split over several machines ---------------------------------------
def _part(shard, *, shards=2, run_id=7, python="3.12", **kw):
    return _artifact(f"smoke-timings-{python}-shard{shard}of{shards}",
                     id_=run_id * 10 + shard, run_id=run_id, **kw)


def _split_sidecar(tmp_path, *, error="", caches=()):
    legs = []
    for i, art in enumerate(smt.select_artifacts([_part(1), _part(2)])):
        directory = _extracted(tmp_path, [_entry(f"imaging/{i}.py", seconds=10.0 + i)], sub=str(i))
        if caches:
            _with_cache(directory, **caches[i])
        legs.append({"artifact": art, "dir": directory, "error": error if i else ""})
    return smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")


def test_a_split_leg_is_read_from_the_newest_run_with_every_part():
    listing = [
        _artifact(id_=1, run_id=5, created="2026-08-30T10:00:00Z"),   # before the split
        _part(1, run_id=6), _part(2, run_id=6),
        _part(1, run_id=7, created="2026-09-02T10:00:00Z"),           # still running
        _artifact("smoke-timings-3.13", id_=2, run_id=6),
    ]
    assert [a["id"] for a in smt.select_artifacts(listing)] == [61, 62, 2]
    assert smt.branch_notes(listing) == ["smoke-timings-3.12: run 7 not read, no part 2 of 2"]

    listing.append(_part(2, run_id=7, created="2026-09-02T10:05:00Z"))
    assert [a["id"] for a in smt.select_artifacts(listing)] == [71, 72, 2]
    assert smt.branch_notes(listing) == []


def test_a_workspace_may_stop_splitting_or_change_the_number_of_parts():
    split = [_part(1), _part(2)]
    whole = _artifact(id_=90, run_id=8, created="2026-09-02T10:00:00Z")
    assert [a["id"] for a in smt.select_artifacts(split + [whole])] == [90]
    three = [_part(i, shards=3, run_id=8, created="2026-09-02T10:00:00Z") for i in (1, 2, 3)]
    assert [a["id"] for a in smt.select_artifacts(split + three)] == [81, 82, 83]


def test_the_parts_become_one_leg(tmp_path):
    (leg,) = _split_sidecar(tmp_path)["legs"]
    assert leg["python"] == "3.12" and leg["run_id"] == 7 and leg["error"] == ""
    assert [e["entry"] for e in leg["entries"]] == ["imaging/0.py", "imaging/1.py"]
    assert leg["counts"]["timed"] == 2 and leg["total_s"] == 21.0


def test_a_part_that_did_not_download_gives_an_error_and_no_half_leg(tmp_path):
    (leg,) = _split_sidecar(tmp_path, error="HTTP 403")["legs"]
    assert leg["error"] == "HTTP 403" and leg["entries"] == [] and leg["counts"]["timed"] == 0


def test_a_cache_is_a_hit_only_if_every_part_restored_it(tmp_path):
    (leg,) = _split_sidecar(tmp_path, caches=(
        {"ds_hit": True, "setup_s": 80}, {"ds_hit": True, "jax_hit": False, "setup_s": 95}))["legs"]
    assert leg["cache"]["jax"] == "miss" and leg["cache"]["datasets"] == "hit"
    assert leg["cache"]["setup_s"] == 95


# --- absolute budgets (heart/budgets.py, #378) --------------------------------
def test_aggregate_rows_carry_a_stable_id_and_a_budget_record(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=75.0), _entry("imaging/y.py", seconds=5.0)]),
        "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    roll = smt.aggregate([side], {}, "2026-11-28T10:00:00+00:00")
    slow, quick = roll["rows"]
    assert slow["id"] == f"script:{REPO}:imaging/x.py:3.12"
    assert slow["budget"]["state"] == "over_budget"
    assert slow["budget"]["measured_s"] == 75.0 and slow["budget"]["budget_s"] == 60.0
    assert slow["budget"]["since"] == "2026-11-28"
    assert quick["budget"]["state"] == "within"


def test_budget_hysteresis_reads_the_board_even_when_the_record_is_the_baseline(tmp_path):
    legs = [{"artifact": _selected(), "dir": _extracted(tmp_path, [
        _entry("imaging/x.py", seconds=55.0)]), "error": ""}]
    side = smt.build_sidecar(REPO, "workspaces", OWNER, legs, "T")
    prev = _prev_board([dict(_prev_row(70.0), id=f"script:{REPO}:imaging/x.py:3.12",
                             budget={"state": "over_budget", "since": "2026-11-20"})])
    roll = smt.aggregate([side], prev, "2026-11-28T10:00:00+00:00",
                         record_prev_rows=_record_rows(50.0))
    (row,) = roll["rows"]
    assert row["budget"]["state"] == "over_budget"
    assert row["budget"]["since"] == "2026-11-20"
