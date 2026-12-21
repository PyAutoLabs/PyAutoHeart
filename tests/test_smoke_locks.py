"""Two smoke runs that share an environment or a workspace checkout.

The environment cache (``<state>/smoke-envs``) is shared by every session on
a machine, and an unclaimed workspace in a task root is a symlink to the
shared checkout. These tests run two ``heart.smoke`` mains at once, in
threads (``flock`` locks belong to each open file, so two threads conflict
just as two processes do), and check that neither run pulls the environment
or ``output/`` out from under the other.
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from heart import smoke

#: How long the second run is given to (wrongly) finish while the first is
#: still going. On the fixed code it is blocked for all of this time.
SECOND_RUN_GRACE = 2.0

# Synthetic fixture names, as in test_smoke.py (tenant firewall).
SPEC = smoke.WorkspaceSpec("demo", "demo_workspace", ("LibraryB",))


def make_tree(tmp_path: Path) -> Path:
    root = tmp_path / "organism"
    workspace = root / SPEC.directory
    (workspace / ".github" / "scripts").mkdir(parents=True)
    (workspace / ".github" / "scripts" / "smoke_install.sh").write_text(
        "#!/usr/bin/env bash\nset -e\n"
    )
    (workspace / ".github" / "scripts" / "run_smoke.py").write_text("")
    for repo in SPEC.chain:
        (root / repo).mkdir(parents=True)
        (root / repo / "pyproject.toml").write_text(
            f'[project]\nname = "{repo.lower()}"\nversion = "1"\n'
        )
    (root / "PyAutoHands" / "autohands").mkdir(parents=True)
    return root


def fake_builds(monkeypatch) -> list[Path]:
    """Make building an environment cheap: a venv is one empty python file."""
    identity = {"executable": "/fake/python", "version": "3.12.8"}
    builds: list[Path] = []
    monkeypatch.setattr(smoke, "_python_identity", lambda _: identity)
    monkeypatch.setattr(smoke, "WORKSPACES", {SPEC.key: SPEC})

    def fake_run(command, **kwargs):
        if "venv" in [str(part) for part in command]:
            environment = Path(command[-1])
            python = smoke._environment_python(environment)
            python.parent.mkdir(parents=True)
            python.write_text("")
            builds.append(environment)
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    monkeypatch.setattr(smoke, "_run", fake_run)
    monkeypatch.setattr(smoke, "_install_environment", lambda *_: None)
    monkeypatch.setattr(smoke, "_preflight", lambda *_: None)
    return builds


def run_main(argv: list[str], results: dict, name: str) -> threading.Thread:
    def target():
        results[name] = smoke.main(argv)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_rebuild_waits_until_the_run_using_the_environment_finishes(
    tmp_path, monkeypatch
):
    root = make_tree(tmp_path)
    state = tmp_path / "state"
    builds = fake_builds(monkeypatch)
    common = ["demo", "--root", str(root), "--state-dir", str(state)]
    assert smoke.main([*common, "--prepare-only"]) == 0
    assert len(builds) == 1

    running = threading.Event()
    release = threading.Event()
    seen: dict[str, object] = {}

    def first_run_scripts(environment, *_):
        python = smoke._environment_python(environment)
        seen["before"] = python.stat().st_ino
        running.set()
        assert release.wait(30)
        # Everything the first run's scripts import must still be the
        # environment it started with.
        seen["after"] = python.stat().st_ino if python.exists() else None
        return 0

    monkeypatch.setattr(smoke, "run_workspace", first_run_scripts)
    results: dict[str, int] = {}
    first = run_main(common, results, "first")
    assert running.wait(30)

    second = run_main([*common, "--rebuild", "--prepare-only"], results, "second")
    second.join(SECOND_RUN_GRACE)
    seen["second_waited"] = second.is_alive()
    release.set()
    first.join(30)
    second.join(30)

    assert results == {"first": 0, "second": 0}
    assert seen["after"] == seen["before"], "environment replaced under a running run"
    assert seen["second_waited"]
    assert len(builds) == 2  # the rebuild still happened, after the run


def git(workspace: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=workspace, check=True, capture_output=True, text=True
    ).stdout


def test_full_run_does_not_wipe_output_while_a_targeted_run_is_running(
    tmp_path, monkeypatch
):
    root = make_tree(tmp_path)
    state = tmp_path / "state"
    fake_builds(monkeypatch)
    workspace = root / SPEC.directory
    git(workspace, "init")
    (workspace / "output").mkdir()
    script_list = tmp_path / "scripts.txt"
    script_list.write_text("scripts/first.py\n")
    generated = workspace / "output" / "first_result.json"

    running = threading.Event()
    release = threading.Event()
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def fake_subprocess_run(command, *args, **kwargs):
        if str(command[0]) == "git":
            return real_run(command, *args, **kwargs)
        if "--list" in command:  # the targeted run's PyAutoHands runner
            generated.write_text("{}")
            running.set()
            assert release.wait(30)
            # A later script of this targeted run reads the earlier result.
            seen["result_survived"] = generated.exists()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(smoke.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(smoke, "selection_mismatch", lambda *_: None)
    common = ["demo", "--root", str(root), "--state-dir", str(state)]
    results: dict[str, int] = {}
    targeted = run_main(
        [*common, "--script-list", str(script_list)], results, "targeted"
    )
    assert running.wait(30)

    full = run_main(common, results, "full")
    full.join(SECOND_RUN_GRACE)
    seen["full_waited"] = full.is_alive()
    release.set()
    targeted.join(30)
    full.join(30)

    assert results == {"targeted": 0, "full": 0}
    assert seen["result_survived"], "full run wiped output/ under a targeted run"
    assert seen["full_waited"]
    assert not generated.exists()  # the full run still wiped, afterwards
