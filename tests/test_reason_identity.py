"""tests/test_reason_identity.py — `reasons_detail`: one failure, one id (#417)."""

from __future__ import annotations

import copy
import re

import pytest

from heart import readiness
from tests.test_readiness import LIBS, make_snapshot

# A polled workspace: a quarantine entry for any other is refused.
WS = next(name for name, group in readiness.load_repo_groups().items()
          if group == "workspaces_test")
LIB, LIB2 = LIBS[4], LIBS[1]
REQUIRED = {"workspaces_test": ["Smoke Tests", "Navigator Check"]}
OLD = "2026-01-01T00:00:00+00:00"   # 151 days before the snapshot
OLDER = "2025-06-01T00:00:00+00:00"


def compute(snap, entries=()):
    return readiness.compute(snap, libraries=LIBS, required_workflows=REQUIRED,
                             quarantine=list(entries), gated_workspaces=[WS])


def _lib(**slices):
    snap = make_snapshot()
    snap["repos"][LIB].update(slices)
    return snap


def _ws(conclusion, run):
    snap = make_snapshot()
    snap["repos"][WS] = {"ci_status": {"group": "workspaces_test", "workflows": {
        "Smoke Tests": {"conclusion": conclusion, "created_at": f"2026-05-0{run}T00:00:00Z",
                        "url": f"https://ci.invalid/runs/{run}"},
        "Navigator Check": {"conclusion": "success"}}}}
    return snap


def _skew(status, floor, newest, leg="version_skew"):
    return make_snapshot(**{leg: {"ts": OLD, "workspaces": [
        {"workspace": WS, "library": LIB, "package": "demopkg", "status": status,
         "floor": floor, "newest_release": newest}]}})


def _validation(**fields):
    snap = make_snapshot()
    snap["validation_report"].update(fields)
    return snap


def _failed(run, script="scripts/a.py", version="2026.6.1.1"):
    return _validation(
        release_ready=False, validation_outcome="fail", testpypi_version=version,
        stages={"integrate": {"status": "fail", "run_url": f"https://ci.invalid/runs/{run}"}},
        failures=[{"project": "p", "script": script}], ts=f"2026-05-{run}T00:00:00+00:00")


def _push(**fields):
    snap = make_snapshot()
    snap["token_push"].update(fields)
    return snap


def _refused(*libs):
    rows = {lib: {"push": lib not in libs} for lib in LIBS}
    return _push(repos=rows)


def _moved(*libs, ancestor=None):
    snap = make_snapshot()
    rows = {}
    for lib in libs:
        head = "f" * 40
        rows[lib] = {"rehearsed": snap["validation_report"]["commit_shas"][lib],
                     "head": head, "status": "ok", "ancestor": ancestor}
        snap["repos"][lib]["ci_status"]["head_sha"] = head
    if ancestor is not None:
        snap["rehearsal_ancestry"] = {"repos": rows}
    return snap


def _unknown_head(*libs):
    snap = make_snapshot()
    for lib in libs:
        snap["repos"][lib]["ci_status"].pop("head_sha")
    return snap


def _drift(*paths, label="chi"):
    return make_snapshot(profiling_drift={"findings": [
        {"path": p, "drift": [{"label": label}]} for p in paths]})


def _entry(**kw):
    return {"workspace": WS, "script": "scripts/demo/s1.py", "bug": "DemoLib#12",
            "filed": "2026-05-29", "expires": "2026-06-05", **kw}


def _skipped(*rows):
    return _validation(quarantined=[
        {"project": project, "script": script, "quarantined": "DemoLib#12",
         "quarantine_entry": {"workspace": WS, "script": "scripts/demo/s1.py"}}
        for project, script in rows])


def _no_libs():
    snap = make_snapshot()
    del snap["repos"][LIB]
    return snap


def _workflow_drift(**row):
    return make_snapshot(required_workflow_drift={"available": True, "repos": [
        {"name": WS, **row}]})


# id -> two readings of the same failure whose counts, ages, versions and run
# numbers all differ. Each value is a snapshot, or (snapshot, quarantine entries).
SAME_FAILURE = {
    f"lib_unknown:{LIB}": (_no_libs(), _no_libs()),
    f"lib_ci_unavailable:{LIB}": (_lib(ci_status={"error": "HTTP 502"}),
                                  _lib(ci_status={"error": "timed out after 30s"})),
    f"lib_ci:{LIB}": (_lib(ci_status={"conclusion": "failure", "url": "u/1"}),
                      _lib(ci_status={"conclusion": "timed_out", "url": "u/2"})),
    f"lib_branch:{LIB}": (_lib(repo_state={"branch": "a"}), _lib(repo_state={"branch": "b"})),
    f"lib_dirty:{LIB}": (_lib(repo_state={"dirty_real": 1}), _lib(repo_state={"dirty_real": 9})),
    f"lib_behind:{LIB}": (_lib(repo_state={"behind": 1}), _lib(repo_state={"behind": 40})),
    f"ws_ci:{WS}:Smoke Tests": (_ws("failure", 1), _ws("timed_out", 2)),
    "test_failing": (
        make_snapshot(test_run={"ready": False, "failed": 9, "run_label": "cloud#1"}),
        make_snapshot(test_run={"ready": False, "failed": 0, "source": "cloud",
                                "run_label": "cloud#2"})),
    "test_stale": (make_snapshot(test_run={"ready": True, "ts": OLD}),
                   make_snapshot(test_run={"ready": True, "ts": OLDER})),
    "test_unknown": (make_snapshot(test_run=None), make_snapshot(test_run={"ready": None})),
    "parked": (make_snapshot(test_run={"ready": True, "parked_stale_count": 1}),
               make_snapshot(test_run={"ready": True, "parked_stale_count": 7})),
    f"skew_unsatisfiable:{WS}:{LIB}": (_skew("UNSATISFIABLE", "9.1", "8.1"),
                                       _skew("UNSATISFIABLE", "9.2", "8.7")),
    f"skew_bad:{WS}:{LIB}": (_skew("BAD", "x", "8.1"), _skew("BAD", "y", "8.7")),
    f"skew_unknown:{WS}:{LIB}": (_skew("UNKNOWN", "9.1", None), _skew("UNKNOWN", "9.2", None)),
    f"skew_pypi_unsatisfiable:{WS}:demopkg": (
        _skew("UNSATISFIABLE", "9.1", "", "version_skew_pypi"),
        _skew("UNSATISFIABLE", "9.2", "", "version_skew_pypi")),
    f"skew_pypi_bad:{WS}:demopkg": (_skew("BAD", "x", "", "version_skew_pypi"),
                                     _skew("BAD", "y", "", "version_skew_pypi")),
    f"skew_pypi_floor_yanked:{WS}:demopkg": (
        _skew("FLOOR_YANKED", "9.1", "", "version_skew_pypi"),
        _skew("FLOOR_YANKED", "9.2", "", "version_skew_pypi")),
    f"skew_pypi_unknown:{WS}:demopkg": (_skew("UNKNOWN", "9.1", "", "version_skew_pypi"),
                                         _skew("UNKNOWN", "9.2", "", "version_skew_pypi")),
    "manifest_drift:hub blurb": tuple(
        make_snapshot(manifest_drift={"available": True, "checks": {
            "hub blurb": {"ok": False, "problems": ["p"] * n}}}) for n in (1, 5)),
    f"required_workflow_drift:{WS}:Smoke Tests": (
        _workflow_drift(missing=["Smoke Tests"]),
        _workflow_drift(missing=["Smoke Tests", "Navigator Check"])),
    "required_workflow_unknown": (_workflow_drift(error="502"), _workflow_drift(error="504")),
    "install_not_ready:testpypi:B,F": tuple(
        make_snapshot(verify_install={"ready": False, "index": "testpypi", "version": v, "checks": [
            {"check": c, "status": "FAIL"} for c in checks]})
        for v, checks in (("2026.6.1.1", "BF"), ("2026.6.2.1", "FBB"))),
    "install_non_release:find-links": tuple(
        make_snapshot(verify_install={"ready": True, "index": "find-links", "ts": t})
        for t in (OLD, OLDER)),
    "install_stale:pypi": tuple(
        make_snapshot(verify_install={"ready": True, "index": "pypi", "ts": t})
        for t in (OLD, OLDER)),
    "install_unknown": (make_snapshot(verify_install=None), make_snapshot(verify_install={})),
    "validation_absent:incomplete": tuple(
        _validation(release_ready=False, validation_outcome="incomplete", testpypi_version=v)
        for v in ("2026.6.1.1", "2026.6.2.1")),
    "validation_absent:no_report": (make_snapshot(validation_report=None),
                                    make_snapshot(validation_report={})),
    "validation_failed:integrate": (_failed(10), _failed(11, "scripts/b.py", "2026.6.2.1")),
    "validation_unknown:no_commit_shas": (_validation(commit_shas={}), _validation(commit_shas=None)),
    "validation_unknown:heads_unknown": (_unknown_head(*LIBS), _unknown_head(*LIBS)),
    "validation_unknown:partial": (_unknown_head(LIB), _unknown_head(LIB, LIB2)),
    "validation_unknown:outcome": (_validation(release_ready=None),
                                   _validation(release_ready=None, ts=OLD)),
    "validation_stale_sha:unproven": (_moved(LIB), _moved(LIB, LIB2)),
    "validation_stale_sha:not_ancestor": (_moved(LIB, ancestor=False),
                                          _moved(LIB, LIB2, ancestor=False)),
    "validation_profile:smoke": (_validation(profile="smoke"),
                                 _validation(profile="Smoke", testpypi_version="9")),
    "validation_stale": (_validation(ts=OLD), _validation(ts=OLDER)),
    "token_push_refused:pyautolabs-bot": (_refused(LIB), _refused(LIB, LIB2)),
    "token_push_unknown:pyautolabs-bot": (_push(repos={LIB: {"push": True}}),
                                          _push(repos={LIB2: {"push": True}})),
    "token_push_stale:pyautolabs-bot": (_push(checked_at=OLD), _push(checked_at=OLDER)),
    "token_push_unknown": (make_snapshot(token_push={}), make_snapshot(token_push={"repos": {}})),
    f"quarantine_active:active:{WS}/scripts/demo/s1.py:DemoLib#12:2026-05-29": (
        (make_snapshot(), [_entry()]),
        (make_snapshot(), [_entry(expires="2026-06-02"), _entry(script="scripts/demo/s2.py")])),
    f"quarantine_active:skipped:{WS}:scripts/demo/s1.py:p:scripts/demo/s1.py": (
        (_skipped(("p", "scripts/demo/s1.py")), [_entry()]),
        (_skipped(("p", "/home/runner/work/R/R/workspace/scripts/demo/s1.py")), [_entry()])),
    f"quarantine_expired:expired:{WS}/scripts/demo/s1.py:DemoLib#12:2026-05-20": (
        (make_snapshot(), [_entry(filed="2026-05-20", expires="2026-05-25")]),
        (make_snapshot(), [_entry(filed="2026-05-20", expires="2026-05-22")])),
    f"quarantine_expired:skipped:{WS}:scripts/demo/s1.py:p:scripts/demo/s1.py": (
        _skipped(("p", "scripts/demo/s1.py")), _skipped(("p", "./scripts/demo/s1.py"))),
    f"quarantine_refused:refused:{WS}/scripts/demo/s1.py:DemoLib#12:2026-05-29": (
        (make_snapshot(), [_entry(expires="2026-06-15")]),
        (make_snapshot(), [_entry(expires="2026-07-15")])),
    "timing_red": tuple(make_snapshot(script_timing={"red_count": n}) for n in (1, 6)),
    "timing_yellow": tuple(make_snapshot(script_timing={"yellow_count": n}) for n in (1, 6)),
    "profiling_drift:a.json": (_drift("a.json"), _drift("b.json", "a.json", label="evidence")),
    "profiling_drift:more": (_drift(*"abcdef"), _drift(*"abcdefghi")),
    f"open_pr:{LIB}": tuple(_lib(open_prs={"open_count": n, "max_age_days": 7 * n})
                            for n in (1, 3)),
}


def _verdict(reading):
    return compute(*reading) if isinstance(reading, tuple) else compute(reading)


def _check_aligned(v):
    details = v["reasons_detail"]
    assert [d["text"] for d in details] == v["reasons"]
    for tier in ("red", "yellow", "stale"):
        assert [d["text"] for d in details if d["severity"] == tier] == v[f"{tier}_reasons"]
    assert len({d["id"] for d in details}) == len(details)
    # A penalty is counted under the key the reason carries.
    assert {p["key"] for p in v["penalties"]} == {d["key"] for d in details}
    for d in details:
        assert set(d) == {"id", "key", "severity", "text", *readiness._Reasons.EVIDENCE}
        assert all(isinstance(value, str) for value in d.values())


@pytest.mark.parametrize("rid", SAME_FAILURE)
def test_two_readings_of_one_failure_share_an_id(rid):
    first, second = (_verdict(r) for r in SAME_FAILURE[rid])
    for v in (first, second):
        _check_aligned(v)
        assert rid in [d["id"] for d in v["reasons_detail"]]


def test_every_gate_key_is_covered_above():
    """A gate added without an id case fails here, not in a consumer."""
    covered = {rid.split(":")[0] for rid in SAME_FAILURE}
    assert set(readiness._WEIGHTS) <= covered


def test_no_id_carries_a_number_that_moves():
    for readings in SAME_FAILURE.values():
        for reading in readings:
            for d in _verdict(reading)["reasons_detail"]:
                if d["key"].startswith("quarantine_"):
                    continue    # carries its entry's filed date, which is fixed
                assert not re.search(r"\d{4}[-.]\d|\bruns?/|cloud#|\d+d\b", d["id"]), d["id"]


def test_everything_wrong_at_once_stays_aligned_and_unique():
    snap = make_snapshot(
        test_run={"ready": False, "failed": 2, "parked_stale_count": 3},
        version_skew={"workspaces": [
            {"workspace": WS, "library": lib, "status": "UNSATISFIABLE", "floor": "9"}
            for lib in (LIB2, LIB)]},
        profiling_drift={"findings": [{"path": p} for p in "abcdefg"]},
        script_timing={"red_count": 2}, verify_install=None, token_push={},
        validation_report=_failed(10)["validation_report"])
    snap["repos"][LIB] = {"ci_status": {"conclusion": "failure"},
                          "repo_state": {"branch": "x", "dirty_real": 1, "behind": 2},
                          "open_prs": {"open_count": 1, "max_age_days": 9}}
    v = compute(snap, [_entry(), _entry(bug="")])
    _check_aligned(v)
    assert v["verdict"] == "red" and len(v["reasons_detail"]) > 15


# --- two reasons that would share an id -------------------------------------
def _ids(*entries, snap=None):
    return [d["id"] for d in compute(snap or make_snapshot(), entries)["reasons_detail"]]


def test_a_quarantine_id_does_not_depend_on_its_neighbours():
    one = _entry(filed="2026-05-10", expires="2026-05-12")
    two = _entry(filed="2026-05-20", expires="2026-05-22")
    forward = _ids(one, two)
    assert len(set(forward)) == 2
    assert _ids(two, one) == forward[::-1]
    assert _ids(one) + _ids(two) == forward     # nor on whether they are there


def test_a_collision_is_told_apart_by_content_not_position():
    def ids(*floors):
        return [d["id"] for d in compute(make_snapshot(version_skew={"workspaces": [
            {"workspace": WS, "library": LIB, "status": "BAD", "floor": f}
            for f in floors]}))["reasons_detail"]]
    assert len(set(ids("x", "y"))) == 2
    assert ids("y", "x") == ids("x", "y")[::-1]


def test_indistinguishable_copies_still_get_unique_ids():
    twin = _entry(filed="2026-05-10", expires="2026-05-12")
    assert len(set(_ids(twin, copy.copy(twin)))) == 2


def test_one_quarantine_entry_skipping_two_scripts_is_two_reasons():
    snap = _skipped(("p", "scripts/demo/s1.py"), ("q", "scripts/demo/s1.py"))
    v = compute(snap)
    assert v["red_reasons"][0] == v["red_reasons"][1]   # the sentences are identical
    _check_aligned(v)


# --- evidence ----------------------------------------------------------------
def _detail(v, key):
    return next(d for d in v["reasons_detail"] if d["key"] == key)


def test_a_failed_validation_publishes_what_tells_two_failures_apart():
    a, b = (_detail(compute(s), "validation_failed")
            for s in (_failed(10), _failed(11, "scripts/b.py", "2026.6.2.1")))
    assert a["id"] == b["id"]
    for field in ("run_url", "wheel_version", "evidence_ts", "failure_signature"):
        assert a[field] and b[field] and a[field] != b[field], field


def test_a_workspace_ci_reason_names_its_own_workflow_run():
    d = _detail(compute(_ws("failure", 2)), "ws_ci")
    assert (d["repo"], d["workflow"]) == (WS, "Smoke Tests")
    assert d["run_url"] == "https://ci.invalid/runs/2"
    assert d["evidence_ts"] == "2026-05-02T00:00:00Z"


def test_a_library_ci_reason_names_the_failing_run_and_its_own_time():
    d = _detail(compute(_lib(ci_status={
        "conclusion": "failure", "url": "u/2", "workflow": "Tests", "workflows": {
            "Docs": {"url": "u/1", "created_at": "2026-05-01T00:00:00Z"},
            "Tests": {"url": "u/2", "created_at": "2026-05-02T00:00:00Z"}}})), "lib_ci")
    assert (d["run_url"], d["workflow"], d["evidence_ts"]) == (
        "u/2", "Tests", "2026-05-02T00:00:00Z")


def test_the_credential_and_install_reasons_name_their_evidence():
    snap = _refused(LIB)
    snap["token_push"]["run_url"] = "u/9"
    snap["verify_install"] = {"ready": False, "index": "pypi", "version": "2026.6.1.1",
                              "ts": OLD, "checks": []}
    v = compute(snap)
    push, install = _detail(v, "token_push_refused"), _detail(v, "install_not_ready")
    assert (push["run_url"], push["evidence_ts"]) == ("u/9", snap["token_push"]["checked_at"])
    assert (install["wheel_version"], install["evidence_ts"]) == ("2026.6.1.1", OLD)


def test_the_more_drift_reason_is_shown_but_not_scored():
    v = compute(_drift(*"abcdefg"))
    assert len(v["reasons_detail"]) == 6
    assert [(p["key"], p["count"]) for p in v["penalties"]] == [("profiling_drift", 5)]


def test_unknown_evidence_is_empty():
    d = _detail(compute(_lib(ci_status={"conclusion": "failure"})), "lib_ci")
    assert (d["run_url"], d["evidence_ts"], d["workflow"]) == ("", "", "")


def test_a_passing_cloud_run_is_not_evidence_for_a_local_failure():
    run = {"ready": False, "failed": 1, "cloud_url": "https://ci.invalid/runs/3", "ts": OLD}
    assert _detail(compute(make_snapshot(test_run={**run, "cloud_ready": True})),
                   "test_failing")["run_url"] == ""
    assert _detail(compute(make_snapshot(test_run={**run, "cloud_ready": False})),
                   "test_failing")["run_url"] == run["cloud_url"]


@pytest.mark.parametrize(("report", "failed", "url"), [
    ({"stages": {"a": {"status": "fail"}}, "run_urls": {"a": "u/a"}}, ["a"], "u/a"),
    ({"stages": {"a": {"run_url": "u/a"}, "b": {}}}, ["b"], ""),       # another stage's run
    ({"stages": {"a": {"run_url": "u/a"}, "b": {}}}, [], ""),          # which one failed?
    ({"stages": {"a": {"run_url": "u/a"}}}, [], "u/a"),
    ({"stages": {}, "failures": [{"log_url": "u/x"}, {"log_url": "u/x"}]}, [], "u/x"),
    ({"stages": {"a": {"run_url": "u/a"}},
      "failures": [{"log_url": "u/x"}, {"log_url": "u/y"}]}, [], ""),
])
def test_the_failing_run_is_named_only_when_the_report_names_it(report, failed, url):
    assert readiness._failing_run_url(report, failed) == url


def test_failure_signature_ignores_order_runner_and_run():
    runner = "/home/runner/work/PyAutoHeart/PyAutoHeart/workspace/scripts/"
    local = "/home/me/checkouts/demo_workspace/scripts/"
    a = [{"project": "p", "script": runner + "imaging/x.py", "log_url": "u/1"},
         {"project": None, "script": "verify_install", "reason": "verify_install FAILED"}]
    b = [dict(a[1]), {"project": "p", "script": local + "imaging/x.py", "log_url": "u/2"}]
    sign = readiness.failure_signature
    assert sign(a) == sign(b) != ""
    assert sign([a[0]]) != sign(a)
    assert sign([{**a[0], "project": "q"}]) != sign([a[0]])
    assert sign([{**a[1], "reason": "other"}]) != sign([a[1]])
    assert sign([]) == sign(None) == sign("junk") == ""


@pytest.mark.parametrize(("raw", "path"), [
    ("/home/runner/work/R/R/workspace/scripts/a/scripts/x.py", "scripts/a/scripts/x.py"),
    ("/home/runner/work/R/R/start_here.py", "start_here.py"),
    ("/opt/actions-runner/_work/R/R/workspace/scripts/x.py", "scripts/x.py"),
    ("scripts/x.py", "scripts/x.py"),
    ("./scripts/x.py", "scripts/x.py"),
    ("/somewhere/else.py", "/somewhere/else.py"),
    (None, ""),
])
def test_workspace_path(raw, path):
    assert readiness._workspace_path(raw) == path


# --- unobserved: RED ids the snapshot cannot judge ---------------------------
def _ws_ci(ci):
    snap = make_snapshot()
    snap["repos"][WS] = {"ci_status": ci} if ci is not None else {}
    return snap


def _install(**fields):
    return make_snapshot(verify_install={"index": "pypi", "ts": OLD, "checks": [], **fields})


_SMOKE = f"ws_ci:{WS}:Smoke Tests"
_WFS = {"Smoke Tests": {"conclusion": "success"}, "Navigator Check": {"conclusion": "success"}}


@pytest.mark.parametrize(("snap", "entry"), [
    (_no_libs(), f"lib_ci:{LIB}"),
    (_no_libs(), f"lib_behind:{LIB}"),
    (_lib(ci_status={"error": "HTTP 502"}), f"lib_ci:{LIB}"),
    (_lib(ci_status={"conclusion": "", "status": "in_progress"}), f"lib_ci:{LIB}"),
    (_lib(ci_status={}), f"lib_ci:{LIB}"),
    (_lib(repo_state={}), f"lib_branch:{LIB}"),
    (_lib(repo_state={}), f"lib_dirty:{LIB}"),
    (_lib(repo_state={"branch": "main", "behind": 0, "upstream": ""}), f"lib_behind:{LIB}"),
    (make_snapshot(), f"ws_ci:{WS}"),
    (_ws_ci(None), f"ws_ci:{WS}"),
    (_ws_ci({"group": "workspaces_test", "workflows": {}}), _SMOKE),
    (_ws_ci({"group": "workspaces_test", "error": "502", "workflows": _WFS}), _SMOKE),
    (_ws_ci({"group": "workspaces_test", "workflows": {
        **_WFS, "Smoke Tests": {"conclusion": None, "status": "in_progress"}}}), _SMOKE),
    (_ws_ci({"group": "workspaces_test", "workflows": {
        **_WFS, "Smoke Tests": {"conclusion": "skipped"}}}), _SMOKE),
    (_ws_ci({"group": "workspaces_test", "conclusion": ""}), f"ws_ci:{WS}"),
    (make_snapshot(validation_report={}), "validation_failed"),
    (make_snapshot(validation_report={}), "quarantine_expired:skipped"),
    (_validation(release_ready=None), "validation_failed"),
    (_validation(release_ready=False, validation_outcome="incomplete"), "validation_failed"),
    (make_snapshot(verify_install={}), "install_not_ready"),
    (_install(ready=None), "install_not_ready"),
    (_install(ready=True, index="find-links"), "install_not_ready"),
    (make_snapshot(token_push={}), "token_push_refused"),
    (_push(repos={LIB: {"push": True}}), "token_push_refused"),
    (make_snapshot(version_skew=None), "skew_unsatisfiable"),
    (_skew("UNKNOWN", "9.1", None), f"skew_bad:{WS}:{LIB}"),
    (make_snapshot(), "skew_pypi_unsatisfiable"),
    (_skew("UNKNOWN", "9.1", "", "version_skew_pypi"), f"skew_pypi_bad:{WS}:demopkg"),
])
def test_what_cannot_be_judged_is_named_and_files_no_red(snap, entry):
    v = compute(snap)
    assert entry in v["unobserved"]
    assert v["unobserved"] == sorted(set(v["unobserved"]))
    assert v["red_reasons"] == []


@pytest.mark.parametrize(("snap", "key"), [
    (make_snapshot(), "lib_"), (make_snapshot(), "validation_failed"),
    (make_snapshot(), "install_not_ready"), (make_snapshot(), "token_push_refused"),
    (make_snapshot(), "skew_unsatisfiable"),
    (_ws_ci({"group": "workspaces_test", "workflows": _WFS}), "ws_ci"),
    (_ws_ci({"group": "workspaces_test", "conclusion": "success"}), "ws_ci"),
    # Old evidence of a pass is still a pass: the last known result was good.
    (_validation(ts=OLD), "validation_failed"), (_install(ready=True), "install_not_ready"),
    # Judged, and RED.
    (_ws("failure", 1), "ws_ci"), (_failed(10), "validation_failed"),
    (_refused(LIB), "token_push_refused"), (_install(ready=False), "install_not_ready"),
    (_lib(ci_status={"conclusion": "failure"}), "lib_ci"),
])
def test_what_was_judged_is_not_unobserved(snap, key):
    assert not [entry for entry in compute(snap)["unobserved"] if entry.startswith(key)]


def test_an_unreadable_quarantine_file_judges_no_entry(monkeypatch):
    def refuse(*_):
        raise ValueError("bad yaml")
    monkeypatch.setattr(readiness._quarantine, "load", refuse)
    v = readiness.compute(make_snapshot(), libraries=LIBS)
    assert "quarantine_refused:file_unreadable" in [d["id"] for d in v["reasons_detail"]]
    assert {"quarantine_expired:expired", "quarantine_refused:refused"} <= set(v["unobserved"])


def test_every_polled_gated_workspace_is_expected_by_default():
    v = readiness.compute(make_snapshot(), libraries=LIBS)
    required = readiness.load_required_workflows()
    gated = [name for name, group in readiness.load_repo_groups().items()
             if group in readiness.GATED_WORKSPACE_GROUPS and required.get(group)]
    assert len(gated) > 1 and {f"ws_ci:{name}" for name in gated} <= set(v["unobserved"])
    assert "ws_ci:PyAutoMind" not in v["unobserved"]    # not a gate


@pytest.mark.parametrize("config", [
    None, "repos: [", "repos:\n  workspaces: true\n",
    "repos:\n  workspaces:\n    - name: [a, b]\n"])
def test_a_bad_config_costs_the_unjudged_list_and_never_the_verdict(config, tmp_path, monkeypatch):
    """The config is read only to name workspaces missing from the snapshot."""
    path = tmp_path / "repos.yaml"
    if config is not None:
        path.write_text(config)
    load = readiness.load_repo_groups
    monkeypatch.setattr(readiness, "load_repo_groups", lambda: load(path))
    out = readiness.compute(make_snapshot(), libraries=LIBS, required_workflows=REQUIRED,
                            quarantine=[])
    good = compute(make_snapshot())
    assert (out["verdict"], out["reasons"], out["score"]) == (
        good["verdict"], good["reasons"], good["score"])
    assert "ws_ci" in out["unobserved"]
