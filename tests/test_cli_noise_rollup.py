"""CLI-noise rollup, history and board block (M7c, PyAutoHeart#387).

Heart reads M7a's ``cli_noise.json`` out of the libraries' main
``unit-timings-<py>`` downloads, re-keys every record with its CURRENT
normaliser, merges the Python legs and publishes an advisory ``noise`` block:
never a Section, never a monitoring finding. Missing coverage is listed, never
read as "no noise".

Fake names throughout (the tenant firewall).
"""
from __future__ import annotations

import copy
import json

from heart import dashboard, monitoring, timings
from heart.checks import cli_noise as cn
from tests.test_dashboard import FRESH_NOW, make_snapshot, make_verdict

TS = "2026-06-01T00:00:00+00:00"


def _record(raw, count=1, warncls="UserWarning", module="test_autoa.mod",
            key="noise:stale", kind="warning", nodeid="tests/test_a.py::test_x"):
    # `key` and `msg` are what an OLDER plugin wrote; Heart must ignore both.
    return {"key": key, "repo": "whatever-the-checkout-was", "warncls": warncls,
            "module": module, "msg": raw, "raw_example": raw, "count": count,
            "first_nodeid": nodeid, "origin": "first_party", "kind": kind}


def _leg_dir(tmp_path, name, records=None, error=None, schema="cli_noise/1",
             python="3.12", write=True):
    d = tmp_path / name
    (d / "test-results").mkdir(parents=True)
    if write:
        payload = {"schema": schema, "repo": "RepoA", "python": python,
                   "at": TS}
        if records is not None:
            payload["records"] = records
        if error:
            payload["error"] = error
            payload["errors"] = 3
        (d / "test-results" / "cli_noise.json").write_text(json.dumps(payload))
    return d


def _art(id_, python, run_id=7, sha="abc123"):
    return {"id": id_, "name": f"unit-timings-{python}", "python": python,
            "run_id": run_id, "head_branch": "main", "head_sha": sha,
            "created_at": "2026-05-31T10:00:00Z"}


def _side(name, legs, source="unit", error=""):
    return cn.build_sidecar(name, "libraries", "OwnerX", source, legs, TS, error=error)


# --- re-key + merge ----------------------------------------------------------
def test_rekey_merges_an_old_unnormalised_key(tmp_path):
    """Two records the old normaliser split (a local-version suffix and an
    exponent shape) are ONE key under Heart's current normaliser."""
    records = [
        _record("pkg 0.1.dev123+gabc1234d tol 1.2e-05", 2,
                key="noise:RepoA:UserWarning:test_autoa.mod:pkg <n>.dev123+gabc1234d tol <n>e-<n>"),
        _record("pkg 0.1.dev124+gdef5678a tol 3e10", 5,
                key="noise:RepoA:UserWarning:test_autoa.mod:pkg <n>.dev124+gdef5678a tol <n>e10"),
    ]
    side = _side("RepoA", [{"artifact": _art(1, "3.12"),
                            "dir": _leg_dir(tmp_path, "a", records), "error": ""}])
    roll = cn.aggregate([side], TS)
    (row,) = roll["repos"]["RepoA"]["keys"]
    assert row["key"] == "noise:RepoA:UserWarning:test_autoa.mod:pkg <v> tol <n>"
    assert row["count"] == 7 and row["by_leg"] == {"unit/3.12": 7}
    assert row["origin"] == "first_party"
    assert roll["schema"] == "cli_noise_rollup/1"


def test_python_legs_merge_and_counts_sum(tmp_path):
    rec = _record("Data has no positive values", 3, module="numpy.core")
    legs = [
        {"artifact": _art(1, "3.12"), "dir": _leg_dir(tmp_path, "a", [rec]), "error": ""},
        {"artifact": _art(2, "3.13"),
         "dir": _leg_dir(tmp_path, "b", [dict(rec, count=4)], python="3.13"), "error": ""},
    ]
    roll = cn.aggregate([_side("RepoA", legs)], TS)
    entry = roll["repos"]["RepoA"]
    (row,) = entry["keys"]
    assert row["count"] == 7
    assert row["by_leg"] == {"unit/3.12": 3, "unit/3.13": 4}
    assert row["origin"] == "third_party"
    assert [l["python"] for l in entry["legs"]] == ["3.12", "3.13"]
    assert entry["total"] == 7 and entry["third_party"] == 7
    assert roll["coverage"]["repos_read"] == ["RepoA"]
    assert roll["totals"] == {"repos": 1, "keys": 1, "count": 7,
                              "first_party": 0, "third_party": 7}


# --- coverage ----------------------------------------------------------------
def test_a_leg_with_no_cli_noise_json_is_missing_not_quiet(tmp_path):
    no_file = _leg_dir(tmp_path, "old", write=False)
    sides = [
        _side("RepoA", [{"artifact": _art(1, "3.12"), "dir": no_file, "error": ""}]),
        _side("RepoB", [], error="gh: HTTP 502"),
        _side("RepoC", [{"artifact": _art(3, "3.12"),
                         "dir": _leg_dir(tmp_path, "c", []), "error": ""}]),
    ]
    roll = cn.aggregate(sides, TS, expected=["RepoA", "RepoB", "RepoC", "RepoD"])
    missing = {m["repo"]: m["reason"] for m in roll["coverage"]["repos_missing"]}
    assert set(missing) == {"RepoA", "RepoB", "RepoD"}
    assert "predates the M7a recorder" in missing["RepoA"]
    assert "502" in missing["RepoB"]
    assert missing["RepoD"] == cn.NO_SIDECAR
    # Zero records, read: the one honest "observed and quiet".
    assert roll["coverage"]["repos_read"] == ["RepoC"]
    assert roll["repos"]["RepoC"]["total"] == 0
    assert "RepoA" not in roll["repos"]


def test_a_plugin_error_is_surfaced_in_coverage_errors(tmp_path):
    d = _leg_dir(tmp_path, "a", [_record("x happened")], error="log handler: boom")
    roll = cn.aggregate([_side("RepoA", [{"artifact": _art(1, "3.12"),
                                          "dir": d, "error": ""}])], TS)
    assert roll["coverage"]["errors"] == [{"repo": "RepoA", "source": "unit",
                                           "python": "3.12",
                                           "error": "log handler: boom", "count": 3}]
    # Its records still count: the error is beside them, not instead of them.
    assert roll["repos"]["RepoA"]["total"] == 1
    # A payload failure (error, no records) is an error AND a missing repo.
    d2 = _leg_dir(tmp_path, "b", None, error="payload: boom")
    roll2 = cn.aggregate([_side("RepoB", [{"artifact": _art(2, "3.12"),
                                           "dir": d2, "error": ""}])], TS)
    assert roll2["coverage"]["errors"][0]["error"] == "payload: boom"
    assert roll2["coverage"]["repos_missing"][0]["repo"] == "RepoB"
    assert roll2["coverage"]["repos_read"] == []


def test_a_smoke_leg_with_cli_noise_joins_and_one_without_is_silent(tmp_path):
    smoke = cn.build_sidecar("ws_a", "workspaces", "OwnerX", "smoke", [
        {"artifact": dict(_art(9, "3.12"), name="smoke-timings-3.12"),
         "dir": _leg_dir(tmp_path, "s", [_record("slow script", module="<script>")]),
         "error": ""}], TS)
    bare = cn.build_sidecar("ws_b", "workspaces", "OwnerX", "smoke", [
        {"artifact": _art(10, "3.12"), "dir": _leg_dir(tmp_path, "t", write=False),
         "error": ""}], TS)
    roll = cn.aggregate([smoke, bare], TS, expected=[])
    assert roll["repos"]["ws_a"]["keys"][0]["by_leg"] == {"smoke/3.12": 1}
    assert roll["coverage"]["repos_missing"] == [] and roll["coverage"]["legs_missing"] == []


def test_the_parts_of_a_split_leg_add_up_and_are_all_named_in_the_history(tmp_path):
    legs = [{"artifact": dict(_art(20 + i, "3.12"), shard=i, shards=2, run_id=7),
             "dir": _leg_dir(tmp_path, f"p{i}", [_record("slow script", module="<script>")]),
             "error": ""} for i in (1, 2)]
    side = cn.build_sidecar("ws_a", "workspaces", "OwnerX", "smoke", legs, TS)
    entry = cn.aggregate([side], TS, expected=[])["repos"]["ws_a"]
    assert entry["keys"][0]["by_leg"] == {"smoke/3.12": 2}
    assert cn.history_line("ws_a", entry, "2026-06-01")["legs"] == [
        "smoke/3.12-1of2", "smoke/3.12-2of2"]


def test_main_writes_no_smoke_sidecar_when_no_leg_carries_the_file(tmp_path):
    listing = {"artifacts": [{"id": 5, "name": "smoke-timings-3.12", "expired": False,
                              "created_at": "2026-05-31T10:00:00Z",
                              "workflow_run": {"id": 7, "head_branch": "main",
                                               "head_sha": "abc"}}]}
    (tmp_path / "listing.json").write_text(json.dumps(listing))
    downloads = tmp_path / "dl"
    (downloads / "5").mkdir(parents=True)
    out = tmp_path / "side"
    args = ["--source", "smoke", "--name", "ws_a", "--group", "workspaces",
            "--owner", "OwnerX", "--listing", str(tmp_path / "listing.json"),
            "--downloads", str(downloads), "--sidecar-dir", str(out)]
    assert cn.main(args) == 0
    assert not (out / "ws_a.smoke.json").exists()
    (downloads / "5" / "cli_noise.json").write_text(json.dumps(
        {"schema": "cli_noise/1", "records": [_record("hi")]}))
    assert cn.main(args) == 0
    side = json.loads((out / "ws_a.smoke.json").read_text())
    assert side["legs"][0]["found"] is True and side["source"] == "smoke"


# --- history -----------------------------------------------------------------
def _roll(tmp_path, run_id=7, count=3):
    rec = _record("Data has no positive values", count)
    legs = [{"artifact": _art(1, "3.12", run_id=run_id),
             "dir": _leg_dir(tmp_path, f"h{run_id}", [rec]), "error": ""}]
    return cn.aggregate([_side("RepoA", legs),
                         _side("RepoB", [], error="gh: HTTP 502")], TS)


def test_history_appends_one_line_per_repo_per_run(tmp_path):
    roll = _roll(tmp_path)
    (tmp_path / "cli_noise.json").write_text(json.dumps(roll))
    rec = tmp_path / "rec"
    argv = ["append", "--cli-noise", str(tmp_path / "cli_noise.json"),
            "--dir", str(rec), "--today", "2026-06-01",
            "--census-out", str(tmp_path / "census.json")]
    assert timings.main(argv) == 0
    lines, _ = timings.read_jsonl(rec / "noise" / "RepoA.jsonl")
    assert lines == [{
        "date": "2026-06-01", "at": "2026-05-31T10:00:00Z", "run_ids": ["7"],
        "run_url": "https://github.com/OwnerX/RepoA/actions/runs/7",
        "head_sha": "abc123", "head_branch": "main", "legs": ["unit/3.12"],
        "keys": {"noise:RepoA:UserWarning:test_autoa.mod:Data has no positive values": 3},
        "totals": {"keys": 1, "records": 3, "first_party": 3, "third_party": 0},
        "omitted": 0}]
    # The missing repo gets no line: no data is not zero noise.
    assert not (rec / "noise" / "RepoB.jsonl").exists()
    # The same run re-read on a quiet day is not a second observation...
    assert timings.main(argv) == 0
    assert len(timings.read_jsonl(rec / "noise" / "RepoA.jsonl")[0]) == 1
    census = json.loads((tmp_path / "census.json").read_text())
    assert census["appended_today"]["noise"] == {}
    # ...but a new run whose noise changed is.
    (tmp_path / "cli_noise.json").write_text(json.dumps(_roll(tmp_path, run_id=8, count=4)))
    assert timings.main(argv) == 0
    assert len(timings.read_jsonl(rec / "noise" / "RepoA.jsonl")[0]) == 2


def test_a_new_run_with_identical_noise_adds_no_line(tmp_path):
    path = tmp_path / "noise" / "RepoA.jsonl"
    first = timings.noise_lines_from_rollup(_roll(tmp_path, run_id=7), "2026-06-01")["RepoA"]
    same = timings.noise_lines_from_rollup(_roll(tmp_path, run_id=8), "2026-06-02")["RepoA"]
    moved = timings.noise_lines_from_rollup(_roll(tmp_path, run_id=9, count=5),
                                            "2026-06-03")["RepoA"]
    assert same["run_ids"] != first["run_ids"] and same["keys"] == first["keys"]
    assert timings.append_noise(path, first) is True
    assert timings.append_noise(path, same) is False          # unchanged content
    assert timings.append_noise(path, moved) is True
    assert [l["run_ids"] for l in timings.read_jsonl(path)[0]] == [["7"], ["9"]]


def test_a_history_line_keeps_the_top_n_keys_and_counts_the_rest(tmp_path):
    n = cn.NOISE_HISTORY_TOP_N + 7
    def word(i):  # digits would normalise to <n>; letters stay distinct
        return "".join(chr(97 + int(d)) for d in f"{i:03d}")

    recs = [_record(f"message {word(i)}", i + 1,
                    module="test_autoa.mod" if i % 2 else "numpy.core") for i in range(n)]
    side = _side("RepoA", [{"artifact": _art(1, "3.12"),
                            "dir": _leg_dir(tmp_path, "cap", recs), "error": ""}])
    roll = cn.aggregate([side], TS)
    line = timings.noise_lines_from_rollup(roll, "2026-06-01")["RepoA"]
    assert cn.NOISE_HISTORY_TOP_N == 50
    assert len(line["keys"]) == 50 and line["omitted"] == 7
    # The 50 highest counts survive; the 7 smallest (counts 1..7) are left out.
    assert sorted(line["keys"].values()) == list(range(8, n + 1))
    total = n * (n + 1) // 2
    first = sum(i + 1 for i in range(n) if i % 2)
    assert line["totals"] == {"keys": n, "records": total,
                              "first_party": first, "third_party": total - first}
    # The full set is still in the rollup the board reads.
    assert roll["repos"]["RepoA"]["distinct"] == n


# --- board -------------------------------------------------------------------
def _noise_rollup(tmp_path, n_keys=3):
    recs = [_record(f"message number {chr(97 + i)}", i + 1,
                    module="test_autoa.mod" if i % 2 else "numpy.core") for i in range(n_keys)]
    side = _side("RepoA", [{"artifact": _art(1, "3.12"),
                            "dir": _leg_dir(tmp_path, f"b{n_keys}", recs), "error": ""}])
    return cn.aggregate([side, _side("RepoB", [], error="gh: HTTP 502")], TS)


def test_board_block_is_present_and_never_a_monitoring_finding(tmp_path):
    roll = _noise_rollup(tmp_path)
    with_noise = make_snapshot(cli_noise=copy.deepcopy(roll))
    without = make_snapshot()
    b1 = dashboard.build_board(with_noise, make_verdict(), now=FRESH_NOW)
    b2 = dashboard.build_board(without, make_verdict(), now=FRESH_NOW)
    payload = dashboard.to_dict(b1)
    noise = payload["performance"]["noise"]
    assert [r["count"] for r in noise["rows"]] == [3, 2, 1]
    assert noise["rows"][0]["origin"] == "third_party"
    assert noise["coverage"]["repos_missing"][0]["repo"] == "RepoB"
    assert noise["totals"]["count"] == 6 and noise["repos"]["RepoA"]["shown"] == 3
    # Not a Section, and the inventory is the same with or without it.
    assert not any("noise" in s.key for s in b1.sections)

    def key(m):
        return sorted((c["id"], c["status"], c["summary"]) for c in m["checks"])

    m1 = monitoring.assess(b1, with_noise, now=FRESH_NOW)
    m2 = monitoring.assess(b2, without, now=FRESH_NOW)
    assert key(m1) == key(m2)
    assert not any("noise" in c["id"] or "noise" in str(c["source"]) for c in m1["checks"])
    # Even handed the block itself under a walked family, walk skips `noise`.
    snap = make_snapshot(ci_timing={"ts": TS, "noise": {"errors": [{"repo": "RepoB",
                                                                   "error": "x"}]}})
    m3 = monitoring.assess(dashboard.build_board(snap, make_verdict(), now=FRESH_NOW),
                           snap, now=FRESH_NOW)
    assert not any("/noise/" in str(c["source"]) for c in m3["checks"])


def test_board_keeps_only_the_top_n_rows_per_repo(tmp_path):
    roll = _noise_rollup(tmp_path, n_keys=dashboard.NOISE_TOP_N + 5)
    payload = dashboard.to_dict(dashboard.build_board(
        make_snapshot(cli_noise=roll), make_verdict(), now=FRESH_NOW))
    noise = payload["performance"]["noise"]
    assert len(noise["rows"]) == dashboard.NOISE_TOP_N
    assert noise["repos"]["RepoA"]["distinct"] == dashboard.NOISE_TOP_N + 5
    assert "raw_example" not in noise["rows"][0]


def test_html_panel_renders_with_origin_badges_and_coverage(tmp_path):
    board = dashboard.build_board(make_snapshot(cli_noise=_noise_rollup(tmp_path)),
                                  make_verdict(), now=FRESH_NOW)
    html = dashboard._render_html(board)
    assert 'id="check-cli_noise"' in html and "CLI noise" in html
    assert '<span class="origin first_party">first party</span>' in html
    assert '<span class="origin third_party">third party</span>' in html
    assert "Not covered" in html and "502" in html
    # No rollup at all: no panel, no block.
    plain = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    assert 'id="check-cli_noise"' not in dashboard._render_html(plain)
    assert "noise" not in (plain.performance or {})


def test_a_full_read_supersedes_a_partial_read_of_the_same_run(tmp_path):
    """One leg 403'd on day 1; day 2 reads both legs of the SAME run. The full
    line lands (no false dip left standing); a later partial read does not."""
    rec = _record("Data has no positive values", 3)
    full_legs = [
        {"artifact": _art(1, "3.12"), "dir": _leg_dir(tmp_path, "p1", [rec]), "error": ""},
        {"artifact": _art(2, "3.13"), "dir": _leg_dir(tmp_path, "p2", [rec], python="3.13"),
         "error": ""}]
    partial = cn.aggregate([_side("RepoA", [full_legs[0], dict(
        full_legs[1], dir=None, error="gh: HTTP 403")])], TS)
    full = cn.aggregate([_side("RepoA", full_legs)], TS)
    path = tmp_path / "noise" / "RepoA.jsonl"
    day1 = timings.noise_lines_from_rollup(partial, "2026-06-01")["RepoA"]
    day2 = timings.noise_lines_from_rollup(full, "2026-06-02")["RepoA"]
    assert day1["run_ids"] == day2["run_ids"] == ["7"]
    assert timings.append_noise(path, day1) is True
    assert timings.append_noise(path, day2) is True
    assert timings.append_noise(path, day1) is False
    lines, _ = timings.read_jsonl(path)
    assert [l["legs"] for l in lines] == [["unit/3.12"], ["unit/3.12", "unit/3.13"]]
    assert lines[-1]["totals"]["records"] == 6


def test_the_noise_panel_escapes_a_script_tag_in_a_message(tmp_path):
    rec = _record("bad <script>alert(1)</script> value", 2)
    roll = cn.aggregate([_side("RepoA", [{"artifact": _art(1, "3.12"),
                                          "dir": _leg_dir(tmp_path, "x", [rec]),
                                          "error": ""}])], TS)
    html = dashboard._render_html(dashboard.build_board(
        make_snapshot(cli_noise=roll), make_verdict(), now=FRESH_NOW))
    panel = html[html.index('id="check-cli_noise"'):]
    panel = panel[:panel.index('<div class="row-actions">')]
    assert "<script>" not in panel
    assert "&lt;script&gt;alert(&lt;n&gt;)&lt;/script&gt;" in panel
