"""Workspace selection, parallel runs and the targeted mode of heart/smoke.py
(PyAutoHeart#352).

A shift worker runs a targeted smoke (only the curated scripts that touch the
change); the close-out runs every affected workspace, ``--jobs N`` at a time,
before an unattended merge. Fixture repo names are synthetic (LibraryA,
LibraryB) for the tenant-firewall reason given in test_smoke.py; the one test
against the real policy file reads library names out of the config rather
than spelling them.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from heart import smoke


# --------------------------------------------------------------------------
# --affected-by: chain-based workspace selection
# --------------------------------------------------------------------------


def test_affected_by_the_real_chain_table():
    workspaces = smoke.WORKSPACES
    # The galaxy library is the last link of the autogalaxy chain; the fit
    # library the last link of the autofit chain. Read, not spelled.
    galaxy = workspaces["autogalaxy"].chain[-1]
    fit = workspaces["autofit"].chain[-1]

    selected, unmatched = smoke.affected_workspaces([galaxy])
    assert unmatched == []
    for skipped in ("autofit", "autocti", "autocti_test"):
        assert skipped not in selected
    assert {"autogalaxy", "autolens", "autolens_test"} <= set(selected)

    selected, _ = smoke.affected_workspaces([fit])
    assert selected == list(workspaces)


def test_affected_by_reports_names_that_select_nothing():
    workspaces = {
        "a": smoke.WorkspaceSpec("a", "a_workspace", ("LibraryA",)),
        "b": smoke.WorkspaceSpec("b", "b_workspace", ("LibraryA", "LibraryB")),
    }
    selected, unmatched = smoke.affected_workspaces(
        ["LibraryB", "SomeOrgan", "a_workspace"], workspaces
    )
    # a_workspace is selected by its own directory name, b by its chain.
    assert selected == ["a", "b"]
    assert unmatched == ["SomeOrgan"]


def test_affected_by_cli_selects_only_affected_workspaces(tmp_path, monkeypatch):
    workspaces = {
        "a": smoke.WorkspaceSpec("a", "a_workspace", ("LibraryA",)),
        "b": smoke.WorkspaceSpec("b", "b_workspace", ("LibraryA", "LibraryB")),
    }
    for spec in workspaces.values():
        (tmp_path / spec.directory).mkdir()
    monkeypatch.setattr(smoke, "WORKSPACES", workspaces)
    prepared = []
    monkeypatch.setattr(
        smoke,
        "environment_in_use",
        lambda root, state, spec, **_: contextlib.nullcontext(
            prepared.append(spec.key) or (tmp_path, False)
        ),
    )
    code = smoke.main(
        ["--affected-by", "LibraryB", "--prepare-only",
         "--root", str(tmp_path), "--state-dir", str(tmp_path / "state")]
    )
    assert code == 0
    assert prepared == ["b"]


# --------------------------------------------------------------------------
# --jobs N: concurrent workspaces, same verdict and result files as serial
# --------------------------------------------------------------------------

RUN_SMOKE = textwrap.dedent(
    """
    import json, os, pathlib, sys
    ws = pathlib.Path(__file__).resolve().parents[2]
    out = ws / "test-results"
    out.mkdir(exist_ok=True)
    fail = (ws / "FAIL").exists()
    caps = {k: os.environ.get(k) for k in
            ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
             "NUMBA_NUM_THREADS", "XLA_FLAGS")}
    (out / "result.json").write_text(json.dumps({"workspace": ws.name, "failed": fail}))
    (out / "env.json").write_text(json.dumps(caps))
    print("ran", ws.name)
    sys.exit(1 if fail else 0)
    """
)

# The parallel path starts one `heart.smoke` process per workspace, so pytest's
# monkeypatching cannot reach it. This child re-creates the same fake world —
# the workspace table and a no-op environment build — then runs the real main.
FAKE_CHILD = textwrap.dedent(
    """
    import contextlib, json, os, pathlib, sys
    from heart import smoke
    table = json.loads(os.environ["FAKE_SMOKE_TABLE"])
    smoke.WORKSPACES = {k: smoke.WorkspaceSpec(k, v["directory"], tuple(v["chain"]))
                        for k, v in table.items()}
    environment = pathlib.Path(os.environ["FAKE_SMOKE_ENV"])
    smoke.environment_in_use = lambda *a, **k: contextlib.nullcontext((environment, False))
    sys.exit(smoke.main(sys.argv[1:]))
    """
)


def make_world(tmp_path: Path, failing: set[str] = frozenset()):
    root = tmp_path / "organism"
    workspaces = {}
    for key, chain in {
        "one": ("LibraryA",),
        "two": ("LibraryA", "LibraryB"),
        "three": ("LibraryA", "LibraryB"),
    }.items():
        spec = smoke.WorkspaceSpec(key, f"{key}_workspace", chain)
        workspaces[key] = spec
        scripts = root / spec.directory / ".github" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "run_smoke.py").write_text(RUN_SMOKE)
        if key in failing:
            (root / spec.directory / "FAIL").write_text("")
    for repo in ("LibraryA", "LibraryB"):
        (root / repo).mkdir()
    (root / "PyAutoHands" / "autohands").mkdir(parents=True)
    environment = tmp_path / "environment"
    python = smoke._environment_python(environment)
    python.parent.mkdir(parents=True)
    # The base interpreter, not a venv's: a venv may pin thread variables at
    # startup (a site .pth), which would mask the caps under test.
    python.symlink_to(getattr(sys, "_base_executable", sys.executable))
    return root, workspaces, environment


def results(root: Path, workspaces) -> dict[str, dict]:
    return {
        key: json.loads(
            (root / spec.directory / "test-results" / "result.json").read_text()
        )
        for key, spec in workspaces.items()
    }


def run_both(tmp_path, monkeypatch, failing=frozenset()):
    """Serial in-process, then --jobs 3 through real child processes."""
    root, workspaces, environment = make_world(tmp_path, set(failing))
    monkeypatch.setattr(smoke, "WORKSPACES", workspaces)
    monkeypatch.setattr(
        smoke,
        "environment_in_use",
        lambda *a, **k: contextlib.nullcontext((environment, False)),
    )
    common = ["--root", str(root), "--state-dir", str(tmp_path / "state")]

    serial_code = smoke.main(common)
    serial = results(root, workspaces)
    for spec in workspaces.values():
        (root / spec.directory / "test-results" / "result.json").unlink()

    child = tmp_path / "fake_child.py"
    child.write_text(FAKE_CHILD)
    monkeypatch.setenv(
        "FAKE_SMOKE_TABLE",
        json.dumps({k: {"directory": s.directory, "chain": list(s.chain)}
                    for k, s in workspaces.items()}),
    )
    monkeypatch.setenv("FAKE_SMOKE_ENV", str(environment))
    real = smoke._child_command
    monkeypatch.setattr(
        smoke,
        "_child_command",
        lambda *a: [sys.executable, str(child), *real(*a)[3:]],
    )
    parallel_code = smoke.main([*common, "--jobs", "3"])
    parallel = results(root, workspaces)
    return root, workspaces, serial_code, serial, parallel_code, parallel


def test_jobs_gives_the_same_verdict_and_result_files_as_serial(
    tmp_path, monkeypatch, capsys
):
    root, workspaces, serial_code, serial, parallel_code, parallel = run_both(
        tmp_path, monkeypatch
    )
    assert serial_code == parallel_code == 0
    assert serial == parallel
    assert set(parallel) == {"one", "two", "three"}
    out = capsys.readouterr().out
    assert "3/3 workspaces passed" in out
    # Each workspace's output went to its own log, not interleaved stdout.
    for key in workspaces:
        (log,) = (tmp_path / "state" / "smoke-runtime" / key).glob("runs/*/smoke.log")
        assert f"ran {key}_workspace" in log.read_text()


def test_one_failing_workspace_fails_the_parallel_run(tmp_path, monkeypatch, capsys):
    _, _, serial_code, serial, parallel_code, parallel = run_both(
        tmp_path, monkeypatch, failing={"two"}
    )
    assert serial_code == parallel_code == 1
    assert serial == parallel
    assert [k for k, r in parallel.items() if r["failed"]] == ["two"]
    out = capsys.readouterr().out
    assert "2/3 workspaces passed" in out
    assert "--- two: last lines of" in out


def test_parallel_children_get_thread_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(smoke.os, "cpu_count", lambda: 12)
    monkeypatch.setenv("XLA_FLAGS", "--xla_dump_to=/x intra_op_parallelism_threads=64")
    root, workspaces, *_ = run_both(tmp_path, monkeypatch)
    for spec in workspaces.values():
        caps = json.loads(
            (root / spec.directory / "test-results" / "env.json").read_text()
        )
        for name in smoke.THREAD_CAP_VARIABLES:
            assert caps[name] == "4", name
        flags = caps["XLA_FLAGS"].split()
        assert "intra_op_parallelism_threads=4" in flags
        assert "intra_op_parallelism_threads=64" not in flags
        assert "--xla_dump_to=/x" in flags


def test_thread_caps_keep_jobs_times_threads_within_cores():
    for jobs, cores in [(1, 8), (3, 8), (3, 12), (4, 2), (16, 16)]:
        caps = smoke.thread_caps(jobs, cpu_count=cores)
        threads = int(caps["OMP_NUM_THREADS"])
        assert threads >= 1
        assert jobs * threads <= max(cores, jobs)
    assert "--xla_cpu_multi_thread_eigen=false" in smoke.thread_caps(8, 8)["XLA_FLAGS"]


# --------------------------------------------------------------------------
# --targeted: curated scripts that reference the changed code
# --------------------------------------------------------------------------

LIBRARY_MODULE = textwrap.dedent(
    """
    def alpha_profile():
        return 1


    def beta_profile():
        return 2


    class GammaModel:
        def fit(self):
            return 3
    """
)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def targeted_world(tmp_path: Path):
    root = tmp_path / "organism"
    library = root / "LibraryA"
    module = library / "librarya" / "sub" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text(LIBRARY_MODULE)
    git(library, "init", "-b", "main")
    git(library, "add", ".")
    git(library, "commit", "-m", "base")
    git(library, "checkout", "-b", "feature")
    # Touch alpha_profile only.
    module.write_text(LIBRARY_MODULE.replace("return 1", "return 10"))
    git(library, "commit", "-am", "change alpha")

    workspaces = {
        "own": smoke.WorkspaceSpec("own", "own_workspace", ("LibraryA",)),
        "other": smoke.WorkspaceSpec("other", "other_workspace", ("LibraryB",)),
    }
    scripts = {
        "uses_alpha.py": "import librarya as la\nla.sub.mod.alpha_profile()\n",
        "uses_beta.py": "import librarya as la\nla.sub.mod.beta_profile()\n",
        "imports_module.py": "from librarya.sub.mod import beta_profile\n",
        "unrelated.py": "import librarya\nprint('alpha_profiles')\n",
        "skipped.py": "alpha_profile()\n",
    }
    for spec in workspaces.values():
        folder = root / spec.directory / "scripts"
        folder.mkdir(parents=True)
        for name, body in scripts.items():
            (folder / name).write_text(body)
        (root / spec.directory / "smoke_tests.txt").write_text(
            "# curated\nunrelated.py\nuses_beta.py\nuses_alpha.py\n"
            "imports_module.py\n# skipped.py\n"
        )
    (root / "LibraryB").mkdir()
    return root, workspaces, module


def test_targeted_selects_scripts_by_import_path_and_touched_names(tmp_path):
    root, workspaces, module = targeted_world(tmp_path)
    changes = smoke.summarise_changes(
        root, [module], base="main", workspaces=workspaces,
        import_names={"LibraryA": "librarya"},
    )
    assert changes.repos == ["LibraryA"]
    # alpha_profile was touched; beta_profile and GammaModel were not.
    assert changes.tokens == {"librarya.sub.mod", "alpha_profile"}

    keys, _ = smoke.affected_workspaces(changes.repos, workspaces)
    assert keys == ["own"]
    selection, reason = smoke.targeted_selection(root, changes, keys, workspaces)
    # List order kept; commented-out entries never run; `alpha_profiles` is a
    # different word, so `unrelated.py` does not match.
    assert selection == {"own": ["uses_alpha.py", "imports_module.py"]}
    assert "referencing" in reason


def test_targeted_falls_back_to_the_cheapest_own_script(tmp_path):
    root, workspaces, _ = targeted_world(tmp_path)
    timings = root / "own_workspace" / "test-results" / "smoke_timings.json"
    timings.parent.mkdir()
    timings.write_text(json.dumps({"entries": [
        {"entry": "scripts/unrelated.py", "kind": "script", "status": "passed", "seconds": 9.0},
        {"entry": "scripts/uses_beta.py", "kind": "script", "status": "passed", "seconds": 2.5},
        {"entry": "scripts/uses_alpha.py", "kind": "script", "status": "failed", "seconds": 0.1},
    ]}))
    changes = smoke.ChangeSummary(["LibraryA"], {"nothing_mentions_this"}, set())
    selection, reason = smoke.targeted_selection(root, changes, ["own"], workspaces)
    assert selection == {"own": ["uses_beta.py"]}
    assert "import check" in reason


def test_a_changed_workspace_script_selects_itself(tmp_path):
    root, workspaces, _ = targeted_world(tmp_path)
    changes = smoke.summarise_changes(
        root, [root / "other_workspace" / "scripts" / "unrelated.py"],
        workspaces=workspaces, import_names={"LibraryA": "librarya"},
    )
    assert changes.repos == ["other_workspace"]
    keys, _ = smoke.affected_workspaces(changes.repos, workspaces)
    selection, _ = smoke.targeted_selection(root, changes, keys, workspaces)
    assert selection == {"other": ["unrelated.py"]}


# Stands in for PyAutoHands' run_python.py: same arguments, same report shape,
# but it records the listed scripts instead of running them. ``FAKE_HANDS``
# makes it misbehave; ``FAKE_HANDS_OVERLAP`` holds it until that many runs have
# started, so every list is written before any list is read.
FAKE_HANDS = textwrap.dedent(
    """
    import argparse, json, os, pathlib, time
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("directory")
    parser.add_argument("--list")
    parser.add_argument("--report-dir")
    args = parser.parse_args()
    gate = pathlib.Path(__file__).parent / "started"
    gate.mkdir(exist_ok=True)
    (gate / str(os.getpid())).touch()
    deadline = time.monotonic() + 30
    while len(list(gate.iterdir())) < int(os.environ.get("FAKE_HANDS_OVERLAP", 1)):
        assert time.monotonic() < deadline, "the other run never started"
        time.sleep(0.01)
    entries = pathlib.Path(args.list).read_text().split()
    mode = os.environ.get("FAKE_HANDS", "")
    status = {e: "passed" for e in entries}
    if mode == "fewer":
        status.pop(entries[-1])
    elif mode == "other":
        status.pop(entries[-1])
        status["uses_beta.py"] = "passed"
    elif mode == "extra":
        status["uses_beta.py"] = "passed"
    elif mode == "skipped":
        status[entries[-1]] = "skipped"
    if mode != "no-report":
        report = pathlib.Path(args.report_dir)
        report.mkdir(parents=True, exist_ok=True)
        (report / f"{args.project}__{args.directory}__script.json").write_text(json.dumps(
            {"results": [{"file": str(pathlib.Path.cwd() / args.directory / e), "status": s}
                         for e, s in status.items()]}))
    print("fake hands ran", *status)
    """
)


def targeted_run_world(tmp_path: Path, monkeypatch):
    """``targeted_world`` with the fake Hands runner, run by real processes."""
    root, workspaces, module = targeted_world(tmp_path)
    monkeypatch.setattr(smoke, "WORKSPACES", workspaces)
    monkeypatch.setattr(smoke, "IMPORT_NAMES", {"LibraryA": "librarya"})
    environment = tmp_path / "environment"
    (environment / "bin").mkdir(parents=True)
    (environment / "bin" / "python").symlink_to(sys.executable)
    monkeypatch.setattr(
        smoke,
        "environment_in_use",
        lambda *a, **k: contextlib.nullcontext((environment, False)),
    )
    hands = root / "PyAutoHands" / "autohands"
    hands.mkdir(parents=True)
    (hands / "run_python.py").write_text(FAKE_HANDS)

    # --jobs children are separate processes: give them the same fake world.
    child = tmp_path / "fake_child.py"
    child.write_text(FAKE_CHILD)
    monkeypatch.setenv(
        "FAKE_SMOKE_TABLE",
        json.dumps({k: {"directory": s.directory, "chain": list(s.chain)}
                    for k, s in workspaces.items()}),
    )
    monkeypatch.setenv("FAKE_SMOKE_ENV", str(environment))
    real = smoke._child_command
    monkeypatch.setattr(
        smoke, "_child_command",
        lambda *a: [sys.executable, str(child), *real(*a)[3:]],
    )
    common = ["--targeted", "--base", "main", "--root", str(root),
              "--state-dir", str(tmp_path / "state"), "--changed-files"]
    return root, module, common


def reported(run_dir: Path) -> list[str]:
    (report,) = (run_dir / "report").glob("*__script.json")
    return [Path(r["file"]).name for r in json.loads(report.read_text())["results"]]


def test_targeted_cli_runs_the_filtered_list_through_hands(tmp_path, monkeypatch):
    root, module, common = targeted_run_world(tmp_path, monkeypatch)
    calls = []
    real = subprocess.run
    monkeypatch.setattr(
        smoke.subprocess, "run",
        lambda command, **kwargs: calls.append((command, kwargs))
        or real(command, **kwargs),
    )
    assert smoke.main([*common, str(module)]) == 0
    command, kwargs = calls[-1]
    (run_dir,) = (tmp_path / "state" / "smoke-runtime" / "own" / "runs").iterdir()
    list_file = run_dir / "targeted_smoke_tests.txt"
    assert list_file.read_text().split() == ["uses_alpha.py", "imports_module.py"]
    assert reported(run_dir) == ["uses_alpha.py", "imports_module.py"]
    assert command[1].endswith(os.path.join("PyAutoHands", "autohands", "run_python.py"))
    assert command[2:] == [
        "own_workspace", "scripts", "--list", str(list_file),
        "--report-dir", str(run_dir / "report"),
    ]
    assert kwargs["cwd"] == root / "own_workspace"


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_overlapping_targeted_runs_keep_their_own_selection(tmp_path, monkeypatch, jobs):
    """PyAutoHeart#402: the second run used to overwrite the first one's list,
    and the first then passed having run the second one's scripts."""
    root, _, common = targeted_run_world(tmp_path, monkeypatch)
    names = ["uses_beta.py", "unrelated.py"]
    # With --jobs each run also covers the other workspace, so four runners.
    folders = ["own_workspace", "other_workspace"][: int(jobs)]
    monkeypatch.setenv("FAKE_HANDS_OVERLAP", str(len(names) * len(folders)))
    with ThreadPoolExecutor(2) as pool:
        codes = list(pool.map(
            lambda name: smoke.main(
                [*common, *(str(root / f / "scripts" / name) for f in folders),
                 "--jobs", jobs]
            ),
            names,
        ))
    assert codes == [0, 0]
    for key in ("own", "other")[: int(jobs)]:
        runs = list((tmp_path / "state" / "smoke-runtime" / key / "runs").iterdir())
        ran = [reported(run) for run in runs]
        assert sorted(ran) == [["unrelated.py"], ["uses_beta.py"]]
        for run, scripts in zip(runs, ran):
            assert (run / "targeted_smoke_tests.txt").read_text().split() == scripts
            if jobs == "2":
                assert f"fake hands ran {scripts[0]}" in (run / "smoke.log").read_text()


@pytest.mark.parametrize("jobs", ["1", "2"])
@pytest.mark.parametrize(
    "mode, message",
    [
        ("fewer", "selected, did not run: scripts/imports_module.py"),
        ("extra", "ran, not selected: scripts/uses_beta.py"),
        ("other", "ran, not selected: scripts/uses_beta.py"),
        ("skipped", "selected, did not run: scripts/imports_module.py"),
        ("no-report", "what ran is unknown"),
    ],
)
def test_running_other_scripts_than_selected_fails(
    tmp_path, monkeypatch, capfd, mode, message, jobs
):
    root, module, common = targeted_run_world(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_HANDS", mode)
    # A second workspace makes --jobs 2 take the parallel path.
    other = [str(root / "other_workspace" / "scripts" / "unrelated.py")] * (jobs == "2")
    assert smoke.main([*common, str(module), *other, "--jobs", jobs]) == 1
    out = capfd.readouterr().out
    assert "SELECTION MISMATCH" in out
    assert message in out


def test_jobs_parent_checks_the_selection_not_just_the_list_file(
    tmp_path, monkeypatch, capfd
):
    """A list file changed after it was written agrees with what the child ran,
    so only the parent, which holds the selection, can see the difference."""
    root, module, common = targeted_run_world(tmp_path, monkeypatch)
    wrapped = smoke._child_command

    def tampered(args, key, run_dir):
        (run_dir / smoke.SCRIPT_LIST_NAME).write_text("uses_beta.py\n")
        return wrapped(args, key, run_dir)

    monkeypatch.setattr(smoke, "_child_command", tampered)
    other = root / "other_workspace" / "scripts" / "unrelated.py"
    assert smoke.main([*common, str(module), str(other), "--jobs", "2"]) == 1
    assert "ran, not selected: scripts/uses_beta.py" in capfd.readouterr().out


def test_a_repeated_list_entry_is_expected_once(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "report").mkdir()
    (tmp_path / "report" / "ws__scripts__script.json").write_text(json.dumps(
        {"results": [{"file": str(workspace / "scripts" / "a.py"), "status": "failed"}]}
    ))
    spec = smoke.WorkspaceSpec("ws", "ws", ())
    assert smoke.selection_mismatch(tmp_path, workspace, spec, ["a.py", "a.py"]) is None


def test_old_run_folders_are_removed_and_recent_ones_kept(tmp_path):
    old, recent = (smoke.new_run_dir(tmp_path, "own") for _ in range(2))
    assert old != recent
    stamp = time.time() - (smoke.RUN_KEEP_DAYS + 1) * 86400
    os.utime(old, (stamp, stamp))
    new = smoke.new_run_dir(tmp_path, "own")
    assert not old.exists()
    assert recent.is_dir() and new.is_dir()


def test_a_missing_or_empty_script_list_is_refused(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing\n")
    key = next(iter(smoke.WORKSPACES))
    for path in (empty, tmp_path / "absent.txt"):
        with pytest.raises(SystemExit):
            smoke.main([key, "--script-list", str(path),
                        "--state-dir", str(tmp_path / "state")])


def test_targeted_needs_changed_files():
    with pytest.raises(SystemExit):
        smoke.main(["--targeted"])


def test_scripts_dir_is_read_from_config(tmp_path):
    config = tmp_path / "repos.yaml"
    config.write_text(
        "smoke:\n"
        "  import_names: {}\n"
        "  workspaces:\n"
        "    flat: {directory: flat_ws, chain: [LibraryA], scripts_dir: '.'}\n"
        "    usual: {directory: usual_ws, chain: [LibraryA]}\n"
    )
    workspaces, _ = smoke.load_smoke_config(config)
    assert workspaces["flat"].scripts_dir == "."
    assert workspaces["usual"].scripts_dir == "scripts"


def test_cli_help_documents_the_new_flags():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["bash", str(root / "bin" / "pyauto-heart"), "help", "smoke"],
        capture_output=True, text=True,
    )
    for flag in ("--affected-by", "--jobs", "--targeted", "--changed-files"):
        assert flag in result.stdout, flag
