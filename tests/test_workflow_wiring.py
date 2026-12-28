"""tests/test_workflow_wiring.py — the validation-channel split stays wired.

One workflow file per meaning (PyAutoHeart#121): workspace-validation.yml is a
workflow_call-only body; workspace-smoke.yml (the continuous channel Heart's
test_run leg reads) and release-integrate.yml (the Stage 3 rehearsal channel
Brain dispatches) are the only entries. These tests parse the YAML so a trigger
or mode drifting back onto the body — recreating the one-channel ambiguity —
fails loudly.

PyYAML parses the bare `on:` key as boolean True, hence the `data[True]` reads.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from heart.checks.test_run import VALIDATION_WORKFLOW

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _triggers(data):
    return data.get("on", data.get(True))


def test_body_is_workflow_call_only():
    triggers = _triggers(_load("workspace-validation.yml"))
    assert set(triggers) == {"workflow_call"}


def test_smoke_entry_owns_the_schedule_and_calls_body_in_smoke_mode():
    data = _load("workspace-smoke.yml")
    triggers = _triggers(data)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    # A `gate` job decides whether the nightly sweep runs (PyAutoHeart#354,
    # tested in test_smoke_sha_gate.py); the sweep itself is the one job
    # calling the body.
    assert set(data["jobs"]) == {"gate", "smoke"}
    job = data["jobs"]["smoke"]
    assert job["uses"].endswith("workspace-validation.yml")
    assert job["with"]["mode"] == "smoke"


def test_pinned_entry_is_dispatch_only_and_calls_body_in_smoke_mode():
    """Bisect runs at pinned SHAs get their own run history (PyAutoHeart#354)
    so they can never become the smoke channel's latest run."""
    data = _load("workspace-smoke-pinned.yml")
    assert set(_triggers(data)) == {"workflow_dispatch"}
    job = data["jobs"]["smoke"]
    assert job["uses"].endswith("workspace-validation.yml")
    assert job["with"]["mode"] == "smoke"
    assert VALIDATION_WORKFLOW != "workspace-smoke-pinned.yml"


def test_release_entry_has_no_mode_input_and_calls_body_in_release_mode():
    data = _load("release-integrate.yml")
    triggers = _triggers(data)
    assert set(triggers) == {"workflow_dispatch", "workflow_call"}
    for trig in triggers.values():
        inputs = (trig or {}).get("inputs", {})
        assert "mode" not in inputs  # the channel IS the mode
        assert set(inputs) == {"testpypi_version", "commit_shas"}
    (job,) = data["jobs"].values()
    assert job["uses"].endswith("workspace-validation.yml")
    assert job["with"]["mode"] == "release"


def test_test_run_reads_an_existing_entry_workflow():
    assert (WORKFLOWS / VALIDATION_WORKFLOW).is_file()
    # ...and specifically the smoke channel, never the body or release entry.
    assert VALIDATION_WORKFLOW == "workspace-smoke.yml"


def test_smoke_reusable_skip_gates_are_wired_fail_closed():
    """Both skip gates must stay fail-closed: the matrix job runs unless the
    changes job explicitly said 'true' (docs-only, PyAutoHeart#126; the
    relevance gate, PyAutoHeart#219). `!= 'true'` and not `== 'false'` is the
    whole property — an output the changes job never managed to write is an
    empty string, which runs the matrix."""
    data = _load("smoke-tests.yml")
    jobs = data["jobs"]
    assert "changes" in jobs
    smoke = jobs["smoke"]
    assert smoke["needs"] == "changes"
    assert smoke["if"] == (
        "needs.changes.outputs.docs_only != 'true'"
        " && needs.changes.outputs.no_smoke_relevant_changes != 'true'"
    )


def test_smoke_reusable_publishes_both_skip_reasons_as_outputs():
    """A reason the `changes` job computes but does not export is a reason the
    `smoke` job's `if:` reads as the empty string — i.e. silently ungated."""
    changes = _load("smoke-tests.yml")["jobs"]["changes"]
    assert changes["outputs"] == {
        "docs_only": "${{ steps.diff.outputs.docs_only }}",
        "no_smoke_relevant_changes":
            "${{ steps.diff.outputs.no_smoke_relevant_changes }}",
        "matrix": "${{ steps.matrix.outputs.matrix }}",
    }


def _step(job, name_fragment):
    for step in job["steps"]:
        if name_fragment in step.get("name", ""):
            return step
    raise AssertionError(f"no step named like {name_fragment!r}")


def test_smoke_reusable_uploads_the_timing_dataset():
    """The per-script timing dataset leaves the job as an artifact.

    PyAutoHands#264: the runner writes smoke_timings.json into its report dir,
    but a report dir dies with the runner unless something uploads it. The
    artifact name carries the matrix python version, and the shard if the
    workspace splits its list, so that no two legs collide.
    """
    smoke = _load("smoke-tests.yml")["jobs"]["smoke"]
    step = _step(smoke, "Upload the smoke report dir")

    assert step["uses"].startswith("actions/upload-artifact@v4")
    assert step["with"]["name"] == (
        "smoke-timings-${{ matrix.python-version }}${{ env.SHARD_SUFFIX }}")
    assert "test-results/" in step["with"]["path"]
    assert "smoke_timings.json" in step["with"]["path"]


def test_smoke_timings_upload_cannot_fail_the_gate():
    """A run with no timings is not a red PR.

    Both guards matter: `always()` so a failing script still yields its
    timings, and `if-no-files-found: ignore` so a pre-report crash (or a
    workspace whose runner wrote nothing) does not turn a missing dataset into
    a failed job.
    """
    smoke = _load("smoke-tests.yml")["jobs"]["smoke"]
    step = _step(smoke, "Upload the smoke report dir")

    assert step["if"] == "always()"
    assert step["with"]["if-no-files-found"] == "ignore"


def test_smoke_timings_upload_runs_before_the_slack_notifier():
    """Ordering is the reason the artifact survives a failing run.

    The Slack step is the job's terminal `failure()` hook; the upload has to
    sit ahead of it so the timings for the run that just failed are collected
    rather than skipped.
    """
    names = [s.get("name", "") for s in _load("smoke-tests.yml")["jobs"]["smoke"]["steps"]]
    upload = next(i for i, n in enumerate(names) if "Upload the smoke report dir" in n)
    slack = next(i for i, n in enumerate(names) if "Slack notify" in n)
    assert upload < slack


# --- the weekly sweep's timings need a name too (PyAutoHeart, follow-on to #167) ---
#
# smoke-tests.yml is the PR gate. The WEEKLY sweep runs through
# workspace-validation.yml, which had no named timing upload at all — its
# smoke_timings.json survived only inside the per-leg `results-*` zips, under no
# name a consumer could glob for. These tests pin the fix in both directions:
# the timings are published as `smoke-timings-*`, and they stay OUT of the
# `results-*` namespace the aggregate consumer reads.

TIMING_LEGS = (("run_scripts", "scripts"), ("run_notebooks", "notebooks"))


def _timing_step(job_name):
    jobs = _load("workspace-validation.yml")["jobs"]
    return _step(jobs[job_name], "Upload the per-script timings")


def test_validation_body_publishes_the_timing_dataset():
    """Both weekly legs upload smoke_timings.json under a `smoke-timings-*` name."""
    for job_name, _leg in TIMING_LEGS:
        step = _timing_step(job_name)
        assert step["uses"].startswith("actions/upload-artifact@v4")
        assert step["with"]["name"].startswith("smoke-timings-")
        assert "smoke_timings.json" in step["with"]["path"]


def test_validation_timing_artifact_names_carry_the_leg():
    """A fixed name is safe on the PR gate and fatal here.

    The gate has one leg per python version; this body runs ~50 legs in one
    weekly run, so the name has to carry the (project, directory) pair the
    script matrix keeps unique — exactly as the sibling `results-*` upload does.
    """
    suffix = {
        # An ordered entry's directory is "." (PyAutoHands#317), so the scripts
        # leg names it `ordered`; per-directory shards keep their directory.
        "scripts": "${{ matrix.project.script_list && 'ordered' || matrix.project.directory }}",
        # The notebook leg never runs an ordered entry (euclid is gated off).
        "notebooks": "${{ matrix.project.directory }}",
    }
    for job_name, leg in TIMING_LEGS:
        name = _timing_step(job_name)["with"]["name"]
        assert name == f"smoke-timings-{leg}-${{{{ matrix.project.name }}}}-{suffix[leg]}"


def test_validation_timing_upload_cannot_fail_the_weekly_sweep():
    """No timings is not a red sweep — same reasoning as the PR gate's copy."""
    for job_name, _leg in TIMING_LEGS:
        step = _timing_step(job_name)
        assert step["if"].startswith("always()")
        assert step["with"]["if-no-files-found"] == "ignore"


def test_validation_notebook_timing_upload_keeps_the_no_notebooks_gate():
    """The *_test workspaces publish no notebooks — that leg never executes."""
    assert _timing_step("run_notebooks")["if"] == (
        "always() && steps.gate.outputs.run == 'true'"
    )


def test_validation_timing_dataset_keeps_full_default_retention():
    """The dataset is the point.

    The sibling `results-*` uploads expire at 30 days; the timings deliberately
    carry no retention-days so they keep the repo's full default window and
    outlive the report dirs they were extracted from (the PR gate's upload
    omits it for the same reason).
    """
    for job_name, _leg in TIMING_LEGS:
        assert "retention-days" not in _timing_step(job_name)["with"]


def test_timing_artifacts_stay_out_of_the_aggregate_namespace():
    """`results-*` and `smoke-timings-*` are two different contracts.

    `analyze` downloads `results-*` and hands it to aggregate_results.py, which
    globs `**/*.json` and skips the timing sidecar BY NAME. Naming the timing
    artifacts into that pattern would aim them at the one consumer that
    deliberately excludes them.
    """
    analyze = _load("workspace-validation.yml")["jobs"]["analyze"]
    pattern = _step(analyze, "Download all result artifacts")["with"]["pattern"]
    assert pattern == "results-*"

    prefix = pattern.rstrip("*")
    for job_name, _leg in TIMING_LEGS:
        assert not _timing_step(job_name)["with"]["name"].startswith(prefix)


def test_validation_result_download_preserves_artifact_directories():
    """Same-named sidecars must never share a concurrent download destination."""
    analyze = _load("workspace-validation.yml")["jobs"]["analyze"]
    download = _step(analyze, "Download all result artifacts")
    assert download["with"]["merge-multiple"] is False
    assert download["with"]["path"] == "all-results"
    guard = _step(analyze, "Reject foreign result paths before aggregation")
    aggregate = _step(analyze, "Aggregate into report.json")
    assert "all-results" in guard["run"]
    assert "all-results/" in aggregate["run"]
    assert analyze["steps"].index(guard) < analyze["steps"].index(aggregate)


# --- the discard-stale-results guard --------------------------------------
#
# A workspace repo that tracks its own test-results/ (one did, by accident, in
# 2026-09) hands every shard a report about some other run: the
# runner writes beside it, the upload step ships the directory whole, and the
# analyze stage folds the stale failures into the release report. Two nightly
# releases stopped at Stage 3 on exactly that (2026-09-09/10) while every
# script that ran passed. The guard is one step, placed between the workspace
# checkout and the runner in both shard jobs (and in the PR gate), whose shell
# is self-contained so it can be executed here against a planted file.

import os
import subprocess

DISCARD_STEP = "Discard result files the workspace checkout carries"


def _job_steps(workflow, job):
    return _load(workflow)["jobs"][job]["steps"]


def _index(steps, needle):
    for i, step in enumerate(steps):
        if needle in step.get("name", ""):
            return i
    raise AssertionError(f"no step named like {needle!r}")


def _run_discard(step, cwd, env=None):
    return subprocess.run(
        ["bash", "-c", step["run"]], cwd=cwd, text=True, capture_output=True,
        env={**os.environ, **(env or {})},
    )


def test_both_shard_jobs_discard_committed_results_after_checkout_and_before_running():
    for job, run_step in (("run_scripts", "Run Python scripts"),
                          ("run_notebooks", "Run notebooks")):
        steps = _job_steps("workspace-validation.yml", job)
        i = _index(steps, DISCARD_STEP)
        assert _index(steps, "Checkout workspace") < i < _index(steps, run_step), job
        assert i < _index(steps, "Upload"), job
        # No `${{ }}` in the shell: the step must be runnable verbatim (below),
        # and nothing in it should depend on a matrix that differs per job.
        assert "${{" not in steps[i]["run"], job
    # The notebooks leg is gated like its checkout; the scripts leg is not.
    nb = _job_steps("workspace-validation.yml", "run_notebooks")
    assert nb[_index(nb, DISCARD_STEP)]["if"] == nb[_index(nb, "Checkout workspace")]["if"]
    assert "if" not in _job_steps("workspace-validation.yml", "run_scripts")[
        _index(_job_steps("workspace-validation.yml", "run_scripts"), DISCARD_STEP)]


def test_the_pr_gate_carries_the_same_guard_before_its_runner():
    """smoke-tests.yml uploads test-results/ and every smoke_timings.json into
    the timings artifact, so the leak rides there too. One step text, so a
    fix to the pattern list lands in both places or neither."""
    gate = _job_steps("smoke-tests.yml", "smoke")
    i = _index(gate, DISCARD_STEP)
    assert _index(gate, "Checkout the workspace") < i < _index(gate, "Mark scripts start") \
        if any("Checkout the workspace" in s.get("name", "") for s in gate) \
        else i < _index(gate, "Mark scripts start")
    body = _job_steps("workspace-validation.yml", "run_scripts")
    assert gate[i]["run"] == body[_index(body, DISCARD_STEP)]["run"]


def test_the_guard_removes_planted_result_files_loudly_and_keeps_the_sidecar(tmp_path):
    steps = _job_steps("workspace-validation.yml", "run_scripts")
    step = steps[_index(steps, DISCARD_STEP)]
    ws = tmp_path / "workspace"
    results = ws / "test-results"
    results.mkdir(parents=True)
    stale_json = results / "some_workspace_test__scripts__script.json"
    stale_json.write_text('{"results": [{"file": "/home/someone/scripts/x.py", "status": "failed"}]}')
    stale_md = results / "some_workspace_test__scripts__script.md"
    stale_md.write_text("| x.py | FAIL |\n")
    stale_timings = results / "smoke_timings.json"
    stale_timings.write_text("{}")
    nested_timings = ws / "scripts" / "smoke_timings.json"
    nested_timings.parent.mkdir()
    nested_timings.write_text("{}")
    sidecar = results / "cache_state.json"
    sidecar.write_text('{"before": {}}')
    # Not a result file: an ordinary tracked script must be untouched, and so
    # must anything under .git (pruned, never walked).
    script = ws / "scripts" / "x.py"
    script.write_text("print(1)\n")
    dotgit = ws / ".git" / "smoke_timings.json"
    dotgit.parent.mkdir()
    dotgit.write_text("{}")

    res = _run_discard(step, tmp_path)

    assert res.returncode == 0, res.stderr
    for gone in (stale_json, stale_md, stale_timings, nested_timings):
        assert not gone.exists(), gone
    for kept in (sidecar, script, dotgit):
        assert kept.exists(), kept
    # One ::warning:: per discarded file, naming it — a leak is never silent.
    warnings = [l for l in res.stdout.splitlines() if l.startswith("::warning")]
    assert len(warnings) == 4, res.stdout
    assert any(stale_json.name in w for w in warnings)


def test_the_guard_is_a_quiet_no_op_on_a_clean_checkout(tmp_path):
    steps = _job_steps("workspace-validation.yml", "run_scripts")
    step = steps[_index(steps, DISCARD_STEP)]
    # No checkout at all (the notebooks leg's gate may skip it): exit 0.
    res = _run_discard(step, tmp_path)
    assert res.returncode == 0 and "::warning" not in res.stdout
    # A checkout with a fresh sidecar and no reports: exit 0, sidecar kept.
    results = tmp_path / "workspace" / "test-results"
    results.mkdir(parents=True)
    (results / "cache_state.json").write_text("{}")
    res = _run_discard(step, tmp_path)
    assert res.returncode == 0 and "::warning" not in res.stdout, res.stdout
    assert (results / "cache_state.json").exists()
    # The directory is configurable for callers that check out elsewhere.
    other = tmp_path / "elsewhere" / "test-results"
    other.mkdir(parents=True)
    (other / "a__script.json").write_text("{}")
    res = _run_discard(step, tmp_path, env={"WORKSPACE_DIR": "elsewhere"})
    assert res.returncode == 0 and not (other / "a__script.json").exists()


_DISCARD_CALLERS = (
    ("workspace-validation.yml", "run_scripts"),
    ("workspace-validation.yml", "run_notebooks"),
    ("smoke-tests.yml", "smoke"),
    ("no-run-retime.yml", "retime"),
)


@pytest.mark.parametrize("workflow,job", _DISCARD_CALLERS)
def test_every_guard_discards_committed_noise_and_retime_sidecars(tmp_path, workflow, job):
    """PyAutoHeart#389: the noise recorder's cli_noise.json (M7a/M7b) and
    no-run-retime's retime_skips.json are results of a run, so a copy that
    arrived from git must go too. ``cli_noise.read_leg`` takes the first
    match in an artifact, so a stale committed copy would otherwise be read
    as this run's noise. Every caller of the guard carries the same list."""
    steps = _job_steps(workflow, job)
    step = steps[_index(steps, DISCARD_STEP)]
    results = tmp_path / "workspace" / "test-results"
    (results / "sub").mkdir(parents=True)
    planted = [results / "cli_noise.json", results / "retime_skips.json",
               results / "sub" / "cli_noise.json"]
    for f in planted:
        f.write_text('{"schema": "stale"}')
    sidecar = results / "cache_state.json"
    sidecar.write_text("{}")

    res = _run_discard(step, tmp_path)

    assert res.returncode == 0, res.stderr
    for gone in planted:
        assert not gone.exists(), (workflow, job, gone)
    assert sidecar.exists()
    warnings = [l for l in res.stdout.splitlines() if l.startswith("::warning")]
    assert len(warnings) == len(planted), res.stdout
    assert any("cli_noise.json" in w for w in warnings)
    assert any("retime_skips.json" in w for w in warnings)


def test_all_discard_guards_are_byte_identical():
    """One pattern list: a fix lands in every caller or in none."""
    runs = {(w, j): _job_steps(w, j)[_index(_job_steps(w, j), DISCARD_STEP)]["run"]
            for w, j in _DISCARD_CALLERS}
    assert len(set(runs.values())) == 1, sorted(runs)


def test_no_eigen_workaround_and_release_leg_leaves_xla_flags_untouched(tmp_path):
    """jax>=0.12 floor (PyAutoNerves#215, PyAutoHeart#335): the
    --xla_cpu_multi_thread_eigen=false workaround is gone from both legs, and the
    release leg passes any inherited XLA_FLAGS through unchanged."""
    import os
    import subprocess

    steps = _load("workspace-validation.yml")["jobs"]["run_scripts"]["steps"]
    release = next(s for s in steps if s.get("name", "").startswith("Run Python scripts [mode=release"))
    smoke = next(s for s in steps if s.get("name", "").startswith("Run Python scripts [mode=smoke"))
    assert release["if"] == "needs.find_scripts.outputs.mode == 'release'"
    for step in (release, smoke):
        assert "xla_cpu_multi_thread_eigen" not in step["run"]
    prefix = release["run"].split("pushd workspace", 1)[0]
    for existing in (None, "", "--existing-flag"):
        env = {k: v for k, v in os.environ.items() if k != "XLA_FLAGS"}
        if existing is not None:
            env["XLA_FLAGS"] = existing
        result = subprocess.run(
            ["bash", "-e", "-c", prefix + '\nprintf "%s" "${XLA_FLAGS-UNSET}"'],
            cwd=tmp_path, env=env, capture_output=True, text=True, check=True,
        )
        assert result.stdout == ("UNSET" if existing is None else existing)


def test_jax_compatibility_runs_without_the_eigen_workaround():
    job = _load("jax-compatibility.yml")["jobs"]["compatibility"]
    assert "XLA_FLAGS" not in job.get("env", {})
    assert not any("multi_thread_eigen" in str(step.get("run", "")) for step in job["steps"])


def test_pipeline_is_selected_for_smoke_and_routes_to_its_checkout(tmp_path):
    import os
    import subprocess

    data = _load("workspace-validation.yml")
    steps = data["jobs"]["find_scripts"]["steps"]
    command = next(s["run"] for s in steps if s.get("id") == "script_matrix")
    stub = tmp_path / "PyAutoHands/autohands/script_matrix.py"
    stub.parent.mkdir(parents=True)
    stub.write_text("import sys; print(' '.join(sys.argv[1:]))")
    output = tmp_path / "output"
    for mode, expected in [("smoke", True), ("release", False)]:
        output.write_text("")
        subprocess.run(["bash", "-ec", command], cwd=tmp_path,
                       env={**os.environ, "MODE": mode, "GITHUB_OUTPUT": str(output)}, check=True)
        assert ("euclid" in output.read_text().split()) is expected
        # euclid's smoke list is order-dependent: it must be one ordered shard,
        # never per-directory (PyAutoHands#317) — and only where it is selected.
        assert ("--ordered euclid" in output.read_text()) is expected
    route = next(s["run"] for s in data["jobs"]["run_scripts"]["steps"] if s.get("id") == "ws")
    route = route.replace("${{ matrix.project.name }}", "euclid")
    output.write_text("")
    subprocess.run(["bash", "-ec", route], env={**os.environ, "GITHUB_OUTPUT": str(output)}, check=True)
    registry = yaml.safe_load((WORKFLOWS.parents[1] / "config/repos.yaml").read_text())
    pipeline = registry["repos"]["pipelines"][0]["name"]
    assert output.read_text().strip() == f"repo={pipeline}"


# --- ordered shards (PyAutoHands#317) --------------------------------------
#
# script_matrix.py --ordered emits ONE entry for an order-dependent project:
# {"name", "directory": ".", "script_list": "smoke_tests.txt"}. Both run steps
# must hand that list to run_python.py --list with the directory as given
# (relative to the workspace root, so root start_here.py and top-level
# scripts/*.py resolve), while per-directory shards keep "scripts/<dir>".

RUN_STEPS = (
    "Run Python scripts [mode=smoke",
    "Run Python scripts [mode=release",
)


def _run_step_argv(step_name, entry, tmp_path):
    """Execute a run step's shell against a stub run_python.py; return its argv."""
    step = _step(_load("workspace-validation.yml")["jobs"]["run_scripts"], step_name)
    env = {
        **os.environ,
        "SHARD_PROJECT": entry["name"],
        "SHARD_DIRECTORY": entry["directory"],
        "SHARD_SCRIPT_LIST": entry.get("script_list", ""),
    }
    for key, value in step.get("env", {}).items():
        if "${{" not in str(value):
            env[key] = str(value)
    hands = tmp_path / "PyAutoHands/autohands"
    hands.mkdir(parents=True, exist_ok=True)
    argv_out = tmp_path / "argv.json"
    (hands / "run_python.py").write_text(
        "import json, sys; json.dump(sys.argv[1:], open(%r, 'w'))" % str(argv_out)
    )
    ws = tmp_path / "workspace"
    (ws / "config/build").mkdir(parents=True, exist_ok=True)
    (ws / "config/build/profile_release.yaml").write_text("defaults: {}\n")
    subprocess.run(["bash", "-ec", step["run"]], cwd=tmp_path, env=env, check=True,
                   capture_output=True, text=True)
    import json
    return json.loads(argv_out.read_text())


def test_run_steps_read_the_shard_from_the_matrix_entry():
    for name in RUN_STEPS:
        env = _step(_load("workspace-validation.yml")["jobs"]["run_scripts"], name)["env"]
        assert env["SHARD_PROJECT"] == "${{ matrix.project.name }}"
        assert env["SHARD_DIRECTORY"] == "${{ matrix.project.directory }}"
        assert env["SHARD_SCRIPT_LIST"] == "${{ matrix.project.script_list }}"


def test_ordered_entry_runs_its_list_from_the_workspace_root(tmp_path):
    entry = {"name": "euclid", "directory": ".", "script_list": "smoke_tests.txt"}
    for i, name in enumerate(RUN_STEPS):
        argv = _run_step_argv(name, entry, tmp_path / str(i))
        assert argv[:4] == ["euclid", ".", "--list", "smoke_tests.txt"]
        assert "--report-dir" in argv


def test_per_directory_shard_keeps_its_historical_invocation(tmp_path):
    entry = {"name": "autolens", "directory": "imaging"}
    for i, name in enumerate(RUN_STEPS):
        argv = _run_step_argv(name, entry, tmp_path / str(i))
        assert argv[:2] == ["autolens", "scripts/imaging"]
        assert "--list" not in argv


def test_ordered_results_artifact_name_is_valid_and_distinct():
    upload = _step(_load("workspace-validation.yml")["jobs"]["run_scripts"], "Upload script results")
    assert upload["with"]["name"] == (
        "results-scripts-${{ matrix.project.name }}-"
        "${{ matrix.project.script_list && 'ordered' || matrix.project.directory }}"
    )


# The untimed-download gate (PyAutoHeart#326): an AST scan of scripts/ in the
# PR gate, self-contained so it runs verbatim here against planted scripts.

DOWNLOAD_STEP = "Reject untimed network downloads"


def _download_step():
    gate = _job_steps("smoke-tests.yml", "smoke")
    return gate, _index(gate, DOWNLOAD_STEP)


def test_download_gate_runs_before_the_install_and_is_self_contained():
    gate, i = _download_step()
    assert _index(gate, "Checkout workspace") < i < _index(gate, "Install")
    assert "${{" not in gate[i]["run"]
    assert "if" not in gate[i]  # every smoke run, every workspace caller


def test_download_gate_flags_untimed_calls_with_file_and_line(tmp_path):
    _, i = _download_step()
    step = _job_steps("smoke-tests.yml", "smoke")[i]
    scripts = tmp_path / "workspace" / "scripts" / "cluster"
    scripts.mkdir(parents=True)
    (scripts / "bad.py").write_text(
        "import urllib.request\n"
        "from urllib.request import urlopen, urlretrieve\n"
        "urllib.request.urlretrieve('https://x', 'f.fits')\n"
        "urlretrieve('https://x', 'f.fits')\n"
        "with urllib.request.urlopen('https://x') as r:\n"
        "    r.read()\n"
        "urlopen('https://x', None)\n"
    )
    res = _run_discard(step, tmp_path)
    assert res.returncode == 1, res.stdout + res.stderr
    plain = [l for l in res.stdout.splitlines() if not l.startswith("::")]
    assert [l.split(":")[1] for l in plain] == ["3", "4", "5", "7"], res.stdout
    assert all(l.startswith("scripts/cluster/bad.py:") for l in plain)
    assert sum(l.startswith("::error file=scripts/cluster/bad.py,line=")
               for l in res.stdout.splitlines()) == 4


def test_download_gate_passes_timed_calls_and_mentions(tmp_path):
    _, i = _download_step()
    step = _job_steps("smoke-tests.yml", "smoke")[i]
    scripts = tmp_path / "workspace" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "ok.py").write_text(
        '"""Never use urlretrieve(url, path) here."""\n'
        "import urllib.request\n"
        "# urllib.request.urlopen(url) without a timeout would hang\n"
        "with urllib.request.urlopen('https://x', timeout=30) as r:\n"
        "    r.read()\n"
        "urllib.request.urlopen('https://x', None, 60)\n"
        "kw = {'timeout': 5}\n"
        "urllib.request.urlopen('https://x', **kw)\n"
    )
    res = _run_discard(step, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "::error" not in res.stdout


def test_download_gate_is_a_no_op_without_scripts_and_honours_workspace_dir(tmp_path):
    _, i = _download_step()
    step = _job_steps("smoke-tests.yml", "smoke")[i]
    res = _run_discard(step, tmp_path)
    assert res.returncode == 0, res.stderr
    other = tmp_path / "elsewhere" / "scripts"
    other.mkdir(parents=True)
    (other / "bad.py").write_text("from urllib.request import urlretrieve\nurlretrieve('u', 'p')\n")
    res = _run_discard(step, tmp_path, env={"WORKSPACE_DIR": "elsewhere"})
    assert res.returncode == 1 and "scripts/bad.py:2" in res.stdout


def test_stage3_release_leg_resolves_the_quarantine_and_retries_once():
    """PyAutoHeart#344: only mode=release resolves Heart's quarantine for the
    shard's workspace and asks the runner for its one retry; the smoke leg
    (the PR/continuous channel) gets neither."""
    job = _load("workspace-validation.yml")["jobs"]["run_scripts"]
    resolve = _step(job, "Resolve the Stage 3 quarantine")
    assert resolve["if"] == "needs.find_scripts.outputs.mode == 'release'"
    assert "heart.quarantine skip-list" in resolve["run"]
    assert "steps.ws.outputs.repo" in resolve["env"]["WS_REPO"]
    release = _step(job, "Run Python scripts [mode=release")
    assert "--retry-failed" in release["run"]
    assert '--quarantine "$GITHUB_WORKSPACE/stage3_quarantine.json"' in release["run"]
    smoke = _step(job, "Run Python scripts [mode=smoke")
    assert "--retry-failed" not in smoke["run"] and "--quarantine" not in smoke["run"]


# --- stdin Python blocks in workflows compile and name nothing undefined ----
# PyAutoHeart#365: the smoke cache-state step called `warnings.simplefilter`
# without importing `warnings`, copied in from the download scanner step that
# does import it. The step is `continue-on-error`, so every run since #326 lost
# its cache_state.json silently, and the three cache-save steps gated on its
# outputs never ran. A Python heredoc inside a workflow is code no linter
# reads, so these tests read it: each `python - <<'TAG'` block must compile and
# must reference no name that is neither bound, imported nor a builtin.

import builtins
import re
import symtable
import textwrap

import pytest

_HEREDOC = re.compile(
    r"python3?[ \t]+-[ \t]*<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*$",
    re.S | re.M,
)
_GHA_EXPR = re.compile(r"\$\{\{.*?\}\}", re.S)
_ALWAYS_BOUND = set(dir(builtins)) | {"__file__", "__name__", "__builtins__"}


def _stdin_python_blocks():
    """(id, source) for every stdin-fed Python heredoc in every workflow."""
    blocks = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for job_name, job in (_load(path.name).get("jobs") or {}).items():
            for i, step in enumerate(job.get("steps") or []):
                run = step.get("run") or ""
                for m in _HEREDOC.finditer(run):
                    label = step.get("name") or step.get("id") or f"step{i}"
                    source = _GHA_EXPR.sub("__gha_expr__", textwrap.dedent(m.group(3)))
                    blocks.append((f"{path.name}::{job_name}::{label}", source))
    return blocks


def _tables(table):
    yield table
    for child in table.get_children():
        yield from _tables(child)


def _undefined_names(source, filename="<workflow>"):
    """Global names a block reads but never binds (not imported, assigned,
    def'd/class'd, nor builtin). Raises SyntaxError if it does not compile."""
    compile(source, filename, "exec")
    top = symtable.symtable(source, filename, "exec")
    bound = set(_ALWAYS_BOUND) | {"__gha_expr__"}
    read = set()
    for table in _tables(top):
        for sym in table.get_symbols():
            name = sym.get_name()
            module_level = table is top
            if module_level and (sym.is_assigned() or sym.is_imported()):
                bound.add(name)
            elif sym.is_declared_global() and sym.is_assigned():
                bound.add(name)
            if sym.is_referenced() and (module_level or sym.is_global()):
                read.add(name)
    return sorted(read - bound)


_BLOCKS = _stdin_python_blocks()


def test_the_block_scanner_finds_the_workflow_heredocs():
    """Guards against the parametrized test going vacuous: the smoke
    cache-state step (the #365 site) and the other known blocks are seen."""
    ids = [block_id for block_id, _src in _BLOCKS]
    assert len(ids) >= 9, ids
    assert any("Record cache state" in block_id for block_id in ids), ids


@pytest.mark.parametrize("block_id,source", _BLOCKS, ids=[b[0] for b in _BLOCKS])
def test_stdin_python_block_compiles_and_names_nothing_undefined(block_id, source):
    assert _undefined_names(source, block_id) == []


def test_the_undefined_name_check_catches_the_365_shape():
    """The exact defect: a module-level call on a name never imported."""
    src = 'import json\n\nwarnings.simplefilter("ignore", SyntaxWarning)\n'
    assert _undefined_names(src) == ["warnings"]
    inner = "import os\n\ndef f():\n    return os.sep + missing\n"
    assert _undefined_names(inner) == ["missing"]
    fine = (
        "import os\nfrom pathlib import Path\nG = 1\n\n"
        "def f(x):\n    global H\n    H = x\n    return [y for y in Path(os.sep).iterdir()] + [G, len(x)]\n\n"
        "class C:\n    attr = G\n\nprint(f, C, H)\n"
    )
    assert _undefined_names(fine) == []
    with pytest.raises(SyntaxError):
        _undefined_names("def broken(:\n")


# --- the weekly no-run re-time (slice M2, PyAutoHeart#383) -------------------

def _retime_steps(name):
    return {s.get("name", ""): s for s in _load("no-run-retime.yml")["jobs"][name]["steps"]}


def test_no_run_retime_is_weekly_plus_dispatch():
    triggers = _triggers(_load("no-run-retime.yml"))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "17 2 * * 0"}]


def test_no_run_retime_permissions_are_read_only_and_secret_free():
    data = _load("no-run-retime.yml")
    assert data["permissions"] == {"contents": "read", "actions": "read"}
    assert "secrets." not in (WORKFLOWS / "no-run-retime.yml").read_text()


def test_no_run_retime_runs_on_one_python_leg():
    data = _load("no-run-retime.yml")
    job = data["jobs"]["retime"]
    assert job["needs"] == "plan"
    assert job["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    pythons = {s["with"]["python-version"] for s in job["steps"]
               if str(s.get("uses", "")).startswith("actions/setup-python")}
    assert pythons == {"3.12"}


def test_no_run_retime_plans_from_the_census():
    steps = _retime_steps("plan")
    run = "\n".join(s.get("run", "") for s in steps.values())
    assert "bash heart/checks/no_run_census.sh" in run
    assert "heart.checks.no_run_retime plan" in run


def test_no_run_retime_runs_the_list_under_the_300s_smoke_cap():
    steps = _retime_steps("retime")
    (run_step,) = [s for n, s in steps.items() if n.startswith("Re-time")]
    assert run_step["env"]["BUILD_SCRIPT_TIMEOUT"] == "300"
    body = run_step["run"]
    assert "run_python.py" in body and "--list" in body and "--report-dir test-results" in body
    assert "--env-config" not in body            # the smoke profile, by default
    # A timeout is the measurement: the runner's exit 1 never fails the job.
    assert "set +e" in body and body.rstrip().endswith("exit 0")


def test_no_run_retime_uploads_its_artifact_always():
    steps = _retime_steps("retime")
    (upload,) = [s for s in steps.values()
                 if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    # Always attempted, but only a run that wrote its dataset uploads: a broken
    # run must never displace the previous good artifact.
    assert upload["if"] == ("always() && hashFiles("
                            "'workspace/test-results/smoke_timings.json') != ''")
    assert upload["with"]["path"] == "workspace/test-results/"
    assert upload["with"]["name"] == "no-run-retime-${{ matrix.workspace }}"
    from heart.checks.no_run_retime import ARTIFACT_PREFIX
    assert upload["with"]["name"].startswith(ARTIFACT_PREFIX)



def _retime_index(name_part):
    return _index(_job_steps("no-run-retime.yml", "retime"), name_part)


def test_no_run_retime_discards_committed_results_like_workspace_validation():
    steps = _job_steps("no-run-retime.yml", "retime")
    i = _retime_index(DISCARD_STEP)
    assert _retime_index("Checkout ${{ matrix.workspace }}") < i < _retime_index("Write the script list")
    body = _job_steps("workspace-validation.yml", "run_scripts")
    assert steps[i]["run"] == body[_index(body, DISCARD_STEP)]["run"]


def test_no_run_retime_checks_imports_before_the_run_with_the_same_pythonpath():
    steps = _job_steps("no-run-retime.yml", "retime")
    i = _retime_index("Check the environment imports")
    run_i = _retime_index("Re-time")
    assert _retime_index("Install third-party deps") < i < run_i
    check, run = steps[i]["run"], steps[run_i]["run"]
    assert "import autofit, autolens" in check
    assert "set +e" not in check                       # a break fails the job
    pythonpath = [ln for ln in run.splitlines() if "export PYTHONPATH" in ln]
    assert pythonpath and pythonpath[0] in check
    assert "cd workspace" in check


def test_no_run_retime_fails_when_the_runner_wrote_no_dataset():
    run = _job_steps("no-run-retime.yml", "retime")[_retime_index("Re-time")]["run"]
    guard = run[run.index("if [ ! -f test-results/smoke_timings.json ]"):]
    assert "exit 1" in guard.split("fi", 1)[0]


def test_no_run_retime_list_step_writes_the_skips_into_the_artifact():
    step = _job_steps("no-run-retime.yml", "retime")[_retime_index("Write the script list")]
    assert step["env"]["ENTRIES"] == "${{ toJSON(matrix.entries) }}"
    assert "--entries-json" in step["run"]
    assert "--skips-out workspace/test-results/retime_skips.json" in step["run"]


def test_no_run_retime_import_check_skips_the_workspace_version_check():
    """The smoke profile sets it for the scripts; the import check must too,
    or a workspace minimum_library_version above source main's stale
    __version__ fails the weekly job on no real break."""
    step = _job_steps("no-run-retime.yml", "retime")[
        _retime_index("Check the environment imports")]
    assert step["env"]["PYAUTO_SKIP_WORKSPACE_VERSION_CHECK"] == "1"


# ---------------------------------------------------------------------------
# lib-tests.yml: the CLI-noise plugin (PyAutoHeart#385, M7a). The `unittest`
# job fetches the Heart's two stdlib-only plugin files, sparse, at the same
# @main as its composite actions, and loads them with `-p pytest_cli_noise`.
# A failed fetch must warn and run the suite exactly as before.

NOISE_FETCH_STEP = "Fetch the CLI-noise plugin"
NOISE_FILES = ["heart/cli_noise.py", "heart/pytest_cli_noise.py"]


def _unit_steps():
    return _job_steps("lib-tests.yml", "unittest")


def _composite_owner_and_ref():
    """The owner/repo and ref the job's composite actions are referenced at."""
    for step in _unit_steps():
        uses = str(step.get("uses", ""))
        if "/.github/actions/" in uses:
            slug, ref = uses.split("@", 1)
            return "/".join(slug.split("/")[:2]), ref
    raise AssertionError("no Heart composite action in the unittest job")


def test_lib_tests_fetches_only_the_two_plugin_files_sparse_and_non_fatally():
    steps = _unit_steps()
    step = steps[_index(steps, NOISE_FETCH_STEP)]
    assert step["uses"].startswith("actions/checkout@")
    assert step["continue-on-error"] is True
    repo, ref = _composite_owner_and_ref()
    assert repo.endswith("/PyAutoHeart")
    assert step["with"]["repository"] == repo
    assert step["with"]["ref"] == ref == "main"
    assert step["with"]["path"] == ".heart-plugin"
    assert step["with"]["sparse-checkout"].split() == NOISE_FILES
    assert step["with"]["sparse-checkout-cone-mode"] is False
    assert _index(steps, NOISE_FETCH_STEP) < _index(steps, "Run tests")


def test_lib_tests_loads_the_plugin_with_the_repo_set_and_the_upload_unchanged():
    steps = _unit_steps()
    step = steps[_index(steps, "Run tests")]
    assert step["env"]["CLI_NOISE_REPO"] == "${{ steps.map.outputs.repo }}"
    run = step["run"]
    assert 'PYTHONPATH="$PYTHONPATH:$ROOT/.heart-plugin/heart"' in run
    assert 'NOISE_ARGS="-p pytest_cli_noise"' in run
    assert "--junitxml=test-results/junit.xml $NOISE_ARGS" in run
    upload = steps[_index(steps, "Upload the unit timings")]
    assert upload["with"]["path"] == "${{ steps.map.outputs.repo }}/test-results/"
    assert upload["if"] == "always()"


def test_the_nojax_job_does_not_load_the_plugin():
    steps = _job_steps("lib-tests.yml", "unittest-nojax")
    assert not any(NOISE_FETCH_STEP in s.get("name", "") for s in steps)
    assert not any("pytest_cli_noise" in str(s.get("run", "")) for s in steps)


def _run_unit_suite_step(tmp_path, with_plugin):
    """Execute the real `Run tests` shell with a fake pytest that records its
    argv and PYTHONPATH, with and without the fetched plugin files."""
    run = _unit_steps()[_index(_unit_steps(), "Run tests")]["run"]
    run = (run.replace("${{ steps.map.outputs.deps }}", "")
              .replace("${{ steps.map.outputs.repo }}", "Lib")
              .replace("${{ inputs.package }}", "pkg"))
    assert "${{" not in run
    (tmp_path / "Lib").mkdir()
    if with_plugin:
        plugin = tmp_path / ".heart-plugin" / "heart"
        plugin.mkdir(parents=True)
        for name in NOISE_FILES:
            (tmp_path / ".heart-plugin" / name).write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "pytest"
    fake.write_text('#!/bin/bash\necho "ARGS:$*"\necho "PYTHONPATH:$PYTHONPATH"\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "PYTHONPATH": ""}
    return subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, text=True,
                          capture_output=True, env=env)


def test_the_suite_runs_with_the_plugin_when_it_was_fetched(tmp_path):
    proc = _run_unit_suite_step(tmp_path, with_plugin=True)
    assert proc.returncode == 0, proc.stderr
    args = next(l for l in proc.stdout.splitlines() if l.startswith("ARGS:"))
    assert args.endswith("--junitxml=test-results/junit.xml -p pytest_cli_noise")
    assert f"{tmp_path}/.heart-plugin/heart" in proc.stdout
    assert "::warning::" not in proc.stdout


def test_a_failed_fetch_warns_and_runs_the_suite_without_the_plugin(tmp_path):
    proc = _run_unit_suite_step(tmp_path, with_plugin=False)
    assert proc.returncode == 0, proc.stderr
    args = next(l for l in proc.stdout.splitlines() if l.startswith("ARGS:"))
    assert args.endswith("--junitxml=test-results/junit.xml")
    assert "pytest_cli_noise" not in args
    assert ".heart-plugin" not in proc.stdout.split("ARGS:", 1)[1]
    assert "::warning::CLI-noise plugin not fetched" in proc.stdout
