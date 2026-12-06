"""heart/checks/mind_checkout_lag.py — a shared Mind checkout held back by a stale edit.

On 2026-12-06 the shared PyAutoMind checkout sat 16 commits behind origin/main,
held back by an uncommitted ``active.md`` edit whose change was already on main.
Nothing reported it: ``repo_state`` saw "behind" and ``worktree_drift`` saw a
dirty canonical checkout, but neither said that the dirt was *already pushed* —
the one fact that tells you the edit is safe to drop and the checkout is lagging
rather than holding real work. The shift watcher read the old working tree and
missed a pushed brief (shift-reliability epic, phase 2).

This check names that state: each modified tracked file in the Mind checkout
whose working-tree change is already on ``origin/main``, plus how many commits
the checkout is behind.

  identical   the working-tree file equals origin/main's version byte for byte
  contained   a three-way merge of the edit (HEAD → working tree) into
              origin/main's version is clean and changes nothing

**Report-only and read-only.** It never fetches, stashes, resets or checks out:
the shared checkout may be in use by another session. It reads the
``origin/main`` ref that ``repo_state`` fetched earlier in the same tick
(``heart/tick.sh`` runs ``repo_state`` before ``worktree_drift``). It never
changes a verdict colour; ``worktree_drift`` carries the finding as a detail
line. Any git failure degrades to "nothing to report".
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_REF = "origin/main"


def _git(repo: Path, *args: str, text: bool = True) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            # --no-optional-locks: `git status` must not refresh the shared
            # checkout's index or take index.lock while another session works.
            ["git", "--no-optional-locks", "-C", str(repo), *args],
            capture_output=True, text=text, timeout=10,
        )
    except Exception:
        return None


def _modified_files(repo: Path) -> list[str]:
    """Tracked files modified in the index or the working tree (untracked ignored)."""
    res = _git(repo, "status", "--porcelain", "--untracked-files=no", "-z")
    if res is None or res.returncode != 0:
        return []
    files = []
    entries = res.stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            i += 1  # -z puts the rename source in the next field
        if "M" in status:
            files.append(path)
    return files


def _merge_is_noop(base: bytes, upstream: bytes, local: bytes) -> bool:
    """True when merging the local edit (base→local) into upstream changes nothing.

    A three-way ``git merge-file`` in a private temp dir — never in the shared
    checkout. Exit 0 means no conflicts; an output equal to ``upstream`` means
    every hunk of the edit is already there, in place."""
    with tempfile.TemporaryDirectory(prefix="heart-mind-lag-") as tmp:
        paths = []
        for name, data in (("upstream", upstream), ("base", base), ("local", local)):
            f = Path(tmp) / name
            f.write_bytes(data)
            paths.append(str(f))
        try:
            res = subprocess.run(["git", "merge-file", "-p", "--quiet", *paths],
                                 capture_output=True, timeout=10)
        except Exception:
            return False
    return res.returncode == 0 and res.stdout == upstream


def _match(repo: Path, path: str, ref: str) -> str | None:
    """``identical`` / ``contained`` when the edit to ``path`` is already on ``ref``.

    ``contained`` is a three-way merge, so position counts: a local change to a
    value that merely appears elsewhere in ``ref``'s file conflicts or adds
    content, and is not reported (review of PyAutoHeart#395)."""
    remote = _git(repo, "show", f"{ref}:{path}", text=False)
    base = _git(repo, "show", f"HEAD:{path}", text=False)
    if remote is None or remote.returncode != 0 or base is None or base.returncode != 0:
        return None
    try:
        local = (repo / path).read_bytes()
    except OSError:
        return None
    if local == remote.stdout:
        return "identical"
    if local != base.stdout and _merge_is_noop(base.stdout, remote.stdout, local):
        return "contained"
    return None


def scan(mind_repo: Path, ref: str = DEFAULT_REF) -> dict[str, Any] | None:
    """The stale-dirty files of ``mind_repo`` against ``ref``, or None when none.

    Returns ``{"repo", "path", "ref", "behind", "stale_files": [{"file", "match"}]}``.
    """
    mind_repo = Path(mind_repo)
    if not (mind_repo / ".git").exists():
        return None
    if (res := _git(mind_repo, "rev-parse", "--verify", "--quiet", ref)) is None or res.returncode != 0:
        return None
    files = _modified_files(mind_repo)
    if not files:
        return None
    stale = [
        {"file": f, "match": m}
        for f in files
        if (m := _match(mind_repo, f, ref)) is not None
    ]
    if not stale:
        return None
    behind_res = _git(mind_repo, "rev-list", "--count", f"HEAD..{ref}")
    try:
        behind = int(behind_res.stdout.strip()) if behind_res and behind_res.returncode == 0 else None
    except ValueError:
        behind = None
    return {
        "repo": mind_repo.name,
        "path": str(mind_repo),
        "ref": ref,
        "behind": behind,
        "stale_files": stale,
    }


def describe(result: dict[str, Any] | None) -> list[str]:
    """One human line per stale file; empty when there is nothing to report."""
    if not result:
        return []
    behind = result.get("behind")
    lag = f"{behind} commit(s) behind" if behind is not None else "commits behind unknown"
    return [
        f"shared Mind checkout dirty with a change already on {result.get('ref', DEFAULT_REF)}: "
        f"{s['file']} ({s['match']}; {lag})"
        for s in result.get("stale_files", [])
    ]
