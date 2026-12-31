"""tests/test_worktree_drift.py — categorisation over synthetic worktree trees.

Covers the three noise mechanisms fixed in PyAutoHeart#123: claims outside the
wt root read as missing forever (path-test instead), symlinked canonical
checkouts counted dirty once per linking worktree (dedupe into their own
category), and parked.md worktrees read as orphans.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from heart.checks import worktree_drift as wd


def _git_repo(path: Path, dirty: bool = False) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if dirty:
        (path / "uncommitted.txt").write_text("x")
    return path


def _registry(path: Path, entries: dict[str, str]) -> Path:
    lines = ["# Registry", ""]
    for task, wt in entries.items():
        lines += [f"## {task}", f"- worktree: {wt}", ""]
    path.write_text("\n".join(lines))
    return path


def test_claim_outside_wt_root_is_not_missing_and_not_orphan(tmp_path):
    outside = tmp_path / "codex-worktrees" / "some-task"
    _git_repo(outside / "RepoA")
    active = _registry(tmp_path / "active.md", {"some-task": str(outside)})
    out = wd.scan(tmp_path / "wt-root", active, tmp_path / "parked.md")
    assert out["missing"] == []
    assert out["orphans"] == []
    assert any(d["path"] == str(outside) for d in out["parked"]) is False


def test_nonexistent_claim_is_missing(tmp_path):
    active = _registry(tmp_path / "active.md", {"gone": str(tmp_path / "nope")})
    out = wd.scan(tmp_path / "wt-root", active, tmp_path / "parked.md")
    assert [m["task"] for m in out["missing"]] == ["gone"]


def test_symlinked_canonical_dirt_counted_once_and_not_task_dirt(tmp_path):
    canonical = _git_repo(tmp_path / "canonical" / "PyAutoMind", dirty=True)
    wt_root = tmp_path / "wt-root"
    for task in ("task-a", "task-b"):
        d = wt_root / task
        d.mkdir(parents=True)
        (d / "PyAutoMind").symlink_to(canonical)
    active = _registry(tmp_path / "active.md", {
        "task-a": str(wt_root / "task-a"), "task-b": str(wt_root / "task-b")})
    out = wd.scan(wt_root, active, tmp_path / "parked.md")
    assert out["dirty"] == []                       # never task drift
    assert len(out["canonical_dirty"]) == 1        # deduped across worktrees
    assert out["canonical_dirty"][0]["repo"] == "PyAutoMind"
    assert out["canonical_dirty"][0]["dirty_files"] == 1


def test_real_worktree_dirt_still_attributed(tmp_path):
    wt_root = tmp_path / "wt-root"
    _git_repo(wt_root / "task-a" / "RepoA", dirty=True)
    active = _registry(tmp_path / "active.md", {"task-a": str(wt_root / "task-a")})
    out = wd.scan(wt_root, active, tmp_path / "parked.md")
    assert out["dirty"] == [
        {"worktree": "task-a", "repo": "RepoA", "dirty_files": 1}]
    assert out["canonical_dirty"] == []


def test_standalone_linked_worktree_is_real_and_reports_its_dirt(tmp_path):
    canonical = _git_repo(tmp_path / "canonical")
    subprocess.run(
        ["git", "-C", str(canonical), "-c", "user.name=Test", "-c",
         "user.email=test@example.org", "commit", "--allow-empty", "-qm", "base"],
        check=True,
    )
    wt_root = tmp_path / "wt-root"
    standalone = wt_root / "standalone"
    subprocess.run(
        ["git", "-C", str(canonical), "worktree", "add", "-qb", "task", str(standalone)],
        check=True,
    )
    (standalone / "uncommitted.txt").write_text("preserve me")
    assert (standalone / ".git").is_file()
    out = wd.scan(wt_root, tmp_path / "active.md", tmp_path / "parked.md")
    assert out["orphans"][0]["has_real_worktrees"] is True
    assert out["dirty"] == [
        {"worktree": "standalone", "repo": "standalone", "dirty_files": 1}
    ]


def test_symlink_only_bundle_does_not_claim_real_worktrees(tmp_path):
    canonical = _git_repo(tmp_path / "canonical", dirty=True)
    bundle = tmp_path / "wt-root" / "links-only"
    bundle.mkdir(parents=True)
    (bundle / "RepoA").symlink_to(canonical)
    out = wd.scan(bundle.parent, tmp_path / "active.md", tmp_path / "parked.md")
    assert out["orphans"][0]["has_real_worktrees"] is False
    assert out["dirty"] == []
    assert out["canonical_dirty"] == [{"repo": "RepoA", "dirty_files": 1}]


def test_parked_worktree_is_not_an_orphan(tmp_path):
    wt_root = tmp_path / "wt-root"
    _git_repo(wt_root / "parked-task" / "RepoA")
    parked = _registry(tmp_path / "parked.md", {"parked-task": str(wt_root / "parked-task")})
    out = wd.scan(wt_root, tmp_path / "active.md", parked)
    assert out["orphans"] == []
    assert [p["name"] for p in out["parked"]] == ["parked-task"]


def test_unclaimed_dir_is_an_orphan(tmp_path):
    wt_root = tmp_path / "wt-root"
    _git_repo(wt_root / "mystery" / "RepoA")
    out = wd.scan(wt_root, tmp_path / "active.md", tmp_path / "parked.md")
    assert [o["name"] for o in out["orphans"]] == ["mystery"]


def test_hidden_dirs_under_wt_root_are_not_orphans(tmp_path):
    """A `.idea` beside a real orphan yields one orphan, not two.

    The wt root is an ordinary directory the user's tools also write into —
    JetBrains puts its project dir at `<wt root>/.idea`. It is a directory, it
    is claimed by neither registry, and before the hidden-name guard it was
    reported as an ORPHAN forever: drift no one can ever clear.
    """
    wt_root = tmp_path / "wt-root"
    _git_repo(wt_root / "mystery" / "RepoA")
    (wt_root / ".idea").mkdir()
    (wt_root / ".idea" / "workspace.xml").write_text("<project/>")
    out = wd.scan(wt_root, tmp_path / "active.md", tmp_path / "parked.md")
    assert [o["name"] for o in out["orphans"]] == ["mystery"]
    assert out["on_disk_count"] == 1


def test_hidden_dir_that_is_explicitly_claimed_is_still_tracked(tmp_path):
    """Only *discovery* is filtered — a claim on a dotted path still counts.

    `.codex-worktrees/<task>` claims are real; the guard must not turn them
    into permanent MISSING lines.
    """
    claimed = tmp_path / ".codex-worktrees" / "some-task"
    _git_repo(claimed / "RepoA")
    active = _registry(tmp_path / "active.md", {"some-task": str(claimed)})
    out = wd.scan(tmp_path / "wt-root", active, tmp_path / "parked.md")
    assert out["missing"] == []
    assert out["orphans"] == []
    assert out["on_disk_count"] == 1


def test_prose_worktree_values_are_ignored(tmp_path):
    parked = tmp_path / "parked.md"
    parked.write_text("## shipped-task\n- worktree: none (pushed; local removed)\n")
    out = wd.scan(tmp_path / "wt-root", tmp_path / "active.md", parked)
    assert out["missing"] == []
    assert out["claimed_count"] == 0


def test_tilde_claims_are_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    wt = tmp_path / "Code" / "wt-root" / "task-a"
    _git_repo(wt / "RepoA")
    active = _registry(tmp_path / "active.md", {"task-a": "~/Code/wt-root/task-a"})
    out = wd.scan(tmp_path / "Code" / "wt-root", active, tmp_path / "parked.md")
    assert out["missing"] == []
    assert out["orphans"] == []


# --- a git status that failed is not a clean worktree -------------------------
def _unread_scan(tmp_path):
    """An orphan task worktree whose repo git cannot read (a broken .git file)."""
    repo = tmp_path / "wt-root" / "task-a" / "RepoA"
    repo.mkdir(parents=True)
    (repo / ".git").write_text("gitdir: /nonexistent/worktrees/RepoA\n")
    (repo / "work.py").write_text("x = 1\n")
    active = _registry(tmp_path / "active.md", {"task-a": str(tmp_path / "wt-root" / "task-a")})
    return wd.scan(tmp_path / "wt-root", active, tmp_path / "parked.md")


def test_an_unreadable_worktree_is_an_error_not_clean(tmp_path):
    out = _unread_scan(tmp_path)
    assert out["dirty"] == []
    assert out["errors"] == [
        {"worktree": "task-a", "repo": "RepoA", "error": "git status failed"}]


def test_a_readable_tree_reports_no_errors_key(tmp_path):
    _git_repo(tmp_path / "wt-root" / "task-a" / "RepoA")
    assert "errors" not in wd.scan(tmp_path / "wt-root", tmp_path / "a.md", tmp_path / "p.md")


def test_the_board_shows_an_unread_worktree_grey_and_never_clean(tmp_path, monkeypatch, capsys):
    import datetime

    from heart import dashboard, fix, monitoring

    now = datetime.datetime.now(datetime.timezone.utc)
    drift = {**_unread_scan(tmp_path), "ts": now.isoformat()}
    snapshot = {"ts": now.isoformat(), "repos": {}, "worktree_drift": drift}

    def section(snap):
        board = dashboard.build_board(snap, {"verdict": "green"}, now=now)
        return board, next(s for s in board.sections if s.key == "worktree_drift")

    board, sec = section(snapshot)
    assert sec.state == dashboard.UNOBS and "1 checkout(s) could not be read" in sec.summary
    assert any("may hold uncommitted files" in d for d in sec.details)
    checks = monitoring.assess(board, snapshot, now=now, families=["worktree_drift"], repos=[])["checks"]
    assert {c["status"] for c in checks if c["family"] == "worktree_drift"} == {"grey"}

    # An orphan is offered for cleanup: never as "(clean)" beside an unread one.
    drift["orphans"] = [{"path": "/x/task-a"}]
    assert "(clean)" not in section(snapshot)[1].summary
    monkeypatch.setattr(fix.state, "load", lambda: snapshot)
    assert fix.fix_drift() == 0
    assert "do not remove" in capsys.readouterr().out
