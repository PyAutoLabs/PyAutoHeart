"""tests/test_dashboard.py — the one unified renderer.

Covers each fmt, the staleness path, the cloud-only "unobserved check" path,
and — crucially — the *unify invariant*: term/oneline/md/json rendered from one
fixture snapshot must report the SAME verdict/score. The surfaces are all
projections of one :class:`~heart.dashboard.Board`, so they cannot disagree.
"""

from __future__ import annotations

import datetime
import json
import re

import pytest

from heart import dashboard

LIBS = ["PyAutoNerves", "PyAutoFit", "PyAutoArray", "PyAutoGalaxy", "PyAutoLens"]
TS = "2026-06-01T00:00:00+00:00"


def _lib(concl: str = "success", branch: str = "main") -> dict:
    return {
        "ci_status": {"conclusion": concl, "group": "libraries"},
        "repo_state": {"group": "libraries", "branch": branch, "dirty_real": 0, "behind": 0},
    }


def make_snapshot(**overrides) -> dict:
    snap = {
        "ts": TS,
        "repos": {
            **{lib: _lib() for lib in LIBS},
            "autolens_workspace": {
                "ci_status": {"conclusion": "success", "group": "workspaces"},
                "repo_state": {"group": "workspaces", "branch": "main", "dirty_real": 0},
                "open_prs": {"open_count": 1, "max_age_days": 3},
            },
        },
        "script_timing": {"red_count": 0, "yellow_count": 0, "green_count": 10},
        "test_run": {"ready": True, "passed": 100, "failed": 0, "parked_stale_count": 0,
                     "run_label": "2026.6.1"},
        "version_skew": {"workspaces": [{"workspace": "autolens_workspace", "status": "OK"}]},
        "validation_report": {
            "release_ready": True, "testpypi_version": "2026.6.1.1.dev100",
            "profile": "release", "stages": {"rehearse": {"status": "pass"},
                                             "integrate": {"status": "pass"}},
            "ts": TS,
        },
    }
    snap.update(overrides)
    return snap


def make_verdict(verdict: str = "green", score: int = 100, **kw) -> dict:
    return {
        "verdict": verdict,
        "score": score,
        "red_reasons": kw.get("red_reasons", []),
        "yellow_reasons": kw.get("yellow_reasons", []),
        "ts": TS,
    }


# A `now` close to the snapshot ts so the board is fresh by default.
FRESH_NOW = datetime.datetime(2026, 6, 1, 0, 1, 0, tzinfo=datetime.timezone.utc)
STALE_NOW = datetime.datetime(2026, 6, 3, 0, 0, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture(autouse=True)
def _no_color(monkeypatch):
    # Deterministic, colour-free strings so the extractors below are stable.
    monkeypatch.setenv("NO_COLOR", "1")


# --- each fmt renders --------------------------------------------------------
@pytest.mark.parametrize("fmt", ["term", "oneline", "md", "html", "json"])
def test_each_fmt_renders(fmt):
    out = dashboard.render(make_snapshot(), make_verdict(), fmt=fmt, now=FRESH_NOW)
    assert isinstance(out, str) and out.strip()


def test_json_is_valid_and_carries_verdict():
    out = dashboard.render(make_snapshot(), make_verdict("yellow", 78), fmt="json", now=FRESH_NOW)
    d = json.loads(out)
    assert d["verdict"] == "yellow"
    assert d["score"] == 78
    assert d["schema_version"] == dashboard.SCHEMA_VERSION
    assert d["stale"] is False
    assert any(s["key"] == "libraries" for s in d["sections"])


def test_html_is_self_contained():
    out = dashboard.render(make_snapshot(), make_verdict("red", 30,
                           red_reasons=["PyAutoLens: CI failure"]), fmt="html", now=FRESH_NOW)
    assert out.lstrip().startswith("<!doctype html>")
    assert "RED" in out
    # The header links the markdown twin and the repository front door. The
    # expected owner comes from the same declared config surface the renderer
    # reads (the tenant firewall keeps org literals out of organ code). The
    # shared Brain theme may restyle the markdown link (PyAutoBrain#499 renders
    # it as an icon), so assert the href survives rather than the label text.
    assert 'href="dashboard.md"' in out
    gh_owner = dashboard.REPO_OWNERS["PyAutoHeart"]
    assert f'<a href="https://github.com/{gh_owner}/PyAutoHeart">PyAutoHeart</a>' in out
    assert 'GitHub Page</a>' not in out
    # No external ASSETS (renders anywhere, loads nothing remote): no src=, no
    # <link>, no fetches. Inline <script> is allowed — the one-tap 📋 copy
    # buttons need the clipboard API — and outbound <a href> links are
    # navigation, not asset loads.
    assert "src=" not in out and "<link" not in out.lower()
    assert "fetch(" not in out and "XMLHttpRequest" not in out
    lowered = out.lower()
    assert '<script src' not in lowered and "import(" not in out
    # Evidence URLs may also occur in prompt text/data-cmd. Those are inert;
    # check actual attributes rather than treating all text as asset loads.
    from html.parser import HTMLParser

    class Attributes(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for name, value in attrs:
                if value and re.search(r"https?://", value):
                    assert name in {"href", "data-cmd"}, (tag, name)

    Attributes().feed(out)


# --- the unify invariant -----------------------------------------------------
def _extract(out: str, fmt: str) -> tuple[str, int]:
    if fmt == "json":
        d = json.loads(out)
        return dashboard._VERDICT_WORD[d["verdict"]], int(d["score"])
    word = re.search(r"\b(RED|YELLOW|GREEN)\b", out).group(1)
    score = int(re.search(r"(?:score |·\s*|[A-Z] )(\d+)", out).group(1))
    return word, score


@pytest.mark.parametrize("verdict,score", [("green", 100), ("yellow", 64), ("red", 22)])
def test_unify_invariant_verdict_and_score_agree(verdict, score):
    snap = make_snapshot()
    v = make_verdict(verdict, score,
                     red_reasons=["a blocker"] if verdict == "red" else [],
                     yellow_reasons=["a warning"] if verdict != "green" else [])
    board = dashboard.build_board(snap, v, now=FRESH_NOW)
    doc = dashboard.to_dict(board)
    assert doc["verdict"] == verdict and doc["score"] == score
    for fmt in ("term", "oneline", "md", "html"):
        out = dashboard.render(snap, v, fmt=fmt, now=FRESH_NOW)
        assert str(board.monitoring["score"]) in out
        assert dashboard._VERDICT_WORD[verdict] in out


# --- staleness path ----------------------------------------------------------
def test_stale_board_flags_itself_in_every_fmt():
    snap = make_snapshot()
    v = make_verdict()
    board = dashboard.build_board(snap, v, now=STALE_NOW)
    assert board.stale is True

    term = dashboard.render(snap, v, fmt="term", now=STALE_NOW)
    assert "stale" in term.lower()
    one = dashboard.render(snap, v, fmt="oneline", now=STALE_NOW)
    assert "stale" in one.lower()
    md = dashboard.render(snap, v, fmt="md", now=STALE_NOW)
    assert "stale" in md.lower()
    d = json.loads(dashboard.render(snap, v, fmt="json", now=STALE_NOW))
    assert d["stale"] is True


def test_fresh_board_not_stale():
    board = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    assert board.stale is False


def test_find_links_install_pass_is_warned_as_development_only():
    snap = make_snapshot(verify_install={
        "ready": True,
        "index": "find-links",
        "ts": TS,
        "checks": [{"check": "B", "status": "PASS"}],
    })

    board = dashboard.build_board(snap, make_verdict("stale", 90), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "verify_install")

    assert section.state == dashboard.WARN
    assert "development-only (find-links" in section.summary


def test_test_run_cloud_conclusion_only_hides_fabricated_zeros():
    # The legacy cloud-only sidecar shape: red conclusion, no count evidence.
    snap = make_snapshot(test_run={
        "ready": False, "passed": 0, "failed": 0, "skipped": 0,
        "source": "cloud", "run_label": "cloud#30516167217"})

    board = dashboard.build_board(snap, make_verdict("yellow", 70), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "test_run")

    assert section.state == dashboard.FAIL
    assert "0p" not in section.summary
    assert "counts not ingested" in section.summary
    assert "cloud#30516167217" in section.summary


def test_test_run_failing_scripts_listed_in_details():
    snap = make_snapshot(test_run={
        "ready": False, "passed": 585, "failed": 2, "skipped": 91,
        "counts_measured": True, "run_label": "cloud#1",
        "failing_scripts": [
            {"project": "autogalaxy", "script": "scripts/interferometer/start_here.py",
             "status": "failed"},
        ]})

    board = dashboard.build_board(snap, make_verdict("yellow", 70), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "test_run")

    assert "585p" in section.summary and "2f" in section.summary
    assert any("autogalaxy scripts/interferometer/start_here.py" in d
               for d in section.details)


def test_install_warn_row_renders_warn_with_detail():
    """A passing run carrying an advisory row renders WARN, not OK.

    Readiness is deliberately blind to WARN rows (decision 2026-09-17), so the
    dashboard is the only place check F's released-bootstrap facet surfaces.
    """
    detail = (
        "released Colab bootstrap (autonerves=2026.9.15.1) broken for readers: "
        "colab gate: corner (autofit/plot.py:95); candidate 2026.9.17.1.dev1 passes"
    )
    snap = make_snapshot(verify_install={
        "ready": True,
        "index": "testpypi",
        "ts": TS,
        "checks": [
            {"check": "F", "status": "WARN", "detail": detail},
            {"check": "F", "status": "PASS", "detail": "Colab manifest live"},
        ],
    })

    board = dashboard.build_board(snap, make_verdict(), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "verify_install")

    assert section.state == dashboard.WARN
    assert "passed with warnings (testpypi; F)" in section.summary
    assert any("released Colab bootstrap" in d for d in section.details)


def test_install_fail_row_still_renders_fail():
    snap = make_snapshot(verify_install={
        "ready": False,
        "index": "testpypi",
        "ts": TS,
        "checks": [{"check": "F", "status": "FAIL", "detail": "colab gate: corner"}],
    })

    board = dashboard.build_board(snap, make_verdict("red", 60), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "verify_install")

    assert section.state == dashboard.FAIL
    assert section.summary.startswith("FAILED")


def test_release_install_pass_names_the_index():
    snap = make_snapshot(verify_install={
        "ready": True,
        "index": "testpypi",
        "ts": TS,
        "checks": [{"check": "B", "status": "PASS"}],
    })

    board = dashboard.build_board(snap, make_verdict(), now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "verify_install")

    assert section.state == dashboard.OK
    assert "passed (testpypi" in section.summary


# --- cloud-only-honest / unobserved path ------------------------------------
def test_cloud_marks_local_only_checks_unobserved():
    snap = make_snapshot()
    board = dashboard.build_board(snap, make_verdict(),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    by_key = {s.key: s for s in board.sections}
    for fam in ("worktree_drift", "script_timing", "version_skew"):
        assert by_key[fam].state == dashboard.UNOBS
        assert "not observed here" in by_key[fam].summary
    assert by_key["test_run"].state == dashboard.OK
    assert "100p" in by_key["test_run"].summary
    # repo_state is folded into the library rows; those rows must not claim a
    # green working tree the cloud never saw.
    libs = by_key["libraries"]
    assert any("repo state n/a here" in d for d in libs.details)


def test_cloud_json_still_reports_observed_checks():
    snap = make_snapshot()
    out = dashboard.render(snap, make_verdict("yellow", 70),
                           fmt="json", unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    d = json.loads(out)
    states = {s["key"]: s["state"] for s in d["sections"]}
    # CI (observed) still present on library rows; version_skew marked unobserved.
    assert states["version_skew"] == dashboard.UNOBS
    assert states["libraries"] in (dashboard.OK, dashboard.WARN, dashboard.FAIL)


def test_local_board_does_not_mark_anything_unobserved():
    board = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    assert all(s.state != dashboard.UNOBS for s in board.sections)


# --- degradation / robustness ------------------------------------------------
def test_empty_snapshot_never_raises():
    for fmt in ("term", "oneline", "md", "html", "json"):
        out = dashboard.render({}, {}, fmt=fmt, now=FRESH_NOW)
        assert isinstance(out, str)


def test_no_cache_age_is_none():
    board = dashboard.build_board({"ts": ""}, {}, now=FRESH_NOW)
    assert board.age_seconds is None
    assert board.stale is False


def test_unknown_fmt_raises():
    with pytest.raises(ValueError):
        dashboard.render(make_snapshot(), make_verdict(), fmt="nope")


# --- badge -------------------------------------------------------------------
@pytest.mark.parametrize("verdict,color", [("green", "brightgreen"), ("yellow", "yellow"),
                                           ("stale", "blue"), ("red", "red")])
def test_badge_endpoint_colour(verdict, color):
    board = dashboard.build_board(make_snapshot(), make_verdict(verdict, 50), now=FRESH_NOW)
    b = dashboard.badge_endpoint(board)
    assert b["schemaVersion"] == 1
    assert b["label"] == "health"
    assert b["color"] == dashboard._BADGE_COLOR.get(board.monitoring["status"], "lightgrey")
    assert dashboard._VERDICT_WORD[verdict] in b["message"]


# --- readiness block is shared (one source of truth) -------------------------
def test_readiness_block_matches_readiness_module():
    from heart import readiness
    v = make_verdict("red", 40, red_reasons=["boom"])
    assert readiness.render_block(v) == dashboard.render_readiness_block(v)


# --- CLI main() no-cache degradation (the I/O shell) -------------------------
def test_main_no_cache_oneline_degrades_cleanly(monkeypatch, tmp_path, capsys):
    from heart import state
    monkeypatch.setattr(state, "HEART_STATE_FILE", tmp_path / "absent.json")
    rc = dashboard.main(["--oneline"])
    out = capsys.readouterr().out
    assert rc == 0                       # must never error the prompt
    assert "no fresh state" in out


def test_main_no_cache_badge_emits_unknown_payload(monkeypatch, tmp_path, capsys):
    # Regression: --badge must reach the no-cache fallback (fmt selection must
    # include "badge"), not exit 2 with the generic "no cache" error.
    from heart import state
    monkeypatch.setattr(state, "HEART_STATE_FILE", tmp_path / "absent.json")
    rc = dashboard.main(["--badge"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["schemaVersion"] == 1
    assert payload["message"] == "unknown"
    assert payload["color"] == "lightgrey"


# --- release-validation row + the stale axis on the machine surface ---------


def _section(board, key):
    return next(s for s in board.sections if s.key == key)


def test_validation_incomplete_renders_warn_not_fail():
    """`incomplete` is an evidence gap; a FAIL row would contradict the header.

    The row is a projection of the same report the readiness gate reads, so it
    has to make the same fail/incomplete distinction — otherwise a stale verdict
    is rendered beside a red-looking validation row.
    """
    snap = make_snapshot(validation_report={
        "release_ready": False, "validation_outcome": "incomplete",
        "testpypi_version": "2026.6.1.1.dev100", "profile": "release",
        "stages": {"integrate": {"status": "pass"}}, "ts": TS,
    })
    board = dashboard.build_board(snap, make_verdict("stale", 85), now=FRESH_NOW)
    assert _section(board, "release_validation").state == dashboard.WARN


def test_validation_fail_still_renders_fail():
    snap = make_snapshot(validation_report={
        "release_ready": False, "validation_outcome": "fail",
        "testpypi_version": "2026.6.1.1.dev100", "profile": "release",
        "stages": {"integrate": {"status": "fail"}}, "ts": TS,
    })
    board = dashboard.build_board(snap, make_verdict("red", 45), now=FRESH_NOW)
    assert _section(board, "release_validation").state == dashboard.FAIL


def test_validation_legacy_false_without_discriminator_renders_fail():
    snap = make_snapshot(validation_report={
        "release_ready": False,
        "testpypi_version": "2026.6.1.1.dev100", "profile": "release",
        "stages": {"integrate": {"status": "pass"}}, "ts": TS,
    })
    board = dashboard.build_board(snap, make_verdict("red", 45), now=FRESH_NOW)
    assert _section(board, "release_validation").state == dashboard.FAIL


def test_machine_surface_carries_stale_reasons():
    """The Health Agent and mobile read `to_dict()`.

    Without this key a reason re-classified from the red axis to the stale one
    would vanish from those surfaces entirely rather than being re-reported.
    """
    verdict = make_verdict("stale", 85)
    verdict["stale_reasons"] = ["release validation incomplete: no rehearsal for current source"]
    board = dashboard.build_board(make_snapshot(), verdict, now=FRESH_NOW)
    payload = dashboard.to_dict(board)
    assert "stale_reasons" in payload
    assert payload["stale_reasons"] == verdict["stale_reasons"]


def test_validation_row_mirrors_the_readiness_normaliser():
    """The row must not contradict the header verdict.

    Both now go through `validate.report_outcome`; when they each re-derived it
    inline, readiness graded these RED while the row rendered a green
    `release_ready`.
    """
    for vr in (
        {"release_ready": False, "validation_outcome": "pass",     # contradictory
         "testpypi_version": "1", "profile": "release",
         "stages": {"integrate": {"status": "pass"}}, "ts": TS},
        {"release_ready": True, "validation_outcome": "PASS",      # malformed
         "testpypi_version": "1", "profile": "release",
         "stages": {"integrate": {"status": "pass"}}, "ts": TS},
    ):
        board = dashboard.build_board(make_snapshot(validation_report=vr),
                                      make_verdict("red", 45), now=FRESH_NOW)
        assert _section(board, "release_validation").state == dashboard.FAIL


def test_malformed_stages_does_not_break_the_board():
    vr = {"release_ready": False, "validation_outcome": "fail",
          "testpypi_version": "1", "profile": "release",
          "stages": [{"stage": "integrate"}], "ts": TS}
    board = dashboard.build_board(make_snapshot(validation_report=vr),
                                  make_verdict("red", 45), now=FRESH_NOW)
    assert _section(board, "release_validation").state == dashboard.FAIL


def test_malformed_stage_entry_does_not_break_the_board():
    """The container was guarded; each ENTRY needs it too."""
    vr = {"release_ready": False, "validation_outcome": "fail",
          "testpypi_version": "1", "profile": "release",
          "stages": {"integrate": []}, "ts": TS}
    board = dashboard.build_board(make_snapshot(validation_report=vr),
                                  make_verdict("red", 45), now=FRESH_NOW)
    assert _section(board, "release_validation").state == dashboard.FAIL


# --- CI query failure is reported as itself, not as a pending run ----------

def test_ci_fragment_flags_failed_query_distinctly():
    """Regression: a broken `gh` call rendered as "CI in_progress" on every
    repo at once, so a dead query and a genuine red looked identical."""
    state, text = dashboard._ci_fragment(
        {"conclusion": "", "status": "unavailable", "error": "unknown flag: --branch"}
    )
    assert "unavailable" in text.lower()
    assert "in_progress" not in text


def test_ci_fragment_still_reports_real_pending():
    state, text = dashboard._ci_fragment({"conclusion": "", "status": "in_progress"})
    assert text == "CI in_progress"


def test_ci_fragment_names_every_failing_workflow_of_an_advisory_repo():
    ci = {"conclusion": "failure", "workflow": "Workspace Smoke", "required": [],
          "workflows": {"Release Integrate": {"conclusion": "failure", "created_at": "1"},
                        "Workspace Smoke": {"conclusion": "failure", "created_at": "2"},
                        "Heart Health": {"conclusion": "success", "created_at": "3"}}}
    assert dashboard._ci_fragment(ci)[1] == "CI ✗ Workspace Smoke, Release Integrate"
    assert dashboard._ci_fragment({**ci, "required": ["Workspace Smoke"]})[1] == "CI ✗ Workspace Smoke"


def test_ci_fragment_success_and_failure_unchanged():
    assert dashboard._ci_fragment({"conclusion": "success"})[1] == "CI ✓"
    assert "Smoke Tests" in dashboard._ci_fragment(
        {"conclusion": "failure", "workflow": "Smoke Tests"}
    )[1]


# --- actionable board: blockers, actions, md-brief, devbox merge -------------
# The failing-run URL is fixture data; the repo URL is DERIVED from the
# declared config surface (dashboard.REPO_OWNERS), so no owner literal
# appears here — the tenant firewall keeps instance facts out of test code.
RUN_URL = "https://ci.invalid/actions/runs/99"
WS_REPO_URL = (
    f"https://github.com/{dashboard.REPO_OWNERS['autolens_workspace']}/autolens_workspace"
)


def _failing_snapshot():
    snap = make_snapshot()
    snap["repos"]["autolens_workspace"]["ci_status"] = {
        "conclusion": "failure", "workflow": "Smoke Tests", "group": "workspaces",
        "url": RUN_URL,
    }
    return snap


def test_blockers_are_structured_with_links_and_prompts():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    board = dashboard.build_board(_failing_snapshot(), v, now=FRESH_NOW)
    (b,) = board.blockers
    assert b["severity"] == "red"
    assert b["repo"] == "autolens_workspace"
    assert b["repo_url"] == WS_REPO_URL
    assert b["run_url"] == RUN_URL
    assert b["prompt"].startswith("Use the bug skill. Heart board: autolens_workspace")
    assert b["run_url"] in b["prompt"]


def test_html_carries_copy_buttons_and_run_links():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    out = dashboard.render(_failing_snapshot(), v, fmt="html", now=FRESH_NOW)
    assert "data-cmd=" in out  # the shared copy handler's payload hook
    assert "Use the bug skill. Heart board: autolens_workspace" in out
    assert RUN_URL in out
    # the failing repo group row links the run too
    assert "autolens_workspace run" in out


def test_md_links_blockers_and_collapses_prompts():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    out = dashboard.render(_failing_snapshot(), v, fmt="md", now=FRESH_NOW)
    assert f"[autolens_workspace]({WS_REPO_URL})" in out
    assert f"([run]({RUN_URL}))" in out
    assert "<details>" in out and "Use the bug skill. Heart board:" in out


def test_md_brief_is_a_strip_not_a_table():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    out = dashboard.render(_failing_snapshot(), v, fmt="md-brief", now=FRESH_NOW)
    assert "**RED**" in out
    assert "[autolens_workspace](" in out
    assert dashboard.PAGES_URL in out
    assert "| Check |" not in out  # no table — the Pages board carries it
    assert "snapshot" not in out   # no timestamp clutter — the board has it
    assert not out.startswith("#")  # the README supplies the section heading


def test_md_brief_is_one_line_unless_something_is_wrong():
    # GREEN and STALE both collapse to the single verdict+link line: evidence
    # gaps are the board's business, not the README's.
    green = dashboard.render(make_snapshot(), make_verdict(), fmt="md-brief",
                             now=FRESH_NOW)
    assert "\n" not in green and dashboard.PAGES_URL in green
    stale_v = {"verdict": "stale", "score": 65,
               "stale_reasons": ["install verification not run"], "ts": TS}
    stale = dashboard.render(make_snapshot(), stale_v, fmt="md-brief", now=FRESH_NOW)
    assert "\n" not in stale
    assert "install verification" not in stale


def test_failing_repo_row_link_carries_its_own_prompt():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    board = dashboard.build_board(_failing_snapshot(), v, now=FRESH_NOW)
    ws = {s.key: s for s in board.sections}["workspaces"]
    (link,) = ws.links
    assert link["prompt"].startswith("Use the bug skill. Heart board: autolens_workspace Smoke Tests")
    assert RUN_URL in link["prompt"]
    html = dashboard.render(_failing_snapshot(), v, fmt="html", now=FRESH_NOW)
    # the row-level 📋 renders beside the run link, not only in the blockers
    assert html.count("Use the bug skill. Heart board: autolens_workspace") >= 2


def test_unobserved_rows_carry_watch_line_and_observe_action():
    out = dashboard.build_board(make_snapshot(), make_verdict(),
                                unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    sec = {s.key: s for s in out.sections}["worktree_drift"]
    assert "not observed here" in sec.summary
    assert any("watches" in d for d in sec.details)
    assert sec.action["payload"] == "pyauto-heart tick && pyauto-heart publish"


def _devbox(ts: str) -> dict:
    return {"schema_version": 1, "ts": ts, "sections": {
        "worktree_drift": {"state": "warn",
                           "summary": "2 orphan dir(s) (clean)",
                           "details": ["wt-a: clean", "wt-b: clean"]}}}


def test_devbox_merge_fills_fresh_and_expires_stale():
    v = make_verdict()
    fresh = dashboard.build_board(make_snapshot(), v,
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES,
                                  now=FRESH_NOW, devbox=_devbox(TS))
    sec = {s.key: s for s in fresh.sections}["worktree_drift"]
    assert sec.state == dashboard.WARN
    assert sec.summary == "2 orphan dir(s) (clean)"
    assert "on the dev box" in sec.observed_ago

    old_ts = "2026-05-01T00:00:00+00:00"  # 31 days before FRESH_NOW
    stale = dashboard.build_board(make_snapshot(), v,
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES,
                                  now=FRESH_NOW, devbox=_devbox(old_ts))
    sec = {s.key: s for s in stale.sections}["worktree_drift"]
    assert sec.state == dashboard.UNOBS
    assert "dev box last looked" in sec.summary


def test_devbox_never_overrides_an_observed_row():
    v = make_verdict()
    board = dashboard.build_board(make_snapshot(), v, unobserved=(),
                                  now=FRESH_NOW, devbox=_devbox(TS))
    by_key = {s.key: s for s in board.sections}
    # Locally the snapshot has no worktree_drift slice, so that section is
    # simply absent — the devbox dict must NOT conjure one up...
    assert "worktree_drift" not in by_key
    # ...and script_timing IS observed locally and must keep its own summary
    # even though a devbox dict is present.
    st = by_key["script_timing"]
    assert st.observed_ago is None
    assert "within baseline" in st.summary


def test_json_v2_carries_blockers_and_actions():
    v = make_verdict("red", 45,
                     red_reasons=["autolens_workspace: Smoke Tests failure on main"])
    out = dashboard.render(_failing_snapshot(), v, fmt="json",
                           unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    d = json.loads(out)
    assert d["schema_version"] == dashboard.SCHEMA_VERSION
    assert d["blockers"][0]["prompt"].startswith("Use the bug skill. ")
    unobs = [s for s in d["sections"] if s["state"] == "unobserved"]
    assert unobs and all(s["action"]["payload"].startswith("pyauto-heart") for s in unobs)


# --- the ⏱ performance surface: CI wall-clock + the NO_RUN census ------------
# Fake repo/workflow names (the tenant firewall): the real ones live in
# config/repos.yaml, which is the declared surface, never in test data.
EVENT_URL = "https://ci.invalid/actions/runs/9"
GATE_URL = "https://ci.invalid/RepoA/actions"
EVENT_PROMPT = (
    "Use the bug skill. kill timer: RepoA Gate One timed_out after 18000s on main "
    f"— {EVENT_URL}"
)
GATE_PROMPT = (
    "Use the bug skill. smoke gate RepoA: Gate One median wall-clock rose 600s → 900s vs its "
    f"recent history — {GATE_URL}"
)
ROW_PROMPT = (
    "Use the bug skill. no_run: RepoA imaging/x.py SLOW since 2026-07-14 with no measurement — "
    "retime against the real cap, then fix it or delete the marker"
)


def _ci_timing_slice(*, events=True, warn=True):
    return {
        "ts": TS,
        "gates": [
            {"repo": "RepoA", "workflow": "Gate One", "median_s": 900.0,
             "pr_median_s": 960.0, "queue_median_s": 12.0, "max_s": 1200.0,
             "runs_counted": 17, "conclusions": {"success": 17}, "superseded": 2,
             "actions_url": GATE_URL, "baseline_s": 600.0, "ratio": 1.5,
             "delta_s": 300.0, "state": "warn" if warn else "ok",
             "prompt": GATE_PROMPT if warn else None},
            {"repo": "RepoB", "workflow": "Gate Two", "median_s": 45.0,
             "pr_median_s": None, "queue_median_s": 3.0, "max_s": 60.0,
             "runs_counted": 4, "conclusions": {"success": 4}, "superseded": 0,
             "actions_url": "https://ci.invalid/RepoB/actions", "baseline_s": None,
             "ratio": None, "delta_s": None, "state": "ok", "prompt": None},
        ],
        "history": [
            {"date": "2026-08-22", "gates": {"RepoA/Gate One": {"p50_s": 600.0, "runs": 10}}},
            {"date": "2026-08-23", "gates": {"RepoA/Gate One": {"p50_s": 700.0, "runs": 12}}},
            {"date": "2026-08-24", "gates": {"RepoA/Gate One": {"p50_s": 900.0, "runs": 17}}},
        ],
        "events": ([{"kind": "timed_out", "repo": "RepoA", "workflow": "Gate One",
                     "run_url": EVENT_URL, "duration_s": 18000.0,
                     "head_branch": "main", "at": TS, "prompt": EVENT_PROMPT}]
                   if events else []),
        "errors": [],
    }


def _no_run_slice():
    return {
        "ts": TS,
        "totals": {"slow": 21, "needs_fix": 4, "permanent": 46,
                   "unmeasured_slow": 7, "repos": 11, "repos_present": 10},
        "repos": [
            {"repo": "RepoA", "present": True, "slow": 3, "needs_fix": 1,
             "permanent": 5, "unmeasured_slow": 2},
            {"repo": "RepoB", "present": False, "slow": 0, "needs_fix": 0,
             "permanent": 0, "unmeasured_slow": 0},
        ],
        "rows": [
            {"repo": "RepoA", "entry": "imaging/x.py", "marker": "SLOW",
             "date": "2026-07-14", "reason": "too slow", "measured": False,
             "prompt": ROW_PROMPT},
            {"repo": "RepoA", "entry": "imaging/y.py", "marker": "NEEDS_FIX",
             "date": "", "reason": "raises", "measured": False,
             "prompt": "Use the bug skill. no_run: RepoA imaging/y.py NEEDS_FIX since unknown date"},
        ],
    }


def _perf_snapshot(**kw):
    return make_snapshot(ci_timing=_ci_timing_slice(**kw), no_run_census=_no_run_slice())


def test_sparkline_is_pure_and_needs_two_points():
    assert dashboard.sparkline([]) == ""
    assert dashboard.sparkline([5]) == ""              # one point is not a trend
    assert dashboard.sparkline([1, 2, 3, 4]) == "▁▃▆█"
    assert dashboard.sparkline([7, 7, 7]) == "▅▅▅"     # flat, never a div-by-zero
    assert dashboard.sparkline([1, "x", 3]) == "▁█"    # garbage dropped


def test_both_performance_sections_render_in_every_fmt():
    snap = _perf_snapshot()
    v = make_verdict()
    board = dashboard.build_board(snap, v, now=FRESH_NOW)
    keys = [s.key for s in board.sections]
    assert "ci_timing" in keys and "no_run_census" in keys
    # ...and they sit after the Test run row, where the spec puts them.
    assert keys.index("ci_timing") > keys.index("test_run")
    for fmt in ("term", "md", "html", "json"):
        # term upper-cases its row titles, so compare case-insensitively.
        out = dashboard.render(snap, v, fmt=fmt, now=FRESH_NOW).lower()
        assert "ci wall-clock" in out and "no_run census" in out


def test_ci_timing_section_states_and_summary():
    sec = _section(dashboard.build_board(_perf_snapshot(), make_verdict(), now=FRESH_NOW),
                   "ci_timing")
    assert sec.state == dashboard.FAIL          # an event is a hard row
    assert "2 gates" in sec.summary
    assert "slowest RepoA Gate One 15m" in sec.summary
    assert "1 slowed" in sec.summary and "1 hang event" in sec.summary
    # Coverage beside time; accessible history is separate from the summary.
    assert sec.details[0].startswith("RepoA · Gate One: median 900.00s · max 1,200.00s · 17 completed runs")
    assert 'role="img"' in sec.timing_html


def test_ci_timing_without_events_is_warn_when_a_gate_slowed():
    sec = _section(dashboard.build_board(_perf_snapshot(events=False), make_verdict(),
                                         now=FRESH_NOW), "ci_timing")
    assert sec.state == dashboard.WARN
    # exactly one slowed gate has no run URL of its own → its prompt rides the row
    assert sec.action["payload"] == GATE_PROMPT


def test_ci_timing_all_quiet_is_ok():
    sec = _section(dashboard.build_board(_perf_snapshot(events=False, warn=False),
                                         make_verdict(), now=FRESH_NOW), "ci_timing")
    assert sec.state == dashboard.OK
    assert sec.action is None and sec.links == []


def test_ci_timing_errors_are_warn_not_silence():
    slice_ = _ci_timing_slice(events=False, warn=False)
    slice_["errors"] = [{"repo": "RepoC", "error": "gh api exited 1"}]
    board = dashboard.build_board(make_snapshot(ci_timing=slice_), make_verdict(),
                                  now=FRESH_NOW)
    sec = _section(board, "ci_timing")
    assert sec.state == dashboard.WARN
    assert "1 unavailable" in sec.summary


def test_ci_timing_links_are_events_with_their_own_prompts():
    sec = _section(dashboard.build_board(_perf_snapshot(), make_verdict(), now=FRESH_NOW),
                   "ci_timing")
    (link,) = sec.links
    assert link["label"] == "RepoA timed_out"
    assert link["url"] == EVENT_URL
    assert link["prompt"] == EVENT_PROMPT


def test_no_run_section_summary_details_and_action():
    sec = _section(dashboard.build_board(_perf_snapshot(), make_verdict(), now=FRESH_NOW),
                   "no_run_census")
    assert sec.state == dashboard.WARN
    assert sec.summary == ("21 SLOW (7 unmeasured) / 4 NEEDS_FIX / 46 permanent "
                           "across 10 workspaces")
    assert sec.details[0] == "RepoA: imaging/x.py SLOW 2026-07-14"
    assert any("no no_run.yaml: RepoB" in d for d in sec.details)
    assert sec.links == []
    assert sec.action == {"label": "copy the fix prompt", "payload": ROW_PROMPT}


def test_no_run_only_permanent_is_info_not_a_todo():
    slice_ = {"ts": TS,
              "totals": {"slow": 0, "needs_fix": 0, "permanent": 46,
                         "unmeasured_slow": 0, "repos": 10, "repos_present": 10},
              "repos": [], "rows": []}
    sec = _section(dashboard.build_board(make_snapshot(no_run_census=slice_),
                                         make_verdict(), now=FRESH_NOW), "no_run_census")
    assert sec.state == dashboard.INFO
    assert sec.action is None


def test_no_run_measured_slow_only_is_ok():
    slice_ = {"ts": TS,
              "totals": {"slow": 3, "needs_fix": 0, "permanent": 5,
                         "unmeasured_slow": 0, "repos": 2, "repos_present": 2},
              "repos": [], "rows": []}
    sec = _section(dashboard.build_board(make_snapshot(no_run_census=slice_),
                                         make_verdict(), now=FRESH_NOW), "no_run_census")
    assert sec.state == dashboard.OK


def test_performance_rows_are_cloud_observed_not_local_only():
    """Both slices come from the GitHub API, so the cloud job measures them
    first-hand — marking them "not observed here" would be a lie."""
    assert "ci_timing" not in dashboard.LOCAL_ONLY_FAMILIES
    assert "no_run_census" not in dashboard.LOCAL_ONLY_FAMILIES
    board = dashboard.build_board(_perf_snapshot(), make_verdict(),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    assert _section(board, "ci_timing").state == dashboard.FAIL
    assert _section(board, "no_run_census").state == dashboard.WARN


def test_board_json_carries_the_performance_block_with_prompts_verbatim():
    """The contract the Brain board consumes: every actionable row carries its
    own ready-to-paste prompt, written by the producer, never re-derived."""
    d = json.loads(dashboard.render(_perf_snapshot(), make_verdict(), fmt="json",
                                    now=FRESH_NOW))
    perf = d["performance"]
    assert perf["schema"] == 1
    gate = next(g for g in perf["gates"] if g["state"] == "warn")
    assert {"repo", "workflow", "median_s", "pr_median_s", "max_s", "runs_counted",
            "state", "prompt", "actions_url", "spark"} == set(gate)
    assert gate["prompt"] == GATE_PROMPT          # verbatim, not re-derived
    assert gate["spark"] == "▁▃█"
    (event,) = perf["events"]
    assert event["prompt"] == EVENT_PROMPT
    assert event["run_url"] == EVENT_URL and event["repo"] == "RepoA"
    assert perf["no_run"]["totals"]["unmeasured_slow"] == 7
    assert perf["no_run"]["rows"][0]["prompt"] == ROW_PROMPT
    assert len(perf["history"]) == 3
    # the performance block is purely additive — it bumps nothing on its own.
    assert d["schema_version"] == dashboard.SCHEMA_VERSION


def test_performance_no_run_rows_are_capped_at_ten():
    slice_ = _no_run_slice()
    slice_["rows"] = [dict(slice_["rows"][0], entry=f"s{i}.py") for i in range(25)]
    board = dashboard.build_board(make_snapshot(no_run_census=slice_), make_verdict(),
                                  now=FRESH_NOW)
    assert len(board.performance["no_run"]["rows"]) == 10


def test_html_carries_the_event_prompt_in_a_data_copy_attribute():
    out = dashboard.render(_perf_snapshot(), make_verdict(), fmt="html", now=FRESH_NOW)
    assert f'data-cmd="{_html_escape(EVENT_PROMPT)}"' in out
    assert EVENT_URL in out


def _html_escape(text: str) -> str:
    import html as _h
    return _h.escape(text, quote=True)


def test_empty_slices_mean_no_sections_and_no_performance_block():
    """An ABSENT block is honest; an empty one would imply "measured, nothing
    there" — the distinction a consumer needs."""
    board = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    keys = [s.key for s in board.sections]
    assert "ci_timing" not in keys and "no_run_census" not in keys
    assert board.performance is None
    assert "performance" not in json.loads(
        dashboard.render(make_snapshot(), make_verdict(), fmt="json", now=FRESH_NOW))


def test_malformed_performance_slices_never_break_the_board():
    for snap in (make_snapshot(ci_timing="nope", no_run_census=[]),
                 make_snapshot(ci_timing={"gates": "nope", "events": None}),
                 make_snapshot(no_run_census={"rows": [None, "x"], "totals": None})):
        for fmt in ("term", "md", "html", "json"):
            assert isinstance(dashboard.render(snap, make_verdict(), fmt=fmt,
                                               now=FRESH_NOW), str)


# --- the ⏱ per-script row: smoke_timings (PyAutoHeart#202) ------------------
# Fake names again — RepoA, an OwnerX-shaped URL on an invalid host, and
# workspace-relative entry paths that name no real script.
SCRIPT_RUN_URL = "https://ci.invalid/OwnerX/RepoA/actions/runs/7"
SCRIPT_PREV_RUN_URL = "https://ci.invalid/OwnerX/RepoA/actions/runs/6"
TIMEOUT_PROMPT = (
    f"Use the bug skill. kill timer: RepoA imaging/slow.py TIMEOUT (600s) on {SCRIPT_RUN_URL} "
    f"— stack tail in the run log"
)
SLOW_SCRIPT_PROMPT = (
    "Use the bug skill. slow script: RepoA imaging/x.py 10s → 30s between runs "
    f"{SCRIPT_PREV_RUN_URL} → {SCRIPT_RUN_URL}"
)


def _script_row(entry="imaging/x.py", seconds=30.0, *, state="ok", prompt=None):
    return {
        "repo": "RepoA", "python": "3.12", "entry": entry, "kind": "script",
        "status": "passed", "seconds": seconds, "cap_s": 600.0, "exit_code": 0,
        "run_id": 7, "run_url": SCRIPT_RUN_URL,
        "prev_s": 10.0 if state == "warn" else None,
        "prev_run_id": 6 if state == "warn" else None,
        "ratio": 3.0 if state == "warn" else None,
        "delta_s": 20.0 if state == "warn" else None,
        "state": state, "prompt": prompt,
    }


def _smoke_timings_slice(*, events=True, warn=True, errors=()):
    rows = [
        _script_row("imaging/x.py", 30.0,
                    state="warn" if warn else "ok",
                    prompt=SLOW_SCRIPT_PROMPT if warn else None),
        _script_row("imaging/y.py", 5.0),
    ]
    return {
        "ts": TS,
        "repos": [{
            "repo": "RepoA", "python": "3.12", "run_id": 7,
            "run_url": SCRIPT_RUN_URL, "head_branch": "feat/x", "at": TS,
            "entries": 3, "timed": 2, "total_s": 35.0, "error": "",
            "slowest": [rows[0], rows[1]],
        }],
        "rows": rows,
        "slowed": [r for r in rows if r["state"] == "warn"],
        "events": ([{"kind": "timeout", "repo": "RepoA", "python": "3.12",
                     "entry": "imaging/slow.py", "cap_s": 600.0,
                     "run_url": SCRIPT_RUN_URL, "at": TS,
                     "prompt": TIMEOUT_PROMPT}] if events else []),
        "errors": list(errors),
        "thresholds": {"slow_factor": 2.0, "min_delta_s": 5, "top_n": 5},
    }


def _scripts_snapshot(**kw):
    return make_snapshot(ci_timing=_ci_timing_slice(), no_run_census=_no_run_slice(),
                         smoke_timings=_smoke_timings_slice(**kw))


def test_smoke_timings_section_renders_in_every_fmt_between_its_siblings():
    snap = _scripts_snapshot()
    v = make_verdict()
    keys = [s.key for s in dashboard.build_board(snap, v, now=FRESH_NOW).sections]
    assert keys.index("ci_timing") < keys.index("smoke_timings") < keys.index("no_run_census")
    for fmt in ("term", "md", "html", "json"):
        out = dashboard.render(snap, v, fmt=fmt, now=FRESH_NOW).lower()
        assert "smoke scripts" in out


def test_smoke_timings_summary_and_details_carry_coverage_beside_time():
    sec = _section(dashboard.build_board(_scripts_snapshot(), make_verdict(),
                                         now=FRESH_NOW), "smoke_timings")
    assert sec.state == dashboard.FAIL          # a TIMEOUT is a hard row
    assert "2 scripts timed across 1 repos" in sec.summary
    assert "slowest RepoA imaging/x.py 30s" in sec.summary
    assert "1 slowed" in sec.summary and "1 timeout" in sec.summary
    assert sec.details[0] == ("RepoA py3.12: imaging/x.py 30s · imaging/y.py 5s"
                             "  (2 scripts, 35s total)")


def test_smoke_timings_timeout_is_a_link_with_its_own_prompt():
    sec = _section(dashboard.build_board(_scripts_snapshot(), make_verdict(),
                                         now=FRESH_NOW), "smoke_timings")
    (link,) = sec.links
    assert link["label"] == "RepoA imaging/slow.py TIMEOUT"
    assert link["url"] == SCRIPT_RUN_URL and link["prompt"] == TIMEOUT_PROMPT
    out = dashboard.render(_scripts_snapshot(), make_verdict(), fmt="html",
                           now=FRESH_NOW)
    assert f'data-cmd="{_html_escape(TIMEOUT_PROMPT)}"' in out


def test_smoke_timings_without_a_timeout_is_warn_when_a_script_slowed():
    sec = _section(dashboard.build_board(_scripts_snapshot(events=False),
                                         make_verdict(), now=FRESH_NOW),
                   "smoke_timings")
    assert sec.state == dashboard.WARN
    # exactly one slowed row → its prompt rides the row's 📋 (the gate rule)
    assert sec.action["payload"] == SLOW_SCRIPT_PROMPT


def test_smoke_timings_all_quiet_is_ok():
    sec = _section(dashboard.build_board(_scripts_snapshot(events=False, warn=False),
                                         make_verdict(), now=FRESH_NOW),
                   "smoke_timings")
    assert sec.state == dashboard.OK
    assert sec.action is None and sec.links == []


def test_smoke_timings_errors_are_warn_not_silence():
    """A leg we could not download must never read as a leg with nothing slow."""
    snap = _scripts_snapshot(events=False, warn=False,
                             errors=[{"repo": "RepoA", "error": "3.11: HTTP 403"}])
    sec = _section(dashboard.build_board(snap, make_verdict(), now=FRESH_NOW),
                   "smoke_timings")
    assert sec.state == dashboard.WARN and "1 unavailable" in sec.summary


def test_board_json_carries_the_scripts_block_verbatim():
    d = json.loads(dashboard.render(_scripts_snapshot(), make_verdict(), fmt="json",
                                    now=FRESH_NOW))
    scripts = d["performance"]["scripts"]
    assert scripts["schema"] == 1
    # The rows are what the NEXT render reads back as its previous observation,
    # so the run id has to survive the round trip untouched.
    row = next(r for r in scripts["rows"] if r["state"] == "warn")
    assert row["run_id"] == 7 and row["run_url"] == SCRIPT_RUN_URL
    assert row["prompt"] == SLOW_SCRIPT_PROMPT          # verbatim, not re-derived
    assert scripts["slowed"] == [row]
    assert scripts["events"][0]["prompt"] == TIMEOUT_PROMPT
    assert scripts["repos"][0]["timed"] == 2
    assert d["schema_version"] == dashboard.SCHEMA_VERSION   # purely additive


def test_an_absent_smoke_slice_leaves_the_older_block_byte_identical():
    """A snapshot taken before this check existed must render exactly as it did:
    no row, and no `scripts` key implying "measured, nothing there"."""
    old = dashboard.build_board(_perf_snapshot(), make_verdict(), now=FRESH_NOW)
    new = dashboard.build_board(_scripts_snapshot(), make_verdict(), now=FRESH_NOW)
    assert "smoke_timings" not in [s.key for s in old.sections]
    assert "ci_timing" in [s.key for s in old.sections]
    assert "no_run_census" in [s.key for s in old.sections]
    assert "scripts" not in old.performance
    assert json.dumps(old.performance, sort_keys=True) == json.dumps(
        {k: v for k, v in new.performance.items() if k != "scripts"}, sort_keys=True)


def test_smoke_timings_alone_still_yields_a_performance_block():
    board = dashboard.build_board(make_snapshot(smoke_timings=_smoke_timings_slice()),
                                  make_verdict(), now=FRESH_NOW)
    keys = [s.key for s in board.sections]
    assert "smoke_timings" in keys
    assert "ci_timing" not in keys and "no_run_census" not in keys
    assert board.performance["scripts"]["rows"]
    assert board.performance["gates"] == [] and board.performance["no_run"]["rows"] == []


def test_malformed_smoke_timings_slices_never_break_the_board():
    for snap in (make_snapshot(smoke_timings="nope"),
                 make_snapshot(smoke_timings=[]),
                 make_snapshot(smoke_timings={"rows": None, "repos": [None, "x"],
                                              "events": "nope", "errors": None}),
                 make_snapshot(smoke_timings={"rows": [None, "x"],
                                              "repos": [{"slowest": [None, "x"]}]})):
        for fmt in ("term", "md", "html", "json"):
            assert isinstance(dashboard.render(snap, make_verdict(), fmt=fmt,
                                               now=FRESH_NOW), str)


def test_smoke_timings_is_cloud_observed_not_local_only():
    """The artifacts come from the Actions API, so the scheduled job measures
    them first-hand — marking the row "not observed here" would be a lie."""
    assert "smoke_timings" not in dashboard.LOCAL_ONLY_FAMILIES
    board = dashboard.build_board(_scripts_snapshot(), make_verdict(),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES,
                                  now=FRESH_NOW)
    assert _section(board, "smoke_timings").state == dashboard.FAIL

def test_html_wears_the_shared_family_theme():
    # The look is the Brain's `board/_theme.py`, not a stylesheet copied in
    # here: the page must carry this board's hero (mark, wordmark, tagline)
    # and its accent, or it has silently fallen out of the family.
    t = dashboard.theme()
    out = dashboard.render(_failing_snapshot(), make_verdict("red", 45),
                           fmt="html", now=FRESH_NOW)
    assert t.MARKS[dashboard.BOARD_KEY] in out
    assert t.ORGANS[dashboard.BOARD_KEY]["tagline"] in out
    assert t.ORGANS[dashboard.BOARD_KEY]["ink_dark"] in out
    assert "#58a6ff" not in out  # the old hard-coded GitHub blue


def _family_without_heart() -> list[str]:
    """The canonical board family, in the order `PyAutoBrain/config/policy.yaml`
    `board: boards:` declares it, minus this board (`heart`).

    Derived from the Brain — the same `_theme.board_links` read the renderer
    makes — never written out here. A literal in this file pinned the
    six-board family and went red the day the Nerves and the Gut got boards
    (PyAutoMind#450); the next organ birth must not re-break it.
    """
    return list(dashboard.theme().board_links("", dashboard.BOARD_KEY))


def test_the_family_footer_carries_the_cortex_in_the_canonical_order():
    """The footer's membership is the Brain's config, not a tuple in here.

    It used to be a tuple in here — written before the Cortex had a board —
    so this page linked five siblings in an ad-hoc order and silently missed
    the sixth. Reading `_theme.board_links` means adding a board to
    `config/policy.yaml` lights it in every footer at once.
    """
    out = dashboard.render(_failing_snapshot(), make_verdict("red", 45),
                           fmt="html", now=FRESH_NOW)
    footer = re.search(r'<ul class="boards">.*?</ul>', out, re.S).group(0)
    family = _family_without_heart()
    assert "cortex" in family and dashboard.BOARD_KEY not in family
    assert re.findall(r'data-organ="(\w+)"', footer) == family
    assert "PyAutoCortex" in footer


def test_the_footer_never_links_the_page_it_is_on():
    out = dashboard.render(_failing_snapshot(), make_verdict("red", 45),
                           fmt="html", now=FRESH_NOW)
    footer = re.search(r'<ul class="boards">.*?</ul>', out, re.S).group(0)
    assert f'data-organ="{dashboard.BOARD_KEY}"' not in footer


def test_the_footer_falls_back_when_the_brain_checkout_predates_the_helper():
    """An older PyAutoBrain beside this repo has no `board_links`. The page
    must still render its footer — from the legacy tuple — rather than crash
    the whole board over a nav strip."""
    class _Older:
        def __init__(self, real):
            self.boards_footer = real.boards_footer

    real = dashboard.theme()
    nav = dashboard._boards_nav_html.__globals__["theme"]
    dashboard._boards_nav_html.__globals__["theme"] = lambda: _Older(real)
    try:
        footer = dashboard._boards_nav_html()
    finally:
        dashboard._boards_nav_html.__globals__["theme"] = nav
    assert re.findall(r'data-organ="(\w+)"', footer) == [
        k for k, _ in dashboard.BOARD_FAMILY]


def test_a_long_out_link_label_cannot_push_the_page_sideways():
    """The out-links carry DATA in their labels (`<repo> run`), and this org's
    longest repo name is 36 characters. Under `white-space:nowrap` that was a
    single unbreakable ~500px word: it set the summary column's min-content
    width and scrolled the whole board sideways on a phone (a 375px viewport
    measured 521px). Short labels have no wrap opportunity to take, so nothing
    is lost by letting them break."""
    out = dashboard.render(
        _failing_snapshot() if "_failing_snapshot" in globals() else make_snapshot(),
        make_verdict("red", 40, red_reasons=["RepoA: CI failure"]),
        fmt="html", now=FRESH_NOW)
    rule = re.search(r"a\.out\{[^}]*\}", out).group(0)
    assert "nowrap" not in rule


# --- evidence gaps carry the check that closes them --------------------------
#
# STALE is the board's steady state, so a gap that only names itself leaves the
# reader with nothing to do. Each row carries its own remedy (looked up by the
# readiness gate key, never sniffed from the sentence), and the tier carries one
# plan that closes all of them at once.

GAPS = ["install verification not run",
        "test run status unknown (no report.json)"]


def _stale_verdict(reasons, keys, score=80):
    return {"verdict": "stale", "score": score, "ts": TS,
            "red_reasons": [], "yellow_reasons": [], "stale_reasons": list(reasons),
            "stale_details": [{"text": t, "key": k} for t, k in zip(reasons, keys)]}


def test_each_gap_carries_the_command_that_closes_it():
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"])
    board = dashboard.build_board(make_snapshot(), v, now=FRESH_NOW)
    install, test_run = [b for b in board.blockers if b["severity"] == "stale"]

    assert install["command"] == dashboard.VERIFY_INSTALL_CMD
    assert test_run["command"] == dashboard.TICK_CMD
    # the prompt names the check AND the gap it closes — not the sentence back
    assert dashboard.VERIFY_INSTALL_CMD in install["prompt"]
    assert GAPS[0] in install["prompt"]
    assert install["prompt"].startswith("Use the health skill.")
    # STALE's rule survives the trip to the chip
    assert "never change code" in install["prompt"]
    assert not any(b["prompt"].startswith("Use the bug skill.") for b in board.blockers)


def test_a_gap_needing_a_conversation_offers_no_command():
    v = _stale_verdict(["no release validation for current source"], ["validation_absent"])
    board = dashboard.build_board(make_snapshot(), v, now=FRESH_NOW)
    (gap,) = board.blockers

    assert gap["command"] is None          # the Heart never dispatches a rehearsal
    assert "release skill with `rehearse`" in gap["prompt"]


def test_an_unkeyed_gap_falls_back_to_the_generic_nudge():
    # A verdict from an older Heart carries no `stale_details` at all: the row
    # must degrade to the old prompt, never to a guessed remedy.
    v = {"verdict": "stale", "score": 90, "ts": TS,
         "stale_reasons": ["some gap nobody has mapped yet"]}
    board = dashboard.build_board(make_snapshot(), v, now=FRESH_NOW)
    (gap,) = board.blockers

    assert gap["command"] is None
    assert gap["prompt"] == "Use the health skill. re-run the stale evidence: some gap nobody has mapped yet"
    assert board.stale_plan is None


def test_the_tier_carries_one_plan_that_clears_every_gap():
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"])
    board = dashboard.build_board(make_snapshot(), v, now=FRESH_NOW)
    plan = board.stale_plan

    assert plan["count"] == 2
    for gap in GAPS:
        assert gap in plan["prompt"]           # every gap named, in order
    assert plan["prompt"].startswith("Use the health skill. clear the Heart's 2 evidence gap(s)")
    # every gap here has a command, so the whole tier is one shell chain that
    # ends by re-reading the verdict
    assert plan["command"] == (f"{dashboard.VERIFY_INSTALL_CMD} && {dashboard.TICK_CMD}"
                               " && pyauto-heart readiness")


def test_the_plan_withholds_a_command_chain_it_cannot_complete():
    # A chain that silently skips the rehearsal would read as "that cleared it".
    v = _stale_verdict(GAPS + ["no release validation for current source"],
                       ["install_unknown", "test_unknown", "validation_absent"])
    board = dashboard.build_board(make_snapshot(), v, now=FRESH_NOW)

    assert board.stale_plan["command"] is None
    assert "release skill with `rehearse`" in board.stale_plan["prompt"]


def test_no_plan_when_nothing_is_stale():
    board = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    assert board.stale_plan is None


def test_surfaces_render_the_remedies_and_the_plan():
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"])
    snap = make_snapshot()

    html = dashboard.render(snap, v, fmt="html", now=FRESH_NOW)
    assert "Refresh all missing evidence" in html and "copy command" in html
    assert dashboard.VERIFY_INSTALL_CMD in html

    md = dashboard.render(snap, v, fmt="md", now=FRESH_NOW)
    assert "Clear every gap in one go" in md
    assert dashboard.VERIFY_INSTALL_CMD in md

    d = json.loads(dashboard.render(snap, v, fmt="json", now=FRESH_NOW))
    assert d["stale_plan"]["count"] == 2
    assert all("command" in b for b in d["blockers"])


def test_a_worded_copy_face_is_a_chip_and_a_glyph_stays_a_square():
    """The theme sizes `button.copy` as a fixed 2.6rem SQUARE. A face carrying
    words needs the `text` modifier or the label wraps inside 42px into a
    one-word-per-line column and spills out of the box — which is what the
    plan line did until it was caught on a laptop.

    Asserted per button rather than by position: the invariant is "this face
    has words, so this button is a chip", which stays true however the board
    reorders its tiers.
    """
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"])
    html = dashboard.render(make_snapshot(), v, fmt="html", now=FRESH_NOW)

    buttons = re.findall(r"<button class='(copy[^']*)'[^>]*>([^<]*)</button>", html)
    assert buttons, "no copy buttons on the board at all"
    for cls, face in buttons:
        is_chip = "text" in cls.split()
        assert is_chip == (len(face.split()) > 1), (cls, face)

    faces = [f for _, f in buttons]
    assert "Refresh all missing evidence" not in faces
    assert "copy prompt: Refresh all missing evidence" in html
    assert "copy prompt" in faces
    assert all(len(face.split()) > 1 for face in faces)


def test_the_plan_and_gaps_remain_visible_alongside_release_blockers():
    # Mixed tiers must remain actionable instead of disappearing behind RED.
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"], score=45)
    v.update(verdict="red", red_reasons=["PyAutoLens: CI failure"])
    html = dashboard.render(make_snapshot(), v, fmt="html", now=FRESH_NOW)

    assert "Refresh all missing evidence" in html
    assert "Release blockers (1)" in html
    assert "Evidence gaps (2)" in html
    assert json.loads(dashboard.render(make_snapshot(), v, fmt="json",
                                       now=FRESH_NOW))["stale_plan"]["count"] == 2


def test_the_terminal_verdict_points_at_the_door_out_of_stale():
    v = _stale_verdict(GAPS, ["install_unknown", "test_unknown"])
    block = "\n".join(dashboard.render_readiness_block(v))
    assert "pyauto-heart fix stale" in block
    # the prompt hook's one-liner stays a one-liner
    quiet = "\n".join(dashboard.render_readiness_block(v, quiet=True))
    assert "fix stale" not in quiet


# --- the committed timing record's census on the two ⏱ rows ------------------
#
# The record (timings/gates.jsonl + timings/scripts/) is where the history now
# durably lives; the board says how much of it stands behind the numbers. It is
# a DETAIL LINE and nothing else: an older snapshot has no census and renders
# exactly as it always did, and the `performance` block never sees it.

TIMINGS_CENSUS = {
    "gates_days": 42, "gates_first": "2026-07-25", "gates_last": "2026-09-05",
    "scripts_observations": 96, "repos": 3, "unparseable": 0,
    "appended_today": {"gates": True, "scripts": {"RepoA": 1}},
}


def _record_snapshot(**kw):
    return make_snapshot(ci_timing=_ci_timing_slice(), no_run_census=_no_run_slice(),
                         smoke_timings=_smoke_timings_slice(),
                         timings_record=TIMINGS_CENSUS, **kw)


def test_the_record_census_renders_one_detail_line_under_each_timing_row():
    board = dashboard.build_board(_record_snapshot(), make_verdict(), now=FRESH_NOW)
    assert _section(board, "ci_timing").details[-1] == (
        "record: timings/gates.jsonl — 42 days")
    assert _section(board, "smoke_timings").details[-1] == (
        "record: timings/scripts/ — 96 observations across 3 repos")


def test_a_snapshot_without_the_census_renders_exactly_as_it_always_did():
    """Older snapshots (and a dev box that never appends) must be byte-identical
    — the census adds a line, it never changes a row."""
    v = make_verdict()
    without = _scripts_snapshot()
    assert "timings_record" not in without
    for fmt in ("term", "md", "html", "json"):
        out = dashboard.render(without, v, fmt=fmt, now=FRESH_NOW)
        assert "timings/gates.jsonl" not in out
        assert "timings/scripts/" not in out
    board = dashboard.build_board(without, v, now=FRESH_NOW)
    assert not any(d.startswith("record:") for d in _section(board, "ci_timing").details)
    assert not any(d.startswith("record:")
                   for d in _section(board, "smoke_timings").details)
    # An empty census is "no record", not "a record of nothing".
    empty = _scripts_snapshot()
    empty["timings_record"] = {}
    assert (dashboard.render(empty, v, fmt="md", now=FRESH_NOW)
            == dashboard.render(without, v, fmt="md", now=FRESH_NOW))


def test_the_census_never_touches_the_performance_block():
    """`performance` is the contract the Brain board and the next render's
    fallback consume verbatim — the census is a render-side detail only."""
    v = make_verdict()
    with_census = json.loads(dashboard.render(_record_snapshot(), v, fmt="json",
                                              now=FRESH_NOW))
    without = json.loads(dashboard.render(_scripts_snapshot(), v, fmt="json",
                                          now=FRESH_NOW))
    assert with_census["performance"] == without["performance"]
    assert "timings_record" not in with_census["performance"]


# --- the unit timings come from CI now (#206) -------------------------------
# The libraries' own gate emits the `unit-timings-<py>` artifact and
# `heart/checks/unit_timings.py` ingests it into the two summary files these
# sections already read — so two families left LOCAL_ONLY_FAMILIES, and a third
# (workspace_testmode_timing) was retired from the board as superseded by the
# per-script smoke row. Fake names throughout (the tenant firewall).

UNIT_NODEID = "tests/foo/test_bar.py::test_x"
UNIT_RUN_URL = "https://ci.invalid/OwnerX/RepoA/actions/runs/7"


def _unit_timings_slice(*, imports=True):
    return {
        "ts": TS,
        "repos": [
            {"repo": "RepoA", "python": "3.12", "run_id": 7,
             "run_url": UNIT_RUN_URL, "head_branch": "main", "head_sha": "abc",
             "at": TS, "tests": 1500, "wall_s": 412.0, "import_s": 3.6,
             "package": "pkg_a", "error": "",
             "suite": {"tests": 1500, "failures": 0, "errors": 0, "skipped": 3,
                       "wall_s": 412.0},
             "slowest": [{"nodeid": UNIT_NODEID, "seconds": 12.5}]},
            {"repo": "RepoB", "python": "3.12", "run_id": 8,
             "run_url": UNIT_RUN_URL, "head_branch": "main", "head_sha": "def",
             "at": TS, "tests": 200, "wall_s": 30.0, "import_s": 1.25,
             "package": "pkg_b", "error": "",
             "suite": {"tests": 200, "failures": 0, "errors": 0, "skipped": 0,
                       "wall_s": 30.0},
             "slowest": []},
        ],
        "tests": [{"repo": "RepoA", "python": "3.12", "nodeid": UNIT_NODEID,
                   "seconds": 12.5, "run_id": 7, "run_url": UNIT_RUN_URL,
                   "prev_s": 4.0, "prev_run_id": 6, "ratio": 3.13,
                   "delta_s": 8.5, "state": "warn", "prompt": "/hygiene perf: x"}],
        "imports": ([{"repo": "RepoA", "package": "pkg_a", "python": "3.12",
                      "seconds": 3.6, "run_id": 7, "run_url": UNIT_RUN_URL,
                      "baseline_s": 1.0, "samples": 3, "ratio": 3.6,
                      "state": "red", "prompt": "/hygiene perf: import"},
                     {"repo": "RepoB", "package": "pkg_b", "python": "3.12",
                      "seconds": None, "run_id": 8, "run_url": UNIT_RUN_URL,
                      "baseline_s": None, "samples": 0, "ratio": None,
                      "state": "building", "prompt": None}]
                    if imports else []),
        "slowed_tests": [], "slowed_imports": [], "errors": [],
        "thresholds": {},
    }


def _legacy_unit(**kw):
    summary = {"python": "ci", "repos_measured": 2, "repos_unavailable": [],
               "new_tests_no_baseline": 0, "red_count": 0, "yellow_count": 0,
               "green_count": 3, "red": [], "yellow": []}
    summary.update(kw)
    return summary


def _legacy_import(**kw):
    summary = {"python": "ci", "packages_measured": 2, "packages_unavailable": [],
               "new_packages_no_baseline": 0, "red_count": 0, "yellow_count": 0,
               "green_count": 2, "red": [], "yellow": []}
    summary.update(kw)
    return summary


def test_the_ingested_families_are_no_longer_local_only():
    """They are measured on the libraries' CI and ingested daily (#206), so
    greying them on the cloud render would be a lie about observed data;
    workspace_testmode_timing is retired from the board as superseded (#203)."""
    for family in ("import_time", "unit_test_timing", "workspace_testmode_timing"):
        assert family not in dashboard.LOCAL_ONLY_FAMILIES
        assert family not in dashboard.UNOBS_WATCHES


def test_a_cloud_render_with_no_slices_shows_no_rows_for_them():
    """No slice, no row — not a grey "not observed here" row either."""
    board = dashboard.build_board(make_snapshot(), make_verdict(),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES,
                                  now=FRESH_NOW)
    keys = [s.key for s in board.sections]
    for family in ("import_time", "unit_test_timing", "workspace_testmode_timing"):
        assert family not in keys


def test_the_ingested_sections_render_their_detail_lines_only_with_the_slice():
    plain = _section(dashboard.build_board(
        make_snapshot(unit_test_timing=_legacy_unit(), import_time=_legacy_import()),
        make_verdict(), now=FRESH_NOW), "unit_test_timing")
    assert plain.details == []

    board = dashboard.build_board(
        make_snapshot(unit_test_timing=_legacy_unit(), import_time=_legacy_import(),
                      unit_timings=_unit_timings_slice()),
        make_verdict(), now=FRESH_NOW)
    unit = _section(board, "unit_test_timing")
    # Suite wall-clock is separate from per-test comparisons and never summed.
    assert unit.details[0].startswith("RepoA · Python 3.12: wall-clock 412.00s · 1500 tests")
    assert "tests/foo/test_bar.py::test_x: 12.50s" in unit.details[1]
    assert "measured regression" in unit.details[1]
    assert unit.details[2].startswith("RepoB · Python 3.12: wall-clock 30.00s · 200 tests")
    imports = _section(board, "import_time")
    assert "pkg_a · Python 3.12: 3.60s · Baseline 1.00s · change +260%" in imports.details[0]
    assert "pkg_b · Python 3.12: unavailable" in imports.details[1]
    assert unit.state == dashboard.OK and imports.state == dashboard.OK


def test_board_json_carries_the_unit_block_only_when_observed():
    old = dashboard.build_board(_perf_snapshot(), make_verdict(), now=FRESH_NOW)
    assert "unit" not in old.performance

    snap = make_snapshot(ci_timing=_ci_timing_slice(), no_run_census=_no_run_slice(),
                         unit_timings=_unit_timings_slice())
    new = dashboard.build_board(snap, make_verdict(), now=FRESH_NOW)
    unit = new.performance["unit"]
    assert unit["schema"] == 1
    assert unit["tests"][0]["prompt"] == "/hygiene perf: x"
    assert unit["imports"][0]["state"] == "red"
    assert len(unit["repos"]) == 2
    # The rest of the block is byte-identical: `unit` is purely additive.
    assert json.dumps(old.performance, sort_keys=True) == json.dumps(
        {k: v for k, v in new.performance.items() if k != "unit"}, sort_keys=True)


def test_unit_timings_alone_still_yields_a_performance_block():
    board = dashboard.build_board(make_snapshot(unit_timings=_unit_timings_slice()),
                                  make_verdict(), now=FRESH_NOW)
    assert board.performance["unit"]["repos"]
    assert board.performance["gates"] == [] and board.performance["no_run"]["rows"] == []


def test_malformed_unit_timings_slices_never_break_the_board():
    for snap in (make_snapshot(unit_timings="nope"),
                 make_snapshot(unit_timings=[]),
                 make_snapshot(unit_timings={"repos": None, "imports": "nope"}),
                 make_snapshot(unit_test_timing=_legacy_unit(),
                               import_time=_legacy_import(),
                               unit_timings={"repos": [None, "x", {"slowest": "no"}],
                                             "imports": [None, "x", {}]})):
        for fmt in ("term", "md", "html", "json"):
            assert isinstance(dashboard.render(snap, make_verdict(), fmt=fmt,
                                               now=FRESH_NOW), str)


# --- the current epoch on the two ⏱ rows (#208) ------------------------------
#
# A boundary in timings/epochs.jsonl is where the world changed, and every
# record reader compares only inside the current one — so the history a timing
# row claims to stand on is the history SINCE that boundary, and the row says
# so. Additive on the same rule as the census itself: a snapshot whose census
# carries no epoch renders byte-identically to how it always did.

TIMINGS_CENSUS_EPOCH = dict(TIMINGS_CENSUS, epochs=1,
                            epoch={"label": "legacy", "date": "2026-09-05"})


def _epoch_snapshot(**kw):
    return make_snapshot(ci_timing=_ci_timing_slice(), no_run_census=_no_run_slice(),
                         smoke_timings=_smoke_timings_slice(),
                         timings_record=TIMINGS_CENSUS_EPOCH, **kw)


def test_both_record_lines_name_the_epoch_they_are_measured_inside():
    board = dashboard.build_board(_epoch_snapshot(), make_verdict(), now=FRESH_NOW)
    assert _section(board, "ci_timing").details[-1] == (
        "record: timings/gates.jsonl — 42 days · epoch legacy since 2026-09-05")
    assert _section(board, "smoke_timings").details[-1] == (
        "record: timings/scripts/ — 96 observations across 3 repos"
        " · epoch legacy since 2026-09-05")


def test_a_census_without_an_epoch_renders_the_lines_it_always_did():
    """One unbroken epoch is the record's old behaviour, and it must read like
    it: no suffix, not an empty one."""
    board = dashboard.build_board(_record_snapshot(), make_verdict(), now=FRESH_NOW)
    for key in ("ci_timing", "smoke_timings"):
        assert "epoch" not in _section(board, key).details[-1]


def test_the_performance_block_carries_the_epoch_only_when_there_is_one():
    """`performance` is the contract the Brain board reads verbatim: the key is
    additive, and a census with no boundary leaves the block byte-identical."""
    v = make_verdict()
    with_epoch = json.loads(dashboard.render(_epoch_snapshot(), v, fmt="json",
                                             now=FRESH_NOW))
    without = json.loads(dashboard.render(_record_snapshot(), v, fmt="json",
                                          now=FRESH_NOW))
    assert with_epoch["performance"]["epoch"] == {"label": "legacy",
                                                  "date": "2026-09-05"}
    assert "epoch" not in without["performance"]
    stripped = dict(with_epoch["performance"])
    stripped.pop("epoch")
    assert stripped == without["performance"]


def test_a_half_written_epoch_is_no_epoch_at_all():
    """A boundary with no label could not be named on a row and a boundary with
    no date could not be compared against — neither is one."""
    v = make_verdict()
    for epoch in (None, {}, {"label": "legacy"}, {"date": "2026-09-05"}, "legacy"):
        census = dict(TIMINGS_CENSUS, epoch=epoch)
        board = dashboard.build_board(
            make_snapshot(ci_timing=_ci_timing_slice(),
                          no_run_census=_no_run_slice(),
                          smoke_timings=_smoke_timings_slice(),
                          timings_record=census),
            v, now=FRESH_NOW)
        assert "epoch" not in _section(board, "ci_timing").details[-1]


# --- hot or cold, on the line the numbers are on ----------------------------
# The smoke gate restores a JAX compile cache between runs, so two legs of the
# same repo can differ by the whole cost of recompiling. A reader looking at a
# jump needs that beside the seconds, not a click away.

def _cached_scripts_snapshot(jax="hit", numba="unknown", **kw):
    slice_ = _smoke_timings_slice(**kw)
    if jax is not None:
        slice_["repos"][0]["cache"] = {"jax": jax, "datasets": "miss",
                                       "numba": numba, "epoch": "1"}
    return make_snapshot(ci_timing=_ci_timing_slice(),
                         no_run_census=_no_run_slice(), smoke_timings=slice_)


def test_a_known_cache_state_is_bracketed_on_the_per_repo_line():
    for state in ("hit", "miss"):
        sec = _section(dashboard.build_board(_cached_scripts_snapshot(state),
                                             make_verdict(), now=FRESH_NOW),
                       "smoke_timings")
        assert sec.details[0].startswith(f"RepoA py3.12 [jax cache {state}]:")
        # Everything after the prefix is untouched.
        assert sec.details[0].endswith("imaging/x.py 30s · imaging/y.py 5s"
                                       "  (2 scripts, 35s total)")


def test_a_known_numba_state_joins_the_same_bracket():
    """The gate restores two caches, so the line says both — and stays exactly
    `[jax cache hit]` for a leg whose numba state is unknown, which is every
    artifact from before that cache existed."""
    sec = _section(dashboard.build_board(
        _cached_scripts_snapshot("hit", numba="miss"), make_verdict(),
        now=FRESH_NOW), "smoke_timings")
    assert sec.details[0].startswith("RepoA py3.12 [jax cache hit, numba miss]:")
    sec = _section(dashboard.build_board(
        _cached_scripts_snapshot("miss", numba="hit"), make_verdict(),
        now=FRESH_NOW), "smoke_timings")
    assert sec.details[0].startswith("RepoA py3.12 [jax cache miss, numba hit]:")
    # Everything after the prefix is untouched.
    assert sec.details[0].endswith("imaging/x.py 30s · imaging/y.py 5s"
                                   "  (2 scripts, 35s total)")


def test_an_unknown_or_absent_cache_state_leaves_the_line_unchanged():
    """A leg from before the cache-state sidecar existed renders exactly as it
    always did — no bracket, and certainly no claim that it ran cold."""
    unchanged = ("RepoA py3.12: imaging/x.py 30s · imaging/y.py 5s"
                 "  (2 scripts, 35s total)")
    for snap in (_cached_scripts_snapshot(None),
                 _cached_scripts_snapshot("unknown"),
                 _cached_scripts_snapshot("warm")):
        sec = _section(dashboard.build_board(snap, make_verdict(), now=FRESH_NOW),
                       "smoke_timings")
        assert sec.details[0] == unchanged


def test_the_scripts_block_inherits_the_cache_state_with_no_renderer_change():
    """`performance.scripts` carries the repos verbatim, so the Brain board and
    the next render's fallback read the field without this file knowing it."""
    d = json.loads(dashboard.render(_cached_scripts_snapshot("hit"), make_verdict(),
                                    fmt="json", now=FRESH_NOW))
    assert d["performance"]["scripts"]["repos"][0]["cache"] == {
        "jax": "hit", "datasets": "miss", "numba": "unknown", "epoch": "1"}
    assert d["schema_version"] == dashboard.SCHEMA_VERSION   # purely additive


# --- the fixed overhead, on the same line as the numbers --------------------
# A fifth of every `_test` leg is spent before the first script runs. A reader
# looking at a leg's total needs that beside it, not in a different artifact.

def _setup_scripts_snapshot(setup_s):
    slice_ = _smoke_timings_slice()
    slice_["repos"][0]["cache"] = {"jax": "unknown", "datasets": "unknown",
                                   "numba": "unknown", "epoch": "",
                                   "setup_s": setup_s}
    return make_snapshot(ci_timing=_ci_timing_slice(),
                         no_run_census=_no_run_slice(), smoke_timings=slice_)


def _scripts_line(snapshot):
    return _section(dashboard.build_board(snapshot, make_verdict(),
                                          now=FRESH_NOW), "smoke_timings").details[0]


def test_a_measured_setup_is_appended_after_the_coverage_tail():
    """After the tail and not inside it: a leg that got faster by running fewer
    scripts and a leg that got faster by installing quicker are different
    events, and the line has to keep them apart."""
    assert _scripts_line(_setup_scripts_snapshot(104)) == (
        "RepoA py3.12: imaging/x.py 30s · imaging/y.py 5s"
        "  (2 scripts, 35s total) · setup 104s")
    # Whole seconds on the line whatever the sidecar carried — the same
    # `_as_int` truncation every other count on this board goes through.
    assert _scripts_line(_setup_scripts_snapshot(103.6)).endswith("· setup 103s")
    # And the cache bracket, when there is one, is unaffected by the addition.
    line = _scripts_line(_cached_scripts_snapshot("hit"))
    assert line.startswith("RepoA py3.12 [jax cache hit]:")


def test_an_unmeasured_setup_leaves_the_line_exactly_as_it_was():
    """Every artifact from before the mark steps existed. The unknown case is
    pinned by the cache-state tests above too; this says the setup work did not
    move it."""
    unchanged = ("RepoA py3.12: imaging/x.py 30s · imaging/y.py 5s"
                 "  (2 scripts, 35s total)")
    for value in (None, "104", True, -5, float("nan")):
        assert _scripts_line(_setup_scripts_snapshot(value)) == unchanged, value
    # No cache block at all — a leg the download failed on, or an older board.
    assert _scripts_line(_cached_scripts_snapshot(None)) == unchanged


# --- the same bracket, on the unit suite line --------------------------------
# The libraries' gate restores a JAX compile cache and a numba function cache
# too, so a suite's wall-clock is only readable beside what it ran under.

def _unit_cached_snapshot(cache):
    slice_ = _unit_timings_slice()
    if cache is not None:
        slice_["repos"][0]["cache"] = cache
    return make_snapshot(unit_test_timing=_legacy_unit(),
                         import_time=_legacy_import(), unit_timings=slice_)


def _unit_line(cache):
    board = dashboard.build_board(_unit_cached_snapshot(cache), make_verdict(),
                                  now=FRESH_NOW)
    return _section(board, "unit_test_timing").details[0]


def test_a_known_unit_cache_state_is_beside_the_suite_time():
    assert "jax cache hit · numba cache miss" in _unit_line({"jax": "hit", "numba": "miss"})
    assert "jax cache miss · numba cache miss" in _unit_line({"jax": "miss", "numba": "miss"})
    assert _unit_line({"jax": "hit", "numba": "unknown"}).endswith("jax cache hit")


def test_an_unknown_or_absent_unit_cache_state_leaves_the_line_unchanged():
    unchanged = _unit_line(None)
    assert "cache" not in unchanged
    for cache in ({}, {"jax": "unknown", "numba": "unknown"},
                  {"jax": "warm", "numba": None}, "nonsense"):
        assert _unit_line(cache) == unchanged


# --- the organ-cockpit state.json feed (PyAutoBrain#416, contract v1) --------
STATE_KEYS = {"schema_version", "organ", "repo", "status", "headline",
              "updated", "pages_url", "items"}


def _assert_valid_state(doc):
    assert set(doc) == STATE_KEYS
    assert doc["schema_version"] == 1
    assert doc["organ"] == "heart" and doc["repo"] == "PyAutoHeart"
    assert doc["status"] in ("green", "yellow", "red", "stale", "grey")
    assert doc["updated"].endswith("Z")
    datetime.datetime.strptime(doc["updated"], "%Y-%m-%dT%H:%M:%SZ")
    assert doc["pages_url"] == dashboard.PAGES_URL
    assert isinstance(doc["headline"], str) and doc["headline"]
    for item in doc["items"]:
        assert item["severity"] in ("red", "yellow", "info")
        assert len(item["text"]) <= 160
        assert "url" in item


def test_to_state_green_board():
    board = dashboard.build_board(make_snapshot(), make_verdict(), now=FRESH_NOW)
    doc = dashboard.to_state(board)
    _assert_valid_state(doc)
    assert doc["status"] == "green"
    assert doc["updated"] == "2026-06-01T00:00:00Z"
    assert "Release GREEN; monitoring" in doc["headline"]
    assert doc["items"]  # this fixture lacks complete monitoring evidence


def test_to_state_red_items_carry_url_and_prompt():
    snap = make_snapshot()
    snap["repos"]["PyAutoFit"]["ci_status"].update(
        conclusion="failure", url="https://example.org/actions/runs/1")
    v = make_verdict("red", 40, red_reasons=["PyAutoFit: CI failure " + "x" * 300],
                     yellow_reasons=["autolens_workspace: open PR"])
    doc = dashboard.to_state(dashboard.build_board(snap, v, now=FRESH_NOW))
    _assert_valid_state(doc)
    assert doc["status"] == "red"
    assert doc["headline"].startswith("Release RED; monitoring RED")
    red = [i for i in doc["items"] if i["severity"] == "red"]
    assert red and red[0]["url"].endswith("/actions/runs/1")
    assert red[0]["prompt"].startswith("Use the bug skill.")
    assert any(i["severity"] == "yellow" for i in doc["items"])


def test_to_state_stale_reasons_become_info_items():
    v = make_verdict("stale", 90)
    v["stale_reasons"] = ["release validation: evidence expired"]
    doc = dashboard.to_state(dashboard.build_board(make_snapshot(), v, now=FRESH_NOW))
    _assert_valid_state(doc)
    assert doc["status"] == "stale"
    assert doc["headline"].startswith("Release STALE; monitoring STALE")
    assert any(i["text"] == "release validation: evidence expired" and i["severity"] == "info" for i in doc["items"])


def test_to_state_naive_and_microsecond_ts_normalise_to_z():
    board = dashboard.build_board(make_snapshot(ts="2026-06-01T00:00:00.123456"),
                                  make_verdict(), now=FRESH_NOW)
    assert dashboard.to_state(board)["updated"] == "2026-06-01T00:00:00Z"


def test_to_state_unknown_verdict_is_grey():
    board = dashboard.build_board({"ts": ""}, {}, now=FRESH_NOW)
    doc = dashboard.to_state(board)
    _assert_valid_state(doc)
    assert doc["status"] == "grey"


def test_state_fmt_renders_json():
    doc = json.loads(dashboard.render(make_snapshot(), make_verdict(), fmt="state",
                                      now=FRESH_NOW))
    _assert_valid_state(doc)


def test_main_no_cache_state_emits_grey(monkeypatch, tmp_path, capsys):
    from heart import state
    monkeypatch.setattr(state, "HEART_STATE_FILE", tmp_path / "absent.json")
    rc = dashboard.main(["--state"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 0
    _assert_valid_state(doc)
    assert doc["status"] == "grey"


def test_state_fmt_without_verdict_is_grey():
    doc = json.loads(dashboard.render(make_snapshot(), None, fmt="state", now=FRESH_NOW))
    _assert_valid_state(doc)
    assert doc["status"] == "grey"


@pytest.mark.parametrize("verdict", ["green", "yellow", "red", "stale"])
def test_rendered_copy_payloads_are_assistant_agnostic(verdict):
    # theme() resolves the shared Brain board directory in local and CI layouts.
    dashboard.theme()
    from copy_contract import assert_portable_copy_payloads
    page = dashboard.render(make_snapshot(), make_verdict(verdict),
                            fmt="html", now=FRESH_NOW)
    assert_portable_copy_payloads(page)


def test_cloud_test_run_without_artifact_is_unobserved():
    snap = make_snapshot(test_run={})
    board = dashboard.build_board(snap, make_verdict("stale", 90),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "test_run")
    assert section.state == dashboard.UNOBS
    assert "no report.json" in section.summary


def test_cloud_test_run_renders_failed_counts_and_no_invented_zeros():
    snap = make_snapshot(test_run={"ready": False, "counts_measured": True,
                                   "passed": 1400, "failed": 1, "skipped": 120,
                                   "run_label": "cloud#42"})
    board = dashboard.build_board(snap, make_verdict("yellow", 80),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "test_run")
    assert section.state == dashboard.FAIL
    assert "1400p / 1f / 120s" in section.summary

    snap["test_run"] = {"ready": False, "run_label": "cloud#43", "source": "cloud"}
    board = dashboard.build_board(snap, make_verdict("yellow", 80),
                                  unobserved=dashboard.LOCAL_ONLY_FAMILIES, now=FRESH_NOW)
    section = next(s for s in board.sections if s.key == "test_run")
    assert "counts not ingested" in section.summary
    assert "0p" not in section.summary


def test_panel_refresh_never_substitutes_verdict_evidence_date(monkeypatch):
    theme = dashboard.theme()
    calls = []
    monkeypatch.setattr(theme, "orchestration_panel", lambda *a, **kw: calls.append(kw) or "")
    snap = make_snapshot()
    dashboard.render(snap, make_verdict(), fmt="html", now=FRESH_NOW)
    assert calls[-1]["refreshed_at"] == snap["ts"]
    assert calls[-1]["refresh_url"].endswith("/actions/workflows/heart-health.yml")
    snap.pop("ts")
    dashboard.render(snap, make_verdict(), fmt="html", now=FRESH_NOW)
    assert calls[-1]["refreshed_at"] is None


def test_the_page_links_once_to_what_maintenance_did_and_nothing_else_changes():
    """A pointer to the Brain's Homeostasis page beside the checks. It is HTML
    only: the verdict, the score and every machine surface never mention it."""
    import copy
    import json
    snap, verdict = _failing_snapshot(), make_verdict("red", 45)
    before = copy.deepcopy((snap, verdict))
    out = dashboard.render(snap, verdict, fmt="html", now=FRESH_NOW)
    base = dashboard.PAGES_URL.rsplit("/", 2)[0]
    assert out.count(f'href="{base}/PyAutoBrain/homeostasis/"') == 1
    # Above the first folded section, so it is seen without opening anything.
    link = out.index('<p class="maintenance-link">')
    assert link < out.index('<details class="board-section">') < out.index("Observed checks</h2>")
    assert (snap, verdict) == before
    for fmt in ("json", "md", "term"):
        other = dashboard.render(snap, verdict, fmt=fmt, now=FRESH_NOW)
        assert "homeostasis" not in (other if isinstance(other, str)
                                     else json.dumps(other)).lower()
