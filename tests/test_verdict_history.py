"""tests/test_verdict_history.py — the committed history of the verdict (#417)."""

from __future__ import annotations

import json

import pytest

from heart import dashboard, readiness, state
from heart import verdict_history as vh
from tests.test_reason_identity import LIB

RED_ID = "validation_failed:integrate"


def verdict(ts, *red, colour=None, yellow=(), stale=(), unobserved=(), **evidence):
    def row(rid, severity):
        return {"id": rid, "key": rid.split(":")[0], "severity": severity, "text": f"about {rid}",
                "run_url": "", "failure_signature": "", **(evidence if severity == "red" else {})}
    return {"ts": ts, "score": 60, "verdict": colour or ("red" if red else "green"),
            "reasons_detail": [row(r, "red") for r in red] + [row(y, "yellow") for y in yellow]
            + [row(x, "stale") for x in stale], "unobserved": list(unobserved)}


def at(day, hour=5):
    return f"2026-12-{day:02d}T{hour:02d}:00:00+00:00"


@pytest.fixture
def log(tmp_path):
    return tmp_path / "timings" / "verdicts.jsonl"


def kinds(log):
    return [(r["kind"], r["verdict"]) for r in vh.read(log)]


def test_red_red_green_writes_one_opening_and_one_closing_transition(log):
    vh.append(verdict(at(1, 5), RED_ID), log)
    assert vh.append(verdict(at(1, 6), RED_ID), log) is None
    vh.append(verdict(at(1, 7)), log)
    assert kinds(log) == [("transition", "red"), ("transition", "green")]


def test_the_row_carries_the_red_evidence_and_the_other_ids(log):
    row = vh.append(verdict(at(1), RED_ID, yellow=["open_pr:B", "open_pr:A"],
                            stale=["test_stale", "parked"], unobserved=["ws_ci:B", "ws_ci:A"],
                            run_url="u/1", failure_signature="abc"), log)
    assert row == json.loads(log.read_text())
    assert row == {"ts": at(1), "kind": "transition", "verdict": "red", "score": 60,
                   "red": [{"id": RED_ID, "text": f"about {RED_ID}", "run_url": "u/1",
                            "failure_signature": "abc"}],
                   "yellow": ["open_pr:A", "open_pr:B"], "stale": ["parked", "test_stale"],
                   "unobserved": ["ws_ci:A", "ws_ci:B"], "pending": []}


@pytest.mark.parametrize("change", [{"run_url": "u/2"}, {"failure_signature": "def"}])
def test_new_evidence_under_the_same_id_is_a_transition(log, change):
    before = {"run_url": "u/1", "failure_signature": "abc"}
    vh.append(verdict(at(1, 5), RED_ID, **before), log)
    row = vh.append(verdict(at(1, 6), RED_ID, **{**before, **change}), log)
    assert row["kind"] == "transition"
    # The reason itself never went away.
    assert vh.first_seen(vh.read(log), RED_ID)["first_seen"] == at(1, 5)


def test_a_changed_red_set_is_a_transition_and_a_changed_yellow_is_not(log):
    vh.append(verdict(at(1, 5), "a"), log)
    assert vh.append(verdict(at(1, 6), "a", yellow=["y"]), log) is None
    assert vh.append(verdict(at(1, 7), "a", "b"), log)["kind"] == "transition"
    assert vh.append(verdict(at(1, 8), "b", "a"), log) is None   # order is not a change


def test_an_unchanged_verdict_leaves_one_daily_row_per_utc_day(log):
    vh.append(verdict(at(1), RED_ID), log)
    assert vh.append(verdict(at(2, 5), RED_ID), log)["kind"] == "daily"
    assert vh.append(verdict(at(2, 9), RED_ID), log) is None
    # 23:30 on the 2nd in New York is already the 3rd in UTC.
    assert vh.append(verdict("2026-12-02T23:30:00-05:00", RED_ID), log)["kind"] == "daily"
    assert vh.first_seen(vh.read(log), RED_ID)["first_seen"] == at(1)


def test_the_same_reading_twice_is_recorded_once_and_an_older_one_is_refused(log):
    vh.append(verdict(at(2), RED_ID), log)
    assert vh.append(verdict(at(2), RED_ID), log) is None
    with pytest.raises(ValueError, match="older"):
        vh.append(verdict(at(1)), log)
    assert len(vh.read(log)) == 1


@pytest.mark.parametrize("bad", [{"ts": None}, {"ts": "soon"}, {"reasons_detail": None}, {"unobserved": None},
                                 {"ts": "9998-01-01T00:00:00+00:00"},
                                 {"verdict": ""}])
def test_a_verdict_that_cannot_be_placed_is_refused(log, bad):
    with pytest.raises(ValueError):
        vh.append({**verdict(at(1)), **bad}, log)
    assert not log.exists()


# --- a missing or damaged file ----------------------------------------------
def test_a_missing_file_reads_empty(log):
    assert vh.read(log) == []
    assert vh.first_seen([], RED_ID) == {"first_seen": "", "first_seen_exact": False}


@pytest.mark.parametrize("damage", [
    b"[" * 200_000 + b"\n",                                          # RecursionError
    b'{"ts":"0001-01-01T00:00:00+14:00","verdict":"red","red":[],"unobserved":[],"pending":[]}\n',
    b'{"ts":"9998-01-01T00:00:00Z","verdict":"red","red":[],"unobserved":[],"pending":[]}\n',
    b'{"ts":"2026-12-01T05:30:00Z","verdict":"red","red":[]}\n',       # cannot tell what was unjudged
    b"not json\n", b"\xff\xfe\n", b"[1]\n", b'{"ts": "x", "verdict": "red", "red": []}\n',
    b'{"ts": "2026-12-01T05:00:00+00:00", "verdict": "red", "red": [3]}\n'])
def test_a_damaged_line_costs_only_itself_and_is_never_rewritten(log, damage):
    vh.append(verdict(at(1, 5)), log)
    with log.open("ab") as handle:
        handle.write(damage)
    before = log.read_bytes()
    vh.append(verdict(at(1, 6), RED_ID), log)
    assert log.read_bytes().startswith(before)
    rows = vh.read(log)
    assert [r and r["verdict"] for r in rows] == ["green", None, "red"]


def test_a_line_cut_short_does_not_swallow_the_next_one(log):
    vh.append(verdict(at(1, 5)), log)
    with log.open("ab") as handle:
        handle.write(b'{"ts": "2026-12')
    vh.append(verdict(at(1, 6), RED_ID), log)
    assert vh.read(log)[-1]["verdict"] == "red"


def test_a_failed_write_leaves_the_old_log_and_no_stray_file(log, monkeypatch):
    vh.append(verdict(at(1, 5)), log)
    before = log.read_bytes()

    def refuse(*_):
        raise OSError("disk full")
    monkeypatch.setattr(vh.os, "replace", refuse)
    with pytest.raises(OSError):
        vh.append(verdict(at(1, 6), RED_ID), log)
    assert log.read_bytes() == before
    assert [p.name for p in log.parent.iterdir()] == ["verdicts.jsonl"]


def test_an_unreadable_log_is_not_replaced_by_a_new_one(log):
    log.mkdir(parents=True)      # reading it raises, and it is not "missing"
    with pytest.raises(OSError):
        vh.append(verdict(at(1), RED_ID), log)


# --- first_seen --------------------------------------------------------------
def _rows(log, *verdicts):
    for v in verdicts:
        vh.append(v, log)
    return vh.read(log)


def test_first_seen_is_the_start_of_the_current_run(log):
    rows = _rows(log, verdict(at(1)), verdict(at(2), RED_ID), verdict(at(3), RED_ID, "b"))
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(2), "first_seen_exact": True}
    assert vh.first_seen(rows, "b") == {"first_seen": at(3), "first_seen_exact": True}


def test_a_red_that_comes_back_starts_afresh(log):
    rows = _rows(log, verdict(at(1)), verdict(at(2), RED_ID), verdict(at(3), "other"),
                 verdict(at(4), RED_ID))
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(4), "first_seen_exact": True}
    assert vh.first_seen(rows, "other") == {"first_seen": "", "first_seen_exact": False}


def test_a_red_on_the_first_line_has_an_unknown_true_start(log):
    rows = _rows(log, verdict(at(1), RED_ID), verdict(at(2), RED_ID))
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(1), "first_seen_exact": False}


@pytest.mark.parametrize("hole", [1, 2])
def test_a_damaged_line_beside_or_inside_the_run_makes_the_start_inexact(log, hole):
    rows = _rows(log, verdict(at(1)), verdict(at(2), RED_ID), verdict(at(3), RED_ID))
    rows.insert(hole, None)
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(2), "first_seen_exact": False}


# --- a RED nobody could judge is not a recovery ------------------------------
CI = f"lib_ci:{LIB}"


def _ci_reading(day, ci):
    from tests.test_reason_identity import _lib, compute
    snap = {**_lib(ci_status=ci), "ts": at(day)}
    v = compute(snap)
    assert (CI in [d["id"] for d in v["reasons_detail"]]) == (ci.get("conclusion") == "failure")
    return v


@pytest.mark.parametrize("unjudged", [{"conclusion": "", "status": "in_progress"},
                                      {"error": "HTTP 502"}])
def test_a_rerun_or_a_failed_query_does_not_restart_first_seen(log, unjudged):
    ok, bad = {"conclusion": "success"}, {"conclusion": "failure"}
    rows = _rows(log, *(_ci_reading(d, ci) for d, ci in ((1, ok), (2, bad), (3, unjudged))))
    assert rows[-1]["pending"] == [CI] and rows[-1]["kind"] == "transition"
    rows = _rows(log, _ci_reading(4, bad))
    assert vh.first_seen(rows, CI) == {"first_seen": at(2), "first_seen_exact": False}


def test_pending_lasts_until_a_reading_judges_it(log):
    """RED, two unjudged days, then healthy: the recovery is its own line even
    though neither the verdict nor the RED set changed there."""
    unjudged = {"colour": "stale", "unobserved": ["validation_failed"]}
    rows = _rows(log, verdict(at(1), RED_ID), verdict(at(2), **unjudged),
                 verdict(at(3), **unjudged), verdict(at(3, 9), colour="stale"))
    assert [(r["kind"], r["pending"]) for r in rows] == [
        ("transition", []), ("transition", [RED_ID]), ("daily", [RED_ID]), ("transition", [])]
    rows = _rows(log, verdict(at(4), RED_ID))
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(4), "first_seen_exact": True}


def test_only_the_unjudged_reds_are_pending(log):
    rows = _rows(log, verdict(at(1), "ws_ci:A:Smoke", "ws_ci:AB:Smoke", "x"),
                 verdict(at(2), "x", unobserved=["ws_ci:A", "x"]))
    assert rows[-1]["pending"] == ["ws_ci:A:Smoke"]


@pytest.mark.parametrize(("entry", "rid", "covered"), [
    ("ws_ci:A", "ws_ci:A", True), ("ws_ci:A", "ws_ci:A:Smoke", True),
    ("skew_bad:A:L", "skew_bad:A:L~1f", True), ("ws_ci:A", "ws_ci:AB", False),
    ("ws_ci:A:Smoke", "ws_ci:A", False)])
def test_covers(entry, rid, covered):
    assert vh.covers(entry, rid) is covered


def test_a_start_after_an_unjudged_line_is_not_exact(log):
    rows = _rows(log, verdict(at(1)), verdict(at(2), unobserved=["validation_failed"]),
                 verdict(at(3), RED_ID))
    assert rows[1]["pending"] == []       # it was never RED before
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(3), "first_seen_exact": False}


@pytest.mark.parametrize("days", [(1, 4, 5), (1, 2, 5)])
def test_a_missing_day_makes_the_start_inexact_but_does_not_move_it(log, days):
    """A gap before the start, and one inside the run."""
    healthy, start, later = days
    rows = _rows(log, verdict(at(healthy)), verdict(at(start), RED_ID), verdict(at(later), RED_ID))
    assert vh.first_seen(rows, RED_ID) == {"first_seen": at(start), "first_seen_exact": False}


def test_a_log_that_stopped_before_now_is_not_exact(log):
    rows = _rows(log, verdict(at(1)), verdict(at(2), RED_ID))
    assert vh.first_seen(rows, RED_ID, at(3))["first_seen_exact"] is True
    assert vh.first_seen(rows, RED_ID, at(4)) == {"first_seen": at(2), "first_seen_exact": False}


def test_entries_that_are_not_records_pass_through(log):
    rows = _rows(log, verdict(at(1), RED_ID))
    odd = [None, "text", 3, {"severity": "red"}]
    assert vh.with_first_seen(odd, rows)[:3] == odd[:3]
    board = dashboard.build_board({"ts": at(1)}, {"verdict": "red", "reasons_detail": odd},
                                  verdict_rows=rows)
    assert board.reasons_detail[:3] == odd[:3]


# --- the CLI the workflow runs -----------------------------------------------
@pytest.fixture
def persisted(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "HEART_STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(readiness, "RELEASE_READY_FILE", tmp_path / "release_ready.json")

    def write(snapshot, v=None):
        state.HEART_STATE_FILE.write_text(json.dumps(snapshot))
        readiness.RELEASE_READY_FILE.write_text(json.dumps(v or readiness.compute(snapshot)))
    return write


def test_append_records_the_persisted_verdict_at_the_snapshots_time(persisted, log, capsys):
    persisted({"ts": at(1), "repos": {}})
    assert vh.main(["append", "--file", str(log)]) == 0
    assert vh.read(log)[0]["ts"] == at(1)
    assert "+1 transition" in capsys.readouterr().out
    assert vh.main(["append", "--file", str(log)]) == 0
    assert len(vh.read(log)) == 1


def test_append_refuses_a_verdict_from_another_snapshot(persisted, log, capsys):
    for snapshot in ({"ts": at(2)}, {}):      # an older verdict; a snapshot with no time
        persisted(snapshot, verdict(at(1)))
        assert vh.main(["append", "--file", str(log)]) == 1
        assert "NOT recorded" in capsys.readouterr().err
    assert not log.exists()


# --- the board ---------------------------------------------------------------
def test_board_json_carries_first_seen_and_no_other_render_changes(log):
    snapshot = {"ts": at(3), "repos": {}}
    v = readiness.compute({"ts": at(3), "repos": {}, "verify_install": {
        "ready": False, "index": "pypi", "checks": [{"check": "B", "status": "FAIL"}]}})
    old = {k: x for k, x in v.items() if k not in ("reasons_detail", "unobserved")}
    rid = "install_not_ready:pypi:B"
    rows = _rows(log, verdict(at(1)), verdict(at(2), rid))
    now = dashboard._parse_ts(at(3))
    new_doc, old_doc = (json.loads(dashboard.render(snapshot, x, fmt="json", now=now,
                                                    verdict_rows=rows)) for x in (v, old))
    details = new_doc.pop("reasons_detail")
    assert [d["text"] for d in details] == v["reasons"]
    assert (details[0]["id"], details[0]["first_seen"], details[0]["first_seen_exact"]) == (
        rid, at(2), True)
    assert all("first_seen" not in d for d in details if d["severity"] != "red")
    assert new_doc.pop("unobserved") == v["unobserved"] != []
    assert old_doc.pop("reasons_detail") is None     # a verdict from an older Heart
    assert old_doc.pop("unobserved") is None
    assert new_doc == old_doc
    for fmt in ("term", "oneline", "md", "md-brief", "html", "state"):
        assert (dashboard.render(snapshot, v, fmt=fmt, now=now, verdict_rows=rows)
                == dashboard.render(snapshot, old, fmt=fmt, now=now)), fmt


def test_the_dashboard_cli_reads_the_committed_log(persisted, log, monkeypatch, capsys):
    snapshot = {"ts": at(2), "repos": {}, "validation_report": {
        "validation_outcome": "fail", "stages": {"integrate": {"status": "fail"}}}}
    persisted(snapshot)
    _rows(log, verdict(at(1)), readiness.compute(snapshot))
    monkeypatch.setattr(vh, "VERDICTS_FILE", log)
    assert dashboard.main(["--json", "--cloud"]) == 0
    red = json.loads(capsys.readouterr().out)["reasons_detail"][0]
    assert (red["id"], red["first_seen"]) == (RED_ID, at(2))


def test_a_failing_history_read_never_stops_the_board(persisted, monkeypatch, capsys):
    persisted({"ts": at(1), "repos": {}})

    def explode(*_):
        raise RuntimeError("boom")
    monkeypatch.setattr(vh, "read", explode)
    assert dashboard.main(["--json", "--cloud"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["reasons_detail"]
    assert "could not read the verdict history" in out.err
