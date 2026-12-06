"""tests/test_mind_checkout_lag.py — a shared Mind checkout held back by a stale edit.

Fixture: a bare origin and two clones of a tiny Mind repo. One clone pushes an
``active.md`` change; the other (the "shared checkout") carries the same change
uncommitted and is one commit behind. The check must name the file and the
behind count, change no colour, and leave the checkout untouched.
"""

from __future__ import annotations

import datetime as dt
import subprocess
from pathlib import Path

from heart import dashboard, readiness
from heart.checks import mind_checkout_lag as mcl

NOW = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)
TS = NOW.isoformat()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout


def _mind_pair(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True,
                   capture_output=True)
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "active.md").write_text("## task-a\n- status: library-dev\n")
    (seed / "planned.md").write_text("# planned\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "push", "-q", "origin", "main")
    shared = tmp_path / "PyAutoMind"
    subprocess.run(["git", "clone", "-q", str(origin), str(shared)], check=True,
                   capture_output=True)
    return seed, shared


def _push_active_change(seed: Path) -> str:
    new = "## task-a\n- status: library-shipped\n"
    (seed / "active.md").write_text(new)
    _git(seed, "commit", "-q", "-am", "ship task-a")
    _git(seed, "push", "-q", "origin", "main")
    return new


def _state(repo: Path) -> tuple[str, str, str]:
    return (_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain"),
            (repo / "active.md").read_text())


def test_stale_dirty_active_md_is_reported_with_behind_count(tmp_path):
    seed, shared = _mind_pair(tmp_path)
    new = _push_active_change(seed)
    _git(shared, "fetch", "-q", "origin")          # repo_state's fetch, earlier in the tick
    (shared / "active.md").write_text(new)          # the stale, already-pushed edit
    before = _state(shared)

    out = mcl.scan(shared)

    assert out is not None
    assert out["behind"] == 1
    assert out["stale_files"] == [{"file": "active.md", "match": "identical"}]
    lines = mcl.describe(out)
    assert lines == ["shared Mind checkout dirty with a change already on origin/main: "
                     "active.md (identical; 1 commit(s) behind)"]
    assert _state(shared) == before                  # read-only towards the checkout


def test_edit_contained_in_origin_main_is_reported(tmp_path):
    seed, shared = _mind_pair(tmp_path)
    # main also gained a new entry above (separated by an unchanged line)
    (seed / "active.md").write_text("## task-b\n- x\n\n## task-a\n- status: library-shipped\n")
    _git(seed, "commit", "-q", "-am", "add b, ship a")
    _git(seed, "push", "-q", "origin", "main")
    _git(shared, "fetch", "-q", "origin")
    (shared / "active.md").write_text("## task-a\n- status: library-shipped\n")

    out = mcl.scan(shared)

    assert out["stale_files"] == [{"file": "active.md", "match": "contained"}]
    assert out["behind"] == 1


def test_real_local_work_is_not_reported(tmp_path):
    seed, shared = _mind_pair(tmp_path)
    _push_active_change(seed)
    _git(shared, "fetch", "-q", "origin")
    (shared / "active.md").write_text("## task-a\n- status: something-new\n")
    assert mcl.scan(shared) is None


def test_value_that_appears_elsewhere_on_main_is_not_contained(tmp_path):
    # Review finding 1: main moved task-a to library-review; the local edit moves
    # it to library-shipped, a line main carries only under task-b. Real work.
    seed, shared = _mind_pair(tmp_path)
    (seed / "active.md").write_text("## task-a\n- status: library-review\n"
                                    "## task-b\n- status: library-shipped\n")
    _git(seed, "commit", "-q", "-am", "review a, add b")
    _git(seed, "push", "-q", "origin", "main")
    _git(shared, "fetch", "-q", "origin")
    (shared / "active.md").write_text("## task-a\n- status: library-shipped\n")
    assert mcl.scan(shared) is None


def test_dash_and_plus_content_lines_are_not_mistaken_for_headers(tmp_path):
    # Review finding 2: a removed markdown `---` rule (still on main) and an
    # added `++` line must count as changes, so this edit is not contained.
    seed, shared = _mind_pair(tmp_path)
    (seed / "planned.md").write_text("# planned\n--- rule\nfoo\n")
    _git(seed, "commit", "-q", "-am", "rule")
    _git(seed, "push", "-q", "origin", "main")
    _git(shared, "pull", "-q", "--ff-only")
    (seed / "planned.md").write_text("# planned\n--- rule\nfoo\nbar\n")
    _git(seed, "commit", "-q", "-am", "bar")
    _git(seed, "push", "-q", "origin", "main")
    _git(shared, "fetch", "-q", "origin")
    (shared / "planned.md").write_text("# planned\nfoo\nbar\n++ local\n")
    assert mcl.scan(shared) is None
    (shared / "planned.md").write_text("# planned\n--- rule\nfoo\nbar\n")
    assert mcl.scan(shared)["stale_files"] == [{"file": "planned.md", "match": "identical"}]


def test_clean_current_checkout_reports_nothing(tmp_path):
    _seed, shared = _mind_pair(tmp_path)
    assert mcl.scan(shared) is None
    assert mcl.describe(mcl.scan(shared)) == []


def test_not_a_repo_or_missing_ref_reports_nothing(tmp_path):
    assert mcl.scan(tmp_path / "nowhere") is None
    _seed, shared = _mind_pair(tmp_path)
    (shared / "active.md").write_text("changed\n")
    assert mcl.scan(shared, ref="origin/no-such-branch") is None


def test_board_and_readiness_colours_unchanged_by_the_finding(tmp_path):
    seed, shared = _mind_pair(tmp_path)
    new = _push_active_change(seed)
    _git(shared, "fetch", "-q", "origin")
    (shared / "active.md").write_text(new)
    lag = mcl.scan(shared)
    verdict = {"verdict": "green", "score": 100}

    def drift(snapshot):
        board = dashboard.build_board(snapshot, verdict, now=NOW)
        return board, next(s for s in board.sections if s.key == "worktree_drift")

    base = {"ts": TS, "repos": {}, "worktree_drift": {
        "orphans": [], "missing": [], "dirty": [], "canonical_dirty": [], "parked": []}}
    with_lag = {**base, "worktree_drift": {**base["worktree_drift"], "mind_checkout_lag": lag}}
    board0, sec0 = drift(base)
    board1, sec1 = drift(with_lag)

    assert sec1.state == sec0.state == dashboard.OK
    assert sec1.summary == sec0.summary
    assert sec1.entries == sec0.entries
    assert any("already on origin/main: active.md" in d for d in sec1.details)
    assert board1.monitoring == board0.monitoring
    libs = ["LibA"]
    v0 = readiness.compute(base, libraries=libs, required_workflows={})
    v1 = readiness.compute(with_lag, libraries=libs, required_workflows={})
    assert (v1["verdict"], v1["score"]) == (v0["verdict"], v0["score"])
