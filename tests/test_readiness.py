"""tests/test_readiness.py — release-readiness verdict logic."""

from __future__ import annotations

import importlib
import json

import pytest

from heart import readiness

# The release-gate libraries (config/repos.yaml); PyAutoCTI joined 2026-11-04,
# PyAutoReduce 2026-12-21.
LIBS = ["PyAutoNerves", "PyAutoFit", "PyAutoArray", "PyAutoGalaxy", "PyAutoLens", "PyAutoCTI", "PyAutoReduce"]

# Deterministic 40-char main HEAD sha per library; the baseline validation
# report's commit_shas match these, so the release-validation gate stays GREEN.
SHAS = {lib: f"{i + 1:040x}" for i, lib in enumerate(LIBS)}


def _green_lib(sha: str = "") -> dict:
    return {
        "ci_status": {"conclusion": "success", "head_sha": sha},
        "repo_state": {"branch": "main", "dirty_real": 0, "behind": 0},
    }


def _green_validation_report(ts: str = "2026-06-01T00:00:00+00:00") -> dict:
    """A fresh, passing release-validation report matching the baseline HEADs."""
    return {
        "schema_version": 1,
        "release_ready": True,
        "testpypi_version": "2026.6.1.1.dev100",
        "profile": "release",
        "commit_shas": dict(SHAS),
        "stages": {
            "rehearse": {"status": "pass", "index": "testpypi", "version": "2026.6.1.1.dev100"},
            "integrate": {"status": "pass", "profile": "release"},
        },
        "totals": {"passed": 100, "failed": 0, "skipped": 0, "timeout": 0},
        "per_project": {},
        "failures": [],
        "run_urls": {},
        "ts": ts,
    }


def _green_token_push(ts: str = "2026-06-01T00:00:00+00:00") -> dict:
    """A sidecar where the App can push to every library, checked at ``ts``."""
    return {
        "schema": "token_push/1",
        "checked_at": ts,
        "identity": "pyautolabs-bot",
        "repos": {lib: {"ls_remote": True, "push": True, "error": None} for lib in LIBS},
    }


def make_snapshot(**overrides) -> dict:
    """A fully-green baseline snapshot; override slices per test."""
    snap = {
        "ts": "2026-06-01T00:00:00+00:00",
        "repos": {lib: _green_lib(SHAS[lib]) for lib in LIBS},
        "script_timing": {"red_count": 0, "yellow_count": 0, "green_count": 10},
        "test_run": {"ready": True, "passed": 100, "failed": 0, "parked_stale_count": 0},
        "version_skew": {"workspaces": [{"workspace": "autolens_workspace", "status": "OK"}]},
        # fresh passing install verification (ts == snapshot ts → age 0, not stale)
        "verify_install": {"ready": True, "ts": "2026-06-01T00:00:00+00:00",
                           "version": "2026.6.1.1", "checks": []},
        # fresh passing release-validation rehearsal matching the current HEADs
        "validation_report": _green_validation_report(),
    }
    snap.update(overrides)
    # fresh App push-credential proof for every library, dated at the
    # snapshot's own ts (so an overridden ts never ages it into a gap)
    snap.setdefault("token_push", _green_token_push(snap["ts"]))
    return snap


def compute(snap):
    return readiness.compute(snap, libraries=LIBS)


def test_all_green_snapshot_is_green():
    v = compute(make_snapshot())
    assert v["verdict"] == "green"
    assert v["score"] == 100
    assert v["red_reasons"] == [] and v["yellow_reasons"] == []


def test_one_library_ci_failing_is_red():
    snap = make_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"]["conclusion"] = "failure"
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("PyAutoLens" in r and "CI" in r for r in v["red_reasons"])
    assert v["reasons"][0] in v["red_reasons"]  # reds first
    assert v["score"] == 70


def test_test_run_stale_is_stale_tier():
    # ready but ~31 days before the snapshot ts → passing-but-expired evidence:
    # the freshness tier, not a warning (last known result was good).
    snap = make_snapshot(test_run={"ready": True, "ts": "2026-05-01T00:00:00+00:00",
                                   "parked_stale_count": 0})
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("test run stale" in r for r in v["stale_reasons"])


def test_test_run_fresh_ready_is_green():
    snap = make_snapshot(test_run={"ready": True, "ts": "2026-06-01T00:00:00+00:00",
                                   "parked_stale_count": 0})
    v = compute(snap)
    assert v["verdict"] == "green"


def test_test_run_failing_is_yellow_not_red():
    # Workspace scripts carry standing debt — failing validation is advisory.
    v = compute(make_snapshot(test_run={"ready": False, "failed": 9, "run_label": "x"}))
    assert v["verdict"] == "yellow"
    assert not v["red_reasons"]
    assert any("workspace validation not passing" in r and "9 failed" in r
               for r in v["yellow_reasons"])
    assert v["score"] == 85


def test_test_run_cloud_conclusion_only_never_fabricates_zero_failed():
    # The 2026-07-30 live bug: cloud red, no local report → the old reason
    # asserted "0 failed". A conclusion-only verdict must say so instead.
    v = compute(make_snapshot(test_run={
        "ready": False, "failed": 0, "source": "cloud",
        "run_label": "cloud#30516167217"}))
    assert v["verdict"] == "yellow"
    assert not any("0 failed" in r for r in v["yellow_reasons"])
    assert any("counts not ingested" in r and "cloud#30516167217" in r
               for r in v["yellow_reasons"])


def test_test_run_explicit_unmeasured_flag_respected():
    v = compute(make_snapshot(test_run={
        "ready": False, "failed": 0, "counts_measured": False,
        "run_label": "cloud#5"}))
    assert any("counts not ingested" in r for r in v["yellow_reasons"])


def test_test_run_failing_reason_names_scripts():
    v = compute(make_snapshot(test_run={
        "ready": False, "failed": 2, "timeout": 1, "run_label": "cloud#1",
        "counts_measured": True,
        "failing_scripts": [
            {"project": "autogalaxy", "script": "scripts/interferometer/start_here.py",
             "status": "failed"},
            {"project": "autolens", "script": "scripts/interferometer/start_here.py",
             "status": "failed"},
            {"project": "autolens", "script": "scripts/group/start_here.py",
             "status": "timeout"},
            {"project": "autofit", "script": "scripts/x.py", "status": "failed"},
        ]}))
    r = next(r for r in v["yellow_reasons"] if "workspace validation" in r)
    assert "2 failed" in r and "1 timeout" in r
    assert "autogalaxy scripts/interferometer/start_here.py" in r
    assert "+1 more" in r


def test_version_skew_unsatisfiable_floor_is_red():
    snap = make_snapshot(version_skew={"workspaces": [
        {"workspace": "autolens_workspace", "library": "PyAutoLens",
         "floor": "2026.8.1.1", "newest_release": "2026.7.15.1", "status": "UNSATISFIABLE"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("floor" in r and "exceeds" in r for r in v["red_reasons"])
    assert v["score"] == 75


def test_version_skew_bad_is_red():
    snap = make_snapshot(version_skew={"workspaces": [
        {"workspace": "autolens_workspace", "floor": "not.a.version",
         "newest_release": "2026.7.15.1", "status": "BAD"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("unparseable" in r for r in v["red_reasons"])


def test_version_skew_unknown_is_stale_tier():
    snap = make_snapshot(version_skew={"workspaces": [
        {"workspace": "autolens_workspace", "library": "PyAutoLens",
         "floor": "2026.7.9.1", "newest_release": None, "status": "UNKNOWN"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("release unknown" in r for r in v["stale_reasons"])


# --- version skew, PyPI yank leg (deep `version_skew --pypi`) ------------------
# The slice is absent from make_snapshot(), so the all-green test already proves
# absence is no signal (the probe is on-demand, not part of the tick).

def test_version_skew_pypi_unsatisfiable_is_red():
    snap = make_snapshot(version_skew_pypi={"workspaces": [
        {"workspace": "autolens_workspace", "library": "PyAutoLens", "package": "autolens",
         "floor": "2026.7.6.649", "status": "UNSATISFIABLE"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("no installable" in r and "yanked" in r for r in v["red_reasons"])
    assert v["score"] == 75


def test_version_skew_pypi_yanked_floor_is_yellow():
    # Floors are >= bounds: a yanked floor with newer installable releases
    # still resolves at install time — warn (bump the floor), never block.
    snap = make_snapshot(version_skew_pypi={"workspaces": [
        {"workspace": "autolens_workspace", "library": "PyAutoLens", "package": "autolens",
         "floor": "2026.7.6.649", "status": "FLOOR_YANKED"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "yellow"
    assert any("yanked" in r and "bump the floor" in r for r in v["yellow_reasons"])


def test_version_skew_pypi_unknown_is_stale_tier():
    # PyPI unreachable (offline box) must degrade to caution, never a false RED.
    snap = make_snapshot(version_skew_pypi={"workspaces": [
        {"workspace": "autolens_workspace", "library": "PyAutoLens", "package": "autolens",
         "floor": "2026.7.9.1", "status": "UNKNOWN"}
    ]})
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("PyPI unreachable" in r for r in v["stale_reasons"])


def test_install_verification_failed_is_red():
    snap = make_snapshot(verify_install={
        "ready": False, "ts": "2026-06-01T00:00:00+00:00",
        "checks": [{"check": "A", "status": "PASS"}, {"check": "B", "status": "FAIL"}],
    })
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("install verification FAILED" in r and "B" in r for r in v["red_reasons"])
    assert v["score"] == 60


def test_install_verification_warn_row_is_verdict_neutral():
    """Check F's released-bootstrap facet (decision 2026-09-17).

    In a rehearsal check F reports the Colab bootstrap a reader gets from the
    CURRENT release as a WARN row. A broken release is not evidence against
    shipping the candidate that fixes it, so the row moves nothing.
    """
    snap = make_snapshot(verify_install={
        "ready": True,
        "ts": "2026-06-01T00:00:00+00:00",
        "index": "testpypi",
        "checks": [
            {"check": "F", "status": "WARN",
             "detail": "released Colab bootstrap (autonerves=2026.9.15.1) broken "
                       "for readers: colab gate: corner (autofit/plot.py:95)"},
            {"check": "F", "status": "PASS"},
        ],
    })
    v = compute(snap)
    assert v["verdict"] == "green"
    assert not any("install" in r for r in v["reasons"])


def test_install_verification_fail_beside_warn_is_still_red():
    """The WARN row is advisory; a FAIL row beside it still blocks."""
    snap = make_snapshot(verify_install={
        "ready": False,
        "ts": "2026-06-01T00:00:00+00:00",
        "index": "testpypi",
        "checks": [
            {"check": "F", "status": "WARN", "detail": "released Colab bootstrap ..."},
            {"check": "B", "status": "FAIL", "detail": "pip install failed"},
        ],
    })
    v = compute(snap)
    assert v["verdict"] == "red"
    assert any("install verification FAILED" in r and "B" in r for r in v["red_reasons"])
    # The advisory row is not mistaken for a failure: only B is named.
    assert any(r.endswith("checks B)") for r in v["red_reasons"])


def test_install_verification_stale_is_stale_tier():
    snap = make_snapshot(verify_install={
        "ready": True, "ts": "2026-05-01T00:00:00+00:00",  # ~31d before snapshot ts
        "checks": [],
    })
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("install verification stale" in r for r in v["stale_reasons"])


def test_install_verification_not_run_is_stale_tier():
    snap = make_snapshot()
    snap.pop("verify_install")
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("install verification not run" in r for r in v["stale_reasons"])


def test_install_verification_fresh_pass_is_green():
    # baseline already carries a fresh passing verify_install → stays green.
    v = compute(make_snapshot())
    assert v["verdict"] == "green"
    assert not any("install" in r for r in v["reasons"])


def test_find_links_install_evidence_cannot_satisfy_release_gate():
    snap = make_snapshot(verify_install={
        "ready": True,
        "ts": "2026-06-01T00:00:00+00:00",
        "index": "find-links",
        "checks": [{"check": "B", "status": "PASS"}],
    })

    v = compute(snap)

    assert v["verdict"] == "stale"
    assert v["score"] == 90
    assert any(
        "development-only (find-links" in reason
        for reason in v["stale_reasons"]
    )


def test_install_verification_reasons_name_the_index():
    """A testpypi pass must never read as proof that installing from PyPI works.

    Stage 3 verifies the about-to-ship wheels from TestPyPI, which satisfies this
    leg for a release gate (human decision, 2026-07-15) — but the verdict has to
    say which install path it actually verified.
    """
    stale_snap = make_snapshot(verify_install={
        "ready": True, "ts": "2026-05-01T00:00:00+00:00",  # ~31d before snapshot ts
        "index": "testpypi", "checks": [],
    })
    assert any(
        "install verification stale (testpypi," in r
        for r in compute(stale_snap)["stale_reasons"]
    )

    red_snap = make_snapshot(verify_install={
        "ready": False, "ts": "2026-06-01T00:00:00+00:00", "index": "testpypi",
        "checks": [{"check": "B", "status": "FAIL"}],
    })
    assert any(
        "install verification FAILED (testpypi;" in r
        for r in compute(red_snap)["red_reasons"]
    )


def test_install_verification_without_index_reports_unknown():
    """A sidecar written before `index` existed must not be guessed at."""
    snap = make_snapshot(verify_install={
        "ready": True, "ts": "2026-05-01T00:00:00+00:00", "checks": [],
    })
    assert any(
        "install verification stale (index unknown," in r
        for r in compute(snap)["stale_reasons"]
    )


def test_ingested_stage_verify_install_clears_the_not_run_leg(tmp_path, monkeypatch):
    """The gap this task closes, end to end: Stage 3 pass -> leg satisfied.

    Before this, Stage 3 ran verify_install against the wheels and passed, the
    result was discarded, and readiness reported "install verification not run"
    forever — which held Heart at YELLOW and meant the GREEN-gated nightly could
    never ship unattended.
    """
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    import heart.state as state_mod
    importlib.reload(state_mod)
    import heart.validate as v_mod
    importlib.reload(v_mod)

    stage_artifact = {
        "stage": "integrate",
        "status": "pass",
        "profile": "release",
        "summary": {"passed": 543, "failed": 0, "skipped": 87, "timeout": 0},
        "verify_install": {
            "ts": "2026-07-15T10:00:00+00:00", "ready": True, "index": "testpypi",
            "version": "2026.7.15.1.dev66201",
            "checks": [{"check": "A", "status": "PASS", "detail": "pip install"}],
        },
    }
    src = tmp_path / "artifacts"
    src.mkdir()
    (src / "integrate.json").write_text(json.dumps(stage_artifact))

    v_mod.run([src])

    # readiness reads the sidecar through the snapshot, exactly as in production.
    snap = make_snapshot(
        ts="2026-07-15T12:00:00+00:00",
        validation_report=_green_validation_report("2026-07-15T10:00:00+00:00"),
        verify_install=json.loads((tmp_path / "verify_install.json").read_text()),
    )
    v = compute(snap)
    assert not any("install verification not run" in r for r in v["stale_reasons"])
    assert not any("install" in r for r in v["reasons"])

    importlib.reload(state_mod)
    importlib.reload(v_mod)


# --- release-validation hard gate (M2) -----------------------------------


def test_validation_fresh_pass_matching_source_is_green():
    # baseline carries a fresh passing report whose commit_shas match the HEADs.
    v = compute(make_snapshot())
    assert v["verdict"] == "green"
    assert not any("release validation" in r for r in v["reasons"])


def test_validation_absent_is_stale_tier():
    snap = make_snapshot()
    del snap["validation_report"]
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert not v["red_reasons"]
    assert any("no release validation for current source" in r for r in v["stale_reasons"])


def test_validation_empty_dict_is_stale_tier():
    v = compute(make_snapshot(validation_report={}))
    assert v["verdict"] == "stale"
    assert any("no release validation" in r for r in v["stale_reasons"])


def test_validation_failed_is_red():
    report = _green_validation_report()
    report["release_ready"] = False
    report["stages"]["integrate"] = {"status": "fail", "profile": "release"}
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"
    assert any("release validation FAILED" in r and "integrate" in r for r in v["red_reasons"])
    assert v["score"] == 60  # validation_failed penalty 40


def test_validation_stale_by_sha_is_stale_tier():
    # A report whose commit_shas no longer match the current main HEADs is
    # expired evidence: the source moved on since the rehearsal → freshness
    # tier, not a blocker, not green.
    snap = make_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"]["head_sha"] = "f" * 40  # HEAD moved
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert not v["red_reasons"]
    assert any("source moved since rehearsal" in r and "PyAutoLens" in r
               for r in v["stale_reasons"])


def test_validation_wrong_profile_is_stale_tier():
    report = _green_validation_report()
    report["profile"] = "smoke"
    report["stages"]["integrate"] = {"status": "pass", "profile": "smoke"}
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert any("profile 'smoke' is not 'release'" in r for r in v["stale_reasons"])


def test_validation_stale_by_age_is_stale_tier():
    # passing + matching + release profile, but the rehearsal is >7d old.
    report = _green_validation_report(ts="2026-05-01T00:00:00+00:00")  # ~31d before snap ts
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert any("release validation stale" in r for r in v["stale_reasons"])


def test_validation_no_commit_shas_is_stale_tier():
    report = _green_validation_report()
    report["commit_shas"] = {}
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert any("source unconfirmed" in r for r in v["stale_reasons"])


def test_validation_missing_ts_is_yellow_not_silently_green():
    # Copilot review finding on PyAutoHeart#24: a missing/unparseable `ts`
    # made _age_days() return None, which the old `age is not None and ...`
    # check treated as "not stale" -> fell through to GREEN-eligible. Mirrors
    # the install_verification block's existing "age is None or age > ..." handling.
    report = _green_validation_report()
    del report["ts"]
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert any("release validation stale" in r and "unknown" in r for r in v["stale_reasons"])


def test_validation_partial_sha_confirmation_is_yellow_not_green():
    # Copilot review finding on PyAutoHeart#24: if some gated libraries match
    # and none explicitly mismatch, but at least one gated repo's current HEAD
    # is unknown (missing from the snapshot), the old logic still reached the
    # GREEN-eligible branch. An unknown must never be silently treated as green.
    report = _green_validation_report()
    snap = make_snapshot(validation_report=report)
    del snap["repos"]["PyAutoLens"]["ci_status"]["head_sha"]
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("partially unconfirmed" in r and "PyAutoLens" in r for r in v["stale_reasons"])


def test_validation_ready_unknown_is_stale_tier():
    report = _green_validation_report()
    report["release_ready"] = None
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert any("release validation status unknown" in r for r in v["stale_reasons"])


def test_validation_failed_dominates_and_reds_first():
    report = _green_validation_report()
    report["release_ready"] = False
    report["stages"]["rehearse"] = {"status": "fail"}
    snap = make_snapshot(validation_report=report, script_timing={"red_count": 2})
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["reasons"][0] in v["red_reasons"]


def test_library_off_main_is_red():
    snap = make_snapshot()
    snap["repos"]["PyAutoFit"]["repo_state"]["branch"] = "feature/x"
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["score"] == 85


def test_library_dirty_is_red():
    snap = make_snapshot()
    snap["repos"]["PyAutoFit"]["repo_state"]["dirty_real"] = 3
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["score"] == 85


def test_library_behind_is_red():
    snap = make_snapshot()
    snap["repos"]["PyAutoArray"]["repo_state"]["behind"] = 2
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["score"] == 80


def test_only_timing_regressions_is_yellow():
    v = compute(make_snapshot(script_timing={"red_count": 2, "yellow_count": 5}))
    assert v["verdict"] == "yellow"
    assert v["red_reasons"] == []
    assert v["score"] == 85


def test_old_open_pr_is_yellow():
    snap = make_snapshot()
    snap["repos"]["PyAutoArray"]["open_prs"] = {"open_count": 1, "max_age_days": 10}
    v = compute(snap)
    assert v["verdict"] == "yellow"
    assert any("open PR" in r for r in v["yellow_reasons"])


def test_parked_stale_is_yellow():
    v = compute(make_snapshot(test_run={"ready": True, "parked_stale_count": 3}))
    assert v["verdict"] == "yellow"
    assert any("parked" in r for r in v["yellow_reasons"])


def test_missing_test_run_is_stale_unknown_not_crash():
    snap = make_snapshot()
    del snap["test_run"]
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("unknown" in r for r in v["stale_reasons"])
    assert v["score"] == 90


REQ_WF = {
    "workspaces": ["Smoke Tests", "Navigator Check"],
    "workspaces_test": ["Smoke Tests"],
    "howto": ["Smoke Tests", "Navigator Check"],
    "libraries": ["Tests"],
}


def _ws_ci(group, **wf_conclusions):
    """A ci_status sidecar for a workspace repo with given workflow conclusions."""
    return {
        "group": group,
        "workflows": {
            name: {"conclusion": concl, "status": "completed", "on_head": True}
            for name, concl in wf_conclusions.items()
        },
    }


def _compute_ws(snap):
    return readiness.compute(snap, libraries=LIBS, required_workflows=REQ_WF)


def test_workspace_red_smoke_with_green_url_is_red():
    """Headline gate of the spec: a red workspace smoke_tests on main is a
    release blocker even though a (non-required) url_check is green."""
    snap = make_snapshot()
    snap["repos"]["autolens_workspace"] = {
        "ci_status": _ws_ci(
            "workspaces",
            **{"Smoke Tests": "failure", "Navigator Check": "success", "url_check": "success"},
        )
    }
    v = _compute_ws(snap)
    assert v["verdict"] == "red"
    assert any("autolens_workspace" in r and "Smoke Tests" in r for r in v["red_reasons"])


def test_workspace_all_required_green_is_green():
    snap = make_snapshot()
    snap["repos"]["autolens_workspace"] = {
        "ci_status": _ws_ci("workspaces", **{"Smoke Tests": "success", "Navigator Check": "success"})
    }
    v = _compute_ws(snap)
    assert v["verdict"] == "green"


def test_howto_navigator_failure_is_red():
    snap = make_snapshot()
    snap["repos"]["HowToLens"] = {
        "ci_status": _ws_ci("howto", **{"Smoke Tests": "success", "Navigator Check": "failure"})
    }
    v = _compute_ws(snap)
    assert v["verdict"] == "red"
    assert any("HowToLens" in r and "Navigator Check" in r for r in v["red_reasons"])


def test_workspace_test_smoke_failure_is_red():
    snap = make_snapshot()
    snap["repos"]["autolens_workspace_test"] = {
        "ci_status": _ws_ci("workspaces_test", **{"Smoke Tests": "failure"})
    }
    assert _compute_ws(snap)["verdict"] == "red"


def test_workspace_in_progress_required_is_not_red():
    # In-progress / not-concluded required workflow is unknown, never a hard RED
    # (mirrors the library gate which does not RED on an empty conclusion).
    snap = make_snapshot()
    snap["repos"]["autolens_workspace"] = {
        "ci_status": _ws_ci("workspaces", **{"Smoke Tests": "", "Navigator Check": "success"})
    }
    v = _compute_ws(snap)
    assert v["verdict"] == "green"
    assert not v["red_reasons"]


def test_workspace_skipped_required_is_not_red():
    # `skipped` is a non-event (e.g. path filter), not a failure.
    snap = make_snapshot()
    snap["repos"]["autolens_workspace"] = {
        "ci_status": _ws_ci("workspaces", **{"Smoke Tests": "skipped", "Navigator Check": "success"})
    }
    assert _compute_ws(snap)["verdict"] != "red"


def test_workspace_ci_fallback_to_rolled_conclusion():
    # Pre-structured sidecar (no `workflows` dict) → fall back to top-level
    # rolled-up conclusion.
    snap = make_snapshot()
    snap["repos"]["autogalaxy_workspace"] = {
        "ci_status": {"group": "workspaces", "conclusion": "failure"}
    }
    assert _compute_ws(snap)["verdict"] == "red"


def test_library_group_not_double_gated_by_workspace_loop():
    # A library carrying a ci_status.group of "libraries" must not be processed
    # by the workspace loop (it is gated by the library loop only).
    snap = make_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"] = {"group": "libraries", "conclusion": "success",
                                                "head_sha": SHAS["PyAutoLens"],
                                                "workflows": {"Tests": {"conclusion": "success",
                                                              "status": "completed", "on_head": True}}}
    v = _compute_ws(snap)
    assert v["verdict"] == "green"


def test_red_dominates_yellow():
    snap = make_snapshot(script_timing={"red_count": 3})
    snap["repos"]["PyAutoLens"]["ci_status"]["conclusion"] = "failure"
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["red_reasons"] and v["yellow_reasons"]
    assert v["reasons"][0] in v["red_reasons"]


def test_missing_library_is_stale_unknown():
    snap = make_snapshot()
    del snap["repos"]["PyAutoNerves"]
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert any("PyAutoNerves" in r and "unknown" in r for r in v["stale_reasons"])


def test_empty_snapshot_not_green_no_crash():
    v = readiness.compute({}, libraries=LIBS)
    assert v["verdict"] == "stale"   # all-unknown evidence gaps, never green on no data
    assert v["stale_reasons"] and not v["red_reasons"] and not v["yellow_reasons"]
    assert v["score"] < 100
    json.dumps(v)


# --- the freshness tier's own semantics --------------------------------------


def test_yellow_dominates_stale_and_reason_order():
    # A genuine warning (timing regression) + an evidence gap (verify_install
    # never run) → YELLOW, with reasons ordered red + yellow + stale.
    snap = make_snapshot(script_timing={"red_count": 1})
    snap.pop("verify_install")
    v = compute(snap)
    assert v["verdict"] == "yellow"
    assert v["yellow_reasons"] and v["stale_reasons"]
    assert v["reasons"] == v["red_reasons"] + v["yellow_reasons"] + v["stale_reasons"]


def test_stale_never_masks_last_known_bad():
    # An old FAILING validation report stays YELLOW — expiry only applies to
    # passing evidence. The freshness tier must never be a skip lever.
    snap = make_snapshot(test_run={"ready": False, "failed": 5,
                                   "run_label": "old", "ts": "2026-05-01T00:00:00+00:00"})
    v = compute(snap)
    assert v["verdict"] == "yellow"
    assert any("workspace validation not passing" in r for r in v["yellow_reasons"])
    assert not any("test run" in r for r in v["stale_reasons"])


def test_multiple_evidence_gaps_is_single_stale_verdict():
    snap = make_snapshot()
    snap.pop("verify_install")
    del snap["validation_report"]
    v = compute(snap)
    assert v["verdict"] == "stale"
    assert len(v["stale_reasons"]) == 2
    assert not v["yellow_reasons"] and not v["red_reasons"]


def test_score_clamped_to_zero_floor():
    snap = make_snapshot(test_run={"ready": False})
    for lib in LIBS:
        snap["repos"][lib]["ci_status"]["conclusion"] = "failure"
        snap["repos"][lib]["repo_state"] = {"branch": "x", "dirty_real": 9, "behind": 9}
    v = compute(snap)
    assert v["verdict"] == "red"
    assert v["score"] >= 0


def test_score_caps_prevent_single_gate_zeroing():
    # All 5 libs behind → behind penalty capped at 40 → score 60, not 0.
    snap = make_snapshot()
    for lib in LIBS:
        snap["repos"][lib]["repo_state"]["behind"] = 5
    v = compute(snap)
    assert v["score"] == 60


def test_legacy_dirty_files_field_counts():
    snap = make_snapshot()
    snap["repos"]["PyAutoFit"]["repo_state"] = {"branch": "main", "dirty_files": 4}
    v = compute(snap)
    assert v["verdict"] == "red"  # fallback path


def test_malformed_version_skew_is_skipped():
    for bad in (None, [], {"workspaces": None}, {"workspaces": ["x"]}):
        v = compute(make_snapshot(version_skew=bad))
        assert v["verdict"] in ("green", "yellow", "red")  # no crash


def test_run_writes_release_ready_json(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    import heart.state as state_mod
    importlib.reload(state_mod)
    import heart.readiness as r_mod
    importlib.reload(r_mod)
    # seed a state.json
    (tmp_path / "state.json").write_text(json.dumps(make_snapshot()))
    v = r_mod.run()
    out = tmp_path / "release_ready.json"
    assert out.is_file()
    assert json.loads(out.read_text())["verdict"] == v["verdict"]
    assert [p for p in tmp_path.iterdir() if ".tmp" in p.name] == []
    # restore modules for other tests
    importlib.reload(state_mod)
    importlib.reload(r_mod)


def test_run_with_no_state_cache_still_writes(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv("HEART_STATE_DIR", str(tmp_path))
    import heart.state as state_mod
    importlib.reload(state_mod)
    import heart.readiness as r_mod
    importlib.reload(r_mod)
    v = r_mod.run()
    assert (tmp_path / "release_ready.json").is_file()
    # empty state = all-unknown evidence gaps -> the freshness tier
    assert v["verdict"] == "stale"
    importlib.reload(state_mod)
    importlib.reload(r_mod)


def test_render_block_no_color_is_plain(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    lines = readiness.render_block(compute(make_snapshot()))
    text = "\n".join(lines)
    assert "RELEASE READINESS" in text
    assert "GREEN" in text
    assert "\033[" not in text


def test_manifest_drift_is_yellow_not_red():
    snap = make_snapshot(manifest_drift={
        "available": True,
        "problem_count": 2,
        "checks": {
            "ensure_workspace_labels.sh": {"ok": False, "problems": ["a", "b"]},
            "local checkout origins": {"ok": True, "problems": []},
        },
    })
    v = compute(snap)
    assert v["verdict"] == "yellow"
    assert v["red_reasons"] == []
    assert any("manifest drift" in r for r in v["yellow_reasons"])


def test_manifest_drift_unavailable_stays_green():
    snap = make_snapshot(manifest_drift={"available": False, "reason": "missing", "checks": {}})
    v = compute(snap)
    assert v["verdict"] == "green"


def _wf_drift(**overrides):
    row = {
        "name": "autolens_workspace",
        "group": "workspaces",
        "required": ["Smoke Tests", "Navigator Check"],
        "present": ["Smoke Tests"],
        "missing": ["Navigator Check"],
        "error": "",
    }
    row.update(overrides)
    return {"available": True, "checked": 1, "repos": [row],
            "missing_count": len(row["missing"]),
            "error_count": 1 if row["error"] else 0}


def test_missing_required_workflow_is_yellow_not_red():
    """A gate that is not wired up is a configuration finding, not red CI."""
    v = compute(make_snapshot(required_workflow_drift=_wf_drift()))
    assert v["verdict"] == "yellow"
    assert v["red_reasons"] == []
    assert any(
        "autolens_workspace" in r and "Navigator Check" in r
        for r in v["yellow_reasons"]
    )


def test_required_workflows_all_present_stays_green():
    v = compute(make_snapshot(required_workflow_drift=_wf_drift(
        present=["Smoke Tests", "Navigator Check"], missing=[])))
    assert v["verdict"] == "green"


def test_required_workflow_drift_unavailable_stays_green():
    """No `gh` (the web/mobile session) is a skip, not a finding."""
    v = compute(make_snapshot(required_workflow_drift={
        "available": False, "reason": "gh not installed", "repos": [],
        "missing_count": 0}))
    assert v["verdict"] == "green"


def test_unreadable_workflow_list_is_stale_not_an_implied_pass():
    """Without this, a missing gate would hide behind a failed fetch."""
    v = compute(make_snapshot(required_workflow_drift=_wf_drift(
        present=[], missing=[], error="HTTP 403")))
    assert v["verdict"] == "stale"
    assert any("required workflows unverified" in r for r in v["stale_reasons"])
    assert any(
        d["key"] == "required_workflow_unknown" for d in v["stale_details"]
    )


# ---------------------------------------------------------------------------
# release-ci profile (the scheduled-nightly gate — design §5 in
# PyAutoHands/docs/nightly_release_design.md). The driver assembles a snapshot
# in CI with no dev box: cloud-refreshable evidence only.
# ---------------------------------------------------------------------------

def make_ci_snapshot(**overrides) -> dict:
    """What the nightly driver assembles in CI: library ci_status (no
    repo_state), the release-validation report, verify_install — none of the
    dev-box-local slices (test_run cache, version_skew, script_timing, ...)."""
    snap = {
        "ts": "2026-06-01T00:00:00+00:00",
        "repos": {
            lib: {"ci_status": {"conclusion": "success", "head_sha": SHAS[lib]}}
            for lib in LIBS
        },
        "verify_install": {"ready": True, "ts": "2026-06-01T00:00:00+00:00",
                           "version": "2026.6.1.1", "checks": []},
        "validation_report": _green_validation_report(),
    }
    snap.update(overrides)
    # fresh App push-credential proof for every library, dated at the
    # snapshot's own ts (so an overridden ts never ages it into a gap)
    snap.setdefault("token_push", _green_token_push(snap["ts"]))
    return snap


def compute_ci(snap):
    return readiness.compute(snap, libraries=LIBS, profile="release-ci")


def test_release_ci_local_gaps_are_na_not_blocking():
    # The same snapshot is STALE on the default profile (missing local test_run
    # cache) but GREEN under release-ci — the gap is scoped out, loudly.
    snap = make_ci_snapshot()
    assert readiness.compute(snap, libraries=LIBS)["verdict"] == "stale"
    v = compute_ci(snap)
    assert v["verdict"] == "green"
    assert v["profile"] == "release-ci"
    assert any("test run" in r for r in v["na_reasons"])
    assert any("not observed in this snapshot" in r for r in v["na_reasons"])
    assert v["stale_reasons"] == []


def test_release_ci_missing_validation_report_still_blocks():
    snap = make_ci_snapshot()
    del snap["validation_report"]
    v = compute_ci(snap)
    assert v["verdict"] == "stale"
    assert any("no release validation" in r for r in v["stale_reasons"])


def test_release_ci_missing_verify_install_still_blocks():
    snap = make_ci_snapshot()
    del snap["verify_install"]
    v = compute_ci(snap)
    assert v["verdict"] == "stale"
    assert any("install verification not run" in r for r in v["stale_reasons"])


def test_release_ci_adverse_local_evidence_still_counts():
    # A present-and-failing local signal is never scoped out: adverse evidence
    # stays yellow/red under every profile.
    snap = make_ci_snapshot(test_run={"ready": False, "failed": 3, "run_label": "x"})
    v = compute_ci(snap)
    assert v["verdict"] == "yellow"
    assert any("workspace validation not passing" in r for r in v["yellow_reasons"])


def test_release_ci_library_ci_failure_is_red():
    snap = make_ci_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"]["conclusion"] = "failure"
    v = compute_ci(snap)
    assert v["verdict"] == "red"


def test_release_ci_stale_validation_sha_still_blocks():
    # Source moved since the rehearsal → stale under release-ci too: the
    # required evidence must match the exact source about to ship.
    snap = make_ci_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"]["head_sha"] = "f" * 40
    v = compute_ci(snap)
    assert v["verdict"] == "stale"
    assert any("source moved since rehearsal" in r for r in v["stale_reasons"])


def test_default_profile_output_is_unchanged_shape():
    # Default profile: verdict/reasons exactly as before; the additive keys are
    # inert ("default", empty na list).
    v = readiness.compute(make_snapshot(), libraries=LIBS)
    assert v["verdict"] == "green"
    assert v["profile"] == "default"
    assert v["na_reasons"] == []


# --- release validation: the fail/incomplete split --------------------------
#
# `test_validation_failed_is_red` above is the control for these: it sets a
# genuinely failed stage and must keep reporting RED, unmodified.


def test_validation_incomplete_is_stale_not_red():
    """A green integrate-only ingest is an evidence gap, not a failure.

    The tick's auto-ingest folds an integrate-only stage report, which can never
    carry a `rehearse` stage, so `release_ready` is false by construction. This
    used to be graded RED `release validation FAILED` on a run where nothing
    failed at all.
    """
    report = _green_validation_report()
    # release_ready deliberately left True: this pins that the *discriminator*
    # drives the verdict. With it False the legacy fallback would reach STALE
    # even if the readiness change were reverted, so the test would prove
    # nothing.
    report["validation_outcome"] = "incomplete"
    report["stages"] = {"integrate": {"status": "pass", "profile": "release"}}
    report["failures"] = []
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert v["red_reasons"] == []
    assert any("release validation incomplete" in r for r in v["stale_reasons"])


def test_validation_incomplete_reason_routes_in_health_agent():
    """The reason text must stay matchable by the Health Agent classifier.

    `health.sh` maps a reason to the `validate` capability by matching
    "release validation" / "validation report"; a reason matching neither falls
    through to `unknown` and recommends a bare tick, which cannot repair this.
    """
    report = _green_validation_report()
    report["release_ready"] = False
    report["validation_outcome"] = "incomplete"
    v = compute(make_snapshot(validation_report=report))
    reasons = [r for r in v["stale_reasons"] if "incomplete" in r]
    assert reasons
    assert all("release validation" in r for r in reasons)


def test_validation_outcome_fail_is_red():
    report = _green_validation_report()
    report["release_ready"] = False
    report["validation_outcome"] = "fail"
    report["stages"]["integrate"] = {"status": "fail", "profile": "release"}
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"
    assert any("release validation FAILED" in r for r in v["red_reasons"])


def test_validation_legacy_false_without_discriminator_stays_red():
    """No `validation_outcome` field at all: fail closed.

    Pre-existing reports carry no discriminator, so `false` cannot be told apart
    from a real failure and must keep blocking.
    """
    report = _green_validation_report()
    report["release_ready"] = False
    report.pop("validation_outcome", None)
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"
    assert any("release validation FAILED" in r for r in v["red_reasons"])


def test_validation_outcome_overrides_stale_release_ready_true():
    """An explicit `fail` blocks even if the legacy boolean says ready."""
    report = _green_validation_report()
    report["release_ready"] = True
    report["validation_outcome"] = "fail"
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"


def test_validation_incomplete_is_stale_even_when_release_ready_is_false():
    """The common shape: both fields set, discriminator decides."""
    report = _green_validation_report()
    report["release_ready"] = False
    report["validation_outcome"] = "incomplete"
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "stale"
    assert v["red_reasons"] == []


def test_validation_outcome_pass_contradicting_release_ready_false_is_red():
    """Contradictory fields are untrustworthy evidence — believe the pessimist."""
    report = _green_validation_report()
    report["release_ready"] = False
    report["validation_outcome"] = "pass"
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"
    assert any("release validation FAILED" in r for r in v["red_reasons"])


def test_validation_malformed_discriminator_is_red_even_with_legacy_true():
    """Present-but-unrecognised must not fall back to the optimistic boolean."""
    report = _green_validation_report()
    report["release_ready"] = True
    report["validation_outcome"] = "PASS"
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"
    assert any("release validation FAILED" in r for r in v["red_reasons"])


def test_native_pass_report_is_green_and_keeps_the_fidelity_checks():
    """The green path on the NATIVE schema, not via the legacy fallback.

    The baseline fixture predates `validation_outcome`, so without this the
    green-path tests would only ever exercise the compatibility branch.
    """
    report = _green_validation_report()
    report["validation_outcome"] = "pass"
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "green"

    # ...and the fidelity checks the `pass` branch owns still fire.
    stale_src = _green_validation_report()
    stale_src["validation_outcome"] = "pass"
    stale_src["commit_shas"]["PyAutoLens"] = "9" * 40
    v2 = compute(make_snapshot(validation_report=stale_src))
    assert any("source moved since rehearsal" in r for r in v2["stale_reasons"])

    wrong_profile = _green_validation_report()
    wrong_profile["validation_outcome"] = "pass"
    wrong_profile["profile"] = "smoke"
    v3 = compute(make_snapshot(validation_report=wrong_profile))
    assert any("is not 'release'" in r for r in v3["stale_reasons"])


@pytest.mark.parametrize("stages", [[{"stage": "integrate"}], "a-string", 42, None])
def test_malformed_stages_never_raises(stages):
    """`compute` promises never to raise on partial/malformed data.

    `(x or {}).items()` catches an EMPTY list but not a populated one, so the
    guard has to be an isinstance check.
    """
    report = _green_validation_report()
    report["release_ready"] = False
    report["validation_outcome"] = "fail"
    report["stages"] = stages
    v = compute(make_snapshot(validation_report=report))
    assert v["verdict"] == "red"


# --- CI query failure is an explicit unknown, never a silent pass ----------

def test_library_ci_fetch_error_is_stale_not_green():
    """A failed CI query means no evidence. It must be said out loud rather
    than leaving the repo looking healthy — the release gate leans on this."""
    snap = make_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"] = {
        "conclusion": "", "status": "unavailable", "error": "unknown flag: --branch",
    }
    v = compute(snap)
    assert v["verdict"] != "green"
    assert any("PyAutoLens" in r and "unavailable" in r for r in v["stale_reasons"])


def test_library_ci_fetch_error_is_not_counted_as_red():
    """Unknown is not the same as failing: an unreachable API must not fake a red."""
    snap = make_snapshot()
    snap["repos"]["PyAutoLens"]["ci_status"] = {
        "conclusion": "", "status": "unavailable", "error": "boom",
    }
    v = compute(snap)
    assert not any("PyAutoLens" in r for r in v["red_reasons"])


# --- every gap says which check produced it ---------------------------------

def test_stale_details_carry_the_gate_key_beside_each_reason():
    """A surface must be able to look up the check that closes a gap. The key
    is the gap's machine-readable identity; the sentence is for humans."""
    snap = make_snapshot()
    del snap["verify_install"]
    del snap["validation_report"]
    v = compute(snap)

    assert v["verdict"] == "stale"
    # index for index with the flat list, which is unchanged
    assert [d["text"] for d in v["stale_details"]] == v["stale_reasons"]
    by_key = {d["key"]: d["text"] for d in v["stale_details"]}
    assert by_key["install_unknown"] == "install verification not run"
    assert by_key["validation_absent"] == "no release validation for current source"


def test_stale_details_are_empty_when_nothing_is_stale():
    v = compute(make_snapshot())
    assert v["verdict"] == "green"
    assert v["stale_details"] == []


def test_release_ci_profile_files_no_details_for_out_of_scope_evidence():
    """Under release-ci a dev-box-local gap is `na`, not stale — so it earns no
    remedy chip either."""
    snap = make_snapshot()
    del snap["test_run"]
    v = compute_ci(snap)

    assert not any(d["key"] == "test_unknown" for d in v["stale_details"])
    assert any("test run status unknown" in r for r in v["na_reasons"])


@pytest.mark.parametrize("conclusion, expected", [("success", "green"), ("failure", "red")])
def test_pipeline_required_smoke_gates_release(conclusion, expected):
    snap = make_snapshot()
    snap["repos"]["PipelineA"] = {
        "ci_status": _ws_ci("pipelines", **{"Smoke Tests": conclusion})
    }
    verdict = compute(snap)
    assert verdict["verdict"] == expected
    if expected == "red":
        assert "PipelineA: Smoke Tests failure on main" in verdict["red_reasons"]


# ---------------------------------------------------------------------------
# release push credential (heart/checks/token_push.py sidecar)
# ---------------------------------------------------------------------------

def test_token_push_all_pushable_and_fresh_is_green():
    v = compute(make_snapshot())
    assert v["verdict"] == "green"
    assert not any("push credential" in r for r in v["reasons"])


def test_token_push_refused_is_red():
    tp = _green_token_push()
    tp["repos"]["PyAutoArray"] = {"ls_remote": True, "push": False,
                                  "error": "push --dry-run: 403"}
    v = compute(make_snapshot(token_push=tp))
    assert v["verdict"] == "red"
    assert any("push credential refused" in r and "PyAutoArray" in r
               and "pyautolabs-bot" in r for r in v["red_reasons"])


def test_token_push_not_run_is_stale_tier():
    v = compute(make_snapshot(token_push={}))
    assert v["verdict"] == "stale"
    assert any("push credential check not run" in r for r in v["stale_reasons"])
    assert any(d["key"] == "token_push_unknown" for d in v["stale_details"])


def test_token_push_older_than_48h_is_stale_tier():
    tp = _green_token_push("2026-05-29T00:00:00+00:00")  # 72 h before snapshot ts
    v = compute(make_snapshot(token_push=tp))
    assert v["verdict"] == "stale"
    assert any("push credential check stale" in r and "72h" in r for r in v["stale_reasons"])
    assert any(d["key"] == "token_push_stale" for d in v["stale_details"])


def test_token_push_library_missing_is_stale_not_pass():
    tp = _green_token_push()
    del tp["repos"]["PyAutoLens"]
    v = compute(make_snapshot(token_push=tp))
    assert v["verdict"] == "stale"
    assert any("unverified" in r and "PyAutoLens" in r for r in v["stale_reasons"])


def test_token_push_refusal_dominates_staleness():
    tp = _green_token_push("2026-05-01T00:00:00+00:00")
    tp["repos"]["PyAutoFit"]["push"] = False
    v = compute(make_snapshot(token_push=tp))
    assert v["verdict"] == "red"
    assert not any("push credential check stale" in r for r in v["stale_reasons"])


# --- the development-ship scope reads the live dependency graph (#340) -------

def test_live_dependency_graph_gives_each_library_its_downstream_dependants():
    deps = readiness.load_dependencies()
    # PyAutoReduce is standalone: nothing here is upstream or downstream of it.
    assert readiness.dependants_of(["PyAutoNerves"], deps) == set(LIBS) - {"PyAutoNerves", "PyAutoReduce"}
    assert readiness.dependants_of(["PyAutoReduce"], deps) == set()
    assert readiness.dependants_of(["PyAutoFit"], deps) == {"PyAutoGalaxy", "PyAutoLens", "PyAutoCTI"}
    assert readiness.dependants_of(["PyAutoArray"], deps) == {"PyAutoGalaxy", "PyAutoLens", "PyAutoCTI"}
    assert readiness.dependants_of(["PyAutoGalaxy"], deps) == {"PyAutoLens"}
    assert readiness.dependants_of(["PyAutoLens"], deps) == set()
    assert readiness.dependants_of(["PyAutoCTI"], deps) == set()


def test_live_dependency_graph_names_only_polled_libraries():
    deps = readiness.load_dependencies()
    libs = set(readiness.load_library_names())
    assert set(deps) <= libs
    assert {u for ups in deps.values() for u in ups} <= libs


def test_live_dev_ship_for_a_library_branch_blocks_on_a_dependants_ci_only():
    snap = make_snapshot()
    snap["repos"]["PyAutoGalaxy"]["ci_status"]["conclusion"] = "failure"
    snap["repos"]["PyAutoLens"]["repo_state"]["behind"] = 3   # checkout state: shown
    now = readiness._parse_ts(snap["ts"])
    fit = readiness.dev_ship(snap, ["PyAutoFit"], now=now, libraries=LIBS)
    assert fit["verdict"] == "red"
    assert fit["red_reasons"] == ["PyAutoGalaxy: CI failure"]
    lens = readiness.dev_ship(snap, ["PyAutoLens"], now=now, libraries=LIBS)
    assert lens["verdict"] == "green"
    assert {"severity": "red", "text": "PyAutoLens: 3 commit(s) behind origin"} in lens["shown_reasons"]


def test_missing_dependency_graph_fails_loudly(tmp_path):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text("repos: {}\n")
    with pytest.raises(ValueError):
        readiness.load_dependencies(cfg)


def test_live_excluded_repos_are_known_but_read_not_polled():
    import yaml
    excluded = yaml.safe_load(readiness.CONFIG_PATH.read_text())["excluded"]
    groups = readiness.load_repo_groups()
    known = set(readiness.load_known_repo_names())
    assert set(excluded) <= known
    s = readiness.dev_scope(excluded[:2], readiness.load_dependencies(),
                            known=list(groups), universe=sorted(known))
    assert s["not_polled"] == excluded[:2]


def test_live_typo_in_a_repo_name_is_a_usage_error():
    with pytest.raises(ValueError, match="PyAutoFitt"):
        readiness.dev_ship(make_snapshot(), ["PyAutoFitt"])


def test_live_release_scope_workflows_cover_the_release_gate_workflows():
    rs = readiness.load_release_scope_workflows()
    assert {"Release Integrate", "Workspace Smoke", "Python Version Matrix",
            "Nightly Release"} <= rs


def test_live_every_polled_advisory_repo_declares_its_ci_workflows():
    """An undeclared advisory repo reads STALE at every ship; keep the
    declaration complete for the polled set, and naming only polled repos."""
    groups = readiness.load_repo_groups()
    ciw = readiness.load_ci_workflows()
    gated = {"libraries"} | set(readiness.GATED_WORKSPACE_GROUPS)
    advisory = {n for n, g in groups.items() if g not in gated}
    assert advisory == set(ciw)
    rs = readiness.load_release_scope_workflows()
    assert not any(set(w) & rs for w in ciw.values())


def test_live_not_heart_gated_names_are_unpolled_excluded_repos():
    """PyAutoHeart#343: the ruled categories resolved to names; every one is
    unpolled and in `excluded:`, and the list is a strict subset of it (a
    repo with no CI stays out — the merge guard would park it anyway)."""
    import yaml
    excluded = set(yaml.safe_load(readiness.CONFIG_PATH.read_text())["excluded"])
    ng = readiness.load_not_heart_gated()
    assert len(ng) >= 7 and set(ng) < excluded
    assert not set(ng) & set(readiness.load_repo_groups())
    v = readiness.dev_ship(make_snapshot(), [ng[0]])
    assert v["gate_deferred"] == [ng[0]]
    assert not any("not polled" in r for r in v["stale_reasons"])


def test_not_heart_gated_refuses_a_polled_or_unexcluded_name(tmp_path):
    cfg = tmp_path / "repos.yaml"
    cfg.write_text("repos:\n  libraries:\n    - {name: LibA, owner: o}\n"
                   "excluded: [Bench]\nnot_heart_gated: [LibA]\n")
    with pytest.raises(ValueError, match="LibA"):
        readiness.load_not_heart_gated(cfg)
    cfg.write_text("repos: {}\nexcluded: [Bench]\nnot_heart_gated: [Other]\n")
    with pytest.raises(ValueError, match="Other"):
        readiness.load_not_heart_gated(cfg)
