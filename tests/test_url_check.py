"""tests/test_url_check.py — offline forbidden-URL regex guard (moved from PyAutoHands)."""

import datetime
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parent.parent / "heart" / "checks" / "url_check.sh"


def run(directory):
    return subprocess.run(
        ["bash", str(SCRIPT), str(directory)],
        capture_output=True,
        text=True,
    )


def test_clean_directory_passes(tmp_path):
    (tmp_path / "README.rst").write_text(
        "See `Try on Colab "
        "<https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.4.13.6/start_here.ipynb>`_."
    )
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_mybinder_url_fails(tmp_path):
    (tmp_path / "README.rst").write_text(
        "See `Binder <https://mybinder.org/v2/gh/PyAutoLabs/autofit_workspace/main?filepath=foo.ipynb>`_."
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "mybinder.org" in result.stdout


def test_jammy2211_colab_owner_fails(tmp_path):
    (tmp_path / "docs.md").write_text(
        "https://colab.research.google.com/github/Jammy2211/autolens_workspace/blob/2026.4.13.6/start_here.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "Jammy2211" in result.stdout


def test_release_branch_ref_fails(tmp_path):
    (tmp_path / "intro.rst").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/release/start_here.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "/blob/release/" in result.stdout
    assert "use /blob/latest-release/" in result.stdout


def test_unscanned_extensions_ignored(tmp_path):
    (tmp_path / "data.txt").write_text("https://mybinder.org/v2/gh/foo/bar/main")
    result = run(tmp_path)
    assert result.returncode == 0


def test_nested_directories_scanned(tmp_path):
    nested = tmp_path / "docs" / "tutorials"
    nested.mkdir(parents=True)
    (nested / "intro.rst").write_text(
        "https://colab.research.google.com/github/Jammy2211/autofit_workspace/blob/release/foo.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "intro.rst" in result.stdout


def test_missing_directory_errors(tmp_path):
    result = run(tmp_path / "does-not-exist")
    assert result.returncode == 2


def test_ipynb_files_scanned(tmp_path):
    (tmp_path / "demo.ipynb").write_text(
        '{"cells": [{"source": ["[Binder](https://mybinder.org/v2/gh/foo/bar/main)"]}]}'
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "demo.ipynb" in result.stdout


def test_blob_main_colab_url_fails(tmp_path):
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/HowToLens/blob/main/notebooks/chapter_1_introduction/tutorial_1_grids_and_galaxies.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "use /blob/latest-release/" in result.stdout


def test_blob_main_non_notebook_repo_passes(tmp_path):
    # /blob/main/ is only forbidden for the six notebook repos — other repos'
    # Colab links (none exist today) are not the bumper's problem.
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/PyAutoFit/blob/main/example.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_workspace_chapter_colab_url_fails(tmp_path):
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autogalaxy_workspace/blob/2026.7.6.649/notebooks/chapter_1_introduction/tutorial_0_visualization.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert "chapters live in HowToFit/HowToGalaxy/HowToLens" in result.stdout


def test_howto_chapter_colab_url_passes(tmp_path):
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/HowToGalaxy/blob/2026.7.6.649/notebooks/chapter_1_introduction/tutorial_0_visualization.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_workspace_non_chapter_notebook_passes(tmp_path):
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/2026.7.6.649/notebooks/imaging/start_here.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_latest_release_colab_url_passes(tmp_path):
    # Library docs link the workspace's latest-release branch, which the
    # release moves to each new tag (PyAutoHands#350).
    (tmp_path / "README.md").write_text(
        "https://colab.research.google.com/github/PyAutoLabs/autolens_workspace/blob/latest-release/notebooks/multi_galaxy/start_here.ipynb\n"
        "https://colab.research.google.com/github/PyAutoLabs/HowToLens/blob/latest-release/notebooks/chapter_1_introduction/tutorial_0_visualization.ipynb"
    )
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


# --- a file grep could not read is not a clean one ---------------------------
def _unreadable(directory):
    """A link to itself: grep cannot open it (chmod does not stop root)."""
    (directory / "loop.md").symlink_to(directory / "loop.md")


def test_an_unread_file_is_not_a_clean_exit(tmp_path):
    _unreadable(tmp_path)
    result = run(tmp_path)
    assert result.returncode == 3
    assert result.stdout.count("NOT SCANNED:") == 1 and "loop.md" in result.stdout


def test_a_dangling_link_hides_no_url_and_stays_clean(tmp_path):
    (tmp_path / "gone.md").symlink_to(tmp_path / "nowhere.md")
    result = run(tmp_path)
    assert (result.returncode, result.stdout) == (0, "")


def test_a_real_match_still_exits_one_beside_an_unread_file(tmp_path):
    _unreadable(tmp_path)
    (tmp_path / "README.rst").write_text("https://mybinder.org/v2/gh/a/b/main")
    result = run(tmp_path)
    assert result.returncode == 1
    assert "FORBIDDEN:" in result.stdout and "NOT SCANNED:" in result.stdout


def _sweep(tmp_path):
    (tmp_path / "state").mkdir()
    subprocess.run(["bash", "-c", """
source "$1/url_sweep.sh"
URL_CHECK_REPOS=(RepoA RepoB RepoC)
root="$2"
heart_repo_path() { echo "$root/$1"; }
check_url_sweep
""", "sweep", str(SCRIPT.parent), str(tmp_path)], check=True, capture_output=True,
                   env={**os.environ, "HOME": str(tmp_path), "HEART_STATE_DIR": str(tmp_path / "state")})
    return json.loads((tmp_path / "state" / "url_check.json").read_text())


def test_the_sweep_and_the_board_show_unscanned_repos_grey(tmp_path):
    from heart import dashboard, monitoring

    for name in ("RepoA", "RepoB"):
        (tmp_path / name).mkdir()
    _unreadable(tmp_path / "RepoB")                                # RepoC: no checkout
    swept = _sweep(tmp_path)
    clean = {r["repo"]: r["clean"] for r in swept["repos"]}
    assert clean == {"RepoA": True, "RepoB": False, "RepoC": False}
    assert {r["repo"] for r in swept["repos"] if r.get("error")} == {"RepoB", "RepoC"}

    now = datetime.datetime.now(datetime.timezone.utc)
    snapshot = {"ts": now.isoformat(), "repos": {}, "url_check": swept}
    board = dashboard.build_board(snapshot, {"verdict": "green"}, now=now)
    section = next(s for s in board.sections if s.key == "url_check")
    assert section.state == dashboard.UNOBS
    assert "1 repos clean, 2 not scanned" in section.summary
    checks = monitoring.assess(board, snapshot, now=now, families=["url_check"], repos=[])["checks"]
    assert {c["status"] for c in checks if c["family"] == "url_check"} == {"grey"}


def _central_sweep(tmp_path, clone):
    """Run url-check.yml's sweep step on one repo with git and both guards stubbed."""
    steps = yaml.safe_load((SCRIPT.parents[2] / ".github/workflows/url-check.yml").read_text())
    (job,) = steps["jobs"].values()
    named = {s.get("id") or s.get("name"): s for s in job["steps"]}
    checks = tmp_path / "heart" / "heart" / "checks"
    checks.mkdir(parents=True)
    (checks / "url_check.sh").write_text(SCRIPT.read_text())
    (checks / "url_check_live.sh").write_text("exit 0\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "git").write_text(f"#!/usr/bin/env bash\n{clone}\n")
    (tmp_path / "bin" / "git").chmod(0o755)
    out = tmp_path / "out"
    body = tmp_path / "body.md"
    subprocess.run(["bash", "-c", named["sweep"]["run"].replace("/tmp/url_body.md", str(body))],
                   cwd=tmp_path, check=True, capture_output=True,
                   env={**os.environ, "REPOS": "RepoA", "GITHUB_OUTPUT": str(out),
                        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    return out.read_text().strip(), body.read_text(), named


@pytest.mark.parametrize("clone", [
    "exit 128", 'mkdir -p "${@: -1}/.git"; exit 128'])     # no tree; a failed checkout
def test_the_central_sweep_does_not_call_a_failed_clone_clean(tmp_path, clone):
    status, body, steps = _central_sweep(tmp_path, clone)
    assert status == "status=unread" and "clone failed" in body and "clean" not in body
    assert steps["Open or update the [url-check] issue"]["if"].endswith("== 'red'")
    assert steps["Close the [url-check] issue when clean"]["if"].endswith("== 'green'")


def test_the_central_sweep_is_still_green_on_a_clean_clone(tmp_path):
    assert _central_sweep(tmp_path, 'mkdir -p "${@: -1}"')[0] == "status=green"


def test_the_central_sweep_does_not_call_an_unscanned_file_clean(tmp_path):
    status, body, _ = _central_sweep(
        tmp_path, 'mkdir -p "${@: -1}"; ln -s loop.md "${@: -1}/loop.md"')
    assert status == "status=unread" and "NOT SCANNED" in body
