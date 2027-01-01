"""Absolute timing budgets (heart/budgets.py, PyAutoHeart#378).

A row over its budget is published as ``over_budget`` with hysteresis, a stable
id and exemptions that carry a reason. It is advisory: never a monitoring
finding, never a readiness input.
"""
from __future__ import annotations

import copy

import pytest

from heart import budgets, dashboard, readiness
from heart.checks import ci_timing as ct
from heart.checks import smoke_timings as smt
from heart.checks import unit_timings as ut
from tests.test_dashboard import FRESH_NOW, LIBS, make_snapshot, make_verdict

TODAY = "2026-11-28"
TOMORROW = "2026-11-29"


def _bud(**kw):
    return budgets.validate(kw or None)


# --- config ------------------------------------------------------------------
def test_defaults_mirror_the_shipped_config():
    shipped = budgets.load_budgets()
    assert shipped.pop("unit_test_files")            # the config's own list
    assert shipped.pop("gate_limits")
    assert {**shipped, "unit_test_files": [], "gate_limits": []} == budgets.DEFAULT_BUDGETS


def test_workspace_smoke_has_its_own_limit_in_the_shipped_config():
    shipped = budgets.load_budgets()
    rid = budgets.row_id("gate", "PyAutoHeart", "Workspace Smoke")
    assert budgets.budget_s(rid, "gate", shipped) > shipped["gate_s"]


def test_absent_block_or_unreadable_config_is_the_defaults(tmp_path):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text("thresholds: {}\n")
    assert budgets.load_budgets(cfg) == budgets.DEFAULT_BUDGETS
    assert budgets.load_budgets(tmp_path / "absent.yaml") == budgets.DEFAULT_BUDGETS


def test_numeric_overrides_and_null_switches_a_kind_off(tmp_path):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text("budgets:\n  gate_s: 300\n  import_s: null\n  leave_factor: 0.5\n")
    bud = budgets.load_budgets(cfg)
    assert bud["gate_s"] == 300.0 and bud["leave_factor"] == 0.5
    assert bud["import_s"] is None and bud["unit_test_s"] == 5.0
    assert budgets.assess("import:R:p:3.12", "import", 99.0, None, bud) is None


@pytest.mark.parametrize("body", [
    "budgets:\n  exempt:\n    - {id: 'unit:R:t:3.12'}\n",                 # no reason
    "budgets:\n  exempt:\n    - {id: 'unit:R:t:3.12', reason: ''}\n",     # empty reason
    "budgets:\n  exempt:\n    - {reason: slow by design}\n",               # no id
    "budgets:\n  exempt:\n    - {id: x, reason: y, owner: z}\n",           # unknown key
    "budgets:\n  unit_budget_s: 5\n",                                       # unknown key
    "budgets:\n  gate_s: fast\n",                                           # not a number
    "budgets:\n  leave_factor: 1.5\n",                                      # out of range
    "budgets:\n  release_execution: [Nightly Release]\n",                   # no repo/
    "budgets:\n  unit_test_files: {repo: R}\n",                            # not a list
    "budgets:\n  unit_test_files:\n    - {repo: R, path: t/a.py, limit_s: 10}\n",               # no reason
    "budgets:\n  unit_test_files:\n    - {repo: R, path: t/a.py, limit_s: 10, reason: ''}\n",   # empty reason
    "budgets:\n  unit_test_files:\n    - {repo: R, path: t/a, limit_s: 10, reason: x}\n",       # neither file nor folder
    "budgets:\n  unit_test_files:\n    - {repo: R, path: t/a.py, limit_s: null, reason: x}\n",  # no limit
    "budgets:\n  unit_test_files:\n    - {repo: R, path: t/, limit_s: 9, reason: x}\n"
    "    - {repo: R, path: t/, limit_s: 10, reason: x}\n",                 # repeated
    "budgets:\n  gate_limits:\n    - {repo: R, workflow: W, limit_s: 10}\n",                     # no reason
    "budgets:\n  gate_limits:\n    - {repo: R, workflow: '', limit_s: 10, reason: x}\n",         # empty name
    "budgets:\n  gate_limits:\n    - {repo: R, workflow: W, limit_s: null, reason: x}\n",        # no limit
    "budgets:\n  gate_limits:\n    - {repo: R, path: t/, limit_s: 10, reason: x}\n",             # not a workflow
])
def test_malformed_budgets_fail_loudly(tmp_path, body):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text(body)
    with pytest.raises(budgets.BudgetConfigError):
        budgets.load_budgets(cfg)


# --- test files with their own limit -------------------------------------------
def _files():
    return _bud(unit_test_files=[
        {"repo": "R", "path": "t/jax/", "limit_s": 10, "reason": "compiles"},
        {"repo": "R", "path": "t/jax/test_big.py", "limit_s": 20, "reason": "compiles more"},
        {"repo": "R", "path": "t/test_one.py", "limit_s": 10, "reason": "compiles"},
    ])


@pytest.mark.parametrize("rid, limit", [
    ("unit:R:t/jax/test_a.py::test_x[1-a:b]:3.12", 10.0),
    ("unit:R:t/jax/deep/test_a.py::test_x:3.13", 10.0),
    ("unit:R:t/jax/test_big.py::test_x:3.12", 20.0),     # the file, not its folder
    ("unit:R:t/test_one.py::test_x:3.12", 10.0),
    ("unit:R:t/test_one.pyx::test_x:3.12", 5.0),
    ("unit:R:t/jaxish/test_a.py::test_x:3.12", 5.0),
    ("unit:R2:t/jax/test_a.py::test_x:3.12", 5.0),
])
def test_a_test_file_can_have_its_own_limit(rid, limit):
    bud = _files()
    over = budgets.assess(rid, "unit", limit + 0.1, None, bud, TODAY)
    assert over["state"] == "over_budget" and over["budget_s"] == limit
    assert over["leave_s"] == limit * 0.8
    assert budgets.assess(rid, "unit", limit, None, bud, TODAY)["state"] == "within"


def test_own_limits_do_not_switch_a_disabled_kind_on():
    bud = budgets.validate({"unit_test_s": None, "unit_test_files": _files()["unit_test_files"]})
    assert budgets.assess("unit:R:t/test_one.py::x:3.12", "unit", 99.0, None, bud) is None


def test_a_state_judged_against_another_limit_is_not_held():
    """9 s was over a 5 s limit. It is within the new 10 s one, though above 8 s."""
    rid = "unit:R:t/test_one.py::x:3.12"
    old = budgets.assess(rid, "unit", 9.0, None, _bud(unit_test_files=[]), TODAY)
    assert old["state"] == "over_budget"
    assert budgets.assess(rid, "unit", 9.0, old, _files(), TOMORROW)["state"] == "within"

    board = {"performance": {"over_budget": [
        {"id": rid, "kind": "unit", "budget_s": 5.0, "since": TODAY}]}}
    prev = budgets.prev_states_of(board)[rid]
    assert budgets.assess(rid, "unit", 9.0, prev, _files(), TOMORROW)["state"] == "within"

    # The same limit still holds the state in the band.
    held = budgets.assess(rid, "unit", 11.0, None, _files(), TODAY)
    assert budgets.assess(rid, "unit", 9.0, held, _files(), TOMORROW)["state"] == "over_budget"


def test_own_limits_are_listed_with_whether_a_row_matched():
    rows = {"unit:R:t/jax/test_a.py::x:3.12"}
    assert [(e["path"], e["matched"]) for e in budgets.unit_file_list(_files(), rows)] == [
        ("t/jax/", True), ("t/jax/test_big.py", False), ("t/test_one.py", False)]


# --- workflows with their own limit ---------------------------------------------
def test_a_workflow_can_have_its_own_limit():
    bud = _bud(gate_limits=[
        {"repo": "R", "workflow": "Big Sweep", "limit_s": 1800, "reason": "runs every script"}])
    rid = budgets.row_id("gate", "R", "Big Sweep")
    assert budgets.assess(rid, "gate", 1800.0, None, bud, TODAY)["state"] == "within"
    over = budgets.assess(rid, "gate", 1801.0, None, bud, TODAY)
    assert over["state"] == "over_budget" and over["budget_s"] == 1800.0
    for other in ("gate:R/Big Sweep (pinned)", "gate:R/Tests", "gate:R2/Big Sweep"):
        assert budgets.budget_s(other, "gate", bud) == 480.0
    assert budgets.budget_s(rid, "gate", {**bud, "gate_s": None}) is None
    assert [e["matched"] for e in budgets.gate_limit_list(bud, {rid})] == [True]
    assert [e["matched"] for e in budgets.gate_limit_list(bud, {"gate:R/Tests"})] == [False]


# --- ids ---------------------------------------------------------------------
def test_ids_are_the_baseline_keys_and_carry_no_run_id():
    assert budgets.row_id("unit", "R", "tests/a.py::test_x", "3.12") == "unit:R:tests/a.py::test_x:3.12"
    assert budgets.row_id("import", "R", "pkg", "3.13") == "import:R:pkg:3.13"
    assert budgets.row_id("script", "R", "imaging/x.py", "3.12") == "script:R:imaging/x.py:3.12"
    assert budgets.row_id("gate", "R", "Smoke Tests") == "gate:R/Smoke Tests"


def test_ids_are_stable_across_two_runs_whose_run_ids_differ():
    def side(run_id):
        return {"name": "R", "error": "", "legs": [{
            "python": "3.12", "run_id": run_id, "run_url": f"u/{run_id}",
            "at": "2026-11-28T10:00:00Z", "error": "", "cache": {},
            "suite": {"tests": 1}, "slowest": [{"nodeid": "t::a", "seconds": 9.0}],
            "import": {"package": "pkg", "seconds": 1.0, "returncode": 0}}]}
    a = ut.aggregate([side(1)], "2026-11-28T10:00:00Z")
    b = ut.aggregate([side(2)], "2026-11-29T10:00:00Z")
    assert a["tests"][0]["id"] == b["tests"][0]["id"] == "unit:R:t::a:3.12"
    assert a["imports"][0]["id"] == b["imports"][0]["id"] == "import:R:pkg:3.12"


# --- assess ------------------------------------------------------------------
def _state(measured, prev=None, rid="script:R:x.py:3.12", bud=None):
    rec = budgets.assess(rid, "script", measured, prev, bud or _bud(), TODAY)
    return rec["state"]


def test_enter_hold_in_band_and_leave_below_it():
    over = {"state": "over_budget", "since": "2026-11-20"}
    within = {"state": "within", "since": "2026-11-20"}
    assert _state(61.0) == "over_budget"                 # enter above the budget
    assert _state(55.0, over) == "over_budget"           # band holds over
    assert _state(55.0, within) == "within"              # band holds within
    assert _state(60.0, over) == "over_budget"           # the budget itself is band
    assert _state(48.0, over) == "over_budget"           # leave line itself is band
    assert _state(47.9, over) == "within"                # leave below the band


def test_no_previous_row_in_the_band_starts_within():
    assert _state(55.0) == "within"
    assert _state(55.0, {"state": "garbage"}) == "within"


def test_no_measurement_carries_over_budget_for_at_most_absent_reads():
    prev = {"state": "over_budget", "since": "2026-11-20",
            "last_measured_at": "2026-11-20"}
    for k in (1, 2, 3):                                   # absent_reads: 3
        rec = budgets.assess("script:R:x.py:3.12", "script", None, prev, _bud(), TODAY)
        assert rec["state"] == "over_budget" and rec["carried"] is True
        assert rec["absent_reads"] == k and rec["since"] == "2026-11-20"
        assert rec["last_measured_at"] == "2026-11-20"
        prev = rec
    rec = budgets.assess("script:R:x.py:3.12", "script", None, prev, _bud(), TODAY)
    assert rec["state"] == "within" and "carried" not in rec   # dropped after N
    assert _state(None) == "within"
    assert _state(None, {"state": "within"}) == "within"
    # A measured read resets the count.
    rec = budgets.assess("script:R:x.py:3.12", "script", 70.0,
                         {"state": "over_budget", "absent_reads": 2}, _bud(), TODAY)
    assert "carried" not in rec and "absent_reads" not in rec


def test_present_and_below_leave_leaves_at_once_even_after_absent_reads():
    prev = {"state": "over_budget", "carried": True, "absent_reads": 2}
    assert _state(10.0, prev) == "within"


def test_absent_reads_must_be_a_non_negative_integer(tmp_path):
    cfg = tmp_path / "repos.yaml"
    for bad in ("-1", "1.5", "many"):
        cfg.write_text(f"budgets:\n  absent_reads: {bad}\n")
        with pytest.raises(budgets.BudgetConfigError):
            budgets.load_budgets(cfg)
    cfg.write_text("budgets:\n  absent_reads: 0\n")
    assert budgets.load_budgets(cfg)["absent_reads"] == 0


def test_since_is_carried_forward_while_the_state_is_unchanged():
    rec = budgets.assess("script:R:x.py:3.12", "script", 70.0,
                         {"state": "over_budget", "since": "2026-11-20"}, _bud(), TODAY)
    assert rec == {"state": "over_budget", "budget_s": 60.0, "leave_s": 48.0,
                   "measured_s": 70.0, "last_measured_at": TODAY,
                   "since": "2026-11-20"}
    rec = budgets.assess("script:R:x.py:3.12", "script", 70.0,
                         {"state": "within", "since": "2026-11-20"}, _bud(), TODAY)
    assert rec["since"] == TODAY


def test_exempt_by_id_carries_its_reason():
    bud = _bud(exempt=[{"id": "script:R:x.py:3.12", "reason": "a long tutorial"}])
    rec = budgets.assess("script:R:x.py:3.12", "script", 500.0, None, bud, TODAY)
    assert rec["state"] == "exempt" and rec["reason"] == "a long tutorial"


def test_release_execution_is_exempt_whatever_it_measures():
    rec = budgets.assess("gate:PyAutoBrain/Nightly Release", "gate", 9000.0,
                         {"state": "over_budget"}, _bud(), TODAY)
    assert rec["state"] == "exempt"
    assert rec["reason"] == budgets.RELEASE_EXECUTION_REASON == "release execution is human-only"


# --- board -------------------------------------------------------------------
def _gate_side(repo, workflow, median):
    return {"name": repo, "error": "", "events": [], "workflows": {workflow: {
        "median_s": median, "runs_counted": 5, "actions_url": f"https://ci.invalid/{repo}"}}}


def _smoke_side(repo, entries, python="3.12", run_id=7):
    return {"name": repo, "error": "", "legs": [{
        "python": python, "run_id": run_id, "run_url": f"https://ci.invalid/{repo}/{run_id}",
        "at": "2026-11-28T10:00:00Z", "error": "", "cache": {},
        "entries": [{"entry": e, "status": "passed", "seconds": s} for e, s in entries]}]}


def _unit_side(repo, tests, import_s=1.0, python="3.12", run_id=7):
    return {"name": repo, "error": "", "legs": [{
        "python": python, "run_id": run_id, "run_url": f"https://ci.invalid/{repo}/{run_id}",
        "at": "2026-11-28T10:00:00Z", "error": "", "cache": {},
        "suite": {"tests": len(tests)},
        "slowest": [{"nodeid": n, "seconds": s} for n, s in tests],
        "import": {"package": "pkg", "seconds": import_s, "returncode": 0}}]}


def _rollups(day, prev_board, gate_s, script_s, unit_s, import_s=1.0, bud=None):
    ts = f"{day}T12:00:00+00:00"
    bud = bud or _bud()
    return {
        "ci_timing": ct.aggregate(
            [_gate_side("RepoA", "Smoke Tests", gate_s),
             _gate_side("PyAutoBrain", "Nightly Release", 9000.0)],
            prev_board, day, ts, budgets=bud),
        "smoke_timings": smt.aggregate(
            [_smoke_side("RepoW", [("x.py", script_s), ("quick.py", 3.0)])],
            prev_board, ts, budgets=bud),
        "unit_timings": ut.aggregate(
            [_unit_side("RepoL", [("t::slow", unit_s), ("t::fast", 0.5)], import_s)],
            ts, prev_board=prev_board, budgets=bud),
    }


def _board(rollups):
    board = dashboard.build_board(make_snapshot(**rollups), make_verdict(), now=FRESH_NOW)
    return board, dashboard.to_dict(board)


def test_board_lists_every_over_budget_row_worst_first_and_exemptions_apart():
    board, payload = _board(_rollups(TODAY, {}, 600.0, 90.0, 12.0, import_s=3.0))
    perf = payload["performance"]
    ids = [o["id"] for o in perf["over_budget"]]
    assert ids == ["unit:RepoL:t::slow:3.12", "script:RepoW:x.py:3.12",
                   "gate:RepoA/Smoke Tests", "import:RepoL:pkg:3.12"]
    first = perf["over_budget"][0]
    assert first == {"id": "unit:RepoL:t::slow:3.12", "kind": "unit", "repo": "RepoL",
                     "name": "t::slow", "python": "3.12", "measured_s": 12.0,
                     "budget_s": 5.0, "since": TODAY,
                     "run_url": "https://ci.invalid/RepoL/7", "carried": False,
                     "absent_reads": 0, "last_measured_at": "2026-11-28T10:00:00Z"}
    # Nightly Release is never listed, and is listed exempt with its reason.
    assert "gate:PyAutoBrain/Nightly Release" not in ids
    assert {"id": "gate:PyAutoBrain/Nightly Release",
            "reason": "release execution is human-only",
            "matched": True} in perf["budget_exempt"]
    assert {"id": "gate:PyAutoHands/PyAuto Release",
            "reason": "release execution is human-only",
            "matched": False} in perf["budget_exempt"]
    nightly = [g for g in perf["gates"] if g["workflow"] == "Nightly Release"][0]
    assert nightly["id"] == "gate:PyAutoBrain/Nightly Release"
    assert nightly["budget"]["state"] == "exempt"
    assert perf["budget"]["gate_s"] == 480.0 and perf["budget"]["leave_factor"] == 0.8
    html = dashboard._render_html(board)
    assert 'id="check-over_budget"' in html and "Over budget" in html
    assert "release execution is human-only" in html


def test_an_exempt_row_is_absent_from_over_budget_and_present_in_budget_exempt():
    bud = _bud(exempt=[{"id": "script:RepoW:x.py:3.12", "reason": "tutorial by design"}])
    _, payload = _board(_rollups(TODAY, {}, 100.0, 90.0, 1.0, bud=bud))
    perf = payload["performance"]
    assert perf["over_budget"] == []
    assert {"id": "script:RepoW:x.py:3.12", "reason": "tutorial by design",
            "matched": True} in perf["budget_exempt"]


def test_complete_is_false_when_the_top_n_cut_may_hide_over_budget_tests():
    many = [(f"t::{i}", 4.5) for i in range(25)]          # 25th slowest >= 4.0 leave
    roll = ut.aggregate([_unit_side("RepoL", many)], f"{TODAY}T12:00:00+00:00",
                        {**ut.DEFAULT_UNIT_TIMINGS_THRESHOLDS, "top_n": 25})
    assert roll["repos"][0]["budget_complete"] is False
    _, payload = _board({"unit_timings": roll})
    assert payload["performance"]["budget"]["complete"] == {"RepoL/3.12": False}
    few = ut.aggregate([_unit_side("RepoL", many[:24])], f"{TODAY}T12:00:00+00:00",
                       {**ut.DEFAULT_UNIT_TIMINGS_THRESHOLDS, "top_n": 25})
    assert few["repos"][0]["budget_complete"] is True
    low = ut.aggregate([_unit_side("RepoL", [(n, 3.0) for n, _ in many])],
                       f"{TODAY}T12:00:00+00:00",
                       {**ut.DEFAULT_UNIT_TIMINGS_THRESHOLDS, "top_n": 25})
    assert low["repos"][0]["budget_complete"] is True


def test_an_older_snapshot_renders_no_budget_block():
    snap = make_snapshot(ci_timing={"gates": [{"repo": "R", "workflow": "W",
                                               "median_s": 900.0, "runs_counted": 3}]})
    perf = dashboard.to_dict(dashboard.build_board(snap, make_verdict(), now=FRESH_NOW))["performance"]
    assert "over_budget" not in perf and "budget" not in perf
    assert "id" not in perf["gates"][0] and "budget" not in perf["gates"][0]


def test_two_reads_a_day_apart_give_the_same_over_budget_set():
    """Day 2's previous board is day 1's; rows near the budget move by +/-8 %."""
    def ids(payload):
        return sorted(o["id"] for o in payload["performance"]["over_budget"])

    # Day 1: every row near its budget, pushed UP 8 %.
    _, day1 = _board(_rollups(TODAY, {}, 500 * 1.08, 58 * 1.08, 5.2 * 1.08,
                              import_s=2.6 * 1.08))
    # Day 2: the same rows pushed DOWN 8 % — inside the band, below the budget.
    _, day2 = _board(_rollups(TOMORROW, day1, 500 * 0.92, 58 * 0.92, 5.2 * 0.92,
                              import_s=2.6 * 0.92))
    assert ids(day1) == ids(day2) == sorted([
        "gate:RepoA/Smoke Tests", "script:RepoW:x.py:3.12",
        "unit:RepoL:t::slow:3.12", "import:RepoL:pkg:3.12"])
    # `since` survives the second day.
    assert {o["since"] for o in day2["performance"]["over_budget"]} == {TODAY}
    # Without the previous board, day 2 would have dropped all four.
    _, cold = _board(_rollups(TOMORROW, {}, 500 * 0.92, 58 * 0.92, 5.2 * 0.92,
                              import_s=2.6 * 0.92))
    assert ids(cold) == []


# --- advisory only -----------------------------------------------------------
def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items()
                if k not in ("budget", "budgets", "budget_complete", "id")}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def test_over_budget_rows_never_change_readiness_or_the_release_verdict():
    rollups = _rollups(TODAY, {}, 900.0, 300.0, 40.0, import_s=9.0)
    with_budget = make_snapshot(**copy.deepcopy(rollups))
    without = make_snapshot(**_strip(copy.deepcopy(rollups)))
    assert any(o for o in _board(rollups)[1]["performance"]["over_budget"])
    assert (readiness.compute(with_budget, libraries=LIBS)
            == readiness.compute(without, libraries=LIBS))
    b1 = dashboard.build_board(with_budget, make_verdict(), now=FRESH_NOW)
    b2 = dashboard.build_board(without, make_verdict(), now=FRESH_NOW)
    assert (b1.verdict, b1.blockers, b1.score) == (b2.verdict, b2.blockers, b2.score)


def test_over_budget_rows_never_become_monitoring_findings():
    rollups = _rollups(TODAY, {}, 900.0, 300.0, 40.0, import_s=9.0)
    b1 = dashboard.build_board(make_snapshot(**copy.deepcopy(rollups)),
                               make_verdict(), now=FRESH_NOW)
    b2 = dashboard.build_board(make_snapshot(**_strip(copy.deepcopy(rollups))),
                               make_verdict(), now=FRESH_NOW)

    def key(m):
        return sorted((f["id"], f["status"], f["summary"]) for f in m["checks"])

    assert key(b1.monitoring) == key(b2.monitoring)
    assert not any("budget" in f["id"] or f["status"] == "over_budget"
                   for f in b1.monitoring["checks"])


def test_release_execution_names_are_real_release_scope_workflows():
    """Only execution workflows: each is a declared release-scope workflow, and
    the checks (Workspace Smoke, Workspace Validation) stay budgeted."""
    scope = readiness.load_release_scope_workflows()
    names = [entry.split("/", 1)[1] for entry in budgets.load_budgets()["release_execution"]]
    assert names and set(names) <= scope
    assert not {"Workspace Smoke", "Workspace Validation"} & set(names)


def test_a_row_absent_from_todays_read_is_carried_for_n_reads_then_dropped():
    """A test that falls out of the top-N has no row at all: the board still
    lists it, flagged carried, for absent_reads consecutive reads."""
    def read(day, prev, tests):
        _, payload = _board({"unit_timings": ut.aggregate(
            [_unit_side("RepoL", tests)], f"{day}T12:00:00+00:00", prev_board=prev)})
        return payload

    board = read("2026-11-25", {}, [("t::slow", 9.0), ("t::fast", 0.5)])
    (item,) = board["performance"]["over_budget"]
    assert item["carried"] is False and item["absent_reads"] == 0
    assert item["last_measured_at"] == "2026-11-28T10:00:00Z"
    for k, day in enumerate(("2026-11-26", "2026-11-27", "2026-11-28"), start=1):
        board = read(day, board, [("t::fast", 0.5)])
        (item,) = board["performance"]["over_budget"]
        assert item["id"] == "unit:RepoL:t::slow:3.12"
        assert item["carried"] is True and item["absent_reads"] == k
        assert item["since"] == "2026-11-25" and item["measured_s"] == 9.0
        assert item["last_measured_at"] == "2026-11-28T10:00:00Z"
    board = read("2026-11-29", board, [("t::fast", 0.5)])
    assert board["performance"]["over_budget"] == []          # dropped after N


def test_a_carried_row_is_marked_not_measured_today_on_the_panel():
    prev = {"performance": {"over_budget": [{
        "id": "script:RepoW:x.py:3.12", "kind": "script", "repo": "RepoW",
        "name": "x.py", "python": "3.12", "measured_s": 90.0, "budget_s": 60.0,
        "since": "2026-11-20", "run_url": "", "carried": False, "absent_reads": 0,
        "last_measured_at": "2026-11-20T10:00:00Z"}]}}
    roll = smt.aggregate([_smoke_side("RepoW", [("quick.py", 3.0)])], prev,
                         f"{TODAY}T12:00:00+00:00")
    board, payload = _board({"smoke_timings": roll})
    (item,) = payload["performance"]["over_budget"]
    assert item["carried"] is True and item["absent_reads"] == 1
    assert "(not measured today)" in dashboard._render_html(board)


def test_a_present_row_below_the_leave_line_leaves_at_once_after_being_carried():
    prev = {"performance": {"over_budget": [{
        "id": "unit:RepoL:t::slow:3.12", "kind": "unit", "repo": "RepoL",
        "name": "t::slow", "python": "3.12", "measured_s": 9.0, "budget_s": 5.0,
        "since": "2026-11-20", "carried": True, "absent_reads": 2}]}}
    roll = ut.aggregate([_unit_side("RepoL", [("t::slow", 1.0)])],
                        f"{TODAY}T12:00:00+00:00", prev_board=prev)
    _, payload = _board({"unit_timings": roll})
    assert payload["performance"]["over_budget"] == []


# --- review fixes: loud exemptions, missing producers, normalised cut ---------
@pytest.mark.parametrize("bad", ["PyAutoHeart", "Workspace Smoke", "tests/a.py::test_x",
                                 "units:R:t:3.12", "R:t:3.12"])
def test_an_exemption_id_that_is_not_a_row_id_fails_loudly(tmp_path, bad):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text(f"budgets:\n  exempt:\n    - {{id: '{bad}', reason: why}}\n")
    with pytest.raises(budgets.BudgetConfigError):
        budgets.load_budgets(cfg)


def test_a_bare_repo_workflow_exemption_means_that_gate(tmp_path):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text("budgets:\n  exempt:\n    - {id: 'PyAutoHeart/Workspace Smoke', "
                   "reason: full sweep}\n")
    bud = budgets.load_budgets(cfg)
    assert bud["exempt"] == [{"id": "gate:PyAutoHeart/Workspace Smoke", "reason": "full sweep"}]
    rec = budgets.assess("gate:PyAutoHeart/Workspace Smoke", "gate", 1680.0, None, bud, TODAY)
    assert rec["state"] == "exempt"


def test_an_exemption_matching_no_row_today_is_published_unmatched():
    bud = _bud(exempt=[{"id": "unit:RepoL:t::gone:3.12", "reason": "removed test"}])
    board, payload = _board(_rollups(TODAY, {}, 100.0, 3.0, 1.0, bud=bud))
    assert {"id": "unit:RepoL:t::gone:3.12", "reason": "removed test",
            "matched": False} in payload["performance"]["budget_exempt"]
    assert "matches no row today" in dashboard._render_html(board)


def test_over_budget_rows_of_a_missing_producer_are_carried_then_dropped():
    """unit_timings failed today: its rollup is absent, so every previous unit
    and import item is carried (bounded), not dropped at once."""
    day1 = _rollups(TODAY, {}, 100.0, 3.0, 9.0, import_s=3.0)
    _, board = _board(day1)
    assert {o["kind"] for o in board["performance"]["over_budget"]} == {"unit", "import"}
    for k in (1, 2, 3):
        ts = f"2026-11-{28 + k:02d}T12:00:00+00:00"
        ci = ct.aggregate([_gate_side("RepoA", "Smoke Tests", 100.0)], board,
                          ts[:10], ts)
        _, board = _board({"ci_timing": ci})               # no unit_timings rollup
        items = board["performance"]["over_budget"]
        assert sorted(o["id"] for o in items) == [
            "import:RepoL:pkg:3.12", "unit:RepoL:t::slow:3.12"]
        assert all(o["carried"] and o["absent_reads"] == k and o["since"] == TODAY
                   for o in items)
    ci = ct.aggregate([_gate_side("RepoA", "Smoke Tests", 100.0)], board,
                      "2026-12-02", "2026-12-02T12:00:00+00:00")
    _, board = _board({"ci_timing": ci})
    assert board["performance"]["over_budget"] == []


def test_complete_uses_the_run_speed_normalised_seconds():
    nodes = [f"t::{i}" for i in range(25)]
    prev = {("RepoL", "3.12", n): {"seconds": 2.0, "run_id": 6, "samples": 3,
                                   "window_s": [2.0, 2.0, 2.0]} for n in nodes}
    # Raw 4.5 s on a runner twice as slow: normalised 2.25 s, under the 4.0 leave line.
    roll = ut.aggregate([_unit_side("RepoL", [(n, 4.5) for n in nodes])],
                        f"{TODAY}T12:00:00+00:00",
                        {**ut.DEFAULT_UNIT_TIMINGS_THRESHOLDS, "top_n": 25},
                        record_prev_rows=prev)
    assert roll["repos"][0]["budget_complete"] is True


def test_the_incomplete_leg_text_names_the_configured_top_n():
    many = [(f"t::{i}", 4.5) for i in range(10)]
    roll = ut.aggregate([_unit_side("RepoL", many)], f"{TODAY}T12:00:00+00:00",
                        {**ut.DEFAULT_UNIT_TIMINGS_THRESHOLDS, "top_n": 10})
    board, payload = _board({"unit_timings": roll})
    assert payload["performance"]["budget"]["top_n"] == 10
    html = dashboard._render_html(board)
    assert "top-10 cut may hide" in html and "top-25" not in html
