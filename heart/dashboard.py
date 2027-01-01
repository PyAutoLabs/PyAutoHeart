"""heart/dashboard.py — the ONE unified health-dashboard renderer.

This module is the single source of truth for "the board": one pure
:func:`render` function projects the SAME cached snapshot (+ the readiness
verdict + the release-validation report) into every surface's format. Nothing
here recomputes health — the web page, the CLI line, and the mobile card are all
projections of ``state.json`` + ``release_ready.json`` (+ ``validation_report``),
so the three surfaces *cannot disagree* (the "unify invariant").

    render(snapshot, verdict, validation, *, fmt) -> str
        fmt = "term"     # the full colour board (what `status`/`readiness` show)
            | "oneline"  # compact one-liner for the venv/prompt hook
            | "md"       # GitHub-flavoured markdown (step summary / issue)
            | "md-brief" # the README strip: verdict + linked blockers + board link
            | "html"     # standalone self-contained page (GitHub Pages)
            | "json"     # the machine surface the Health Agent + mobile consume

Both ``render`` and the intermediate :func:`build_board` are **pure** (snapshot
in → value out, no I/O), mirroring ``heart/readiness.py::compute`` and
``heart/status.py::render``, so they stay trivially testable on Heart's
stdlib-only test footprint. ``status.render`` and ``readiness.render_block``
delegate here so there is exactly one definition of what the board looks like.

**Cloud-only-honest.** The scheduled cloud job only observes the two API-safe
checks (ci_status, open_prs); it has no local working tree. Passing the
local-only check families in ``unobserved`` makes the board mark them
"not observed here" instead of silently showing them green. The dev box
enriches the SAME page — never a second, competing page — via
``pyauto-heart publish`` (heart/publish.py), which commits a distilled
``state/devbox_board.json`` this renderer merges in (``devbox=``), each row
age-stamped "observed Nh ago on the dev box" and falling back to unobserved
once the observation is older than ``DEVBOX_FRESH_SECONDS``.

**Actionable, not just readable.** Every blocker/warning is also structured
(``Board.blockers``: text, repo, run url, and a copyable ``/bug`` prompt), and
sections that need a hand carry an ``action`` — the exact command or AI
prompt to copy. An evidence gap carries more: the ``command`` that re-runs the
check behind it (looked up from ``STALE_REMEDIES`` by the readiness gate key,
never guessed from the sentence), and the whole stale tier carries one
``stale_plan`` — a single prompt, and where possible a single command chain,
that closes every current gap at once. The html surface renders these as one-tap 📋 buttons (the
PyAutoMind dashboard pattern); md links them; json carries them verbatim.
"""

from __future__ import annotations

import datetime
import html as _html
import json
import os
import pathlib
import shlex
import sys
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from heart import _workspace, validate, timing_display
from heart.checks import mind_checkout_lag
from heart.checks.ci_status import failing_workflows
from heart.checks.test_run import counts_measured as tr_counts_measured
from heart.heart_color import (
    c_bold, c_dim, c_fail, c_info, c_meta, c_ok, c_warn,
    glyph_fail, glyph_info, glyph_ok, glyph_warn,
)

# --- states a section / row can carry ---------------------------------------
OK = "ok"
WARN = "warn"
FAIL = "fail"
UNOBS = "unobserved"
INFO = "info"

# Check families that only a local working tree can observe. On the cloud job
# these are passed as ``unobserved`` so the board marks them honestly rather
# than implying they are green. (Spec §2 "Cloud-safe caveat".)
#
# Three families LEFT this tuple in #206, and cloud test-run evidence
# leaves it once the scheduled job ingests the workspace validation artifact.
# `import_time` and `unit_test_timing`
# are now cloud-OBSERVED by ingestion: the libraries' own CI emits the
# `unit-timings-<py>` artifact and `heart/checks/unit_timings.py` writes exactly
# these two summary files from it, so greying the rows on the cloud job would be
# a lie about data the job measured. `workspace_testmode_timing` is superseded
# on the board by the per-script Smoke scripts row (#203) — the smoke gates
# already run those scripts in TEST_MODE=2 on every PR — and is retired from the
# board rather than greyed: its section still renders if a dev-box snapshot
# carries the slice, but the cloud render no longer claims to be watching it.
LOCAL_ONLY_FAMILIES = (
    "repo_state",
    "worktree_drift",
    "script_timing",
    "profiling_drift",
    "version_skew",
)

# The board advertises its own age; older than this (seconds) is "stale" — a
# cached board that does not flag its own staleness is a footgun. The daemon
# ticks every ~5 min, so an hour without a fresh tick warrants a nudge.
STALE_AFTER_SECONDS = 3600

# A published dev-box observation older than this renders as unobserved again
# (with its age) rather than as live data — a two-day-old drift report shown
# as current would be worse than the honest grey row.
DEVBOX_FRESH_SECONDS = 48 * 3600

# GitHub owner per repo, for repo/run links on blockers. Derived from the
# declared config surface (config/repos.yaml `owner:`), never hardcoded —
# the tenant firewall keeps instance facts out of organ code.
def _repo_owners() -> dict:
    import pathlib

    import yaml

    cfg_path = pathlib.Path(__file__).resolve().parents[1] / "config" / "repos.yaml"
    cfg = yaml.safe_load(cfg_path.read_text()) or {}
    owners: dict = {}
    for group in (cfg.get("repos") or {}).values():
        for r in group if isinstance(group, list) else []:
            if isinstance(r, dict) and r.get("name") and r.get("owner"):
                owners[str(r["name"])] = str(r["owner"])
    return owners


REPO_OWNERS = _repo_owners()

# One line per local-only family on WHAT the dev box would observe — shown on
# the grey rows so "not observed here" is a fact with a remedy, not a shrug.
# One line per LOCAL-ONLY family, exactly: the three that left
# LOCAL_ONLY_FAMILIES in #206 have no entry here either, because a watch line
# for a family that is never unobserved describes a grey row that can no longer
# render.
UNOBS_WATCHES = {
    "worktree_drift": "task worktrees vs the active.md ledger (orphans, missing, dirty)",
    "script_timing": "workspace script runtimes vs their baselines",
    "profiling_drift": "pinned profiling results vs their baselines",
    "version_skew": "workspace version floors vs the newest releases",
}

# What 📋 on a grey row copies: observe the family locally, then publish the
# distilled observation so this page fills in.
OBSERVE_ACTION = {"label": "observe on the dev box",
                  "payload": "pyauto-heart tick && pyauto-heart publish"}

# Library repos, used to split the per-repo table into libraries vs workspaces
# when a repo body carries no group label. Derived from the policy file
# (config/repos.yaml `repos.libraries`) — dashboard cannot import readiness
# (cycle), so it reads the same file directly.
def _library_names() -> tuple:
    import pathlib

    import yaml

    cfg_path = pathlib.Path(__file__).resolve().parents[1] / "config" / "repos.yaml"
    cfg = yaml.safe_load(cfg_path.read_text()) or {}
    return tuple(r["name"] for r in cfg["repos"]["libraries"])


DEFAULT_LIBRARIES = _library_names()
GATED_WORKSPACE_GROUPS = frozenset({"workspaces", "workspaces_test", "howto"})

# The public Pages board (the badge's entry point). Kept here so every surface
# that links "the webpage" agrees on the URL.
PAGES_URL = "https://pyautolabs.github.io/PyAutoHeart/"

# The family look lives once, in the Brain (``board/_theme.py``): the
# stylesheet, the hero that redraws this organ's logo as a mark, and the
# cross-board footer. Imported rather than copied, so the look moves for the
# whole family at once — heart-health.yml checks PyAutoBrain out beside this
# repo, and a local run finds the sibling checkout the way the other PyAuto
# tools resolve each other.
HEART_HOME = pathlib.Path(__file__).resolve().parents[1]
BOARD_KEY = "heart"  # this board's entry in the Brain's palette table


def _workspace_root() -> pathlib.Path:
    """Where the sibling PyAuto checkouts live — via `heart/_workspace.py`.

    The workspace directory's own name is an instance fact, so it is never
    written here; neither is the `$HOME`-relative path this used to fall back
    to. That fallback named the directory ABOVE the workspace, so `_workspace_root() /
    "PyAutoBrain"` pointed at a path that has never existed — masked only
    because `theme()` tries it last, after the sibling checkout that answers.
    `$PYAUTO_ROOT` still wins, as the resolver's first rule.
    """
    return _workspace.workspace_root()


def theme():
    """The shared theme module, or a RuntimeError naming the fix.

    Only the html surface needs it; the md/json/badge surfaces never call
    here, so the Health Agent keeps working with no PyAutoBrain in reach.
    """
    for cand in (os.environ.get("PYAUTO_BRAIN"), HEART_HOME / "PyAutoBrain",
                 HEART_HOME.parent / "PyAutoBrain",
                 _workspace.repo_path(_workspace_root(), "PyAutoBrain")):
        if not cand:
            continue
        board_dir = pathlib.Path(cand) / "board"
        if (board_dir / "_theme.py").is_file():
            if str(board_dir) not in sys.path:
                sys.path.insert(0, str(board_dir))
            import _theme
            return _theme
    raise RuntimeError(
        "the shared board theme (PyAutoBrain/board/_theme.py) is not in reach "
        "— check PyAutoBrain out beside this repo or set PYAUTO_BRAIN")

# The one-tap board family — the cross-board footer nav every board carries,
# each board skipping its own entry.
#
# Membership and order are NOT decided here: they live once, in the Brain's
# `config/policy.yaml` `board: boards:`, and `_theme.board_links` is the read.
# This file used to keep its own tuple, written before the Cortex had a board
# — so this footer was short a chip and out of the family's order, and nothing
# noticed. The tuple below survives only as the fallback for an older
# PyAutoBrain checkout whose theme predates the helper; it is deliberately the
# old list, because a fallback that guessed at the current one would drift the
# same way. The base comes from PAGES_URL so the owner is named exactly once
# in this file.
BOARD_FAMILY = (("mind", "PyAutoMind"), ("brain", "PyAutoBrain"),
                ("hands", "PyAutoHands"), ("memory", "PyAutoMemory"),
                ("organism", "PyAutoScientist"))


def _boards_nav_html() -> str:
    """The cross-board footer — one chip per sibling, each in its own organ's
    colour (the theme owns the chip palette AND the family's membership; this
    board owns only which page it is)."""
    t_ = theme()
    base = PAGES_URL.rsplit("/", 2)[0]
    links = getattr(t_, "board_links", None)
    links = (links(base, BOARD_KEY) if links else
             {key: f"{base}/{repo}/" for key, repo in BOARD_FAMILY})
    return t_.boards_footer(links, BOARD_KEY)


def _html_maintenance() -> str:
    """One link to what maintenance did about these checks (the Brain's
    Homeostasis page). A pointer only: nothing here reads that page, and it
    never enters the verdict, the score or monitoring. It sits above the
    section, because the shared layout folds each section shut."""
    base = PAGES_URL.rsplit("/", 2)[0]
    return ('<p class="maintenance-link">Is upkeep helping? '
            f'<a href="{base}/PyAutoBrain/homeostasis/">See what maintenance has '
            'fixed and what is still waiting</a>.</p>')


# v2: sections gained links/action/observed_ago; the board gained structured
# `blockers` ({text, severity, repo, repo_url, run_url, prompt}). Additive.
# v3: a blocker gained `command` (the shell remedy behind a stale row, None
# when the gap needs a conversation) and the board gained `stale_plan` — the
# ONE payload that closes every current evidence gap. Additive.
SCHEMA_VERSION = 3


@dataclass
class Section:
    """One board row: a topic, its worst-of state, a summary, and details."""

    key: str
    title: str
    state: str
    summary: str
    details: list[str] = field(default_factory=list)
    # {label, url} — e.g. the failing CI runs behind a red repo group.
    links: list[dict] = field(default_factory=list)
    # {label, payload} — what a 📋 button copies for this row (a command or a
    # AI prompt), or None when the row needs no hand.
    action: dict | None = None
    # "observed 6h ago on the dev box" when this row came from a published
    # dev-box observation rather than this render's own snapshot.
    observed_ago: str | None = None
    # HTML-only projection built from measurement fields, never parsed prose.
    detail_html: list[str] = field(default_factory=list)
    entries: list[dict] = field(default_factory=list)
    timing_html: str = ""


@dataclass
class Board:
    """The whole board as data — every surface is a projection of this."""

    verdict: str          # green | stale | yellow | red
    score: int
    ts: str               # snapshot timestamp
    age_seconds: float | None
    stale: bool           # board-tick staleness (snapshot age), NOT the verdict tier
    red_reasons: list[str]
    yellow_reasons: list[str]
    sections: list[Section]
    monitoring: dict | None = None
    # readiness freshness tier: evidence missing/expired, nothing known-bad
    # (heart/readiness.py) — distinct from the tick-age `stale` bool above.
    stale_reasons: list[str] = field(default_factory=list)
    # The reasons above, STRUCTURED: {text, severity, repo, repo_url, run_url,
    # prompt}. The flat lists stay for compatibility; this is what the html
    # 📋 buttons, the md links, and the json consumers act on.
    blockers: list[dict] = field(default_factory=list)
    # The ⏱ performance surface: CI wall-clock gates + their history, hang/kill
    # events, the per-SCRIPT smoke timings, and the NO_RUN census — the block
    # the Brain board consumes verbatim. Every actionable row inside carries its
    # own ready-to-paste prompt; the consumer never re-derives one. None when no
    # timing slice was observed (an absent block is honest; an empty one implies
    # "measured, nothing there").
    performance: dict | None = None
    # {count, command, prompt}: one copyable plan that closes EVERY current
    # evidence gap, so a STALE board is one tap from being cleared instead of
    # N. None when nothing is stale, or when no gap has a known remedy.
    stale_plan: dict | None = None
    fix_plan: dict | None = None
    penalties: list[dict] | None = None
    # The verdict's `reasons_detail` (stable id + evidence per reason), with
    # `first_seen` on each red one. Published in board.json only; None when the
    # verdict predates the field.
    reasons_detail: list[dict] | None = None
    # The verdict's `unobserved`: RED ids it could not judge. board.json only.
    unobserved_ids: list[str] | None = None
    vantage: str = "local snapshot"
    devbox_observed: str | None = None
    # Capture time only; verdict evidence timestamps cannot establish a refresh.
    refreshed_at: str | None = None


    resource_catalogue: dict | None = None
    resource_repos: dict = field(default_factory=dict)
    resource_now: datetime.datetime | None = None

# --- verdict/state → glyph & colour maps ------------------------------------
_VERDICT_STATE = {"red": FAIL, "yellow": WARN, "stale": INFO, "green": OK}
_VERDICT_WORD = {"red": "RED", "yellow": "YELLOW", "stale": "STALE", "green": "GREEN"}
_STATE_MD = {OK: "🟢", WARN: "🟡", FAIL: "🔴", UNOBS: "⚪", INFO: "🔵"}
_STATE_HTML = {OK: "ok", WARN: "warn", FAIL: "fail", UNOBS: "unobs", INFO: "info"}
_BADGE_COLOR = {"red": "red", "yellow": "yellow", "stale": "blue", "green": "brightgreen"}


def _colour(state: str, text: str) -> str:
    if state == OK:
        return c_ok(text)
    if state == WARN:
        return c_warn(text)
    if state == FAIL:
        return c_fail(text)
    if state == UNOBS:
        return c_meta(text)
    return c_info(text)


def _glyph(state: str) -> str:
    if state == OK:
        return glyph_ok()
    if state == WARN:
        return glyph_warn()
    if state == FAIL:
        return glyph_fail()
    if state == UNOBS:
        return c_meta("·")
    return glyph_info()


# The sparkline ramp. Eight levels is enough resolution for a 30-point daily
# history and narrow enough to sit inside a table cell on a phone.
SPARK_CHARS = "▁▂▃▄▅▆▇█"


def sparkline(values: Sequence[Any]) -> str:
    """A unicode sparkline over ``values``; "" under two points.

    Pure and defensive: non-numeric entries are dropped, and a flat series
    renders mid-ramp rather than dividing by zero. One point is not a trend —
    the empty string keeps the board from drawing a shape that means nothing
    (the "every stored history is one value repeated seven times" lesson).
    """
    nums = [float(v) for v in (values or []) if isinstance(v, (int, float))]
    if len(nums) < 2:
        return ""
    lo, hi = min(nums), max(nums)
    if hi <= lo:
        return SPARK_CHARS[len(SPARK_CHARS) // 2] * len(nums)
    span = hi - lo
    last = len(SPARK_CHARS) - 1
    return "".join(
        SPARK_CHARS[min(last, int((n - lo) / span * len(SPARK_CHARS)))] for n in nums
    )


def _dur(seconds: Any) -> str:
    """Compact wall-clock: minutes above a minute, seconds below it."""
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return "?"
    if seconds < 60:
        return f"{int(round(seconds))}s"
    return f"{int(round(seconds / 60))}m"


def _setup_seconds(cache):
    """A leg's measured setup seconds out of its cache block, or ``None``.

    The block is read straight off the published board or a fresh snapshot, so
    it may be anything at all: only a finite non-negative number is a
    measurement, and everything else — absent, a string, a bool — is the
    honest unknown that renders nothing.
    """
    src = cache if isinstance(cache, dict) else {}
    value = src.get("setup_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return seconds if seconds >= 0 else None


def _cache_bracket(cache: Any, jax_label: str = "jax") -> str:
    """`` [jax hit, numba miss]`` for the states that are KNOWN, else ``""``.

    Hot or cold, said on the line the numbers are on: a leg that ran with a
    restored compile cache is not comparable to one that recompiled, and a
    reader looking at a jump needs that beside the seconds rather than a click
    away. Only known states are named — a leg from before the cache-state
    sidecar existed, or from before the numba cache was added, renders exactly
    as it always did.

    ``jax_label`` is the scripts row's ``jax cache`` wording, kept verbatim so
    that row is unchanged for every leg whose numba state is unknown.
    """
    src = cache if isinstance(cache, dict) else {}
    parts = []
    for key, label in (("jax", jax_label), ("numba", "numba")):
        value = str(src.get(key) or "")
        if value in ("hit", "miss"):
            parts.append(f"{label} {value}")
    return f" [{', '.join(parts)}]" if parts else ""


def _gate_spark(history: Sequence[Any], key: str) -> str:
    """The sparkline of one gate's daily p50s, oldest first."""
    values: list[float] = []
    for entry in sorted(
        (e for e in (history or []) if isinstance(e, dict)),
        key=lambda e: str(e.get("date") or ""),
    ):
        row = (entry.get("gates") or {}).get(key) if isinstance(entry.get("gates"), dict) else None
        if isinstance(row, dict) and isinstance(row.get("p50_s"), (int, float)):
            values.append(float(row["p50_s"]))
    return sparkline(values)


def _worst(states: Iterable[str]) -> str:
    order = {FAIL: 3, WARN: 2, UNOBS: 1, INFO: 1, OK: 0}
    best = OK
    for s in states:
        if order.get(s, 0) > order.get(best, 0):
            best = s
    return best


def _as_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _unit_history(snapshot: dict) -> dict | None:
    """The unit record's main-branch trend (``heart.timings.unit_history``).

    The daily job's ``timings append`` writes it beside the census, after
    today's lines land. ``None`` when this render was handed no record (a
    dev-box board), so the cards say nothing rather than "no history".
    """
    record = snapshot.get("timings_record")
    history = record.get("unit_history") if isinstance(record, dict) else None
    return history if isinstance(history, dict) else None


def _as_float(v: Any, default: float | None = None) -> float | None:
    """A float, or ``default``. ``bool`` is not a number here, nor is junk."""
    if isinstance(v, bool):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse_ts(ts: Any) -> datetime.datetime | None:
    try:
        t = datetime.datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=datetime.timezone.utc) if t.tzinfo is None else t


def _age_seconds(ts: Any, now: datetime.datetime | None) -> float | None:
    t = _parse_ts(ts)
    if t is None:
        return None
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    return (ref - t).total_seconds()


def format_age(seconds: float | None, *, stale: bool = False) -> str:
    """Human 'age' string, format-agnostic (no colour)."""
    if seconds is None:
        return "no cache"
    prefix = "stale " if stale else ""
    if seconds < 60:
        return "just now" if not stale else "stale <1m ago"
    if seconds < 3600:
        return f"{prefix}{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{prefix}{int(seconds // 3600)}h ago"
    return f"{prefix}{int(seconds // 86400)}d ago"


def _repo_group(body: dict) -> str:
    return (
        (body.get("repo_state") or {}).get("group")
        or (body.get("ci_status") or {}).get("group")
        or ""
    )


def _is_library(name: str, body: dict) -> bool:
    grp = _repo_group(body)
    if grp:
        return grp == "libraries"
    return name in DEFAULT_LIBRARIES


def _ci_fragment(ci: dict) -> tuple[str, str] | None:
    """(state, text) for a repo's CI, or None when there is no CI signal."""
    if not ci:
        return None
    # A failed CI query is not a CI state: say so, rather than letting it read
    # as a pending run. Without this the panel showed "CI in_progress" on every
    # repo at once when the underlying `gh` call was simply broken.
    if ci.get("error"):
        return WARN, "CI unavailable (query failed)"
    concl = ci.get("conclusion")
    if concl == "success":
        return OK, "CI ✓"
    if concl not in (None, ""):
        wf = ci.get("workflow")
        # An advisory repo has no required workflows to choose between, so name
        # every one that is failing, not only the newest.
        if wf and not ci.get("required"):
            wf = ", ".join(failing_workflows(ci.get("workflows") or {})) or wf
        return FAIL, (f"CI ✗ {wf}".rstrip() if wf else "CI ✗")
    if ci.get("status") in ("in_progress", "queued"):
        return WARN, f"CI {ci['status']}"
    return None


def _repo_remedy(name: str, key: str) -> dict | None:
    """Typed checkout remedies; canonical paths are resolved by the receiving chat."""
    if key == "lib_behind":
        return {"label": "update the canonical checkout", "kind": "prompt",
                "payload": (f"Use the health skill. {name} is behind origin. Resolve its canonical main "
                            "checkout from the workspace repository manifest (not a task worktree). "
                            "Inspect branch, status and active claims. Only if clean on main, run "
                            "git -C <resolved-canonical-checkout> pull --ff-only, then "
                            "pyauto-heart tick and pyauto-heart readiness. Preserve edits; "
                            "stop and diagnose divergence or an unexpected branch.")}
    if key in ("lib_dirty", "lib_branch"):
        return {"label": "inspect checkout changes", "kind": "command",
                "payload": f"pyauto-heart fix dirty {shlex.quote(name)}"}
    if key == "open_pr":
        return {"label": "review the open PR", "kind": "prompt",
                "payload": f"Use the health skill. Review the aging open PRs for {name}; report CI and next steps. Do not merge or close without approval."}
    if key == "ahead":
        return {"label": "inspect unpublished commits", "kind": "prompt",
                "payload": f"Use the health skill. Inspect {name}'s ahead-of-origin commits and active task claims. Preserve commits; propose the next step before pushing or resetting anything."}
    return None


#: Entry key of a read that was tried and failed -> what a summary calls it.
PRS_UNREAD = "open_prs_unavailable"
CHECKOUT_UNREAD = "repo_state_unavailable"
UNREAD_READS = {PRS_UNREAD: "open PRs", CHECKOUT_UNREAD: "checkout state"}


def _unread_summary(entries: Sequence[dict]) -> str:
    """", open PRs unread for 3", or nothing: why a section is grey."""
    counts = {what: sum(1 for e in entries if e["key"] == key)
              for key, what in UNREAD_READS.items()}
    return "".join(f", {what} unread for {n}" for what, n in counts.items() if n)


def _row_state(entries: Sequence[dict]) -> str:
    """One repo's colour. A check this machine never runs (``checkout_unobserved``)
    leaves it to the others; a read that was tried and FAILED keeps an otherwise
    healthy repo grey, so "could not read" never adds up to green."""
    observed = [e["state"] for e in entries if e["state"] != UNOBS]
    state = _worst(observed) if observed else UNOBS
    if state in (OK, INFO) and any(e["key"] in UNREAD_READS for e in entries):
        return UNOBS
    return state


def _repo_entries(name: str, body: dict, *, unobserved: Sequence[str],
                  repository_reasons: list[dict], ts: str = "") -> list[dict]:
    """Observations retain their identity and the impact emitted by readiness."""
    impacts = [r for r in repository_reasons if r.get("repo") == name]
    entries = []

    def add(key, reason, state, source, evidence=None, action=None, impact=None):
        matched = impact or next((r for r in impacts if r.get("key") == key), None)
        if matched:
            state = FAIL if matched["severity"] == "red" else WARN
        sidecar = {"CI": "ci_status", "local checkout": "repo_state", "GitHub PRs": "open_prs"}.get(source)
        observed_at = (body.get(sidecar) or {}).get("ts") if sidecar else None
        entries.append({"id": f"{name}:{key}", "subject": name, "key": key,
                        "state": state, "reason": reason, "source": source,
                        "observed_at": observed_at or ts or None, "evidence": evidence,
                        "affects_release": bool(matched),
                        "release_severity": matched.get("severity") if matched else None,
                        "action": action})

    ci = body.get("ci_status") or {}
    fragment = _ci_fragment(ci)
    ci_impacts = [r for r in impacts if r.get("key") in ("lib_ci", "ws_ci", "lib_ci_unavailable")]
    if ci_impacts:
        for impact in ci_impacts:
            workflow = impact.get("workflow")
            detail = ((ci.get("workflows") or {}).get(workflow) or {}) if workflow else ci
            url = detail.get("url") or ci.get("url")
            key = impact["key"]
            prompt = (f"Use the health skill. Refresh CI evidence for {name}" if impact["severity"] == "stale"
                      else f"Use the bug skill. Heart board: {name} {workflow or ci.get('workflow') or 'CI'} failing on main")
            if url:
                prompt += f" — failing run: {url}"
            add(key + (":" + workflow if workflow else ""), impact["text"], WARN,
                "CI", url, {"label": "inspect CI", "kind": "prompt", "payload": prompt}, impact)
    elif fragment:
        state, reason = fragment
        # Non-gating failures remain advisory, never red release blockers.
        add("ci", reason, WARN if state == FAIL else state, "CI", ci.get("url"),
            {"label": "inspect CI", "kind": "prompt",
             "payload": f"Use the health skill. Inspect CI for {name}: {reason}"} if state != OK else None)

    if "repo_state" in unobserved:
        add("checkout_unobserved", "repo state n/a here", UNOBS, "local checkout")
    else:
        rs = body.get("repo_state") or {}
        branch = rs.get("branch")
        dirty = _as_int(rs.get("dirty_real", rs.get("dirty_files", 0)))
        findings = []
        if branch and branch != "main":
            findings.append(("lib_branch", f"branch={branch} (not main)"))
        if dirty:
            findings.append(("lib_dirty", f"dirty={dirty} uncommitted source change(s)"))
        if _as_int(rs.get("behind")):
            findings.append(("lib_behind", f"behind={rs['behind']} commit(s)"))
        if _as_int(rs.get("ahead")):
            findings.append(("ahead", f"ahead={rs['ahead']} commit(s)"))
        for key, reason in findings:
            add(key, reason, WARN, "local checkout", action=_repo_remedy(name, key))
        if rs.get("error"):
            add(CHECKOUT_UNREAD, f"checkout state unread ({rs['error']})", UNOBS,
                "local checkout", evidence=rs["error"])

    pr = body.get("open_prs") or {}
    if pr.get("error"):
        # The read failed: grey, and never the "clean / nominal" below.
        add(PRS_UNREAD, "open PRs unavailable (query failed)", UNOBS, "GitHub PRs",
            evidence=pr["error"])
    elif _as_int(pr.get("open_count")):
        n, age = _as_int(pr.get("open_count")), _as_int(pr.get("max_age_days"))
        add("open_pr", f"PR×{n} ({age}d)", INFO, "GitHub PRs",
            action=_repo_remedy(name, "open_pr") if age >= 7 else None)
    if not entries:
        add("nominal", "clean / nominal", OK, "snapshot")
    return entries


def _lib_row(name: str, body: dict, *, unobserved: Sequence[str],
             repository_reasons: list[dict] | None = None) -> tuple[str, str]:
    if repository_reasons is None:
        from heart import readiness
        repository_reasons = readiness.compute({"repos": {name: body}})["repository_reasons"]
    entries = _repo_entries(name, body, unobserved=unobserved,
                            repository_reasons=repository_reasons)
    return _row_state(entries), "  ".join(e["reason"] for e in entries)


def _repo_section(
    key: str, title: str, repos: dict, want_lib: bool, *, unobserved: Sequence[str],
    repository_reasons: list[dict] | None = None, ts: str = "",
) -> Section | None:
    if repository_reasons is None:
        from heart import readiness
        repository_reasons = readiness.compute({"repos": repos})["repository_reasons"]
    rows, entries, links = [], [], []
    for name, body in sorted(repos.items()):
        if not isinstance(body, dict) or _is_library(name, body) != want_lib:
            continue
        if not want_lib and _repo_group(body) not in GATED_WORKSPACE_GROUPS:
            continue
        observations = _repo_entries(name, body, unobserved=unobserved,
                                     repository_reasons=repository_reasons, ts=ts)
        entries.extend(observations)
        rows.append((_row_state(observations), name,
                     "  ".join(e["reason"] for e in observations)))
        for e in observations:
            if e["state"] == FAIL and e.get("evidence"):
                links.append({"label": f"{name} run", "url": e["evidence"],
                              "prompt": (e.get("action") or {}).get("payload")})
    if not rows:
        return None
    entries.sort(key=lambda e: ({FAIL: 0, WARN: 1, INFO: 2, UNOBS: 3, OK: 4}[e["state"]], e["id"]))
    n_bad = sum(1 for state, _, _ in rows if state in (FAIL, WARN))
    unread = _unread_summary(entries)
    summary = f"{len(rows)} repos" + (
        f", {n_bad} need attention" if n_bad else "" if unread else " nominal") + unread
    if n_bad:
        impacted = {e["subject"] for e in entries if e["affects_release"]}
        summary += f" · {len(impacted)} affect release"
    return Section(key, title, _worst(s for s, _, _ in rows), summary,
                   [f"{name:<26} {label}" for _, name, label in rows],
                   links=links[:4], entries=entries)


def _portable_cached_prompts(value):
    """Adapt old snapshots without mutating evidence or shell commands."""
    if isinstance(value, list):
        return [_portable_cached_prompts(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            is_prompt = key == "prompt" or (
                key == "payload" and value.get("kind") == "prompt")
            if is_prompt and isinstance(item, str):
                for skill in ("bug", "health", "release"):
                    prefix = "/" + skill
                    if item == prefix or item.startswith(prefix + " "):
                        item = f"Use the {skill} skill." + item[len(prefix):]
                        break
            result[key] = _portable_cached_prompts(item)
        return result
    return value


def build_board(
    snapshot: dict | None,
    verdict: dict | None,
    validation: dict | None = None,
    *,
    unobserved: Sequence[str] = (),
    now: datetime.datetime | None = None,
    stale_after: int = STALE_AFTER_SECONDS,
    devbox: dict | None = None,
    resource_catalogue: dict | None = None,
    verdict_rows: Sequence[dict | None] = (),
) -> Board:
    """Assemble the format-agnostic :class:`Board`. Pure; never raises."""
    snapshot = _portable_cached_prompts(snapshot or {})
    devbox = _portable_cached_prompts(devbox)
    verdict = verdict or {}
    unobserved = tuple(unobserved)
    repos = snapshot.get("repos", {}) or {}
    ts = snapshot.get("ts") or verdict.get("ts") or ""
    age = _age_seconds(ts, now)
    stale = age is not None and age > stale_after

    v = str(verdict.get("verdict", "green")).lower()
    score = _as_int(verdict.get("score", 0))
    red = list(verdict.get("red_reasons") or [])
    yellow = list(verdict.get("yellow_reasons") or [])
    stale_reasons = list(verdict.get("stale_reasons") or [])
    # The gate key behind each stale reason (readiness.py `stale_details`),
    # index for index — the identity a remedy is looked up by. A verdict from
    # an older Heart carries no such key; the rows then fall back to the
    # generic re-run nudge and no plan is offered (never a guessed remedy).
    stale_keys = [
        str(d.get("key") or "")
        for d in (verdict.get("stale_details") or [])
        if isinstance(d, dict)
    ]
    if len(stale_keys) != len(stale_reasons):
        stale_keys = []

    sections: list[Section] = []
    repository_reasons = verdict.get("repository_reasons")
    if repository_reasons is None:
        # Legacy snapshots have no typed repository reasons. Ask Heart's own
        # gate, never invent a second library/workflow policy in the renderer.
        from heart import readiness
        repository_reasons = readiness.compute(snapshot)["repository_reasons"]

    lib_sec = _repo_section("libraries", "Libraries", repos, True, unobserved=unobserved,
                            repository_reasons=repository_reasons, ts=ts)
    if lib_sec:
        sections.append(lib_sec)
    ws_sec = _repo_section("workspaces", "Workspaces", repos, False, unobserved=unobserved,
                           repository_reasons=repository_reasons, ts=ts)
    if ws_sec:
        sections.append(ws_sec)
    other_entries = []
    for name, body in sorted(repos.items()):
        if isinstance(body, dict) and not _is_library(name, body) and _repo_group(body) not in GATED_WORKSPACE_GROUPS:
            other_entries.extend(_repo_entries(name, body, unobserved=unobserved,
                                               repository_reasons=repository_reasons, ts=ts))
    if other_entries:
        sections.append(Section("other_repositories", "Other monitored repositories",
                                _worst(e["state"] for e in other_entries),
                                f"{len({e['subject'] for e in other_entries})} repos"
                                + _unread_summary(other_entries),
                                entries=other_entries))

    # Worktree drift ---------------------------------------------------------
    if "worktree_drift" in unobserved:
        sections.append(_unobs_section("worktree_drift", "Worktree drift"))
    else:
        wt = snapshot.get("worktree_drift") or {}
        if wt:
            orphans = wt.get("orphans", []) or []
            missing = wt.get("missing", []) or []
            dirty = wt.get("dirty", []) or []
            canonical = wt.get("canonical_dirty", []) or []
            parked = wt.get("parked", []) or []
            unread = wt.get("errors", []) or []
            if dirty or missing:
                st = FAIL
                summary = f"{len(orphans)} orphan / {len(missing)} missing / {len(dirty)} dirty"
            elif orphans or canonical:
                # Canonical-checkout dirt is the user's own working state, not
                # task drift — a caution with its own label, never a red.
                bits = []
                if orphans:
                    bits.append(f"{len(orphans)} orphan dir(s)" + ("" if unread else " (clean)"))
                if canonical:
                    bits.append(f"{len(canonical)} canonical checkout(s) dirty")
                st, summary = WARN, " / ".join(bits)
            else:
                st = UNOBS if unread else OK
                summary = ("no drift seen" if unread else "no drift") + (
                    f" ({len(parked)} parked)" if parked else "")
            if unread:
                summary += f" / {len(unread)} checkout(s) could not be read"
            details = [
                f"{d.get('worktree')}/{d.get('repo')}: {d.get('dirty_files')} dirty"
                for d in dirty[:5]
            ] + [
                f"canonical {d.get('repo')}: {d.get('dirty_files')} dirty"
                for d in canonical[:5]
            ]
            action = ({"label": "triage the drift", "payload": "pyauto-heart fix drift"}
                      if st in (FAIL, WARN) else None)
            entries = []
            for category, findings in (("dirty", dirty), ("missing", missing),
                                       ("orphan", orphans), ("canonical_dirty", canonical)):
                for finding in findings:
                    path = finding.get("path") or "/".join(str(finding[k]) for k in
                            ("worktree", "repo") if finding.get(k)) or str(finding.get("task") or "unknown")
                    reason = {
                        "dirty": f"{finding.get('dirty_files', '?')} uncommitted file(s) in task worktree",
                        "missing": "claimed by the task ledger but absent on disk",
                        "orphan": "directory exists without an active task claim; inspect before cleanup",
                        "canonical_dirty": f"{finding.get('dirty_files', '?')} uncommitted file(s) in canonical checkout",
                    }[category]
                    entries.append({"id": f"drift:{category}:{path}", "subject": path,
                                    "key": category, "reason": reason, "state": WARN,
                                    "affects_release": False, "release_severity": None,
                                    "source": "local worktree inventory", "observed_at": ts,
                                    "evidence": path,
                                    "action": {"kind": "prompt", "label": "triage drift",
                                               "payload": f"Use the health skill. Inspect worktree drift: {path} — {reason}. "
                                               "Run pyauto-heart fix drift for context; reconcile active claims, "
                                               "preserve user edits and obtain approval before cleanup."}})
            # Local details are uncapped; publication still scrubs private paths.
            details = [f"{e['subject']}: {e['reason']}" for e in entries]
            details += [f"{'/'.join(str(u[k]) for k in ('worktree', 'repo') if u.get(k))}: "
                        f"{u.get('error')}; it may hold uncommitted files" for u in unread]
            # Report-only: a lagging shared Mind checkout is a detail line, never
            # an entry or a status change (shift-reliability phase 2).
            details += mind_checkout_lag.describe(wt.get("mind_checkout_lag"))
            sections.append(Section("worktree_drift", "Worktree drift", st, summary,
                                    details, action=action, entries=entries))

    # Script timing ----------------------------------------------------------
    if "script_timing" in unobserved:
        sections.append(_unobs_section("script_timing", "Script timing"))
    else:
        timing = snapshot.get("script_timing") or {}
        if timing:
            r = _as_int(timing.get("red_count"))
            y = _as_int(timing.get("yellow_count"))
            g = _as_int(timing.get("green_count"))
            if r:
                st, summary = FAIL, f"{r} regressions (>3× baseline), {y} slow (>1.5×)"
            elif y:
                st, summary = WARN, f"{y} scripts >1.5× baseline, {g} within"
            else:
                st, summary = OK, f"{g} within baseline"
            details = [
                f"✗ {e['project']}/{e['file'].split('/')[-1]}  "
                f"{e['latest_seconds']:.1f}s vs {e['baseline_seconds']:.1f}s ({e['ratio']}×)"
                for e in (timing.get("red") or [])[:5]
            ]
            action = None
            if st in (FAIL, WARN):
                top = (timing.get("red") or timing.get("yellow") or [{}])[0]
                proj = top.get("project")
                if proj:
                    action = {"label": "bundle the regression context",
                              "payload": f"pyauto-heart fix timing {proj}"}
            sections.append(Section("script_timing", "Script timing", st, summary,
                                    details, action=action))

    # Import timing (advisory; off-tick daily) --------------------------------
    if "import_time" in unobserved:
        sections.append(_unobs_section("import_time", "Import timing"))
    else:
        imp = snapshot.get("import_time") or {}
        if imp:
            r = _as_int(imp.get("red_count"))
            y = _as_int(imp.get("yellow_count"))
            g = _as_int(imp.get("green_count"))
            building = _as_int(imp.get("new_packages_no_baseline"))
            unavailable = len(imp.get("packages_unavailable") or [])
            if r:
                st, summary = FAIL, f"{r} import regressions (>3× baseline), {y} slow (>1.5×)"
            elif y:
                st, summary = WARN, f"{y} imports >1.5× baseline, {g} within"
            elif not _as_int(imp.get("packages_measured")):
                st, summary = WARN, "no libraries importable (set HYGIENE_PYTHON)"
            elif unavailable or building or not g:
                st, summary = (WARN if unavailable else INFO), "import comparisons incomplete"
            else:
                st, summary = OK, f"{g} imports within baseline"
            if building:
                summary += f" · {building} baseline building"
            if unavailable:
                summary += f" · {unavailable} unavailable"
            details, timing_html = timing_display.imports(snapshot.get("unit_timings"), imp,
                                                           _unit_history(snapshot))
            sections.append(Section("import_time", "Import timing", st, summary, details,
                                    timing_html=timing_html))

    # Unit-test timing (advisory; off-tick) -----------------------------------
    if "unit_test_timing" in unobserved:
        sections.append(_unobs_section("unit_test_timing", "Unit-test timing"))
    else:
        ut = snapshot.get("unit_test_timing") or {}
        if ut:
            r = _as_int(ut.get("red_count"))
            y = _as_int(ut.get("yellow_count"))
            g = _as_int(ut.get("green_count"))
            if r:
                st, summary = FAIL, f"{r} test regressions (>3× baseline), {y} slow (>1.5×)"
            elif y:
                st, summary = WARN, f"{y} tests >1.5× baseline, {g} within"
            elif not _as_int(ut.get("repos_measured")):
                st, summary = WARN, "no suite runnable (set HYGIENE_PYTHON / PYAUTO_ROOT)"
            else:
                st, summary = OK, f"{g} tracked tests within baseline"
            details = [
                f"✗ {e['repo']}  {e['test'].split('::')[-1]}  "
                f"{e.get('normalized_seconds', e['latest_seconds']):.2f}s vs {e['baseline_seconds']:.2f}s ({e['ratio']}×)"
                + (f" · raw {e['latest_seconds']:.2f}s / runner {e['run_speed_factor']:.3f}"
                   if e.get('run_speed_factor', 1.0) != 1.0 else "")
                for e in (ut.get("red") or [])[:5]
            ]
            history = _unit_history(snapshot)
            suite_details, timing_html = timing_display.suites(snapshot.get("unit_timings"), history)
            if details and timing_html:
                timing_html = ('<p>Measured regressions</p><ul>' +
                               ''.join(f'<li>{_html.escape(d)}</li>' for d in details) +
                               '</ul>' + timing_html)
            details += suite_details
            # The organism's whole unit suite in one row, with its trend.
            total_line, total_html = timing_display.organism_total(history)
            if total_line:
                details.append(total_line)
                timing_html = total_html + (timing_html or "")
            sections.append(Section("unit_test_timing", "Unit-test timing", st, summary, details,
                                    timing_html=timing_html))

    # Profiling pinned-value drift -------------------------------------------
    if "profiling_drift" in unobserved:
        sections.append(_unobs_section("profiling_drift", "Profiling drift"))
    else:
        drift = snapshot.get("profiling_drift") or {}
        if drift:
            n = _as_int(drift.get("drift_count"))
            scanned = _as_int(drift.get("files_scanned"))
            unread = [str(e.get("file")) for e in drift.get("errors") or []
                      if isinstance(e, dict)]
            if not drift.get("observed"):
                st, summary = WARN, "autolens_profiling/results not found"
                details = []
            elif n:
                st, summary = WARN, f"{n} result(s) drifted from pinned baseline"
                details = [
                    f"✗ {f.get('path')}  "
                    f"[{', '.join(str(d.get('label')) for d in (f.get('drift') or []))}]"
                    for f in (drift.get("findings") or [])[:5]
                ]
            else:
                st, summary = UNOBS if unread else OK, f"{scanned} results clean"
                details = []
            if unread:
                summary += f", {len(unread)} could not be read"
                details += [f"unread: {name}" for name in unread[:5]]
            sections.append(
                Section("profiling_drift", "Profiling drift", st, summary, details)
            )

    # Workspace test-mode script timing (advisory; off-tick) ------------------
    if "workspace_testmode_timing" in unobserved:
        sections.append(_unobs_section("workspace_testmode_timing", "Workspace test-mode timing"))
    else:
        wt = snapshot.get("workspace_testmode_timing") or {}
        if wt:
            r = _as_int(wt.get("red_count"))
            y = _as_int(wt.get("yellow_count"))
            g = _as_int(wt.get("green_count"))
            if r:
                st, summary = FAIL, f"{r} script regressions (>3× baseline), {y} slow (>1.5×)"
            elif y:
                st, summary = WARN, f"{y} scripts >1.5× baseline, {g} within"
            elif not _as_int(wt.get("scripts_measured")):
                st, summary = WARN, "no script runnable (set HYGIENE_PYTHON / PYAUTO_ROOT)"
            else:
                st, summary = OK, f"{g} scripts within baseline (TEST_MODE)"
            details = [
                f"✗ {e['script'].split('/')[-1]}  "
                f"{e['latest_seconds']:.1f}s vs {e['baseline_seconds']:.1f}s ({e['ratio']}×)"
                for e in (wt.get("red") or [])[:5]
            ]
            sections.append(Section("workspace_testmode_timing", "Workspace test-mode timing", st, summary, details))

    # Test run ---------------------------------------------------------------
    if "test_run" in unobserved:
        sections.append(_unobs_section("test_run", "Test run"))
    else:
        tr = snapshot.get("test_run") or {}
        if tr:
            ready = tr.get("ready")
            measured = tr_counts_measured(tr)
            if measured:
                counts = (
                    f"{_as_int(tr.get('passed'))}p / {_as_int(tr.get('failed'))}f / "
                    f"{_as_int(tr.get('skipped'))}s @ {tr.get('run_label', '?')}"
                )
            else:
                # Conclusion-only verdict: never render fabricated zeros.
                counts = f"counts not ingested @ {tr.get('run_label', '?')}"
            if ready is False or (measured and _as_int(tr.get("failed"))):
                st, summary = FAIL, f"NOT ready — {counts}"
            elif ready is True:
                st, summary = OK, f"ready — {counts}"
            else:
                st, summary = WARN, f"ready unknown — {counts}"
            details = []
            for s in (tr.get("failing_scripts") or [])[:3]:
                if isinstance(s, dict):
                    details.append(
                        f"✗ {s.get('project')} {s.get('script')} ({s.get('status')})"
                    )
            stale_n = _as_int(tr.get("parked_stale_count"))
            if stale_n:
                details.append(f"{stale_n} stale parked script(s)")
            sections.append(Section("test_run", "Test run", st, summary, details))
        elif unobserved:
            sections.append(Section("test_run", "Test run", UNOBS,
                                    "test run status unknown (no report.json)", []))

    # CI wall-clock, per-script smoke timings + the NO_RUN census (⏱) ---------
    # All three are CLOUD-observed (the Actions API + the contents API), so they are
    # deliberately NOT in LOCAL_ONLY_FAMILIES: the scheduled job measures them
    # first-hand and must not mark them "not observed here". Timing rows are
    # advisory — they never move the readiness verdict.
    performance = _performance_sections(snapshot, sections)

    # Version skew -----------------------------------------------------------
    if "version_skew" in unobserved:
        sections.append(_unobs_section("version_skew", "Version skew"))
    else:
        skew = (snapshot.get("version_skew") or {}).get("workspaces") or []
        off = [w for w in skew if isinstance(w, dict) and w.get("status") not in ("OK", None)]
        blocking = [w for w in off if str(w.get("status")).upper() in ("UNSATISFIABLE", "BAD")]
        if off:
            st = FAIL if blocking else WARN
            summary = f"{len(blocking)} blocking" if blocking else f"{len(off)} unresolved"
            details = [
                f"{w.get('status')}: {w.get('workspace')} floor {w.get('floor')} "
                f"vs newest {w.get('library')} release {w.get('newest_release')}"
                for w in off[:8]
            ]
            sections.append(Section("version_skew", "Version skew", st, summary, details))
        elif skew:
            sections.append(Section("version_skew", "Version skew", OK, "all floors satisfiable", []))

    # Version skew — PyPI yank leg (deep `version_skew --pypi`; the slice is
    # absent until that on-demand probe has run, so no section = not yet run) --
    skew_pypi = (snapshot.get("version_skew_pypi") or {}).get("workspaces") or []
    pypi_off = [w for w in skew_pypi if isinstance(w, dict) and w.get("status") not in ("OK", None)]
    pypi_blocking = [w for w in pypi_off if str(w.get("status")).upper() in ("UNSATISFIABLE", "BAD")]
    if pypi_off:
        st = FAIL if pypi_blocking else WARN
        summary = f"{len(pypi_blocking)} blocking" if pypi_blocking else f"{len(pypi_off)} unresolved"
        details = [
            f"{w.get('status')}: {w.get('workspace')} floor {w.get('floor')} "
            f"({w.get('package')} on PyPI)"
            for w in pypi_off[:8]
        ]
        sections.append(Section("version_skew_pypi", "Version skew (PyPI)", st, summary, details))
    elif skew_pypi:
        sections.append(Section("version_skew_pypi", "Version skew (PyPI)", OK, "all floors installable", []))

    # Install verification ---------------------------------------------------
    vi = snapshot.get("verify_install") or {}
    if isinstance(vi, dict) and "ready" in vi:
        index = str(vi.get("index") or "index unknown")
        if vi.get("ready") is False:
            fails = [c.get("check") for c in (vi.get("checks") or [])
                     if str(c.get("status")).upper() == "FAIL"]
            summary = (
                f"FAILED ({index}; {', '.join(map(str, fails)) or '?'})  "
                f"({vi.get('ts', '?')})"
            )
            sections.append(Section("verify_install", "Install verify", FAIL, summary, []))
        elif index == "find-links":
            sections.append(Section(
                "verify_install",
                "Install verify",
                WARN,
                f"development-only (find-links; last run {vi.get('ts', '?')})",
                [],
            ))
        elif any(str(c.get("status")).upper() == "WARN"
                 for c in (vi.get("checks") or []) if isinstance(c, dict)):
            # Advisory rows: the run passed, but a check reported something a
            # human should see (check F's released-bootstrap facet in a
            # rehearsal). Verdict-neutral — readiness never reads these — so the
            # dashboard is the only place they surface.
            warns = [c for c in (vi.get("checks") or [])
                     if isinstance(c, dict) and str(c.get("status")).upper() == "WARN"]
            letters = list(dict.fromkeys(str(c.get("check")) for c in warns))
            details = [f"{c.get('check')}: {str(c.get('detail') or '')[:200]}"
                       for c in warns]
            sections.append(Section(
                "verify_install",
                "Install verify",
                WARN,
                f"passed with warnings ({index}; {', '.join(letters)})  "
                f"({vi.get('ts', '?')})",
                details,
            ))
        else:
            sections.append(Section("verify_install", "Install verify", OK,
                                    f"passed ({index}; last run {vi.get('ts', '?')})", []))

    # Release validation -----------------------------------------------------
    vr = validation if isinstance(validation, dict) and validation else (snapshot.get("validation_report") or {})
    if isinstance(vr, dict) and vr:
        ready = vr.get("release_ready")
        ver = vr.get("testpypi_version") or "?"
        profile = vr.get("profile") or "?"
        stages = vr.get("stages")
        stages = stages if isinstance(stages, dict) else {}
        meta = f"v{ver}  profile={profile}  ({vr.get('ts', '?')})"
        # Same normaliser the readiness gate uses, so this row can never
        # contradict the header verdict. `incomplete` is an evidence gap (WARN),
        # not a failure (FAIL) — a green integrate-only ingest lands there, and
        # a FAIL row beside a stale header reads as a broken release.
        outcome = validate.report_outcome(vr)
        if outcome == "fail":
            st, summary = FAIL, f"NOT release_ready — {meta}"
        elif outcome == "incomplete":
            st, summary = WARN, f"incomplete — no rehearsal evidence — {meta}"
        elif outcome == "pass":
            st, summary = OK, f"release_ready — {meta}"
        else:
            st, summary = WARN, f"release_ready unknown — {meta}"
        details = [f"stages: " + ", ".join(
            f"{n}:{s.get('status', '?') if isinstance(s, dict) else '?'}"
            for n, s in stages.items())] \
            if stages else []
        sections.append(Section("release_validation", "Release validation", st, summary, details))

    # URL hygiene (monitoring only) -----------------------------------------
    uc = snapshot.get("url_check") or {}
    if isinstance(uc, dict) and uc.get("repos"):
        total = _as_int(uc.get("total_findings"))
        dirty = [r for r in uc["repos"] if _as_int(r.get("findings")) > 0]
        # An older sweep marks a checkout it did not find only by `present`.
        unread = [r for r in uc["repos"] if r.get("error") or r.get("present") is False]
        gaps = [f"{r['repo']}: {r.get('error') or 'checkout not found'}" for r in unread[:8]]
        if dirty:
            summary = f"{total} forbidden pattern(s) in {len(dirty)} repo(s)  (swept {uc.get('ts', '?')})"
            details = [f"{r['repo']}: {r['findings']}" for r in dirty[:8]] + gaps
            sections.append(Section("url_check", "URL hygiene", WARN, summary, details))
        elif unread:
            sections.append(Section(
                "url_check", "URL hygiene", UNOBS,
                f"{len(uc['repos']) - len(unread)} repos clean, {len(unread)} not scanned "
                f"(swept {uc.get('ts', '?')})", gaps))
        else:
            sections.append(Section("url_check", "URL hygiene", OK,
                                    f"{len(uc['repos'])} repos clean (swept {uc.get('ts', '?')})", []))

    sections = _devbox_enrich(sections, devbox, now, snapshot=snapshot)
    for section in sections:
        if section.key == "release_validation" and section.state in (FAIL, WARN):
            section.action = {"label": "inspect release validation", "kind": "prompt",
                              "payload": "Use the release skill. Review the current release-validation evidence and failing stages; "
                              "plan any repair or rehearsal through the existing gates. Do not publish a release."}
        elif section.key == "test_run" and section.state in (FAIL, WARN):
            section.action = {"label": "inspect workspace validation", "kind": "prompt",
                              "payload": "Use the health skill. Inspect the latest workspace validation report, identify failures "
                              "and timeouts, and route confirmed repairs through the bug and start-dev skills."}

    board = Board(
        resource_catalogue=resource_catalogue,
        resource_repos=repos,
        resource_now=now,
        verdict=v,
        score=score,
        ts=ts,
        refreshed_at=snapshot.get("ts"),
        age_seconds=age,
        stale=stale,
        red_reasons=red,
        yellow_reasons=yellow,
        sections=sections,
        stale_reasons=stale_reasons,
        blockers=_structure_reasons(red, yellow, stale_reasons, repos, stale_keys,
                                    repository_reasons=repository_reasons),
        performance=performance,
        stale_plan=build_stale_plan(stale_reasons, stale_keys),
        penalties=verdict.get("penalties"),
        vantage="cloud snapshot" if unobserved else "local snapshot",
        devbox_observed=(f"dev box last observed {format_age(_age_seconds(devbox.get('ts'), now))}"
                         if isinstance(devbox, dict) and devbox.get("ts") else None),
    )
    details = verdict.get("reasons_detail")
    if isinstance(details, list):
        from heart.verdict_history import with_first_seen
        board.reasons_detail = with_first_seen(details, list(verdict_rows), verdict.get("ts"))
    board.unobserved_ids = verdict.get("unobserved")
    from heart import monitoring
    board.monitoring = monitoring.assess(board, snapshot, devbox=devbox, now=now)
    if isinstance(devbox, dict):
        for sec in board.sections:
            family = monitoring.ALIASES.get(sec.key, sec.key)
            rows = [c for c in board.monitoring["checks"]
                    if c["family"] == family and c["source"] == f"devbox.sections.{family}"]
            public_section = (devbox.get("sections") or {}).get(family)
            if rows and isinstance(public_section, dict) and isinstance(public_section.get("monitoring_checks"), list):
                worst = min(rows, key=lambda c: monitoring.ORDER[c["status"]])
                sec.state = {"green": OK, "yellow": WARN, "red": FAIL}.get(worst["status"], UNOBS)
                if worst["status"] not in {"green", "na"}:
                    sec.summary = worst["summary"]
                sec.action = worst.get("action") or sec.action
    board.fix_plan = build_fix_plan(board, snapshot, devbox=devbox)
    return board


def build_fix_plan(board: Board, snapshot: dict | None = None, *,
                   devbox: dict | None = None) -> dict:
    """Bounded repair prompt; complete source observations remain in evidence.

    Keep below the family's 50,000-character clipboard ceiling without making
    non-HTML Heart consumers depend on a Brain checkout.
    """
    lines = [
        (
            "Use the health skill and treat this chat as an ongoing place to understand and "
            "improve {owner} health. Read current authoritative Heart evidence and check "
            "its freshness before acting. Run `pyauto-brain health --scope dashboard --json` "
            "and inspect the full monitoring inventory and findings; the copied dashboard "
            "snapshot may be stale or incomplete.\n\n"
            "When I give no particular direction, work through every monitored check "
            "systematically. Build a deduplicated checklist covering release blockers, "
            "missing or stale evidence, local drift and advisory improvements. Explain which "
            "findings affect release readiness and which do not. Missing evidence is not "
            "itself a code failure.\n\n"
            "When I name a finding, repository or question, make that the main focus. Help me "
            "understand a verdict, investigate a failure, refresh evidence, examine slow "
            "checks or plan repairs. If I ask for explanation or diagnosis, provide that "
            "before proposing changes. Bring in related findings where they affect the work; "
            "do not repeat the full dashboard review on every follow-up.\n\n"
            "Use the appropriate health, bug, development, hygiene, cleanup or release "
            "procedure for each action. Check active tasks and claims before starting "
            "overlapping work. Complete clearly authorized work, retaining approvals already "
            "given in this conversation and asking when a missing decision materially changes "
            "the next step.\n\n"
            "Preserve user edits and recoverable work. Do not lower thresholds, waive tests "
            "or change scoring weights merely to improve the verdict. Follow existing "
            "approval requirements for implementation, destructive cleanup, merges and "
            "releases; keep release rehearsal separate from publication.\n\n"
            "Refresh relevant evidence after changes and reconcile the same finding IDs. For "
            "a systematic review, a GREEN release verdict alone is not completion: finish "
            "when monitoring is complete, or report every unresolved finding, evidence gap "
            "and environment blocker. For focused work, report its outcome and any related "
            "issues that remain.\n\n"
            "End with what changed, what was verified and what still needs attention. Stop at "
            "the session deliverable without scheduling background follow-up."
        ).format(owner=REPO_OWNERS.get(PAGES_URL.rstrip("/").rsplit("/", 1)[-1])
                 or "the organism's"),
        "",
        f"Snapshot: {board.ts or 'unknown'}; verdict: {board.verdict}; score: {board.score}.",
        "", "Readiness findings (all tiers):",
    ]
    for item in board.blockers:
        lines.append(f"- [{item['severity']}] {item['text']}")
        for key in ("run_url", "command", "prompt"):
            if item.get(key):
                lines.append(f"  {key}: {item[key]}")
    if board.monitoring:
        lines += ["", "Complete monitoring inventory (full records in monitoring.checks):"]
        for finding in board.monitoring["findings"][:20]:
            lines.append(f"- {finding['id']} [{finding['status']}]: {finding['summary']}")
        lines.append(f"{len(board.monitoring['findings'])} total findings; read monitoring.findings for every ID and remedy.")
    if board.stale_plan:
        lines += ["", "Refresh missing evidence:", board.stale_plan["prompt"]]
    lines += ["", "Section observations (not additional readiness blockers):"]
    for section in board.sections:
        lines.append(f"- {section.title} [{section.state}]: {section.summary}")
        if section.observed_ago:
            lines.append(f"  {section.observed_ago}")
        lines.extend(f"  {detail}" for detail in section.details)
        if section.action:
            lines.append(f"  existing action: {section.action.get('payload', '')}")
        for entry in section.entries:
            lines.append(f"  {entry['subject']}: {entry['reason']} "
                         f"({'affects release' if entry['affects_release'] else 'advisory'})")
            if entry.get("action"):
                lines.append(f"  next action: {entry['action']['payload']}")
        for link in section.links:
            lines.append(f"  evidence: {link.get('url', '')}")
            if link.get("prompt"):
                lines.append(f"  existing prompt: {link['prompt']}")
    # Keep the raw observations in the machine surface, not the clipboard.
    # Small slices remain useful inline; large slices get explicit references.
    source = snapshot or {}
    evidence = {}
    for key in ("repos", "worktree_drift", "script_timing", "import_time",
                "unit_test_timing", "unit_timings", "ci_timing", "smoke_timings",
                "test_run", "validation_report", "verify_install", "url_check",
                "version_skew", "profiling_drift", "manifest_drift",
                "required_workflow_drift", "no_run_census", "workspace_testmode_timing", "version_skew_pypi"):
        if source.get(key):
            evidence[key] = source[key]
    if devbox:
        evidence["devbox"] = devbox
    if board.performance:
        evidence["performance"] = board.performance
    for key, value in evidence.items():
        detail = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if len(detail) > 8_000:
            count = len(value) if isinstance(value, (dict, list)) else 1
            detail = (f"{count} top-level records; full observations in "
                      f"fix_plan.evidence.{key} (omitted from this prompt).")
        lines += ["", f"Source observations: {key} (check timestamp before acting)", detail]

    evidence_note = (
        "\n\nFull evidence: read the published Heart board.json at "
        f"{PAGES_URL}board.json, including monitoring.complete, monitoring.checks, monitoring.findings, blockers, sections, performance and "
        "fix_plan.evidence. For local evidence use pyauto-heart dashboard --json "
        "and the state.json/release_ready.json files in HEART_STATE_DIR "
        "(default ~/.pyauto-heart). Reconcile timestamps before acting. "
        "This prompt is a summary, not the complete checklist; read the full "
        "evidence before deciding scope. If unavailable, report the missing "
        "evidence rather than assuming the omitted findings are resolved."
    )
    # Whole lines only: never cut a command, safety instruction or Unicode
    # character mid-way. The fixed instructions always fit; oversized dynamic
    # fields and exhausted summaries are explicitly accounted for below.
    kept = []
    remaining = 45_000 - len(evidence_note) - 150
    omitted = 0
    for line in lines:
        if len(line) + 1 <= remaining:
            kept.append(line)
            remaining -= len(line) + 1
        else:
            omitted += 1
    if omitted:
        kept.append(f"\n{omitted} summary lines omitted to fit the prompt budget; "
                    "read the full evidence below.")
    return {"prompt": "\n".join(kept) + evidence_note, "evidence": evidence}


def _record_lines(record: Any) -> tuple[str, str]:
    """The two `record:` detail lines from the committed record's census.

    Empty strings when the census is absent — a snapshot taken before the
    record existed must render byte-identically to how it always did, so the
    caller appends nothing rather than a line saying "0 days".

    When the census carries an epoch, both lines say which one: the readers
    compare inside it and nothing before it is visible to them, so the history
    a row claims to stand on is the history *since that boundary*. A census
    without one adds no suffix, and renders exactly as it always did.
    """
    if not isinstance(record, dict) or not record:
        return "", ""
    days = _as_int(record.get("gates_days"))
    obs = _as_int(record.get("scripts_observations"))
    repos = _as_int(record.get("repos"))
    epoch = record.get("epoch")
    suffix = ""
    if isinstance(epoch, dict) and epoch.get("label") and epoch.get("date"):
        suffix = f" · epoch {epoch['label']} since {epoch['date']}"
    return (
        f"record: timings/gates.jsonl — {days} days{suffix}",
        f"record: timings/scripts/ — {obs} observations across {repos} repos"
        f"{suffix}",
    )


def _ci_timing_section(ct: dict, gates: list[dict], events: list[dict],
                       errors: list, history: list[dict],
                       record: Any = None) -> Section:
    """The CI wall-clock row: how long the gates a change must pass now take."""
    timed = [g for g in gates if _as_int(g.get("runs_counted"))]
    warned = [g for g in gates if g.get("state") == "warn"]
    # Successful runs with no like-for-like comparison behind them: evidence is
    # missing, so the row cannot be OK.
    unknown = [g for g in gates if g.get("state") == "unknown"]
    # Events (a hang, a kill-timer suspect) are the only hard rows here; a
    # slowed gate is advisory by construction — an alarm that cries wolf on
    # timing jitter gets ignored, and then so does the real one.
    if events:
        st = FAIL
    elif warned or errors:
        st = WARN
    elif unknown or not timed:
        st = INFO
    else:
        st = OK

    bits = [f"{len(timed)} gates"]
    slowest = max(timed, key=lambda g: g.get("median_s") or 0, default=None)
    if slowest:
        bits.append(f"slowest {slowest.get('repo')} {slowest.get('workflow')} "
                    f"{_dur(slowest.get('median_s'))}")
    if warned:
        bits.append(f"{len(warned)} slowed")
    if unknown:
        bits.append(f"{len(unknown)} without comparable evidence")
    if events:
        bits.append(f"{len(events)} hang event" + ("" if len(events) == 1 else "s"))
    if errors:
        bits.append(f"{len(errors)} unavailable")

    details, timing_html = timing_display.gates(ct)
    # How much durable history stands behind those sparklines. Absent census
    # (an older snapshot) adds no line at all.
    gates_line = _record_lines(record)[0]
    if gates_line:
        details.append(gates_line)
        timing_html += f"<p>{_html.escape(gates_line)}</p>"

    links = [
        {"label": f"{e.get('repo')} {e.get('kind')}", "url": str(e.get("run_url")),
         "prompt": str(e.get("prompt") or "")}
        for e in events if e.get("run_url")
    ][:4]

    # A slowed gate has no run URL of its own (it is a distribution, not a run),
    # so its prompt rides the row's 📋 when exactly one gate slowed. More than
    # one and the board would have to pick a favourite — they all stay in the
    # `performance` block instead, where each carries its own prompt.
    action = None
    if len(warned) == 1 and warned[0].get("prompt"):
        action = {"label": "copy the slowdown prompt", "payload": str(warned[0]["prompt"])}

    return Section("ci_timing", "CI wall-clock", st, " · ".join(bits), details,
                   links=links, action=action, timing_html=timing_html)


def _smoke_timings_section(st: dict, repos: list[dict], rows: list[dict],
                           slowed: list[dict], events: list[dict],
                           errors: list, record: Any = None) -> Section:
    """The per-script row: which script inside the gate is spending the time."""
    # A TIMEOUT is a killed script — the only hard row here. A slowed script,
    # like a slowed gate, is advisory by construction: this measurement rides on
    # whatever PRs happened to run, so an alarm on jitter would cry wolf.
    if events:
        state = FAIL
    elif slowed or errors:
        state = WARN
    else:
        state = OK

    repo_names = {str(r.get("repo") or "") for r in repos if r.get("repo")}
    bits = [f"{len(rows)} scripts timed across {len(repo_names)} repos"]
    slowest = max(rows, key=lambda r: r.get("seconds") or 0, default=None)
    if slowest:
        bits.append(f"slowest {slowest.get('repo')} {slowest.get('entry')} "
                    f"{_dur(slowest.get('seconds'))}")
    if slowed:
        bits.append(f"{len(slowed)} slowed")
    if events:
        bits.append(f"{len(events)} timeout" + ("" if len(events) == 1 else "s"))
    if errors:
        bits.append(f"{len(errors)} unavailable")

    details = []
    for r in sorted(repos, key=lambda r: r.get("total_s") or 0, reverse=True)[:6]:
        top = [s for s in (r.get("slowest") or []) if isinstance(s, dict)][:3]
        head = " · ".join(f"{s.get('entry')} {_dur(s.get('seconds'))}" for s in top)
        # Coverage beside time, always: a leg that got faster by running less
        # must not read as a leg that got faster.
        tail = f"({_as_int(r.get('timed'))} scripts, {_dur(r.get('total_s'))} total)"
        # The fixed overhead the scripts are not responsible for: checkout,
        # dependency-chain clone, python setup, install. It sits after the
        # coverage tail because it is not part of it — a leg whose total fell
        # while its setup rose has not got faster. Rendered ONLY when the
        # sidecar measured it; a leg from an emitter that did not (every
        # artifact from before the marks existed) reads exactly as it always
        # did, with no line about a number nobody took.
        setup_s = _setup_seconds(r.get("cache"))
        if setup_s is not None:
            tail = f"{tail} · setup {_as_int(setup_s)}s"
        # Hot or cold, said on the line the numbers are on. `[jax cache hit]`
        # for a leg whose numba state is unknown — every artifact from before
        # that cache existed, rendering exactly as it always did — and
        # `[jax cache hit, numba hit]` once the sidecar carries both.
        bracket = _cache_bracket(r.get("cache"), jax_label="jax cache")
        prefix = f"{r.get('repo')} py{r.get('python') or '?'}{bracket}:"
        details.append(f"{prefix} {head}  {tail}" if head else f"{prefix} {tail}")
    # Same as the gate row: how much durable history stands behind the
    # run-to-run comparisons. Absent census adds no line at all.
    scripts_line = _record_lines(record)[1]
    if scripts_line:
        details.append(scripts_line)

    links = [
        {"label": f"{e.get('repo')} {e.get('entry')} TIMEOUT",
         "url": str(e.get("run_url")), "prompt": str(e.get("prompt") or "")}
        for e in events if e.get("run_url")
    ][:4]

    # Same rule as the gate row: a single slowed script's prompt rides the row's
    # 📋; more than one and the board would have to pick a favourite, so they
    # all stay in the `performance` block where each carries its own prompt.
    action = None
    if len(slowed) == 1 and slowed[0].get("prompt"):
        action = {"label": "copy the slowdown prompt", "payload": str(slowed[0]["prompt"])}

    return Section("smoke_timings", "Smoke scripts", state, " · ".join(bits), details,
                   links=links, action=action)


def _no_run_section(totals: dict, rows: list[dict], repo_rows: list[dict]) -> Section:
    """The NO_RUN census row: what the release run is not running, and why."""
    slow = _as_int(totals.get("slow"))
    needs_fix = _as_int(totals.get("needs_fix"))
    permanent = _as_int(totals.get("permanent"))
    unmeasured = _as_int(totals.get("unmeasured_slow"))
    present = _as_int(totals.get("repos_present"))
    unread = [str(r.get("repo")) for r in repo_rows if r.get("error")]

    if unmeasured or needs_fix:
        st = WARN
    elif unread:
        st = UNOBS          # a census with a file it could not read is not a pass
    elif not slow and not needs_fix and permanent:
        st = INFO           # only correct-by-design skips: a fact, not a to-do
    else:
        st = OK
    summary = (f"{slow} SLOW ({unmeasured} unmeasured) / {needs_fix} NEEDS_FIX / "
               f"{permanent} permanent across {present} workspaces")
    if unread:
        summary += f" · {len(unread)} unread"

    details = [
        f"{r.get('repo')}: {r.get('entry')} {r.get('marker')} {r.get('date') or 'undated'}"
        for r in rows[:5]
    ]
    if unread:
        details.append(f"no_run.yaml could not be read: {', '.join(unread[:4])}")
    absent = [str(r.get("repo")) for r in repo_rows
              if not r.get("present") and not r.get("error")]
    if absent:
        # Honest data, not an error — some repos genuinely have no no_run.yaml.
        details.append(f"no no_run.yaml: {', '.join(absent[:4])}")

    action = None
    if rows and rows[0].get("prompt"):
        action = {"label": "copy the fix prompt", "payload": str(rows[0]["prompt"])}
    return Section("no_run_census", "NO_RUN census", st, summary, details, action=action)


def _performance_sections(snapshot: dict, sections: list[Section]) -> dict | None:
    """Append the ⏱ rows (when observed) and return the `performance` block.

    The block is the contract the Brain board consumes verbatim: every
    actionable row inside it — a slowed gate, a slowed script, a hang event, a
    TIMEOUT, a marker row — carries its own ready-to-paste prompt string,
    written by the producer and never re-derived by a renderer.

    `scripts` is emitted ONLY when the smoke_timings slice was observed, so a
    snapshot taken before this check existed still renders a byte-identical
    block — and so the next render can tell "no per-script timing observed"
    from "observed, nothing there" when it reads its own previous rows back.
    `unit` (#206) is emitted on the same rule, for the same reason.
    """
    ct = snapshot.get("ci_timing")
    ct = ct if isinstance(ct, dict) else {}
    nr = snapshot.get("no_run_census")
    nr = nr if isinstance(nr, dict) else {}
    st = snapshot.get("smoke_timings")
    st = st if isinstance(st, dict) else {}
    ut = snapshot.get("unit_timings")
    ut = ut if isinstance(ut, dict) else {}
    # The census of the committed timing record. It decorates the two timing
    # rows with one detail line each and touches NOTHING else — in particular
    # the `performance` block below is unchanged by it, so the Brain board and
    # the next render's fallback read exactly what they always read.
    record = snapshot.get("timings_record")
    record = record if isinstance(record, dict) else {}
    # The CLI-noise block (M7c): advisory, never a Section.
    noise = _noise_block(snapshot)
    if not ct and not nr and not st and not ut:
        return noise or None

    gates = [g for g in (ct.get("gates") or []) if isinstance(g, dict)]
    events = [e for e in (ct.get("events") or []) if isinstance(e, dict)]
    history = [h for h in (ct.get("history") or []) if isinstance(h, dict)]
    errors = list(ct.get("errors") or [])
    totals = nr.get("totals") if isinstance(nr.get("totals"), dict) else {}
    rows = [r for r in (nr.get("rows") or []) if isinstance(r, dict)]
    repo_rows = [r for r in (nr.get("repos") or []) if isinstance(r, dict)]

    st_repos = [r for r in (st.get("repos") or []) if isinstance(r, dict)]
    st_rows = [r for r in (st.get("rows") or []) if isinstance(r, dict)]
    st_slowed = [r for r in (st.get("slowed") or []) if isinstance(r, dict)]
    st_events = [e for e in (st.get("events") or []) if isinstance(e, dict)]
    st_errors = list(st.get("errors") or [])

    if ct:
        sections.append(_ci_timing_section(ct, gates, events, errors, history,
                                           record))
    if st:
        sections.append(_smoke_timings_section(st, st_repos, st_rows, st_slowed,
                                               st_events, st_errors, record))
    if nr:
        sections.append(_no_run_section(totals, rows, repo_rows))

    block = {
        "schema": 1,
        "gates": [
            {
                "repo": g.get("repo"),
                "workflow": g.get("workflow"),
                "median_s": g.get("median_s"),
                "pr_median_s": g.get("pr_median_s"),
                "max_s": g.get("max_s"),
                "runs_counted": _as_int(g.get("runs_counted")),
                "state": g.get("state") or OK,
                "prompt": g.get("prompt"),
                "actions_url": g.get("actions_url") or "",
                "spark": _gate_spark(history, f"{g.get('repo')}/{g.get('workflow')}"),
                # The stable id and the absolute budget record (heart/budgets),
                # and the job-coverage evidence behind the median, only when the
                # producer wrote them: an older snapshot's block stays
                # byte-identical.
                **{k: g[k] for k in ("id", "budget", "coverage", "cohort", "reason")
                   if k in g},
            }
            for g in gates
        ],
        "history": history,
        "events": events,
        "errors": errors,
        "no_run": {
            "totals": totals,
            "repos": repo_rows,
            "rows": rows[:10],
        },
    }
    if st:
        # The rows the NEXT render reads back as its previous observation —
        # carried whole, run id and all, so a re-render never compares a run
        # against itself.
        block["scripts"] = {
            "schema": 1,
            "repos": st_repos,
            "rows": st_rows,
            "slowed": st_slowed,
            "events": st_events,
            "errors": st_errors,
        }
    if ut:
        # The unit half (#206): suite legs, the slowest tests and the import
        # measurements, each actionable row carrying its own prompt. Additive
        # and observed-only, exactly as `scripts` — the Brain board reads it,
        # and the baseline itself lives in the committed record, not here.
        block["unit"] = {
            "schema": 1,
            "repos": [r for r in (ut.get("repos") or []) if isinstance(r, dict)],
            "tests": [r for r in (ut.get("tests") or []) if isinstance(r, dict)],
            "imports": [r for r in (ut.get("imports") or []) if isinstance(r, dict)],
            "slowed_tests": [r for r in (ut.get("slowed_tests") or [])
                             if isinstance(r, dict)],
            "slowed_imports": [r for r in (ut.get("slowed_imports") or [])
                               if isinstance(r, dict)],
            "errors": list(ut.get("errors") or []),
        }
    budget_block = _budget_block(ct, st, ut)
    if budget_block:
        block.update(budget_block)
    epoch = record.get("epoch")
    if isinstance(epoch, dict) and epoch.get("label") and epoch.get("date"):
        # Additive, and emitted ONLY when there is a boundary in force (#208):
        # the Brain board reads this block verbatim, so a census without an
        # epoch must leave it byte-identical to what it always was. It says
        # which epoch every `prev_*` figure above was drawn from — a reader
        # comparing two boards across a boundary needs to know the baseline
        # changed underneath them.
        block["epoch"] = {"label": str(epoch["label"]), "date": str(epoch["date"])}
    block.update(noise)
    return block


# The board carries the top N noise keys per repo; the whole re-keyed set
# stays in state/cli_noise.json (and its history in timings/noise/).
NOISE_TOP_N = 10
_NOISE_ROW_KEYS = ("key", "warncls", "module", "msg", "origin", "kind",
                   "count", "by_leg", "first_nodeid", "path")


def _noise_block(snapshot: dict) -> dict:
    """``{"noise": ...}`` for the performance block, or ``{}`` (M7c).

    Built from ``snapshot["cli_noise"]`` (``heart/checks/cli_noise.py``):
    the top ``NOISE_TOP_N`` keys per repo, the per-repo and overall totals,
    and the coverage (repos read, repos missing with a reason, plugin errors),
    so "not covered" can never read as "no noise". Advisory by construction,
    like the budget block: NOT a Section, so never a monitoring finding
    (``monitoring.walk`` also skips the ``noise`` key), never a readiness
    input. Only the top rows are published, to keep ``board.json`` small.
    """
    cn = snapshot.get("cli_noise")
    if not isinstance(cn, dict) or not cn:
        return {}
    repos = cn.get("repos") if isinstance(cn.get("repos"), dict) else {}
    rows: list[dict] = []
    per_repo: dict[str, dict] = {}
    for repo in sorted(repos):
        entry = repos[repo] if isinstance(repos[repo], dict) else {}
        keys = [k for k in entry.get("keys") or [] if isinstance(k, dict)]
        for k in keys[:NOISE_TOP_N]:
            row = {"repo": repo, **{f: k[f] for f in _NOISE_ROW_KEYS if f in k}}
            if isinstance(row.get("first_nodeid"), str):
                row["first_nodeid"] = row["first_nodeid"][:160]
            rows.append(row)
        per_repo[repo] = {
            **{f: entry.get(f) for f in ("total", "distinct", "first_party",
                                         "third_party")},
            "shown": min(len(keys), NOISE_TOP_N),
            "run_urls": sorted({str(l.get("run_url")) for l in entry.get("legs") or []
                                if isinstance(l, dict) and l.get("run_url")}),
        }
    cov = cn.get("coverage") if isinstance(cn.get("coverage"), dict) else {}
    return {"noise": {
        "schema": 1,
        "observed_at": cn.get("ts"),
        "top_n": NOISE_TOP_N,
        "rows": rows,
        "repos": per_repo,
        "totals": dict(cn.get("totals") or {}),
        "coverage": {
            "repos_read": list(cov.get("repos_read") or []),
            "repos_missing": [m for m in cov.get("repos_missing") or [] if isinstance(m, dict)],
            "legs_missing": [m for m in cov.get("legs_missing") or [] if isinstance(m, dict)],
            "errors": [e for e in cov.get("errors") or [] if isinstance(e, dict)],
        },
    }}


def _html_noise(performance: dict | None) -> str:
    """The "CLI noise" panel: the top keys per repo with an origin badge, and
    the coverage beside them. Drawn from ``performance.noise``, never a
    Section (advisory, like "Over budget")."""
    if not isinstance(performance, dict) or not isinstance(performance.get("noise"), dict):
        return ""
    noise = performance["noise"]
    cov = noise.get("coverage") if isinstance(noise.get("coverage"), dict) else {}
    read = list(cov.get("repos_read") or [])
    missing = [m for m in cov.get("repos_missing") or [] if isinstance(m, dict)]
    errors = [e for e in cov.get("errors") or [] if isinstance(e, dict)]
    totals = noise.get("totals") if isinstance(noise.get("totals"), dict) else {}
    rows = [r for r in noise.get("rows") or [] if isinstance(r, dict)]
    parts = [f"{totals.get('count', 0)} records · {totals.get('keys', 0)} keys "
             f"across {len(read)} repos"] if read else ["no noise data read"]
    if missing:
        parts.append(f"{len(missing)} not covered")
    if errors:
        parts.append(f"{len(errors)} plugin errors")
    summary = " · ".join(parts)
    body = ""
    per_repo = noise.get("repos") if isinstance(noise.get("repos"), dict) else {}
    for repo in sorted(per_repo):
        info = per_repo[repo] if isinstance(per_repo[repo], dict) else {}
        head = (f"{repo}: {info.get('total', 0)} records, {info.get('distinct', 0)} keys "
                f"(top {info.get('shown', 0)} shown)")
        links = "".join(f' <a class="out" href="{_html.escape(u, quote=True)}">run ↗</a>'
                        for u in info.get("run_urls") or [])
        items = []
        for r in (r for r in rows if r.get("repo") == repo):
            origin = str(r.get("origin") or "third_party")
            badge = (f'<span class="origin {_html.escape(origin, quote=True)}">'
                     f'{_html.escape(origin.replace("_", " "))}</span>')
            text = f"{r.get('count', 0)}× {r.get('warncls')} {r.get('module')}: {r.get('msg')}"
            items.append(f"<li>{badge}{_html.escape(text)}</li>")
        body += f"<p><strong>{_html.escape(head)}</strong>{links}</p>"
        if items:
            body += f'<ul class="det">{"".join(items)}</ul>'
    if missing:
        body += ("<p>Not covered (no data is not \u201cno noise\u201d)</p><ul class=\"det\">"
                 + "".join(f"<li>{_html.escape(str(m.get('repo')))}: "
                           f"{_html.escape(str(m.get('reason')))}</li>" for m in missing)
                 + "</ul>")
    if errors:
        body += ("<p>Plugin errors</p><ul class=\"det\">"
                 + "".join(f"<li>{_html.escape(str(e.get('repo')))} "
                           f"{_html.escape(str(e.get('source') or ''))}/"
                           f"{_html.escape(str(e.get('python') or '?'))}: "
                           f"{_html.escape(str(e.get('error')))}</li>" for e in errors)
                 + "</ul>")
    body += "<p>advisory; never a readiness input or a monitoring finding</p>"
    first = any(r.get("origin") == "first_party" for r in rows)
    cls = _STATE_HTML[UNOBS if not read else WARN if first else OK]
    return (f'<div class="check-row {cls}"><details class="check" id="check-cli_noise">'
            f'<summary><span class="dot" aria-hidden="true"></span>'
            f'<span class="name">CLI noise</span>'
            f'<span class="sum" title="{_html.escape(summary, quote=True)}">'
            f'{_html.escape(summary)}</span></summary>'
            f'<div class="check-body">{body}</div></details>'
            f'<div class="row-actions"></div></div>')


def _budget_block(ct: dict, st: dict, ut: dict) -> dict:
    """``over_budget`` / ``budget_exempt`` / ``budget`` for the performance block.

    Additive and emitted ONLY when a producer wrote budgets (an older snapshot
    keeps a byte-identical block). One list over all four kinds, worst first
    by measured / budget. Advisory by construction: it is NOT a Section, so it
    never becomes a monitoring finding, and readiness never reads it.
    """
    from heart import budgets as _budgets

    bud = next((r.get("budgets") for r in (ct, st, ut)
                if isinstance(r.get("budgets"), dict)), None)
    if bud is None:
        return {}
    candidates: list[tuple[str, dict, str, str, str]] = []
    for g in ct.get("gates") or []:
        if isinstance(g, dict):
            candidates.append(("gate", g, str(g.get("workflow") or ""), "",
                               str(g.get("actions_url") or "")))
    for r in st.get("rows") or []:
        if isinstance(r, dict):
            candidates.append(("script", r, str(r.get("entry") or ""),
                               str(r.get("python") or ""), str(r.get("run_url") or "")))
    for r in ut.get("tests") or []:
        if isinstance(r, dict):
            candidates.append(("unit", r, str(r.get("nodeid") or ""),
                               str(r.get("python") or ""), str(r.get("run_url") or "")))
    for r in ut.get("imports") or []:
        if isinstance(r, dict):
            candidates.append(("import", r, str(r.get("package") or ""),
                               str(r.get("python") or ""), str(r.get("run_url") or "")))
    over = []
    for kind, row, name, python, url in candidates:
        b = row.get("budget")
        if not (isinstance(b, dict) and b.get("state") == _budgets.OVER and row.get("id")):
            continue
        over.append({
            "id": str(row["id"]), "kind": kind, "repo": str(row.get("repo") or ""),
            "name": name, "python": python or None,
            "measured_s": b.get("measured_s"), "budget_s": b.get("budget_s"),
            "since": b.get("since"), "run_url": url,
            "carried": bool(b.get("carried")),
            "absent_reads": int(b.get("absent_reads") or 0),
            "last_measured_at": b.get("last_measured_at"),
        })
    seen = {o["id"] for o in over}
    for r in (ct, st, ut):
        for item in r.get("budget_carried") or []:
            if isinstance(item, dict) and item.get("id") and item["id"] not in seen:
                seen.add(item["id"])
                over.append(dict(item))
    # A producer whose rollup is missing today (its check failed): carry the
    # previous board's over_budget items of its kinds, with the same bounded
    # absent_reads count, rather than dropping them all at once.
    prev_items = next((r.get("budget_prev_over") for r in (ct, st, ut)
                       if isinstance(r.get("budget_prev_over"), list)), [])
    missing = ([] if ct else ["gate"]) + ([] if st else ["script"]) + (
        [] if ut else ["unit", "import"])
    for kind in missing:
        for item in _budgets.carry_items(prev_items, kind, set(), bud):
            if item["id"] not in seen:
                seen.add(item["id"])
                over.append(item)
    over.sort(key=lambda o: (-((o["measured_s"] or 0.0) / (o["budget_s"] or 1.0)), o["id"]))
    complete = {
        f"{r.get('repo')}/{r.get('python')}": bool(r.get("budget_complete"))
        for r in (ut.get("repos") or [])
        if isinstance(r, dict) and "budget_complete" in r
    }
    row_ids = {str(row.get("id")) for _, row, *_ in candidates if row.get("id")}
    top_n = (ut.get("thresholds") or {}).get("top_n") if isinstance(
        ut.get("thresholds"), dict) else None
    return {
        "over_budget": over,
        "budget_exempt": _budgets.exempt_list(bud, row_ids),
        "budget": {
            **{k: bud.get(k) for k in ("unit_test_s", "script_s", "gate_s",
                                       "import_s", "leave_factor", "absent_reads")},
            "unit_test_files": _budgets.unit_file_list(bud, row_ids),
            "gate_limits": _budgets.gate_limit_list(bud, row_ids),
            "top_n": top_n,
            "complete": complete,
        },
    }


def _html_over_budget(performance: dict | None) -> str:
    """The "Over budget" panel: count per kind, the worst ten, the exemptions.

    Drawn from the ``performance`` block, never a Section: a Section is read by
    monitoring, and an over-budget row is advisory, not a finding.
    """
    if not isinstance(performance, dict) or "over_budget" not in performance:
        return ""
    over = [o for o in performance.get("over_budget") or [] if isinstance(o, dict)]
    exempt = [e for e in performance.get("budget_exempt") or [] if isinstance(e, dict)]
    budget = performance.get("budget") if isinstance(performance.get("budget"), dict) else {}
    counts: dict[str, int] = {}
    for o in over:
        counts[o.get("kind") or "?"] = counts.get(o.get("kind") or "?", 0) + 1
    kinds = ("unit", "script", "gate", "import")
    summary = (" · ".join(f"{counts.get(k, 0)} {k}" for k in kinds)
               if over else "nothing over budget")
    items = []
    for o in over[:10]:
        where = " ".join(x for x in (o.get("repo"), o.get("name"),
                                     f"py{o['python']}" if o.get("python") else "") if x)
        since = f" since {o['since']}" if o.get("since") else ""
        if o.get("carried"):
            since += " (not measured today)"
        text = (f"{where}: {_dur(o.get('measured_s'))} over the "
                f"{_dur(o.get('budget_s'))} budget{since}")
        link = (f' <a class="out" href="{_html.escape(str(o["run_url"]), quote=True)}">run ↗</a>'
                if o.get("run_url") else "")
        items.append(f"<li>{_html.escape(text)}{link}</li>")
    if len(over) > 10:
        items.append(f"<li>{len(over) - 10} more in board.json performance.over_budget</li>")
    incomplete = sorted(k for k, v in (budget.get("complete") or {}).items() if not v)
    body = f'<ul class="det">{"".join(items)}</ul>' if items else ""
    if incomplete:
        body += ("<p>" + _html.escape(
            f"top-{budget.get('top_n') or 'N'} cut may hide more over-budget tests on: "
            + ", ".join(incomplete))
            + "</p>")
    limits = ", ".join(f"{k} {budget[k]}" for k in ("unit_test_s", "script_s", "gate_s",
                                                    "import_s", "leave_factor")
                       if budget.get(k) is not None)
    if limits:
        body += f"<p>{_html.escape('budgets: ' + limits + ' (advisory; never a readiness input)')}</p>"
    for key, name, title in (("unit_test_files", "path", "Test files"),
                             ("gate_limits", "workflow", "Workflows")):
        own = [e for e in budget.get(key) or [] if isinstance(e, dict)]
        if own:
            body += (f"<p>{title} with their own limit</p><ul class=\"det\">" + "".join(
                f"<li>{_html.escape(str(e.get('repo')))} {_html.escape(str(e.get(name)))}: "
                f"{_dur(e.get('limit_s'))}, {_html.escape(str(e.get('reason')))}"
                f"{'' if e.get('matched', True) else ' (matches no row today)'}</li>"
                for e in own) + "</ul>")
    if exempt:
        body += ("<p>Exempt</p><ul class=\"det\">" + "".join(
            f"<li>{_html.escape(str(e.get('id')))}: {_html.escape(str(e.get('reason')))}"
            f"{'' if e.get('matched', True) else ' (matches no row today)'}</li>"
            for e in exempt) + "</ul>")
    cls = _STATE_HTML[WARN if over else OK]
    return (f'<div class="check-row {cls}"><details class="check" id="check-over_budget">'
            f'<summary><span class="dot" aria-hidden="true"></span>'
            f'<span class="name">Over budget</span>'
            f'<span class="sum" title="{_html.escape(summary, quote=True)}">'
            f'{_html.escape(summary)}</span></summary>'
            f'<div class="check-body">{body}</div></details>'
            f'<div class="row-actions"></div></div>')


def _unobs_section(key: str, title: str) -> Section:
    watches = UNOBS_WATCHES.get(key)
    return Section(
        key, title, UNOBS,
        "not observed here — measured on the dev box",
        [f"watches {watches}"] if watches else [],
        action=dict(OBSERVE_ACTION),
    )


# --- what closes an evidence gap -------------------------------------------
#
# gate key (heart/readiness.py `stale_details`) -> the check that closes it.
# STALE's rule is the whole design here: every remedy RE-RUNS a check and none
# of them touches code — that is what separates the tier from yellow. `command`
# is what a terminal copies; it is None where the remedy genuinely needs a
# conversation (a release rehearsal is dispatched by the Brain's Release Agent,
# never by the Heart). `step` is the imperative phrase both the per-row prompt
# and the all-in-one plan are written from, so the two can never disagree.
TICK_CMD = "pyauto-heart tick"
VERIFY_INSTALL_CMD = "pyauto-heart verify_install --report-json"
# Heart's own owner from config/repos.yaml (REPO_OWNERS above), never a literal.
TOKEN_PUSH_CMD = ("gh workflow run token_push_check.yml -R "
                  f"{REPO_OWNERS.get('PyAutoHeart', '<owner>')}/PyAutoHeart")
REHEARSE_STEP = ("dispatch a release rehearsal with the release skill with `rehearse`, then "
                 "`pyauto-heart validate --ingest <artifacts>`")

STALE_REMEDIES: dict[str, dict] = {
    # install verification — the deep pip/conda install-path check
    "install_unknown": {"command": VERIFY_INSTALL_CMD,
                        "step": f"run `{VERIFY_INSTALL_CMD}`"},
    "install_stale": {"command": VERIFY_INSTALL_CMD,
                      "step": f"re-run `{VERIFY_INSTALL_CMD}` (the evidence expired)"},
    "install_non_release": {
        "command": VERIFY_INSTALL_CMD,
        "step": (f"re-run `{VERIFY_INSTALL_CMD}` against PyPI/TestPyPI "
                 "(find-links evidence cannot satisfy a release gate)")},
    # the workspace validation surface — PyAutoHands writes the report, the
    # tick reads it, so the remedy names both halves.
    "test_unknown": {
        "command": TICK_CMD,
        "step": (f"re-read the latest workspace validation run with `{TICK_CMD}` "
                 "(run the suite first if PyAutoHands has no "
                 "`run_logs/latest/report.json`)")},
    "test_stale": {
        "command": TICK_CMD,
        "step": (f"re-run the workspace validation suite, then `{TICK_CMD}` "
                 "(the last report aged out)")},
    # the release-validation rehearsal — Brain-dispatched, so no command
    "validation_absent": {"command": None, "step": REHEARSE_STEP},
    "validation_stale": {"command": None,
                         "step": REHEARSE_STEP + " (the last rehearsal aged out)"},
    "validation_stale_sha": {
        "command": None,
        "step": REHEARSE_STEP + " (main moved since the last rehearsal)"},
    "validation_profile": {"command": None,
                           "step": REHEARSE_STEP + " under the `release` profile"},
    "validation_unknown": {"command": None,
                           "step": REHEARSE_STEP + " so the shipped source is confirmed"},
    # repo/CI evidence the tick re-polls
    "lib_unknown": {"command": TICK_CMD,
                    "step": f"re-poll the repo with `{TICK_CMD}`"},
    "lib_ci_unavailable": {
        "command": TICK_CMD,
        "step": f"re-poll CI with `{TICK_CMD}` (the query failed, not the CI)"},
    "skew_unknown": {"command": TICK_CMD,
                     "step": f"re-read the version floors with `{TICK_CMD}`"},
    "skew_pypi_unknown": {
        "command": None,
        "step": ("re-run the deep PyPI leg "
                 "(`python3 -m heart.checks.version_skew --pypi` from the Heart "
                 "checkout) once PyPI answers again")},
    # the release push credential — a GitHub workflow, so the remedy dispatches
    # it (the sidecar it commits lands on the next pull of Heart)
    "token_push_unknown": {"command": TOKEN_PUSH_CMD,
                           "step": f"run the push-credential check with `{TOKEN_PUSH_CMD}`, "
                                   "then pull PyAutoHeart"},
    "token_push_stale": {"command": TOKEN_PUSH_CMD,
                         "step": f"re-run the push-credential check with `{TOKEN_PUSH_CMD}`, "
                                 "then pull PyAutoHeart (the evidence expired)"},
}

# What a stale row copies when its key has no entry here (a gap added since
# this table, or a verdict from an older Heart that carries no keys at all).
GENERIC_STALE_PROMPT = "Use the health skill. re-run the stale evidence: {text}"


def stale_remedy(key: str) -> dict | None:
    """The remedy for one gate key, or None when this board has none."""
    remedy = STALE_REMEDIES.get(key or "")
    return dict(remedy) if remedy else None


def _stale_prompt(text: str, remedy: dict | None) -> str:
    """One gap's AI prompt: what to re-run, on which gap, and the rule."""
    if not remedy:
        return GENERIC_STALE_PROMPT.format(text=text)
    return (f"Use the health skill. {remedy['step']} — the Heart's evidence gap: \"{text}\". "
            "Re-run the check only, never change code to clear it; then "
            f"`{TICK_CMD}` and re-read `pyauto-heart readiness`.")


def build_stale_plan(stale_reasons: list, stale_keys: list) -> dict | None:
    """The ONE payload that clears the whole tier.

    A STALE board is normally several gaps at once, and closing them one chip
    at a time is exactly the friction that leaves a board stale for weeks. So
    the gaps are also published as a single ordered plan: ``prompt`` names every
    gap with the check that closes it, and ``command`` is the shell chain that
    does the same — offered ONLY when every gap has a command, because a chain
    that silently skips a gap reads as "that cleared it" when it did not.

    None when nothing is stale, or when no gap has a known remedy.
    """
    if not stale_reasons:
        return None
    keys = list(stale_keys) + [""] * (len(stale_reasons) - len(stale_keys))
    remedies = [stale_remedy(k) for k in keys[:len(stale_reasons)]]
    if not any(remedies):
        return None
    steps, commands = [], []
    for n, (text, remedy) in enumerate(zip(stale_reasons, remedies), 1):
        step = remedy["step"] if remedy else "re-run the check behind it"
        steps.append(f"{n}. {text} → {step}")
        cmd = (remedy or {}).get("command")
        if cmd and cmd not in commands:
            commands.append(cmd)
    prompt = (
        f"Use the health skill. clear the Heart's {len(stale_reasons)} evidence gap(s) — re-run "
        "the checks named below; never change code to clear one:\n"
        + "\n".join(steps)
        + f"\nThen run `{TICK_CMD} && pyauto-heart readiness` and report the new verdict."
    )
    command = None
    if all(r and r.get("command") for r in remedies):
        chain = commands + [c for c in (TICK_CMD, "pyauto-heart readiness")
                            if c not in commands]
        command = " && ".join(chain)
    return {"count": len(stale_reasons), "command": command, "prompt": prompt}


def _reason_item(text: str, severity: str, repos: dict, key: str = "",
                 detail: dict | None = None) -> dict:
    """Structure one flat reason string into an actionable blocker.

    Reasons follow the ``"<repo>: <problem>"`` convention (readiness.py), so
    the prefix resolves the repo; the repo's cached ``ci_status.url`` is the
    failing run when CI is red. The prompt is what 📋 copies — a `/bug` door
    into the Brain for real problems, and for an evidence gap the check that
    actually closes it, looked up by its gate ``key`` (STALE's rule: re-run the
    check, never fix code). A stale row also carries ``command`` — the shell
    remedy — or None where the remedy needs a conversation.
    """
    head = text.split(":", 1)[0].strip()
    body = repos.get(head) if isinstance(repos, dict) else None
    repo = head if isinstance(body, dict) else None
    owner = REPO_OWNERS.get(repo) if repo else None
    repo_url = f"https://github.com/{owner}/{repo}" if owner else None
    run_url = None
    if repo:
        ci = body.get("ci_status") or {}
        if ci.get("url") and str(ci.get("conclusion") or "") not in ("", "success"):
            run_url = str(ci["url"])
    command = None
    if severity == "stale":
        remedy = stale_remedy(key)
        command = (remedy or {}).get("command")
        prompt = _stale_prompt(text, remedy)
    else:
        prompt = f"Use the bug skill. Heart board: {text}"
        if run_url:
            prompt += f" — failing run: {run_url}"
        remedy = _repo_remedy(repo or "", (detail or {}).get("key", ""))
        if remedy:
            # A checkout observation is not a CI failure even while CI runs.
            run_url = None
            if remedy["kind"] == "command":
                command = remedy["payload"]
                prompt = f"Use the health skill. Inspect {repo}'s checkout using `{command}`; preserve user edits and review before changing it."
            else:
                prompt = remedy["payload"]
    return {"text": text, "severity": severity, "repo": repo,
            "repo_url": repo_url, "run_url": run_url, "prompt": prompt,
            "command": command}


def _structure_reasons(red: list, yellow: list, stales: list, repos: dict,
                       stale_keys: list | None = None, *,
                       repository_reasons: Sequence[dict] = ()) -> list[dict]:
    """Every reason as an actionable item. ``stale_keys`` rides index for index
    with ``stales`` (empty when the verdict predates them)."""
    keys = list(stale_keys or [])
    keys += [""] * (len(stales) - len(keys))
    typed = {r["text"]: r for r in repository_reasons}
    items = [_reason_item(str(t), sev, repos, detail=typed.get(str(t)))
             for sev, texts in (("red", red), ("yellow", yellow))
             for t in texts]
    items += [_reason_item(str(t), "stale", repos, k) for t, k in zip(stales, keys)]
    return items


def _devbox_enrich(
    sections: list[Section], devbox: dict | None, now: datetime.datetime | None,
    *, snapshot: dict | None = None
) -> list[Section]:
    """Fill unobserved rows from a published dev-box observation.

    A fresh (< ``DEVBOX_FRESH_SECONDS``) family renders with its real state and
    an "observed Nh ago on the dev box" stamp; an expired one stays grey but
    says when the dev box last looked. Rows this render observed itself are
    never overridden — the dev-box data only ever fills gaps.
    """
    if not isinstance(devbox, dict):
        return sections
    dsecs = devbox.get("sections") or {}
    from heart import monitoring
    if not isinstance(dsecs, dict):
        return sections
    if snapshot is not None:
        existing = {monitoring.ALIASES.get(sec.key, sec.key) for sec in sections}
        for family in dsecs:
            if (family in monitoring.FAMILIES and family not in existing
                    and isinstance(dsecs[family], dict)
                    and monitoring.published_checks(family, dsecs[family])[1]):
                sections.append(Section(family, monitoring.FAMILIES[family], UNOBS, "No observation here", []))
        for sec in sections:
            family = monitoring.ALIASES.get(sec.key, sec.key)
            if family in dsecs and not monitoring.family_data(snapshot, family):
                sec.state = UNOBS
    age = _age_seconds(devbox.get("ts"), now)
    if age is None or not isinstance(dsecs, dict):
        return sections
    ago = format_age(age)
    out: list[Section] = []
    for sec in sections:
        d = dsecs.get(monitoring.ALIASES.get(sec.key, sec.key))
        if sec.state != UNOBS or not isinstance(d, dict):
            out.append(sec)
            continue
        observation = d.get("observed_at", devbox.get("ts"))
        age = _age_seconds(observation, now)
        ago = format_age(age)
        if age is not None and 0 <= age <= DEVBOX_FRESH_SECONDS and d.get("state") in (OK, WARN, FAIL, INFO):
            out.append(Section(
                sec.key, sec.title, str(d["state"]),
                str(d.get("summary") or ""),
                [str(x) for x in (d.get("details") or [])][:8],
                links=sec.links, action=sec.action,
                observed_ago=f"observed {ago} on the dev box",
                entries=[{**e, "original_source": e.get("source"), "source": "published dev-box observation",
                          "observed_at": e.get("observed_at", observation)} for e in d.get("entries", [])
                         if isinstance(e, dict)],
            ))
        else:
            out.append(Section(
                sec.key, sec.title, UNOBS,
                f"not observed here — dev box last looked {ago}",
                sec.details, links=sec.links, action=sec.action,
                entries=[{**e, "original_source": e.get("source"),
                          "source": "published dev-box observation",
                          "observed_at": e.get("observed_at", observation)}
                         for e in d.get("entries", []) if isinstance(e, dict)],
            ))
    return out


# --- readiness header (shared by term + readiness.render_block) --------------
def render_readiness_block(verdict: dict[str, Any], *, quiet: bool = False) -> list[str]:
    """The coloured RELEASE READINESS header lines (one source of truth)."""
    v = str(verdict.get("verdict", "green")).lower()
    score = _as_int(verdict.get("score", 0))
    state = _VERDICT_STATE.get(v, OK)
    word = _colour(state, _VERDICT_WORD.get(v, "GREEN"))
    lines = [f"{c_info('RELEASE READINESS')}  {_glyph(state)} {word}  {c_meta(f'score {score}')}"]
    reds = verdict.get("red_reasons") or []
    yellows = verdict.get("yellow_reasons") or []
    stales = verdict.get("stale_reasons") or []
    limit = 1 if quiet else len(reds) + len(yellows) + len(stales)
    shown = 0
    for r in reds:
        lines.append("  " + c_fail(f"✗ {r}"))
        shown += 1
        if shown >= limit:
            break
    if shown < limit:
        for y in yellows[: limit - shown]:
            lines.append("  " + c_warn(f"! {y}"))
            shown += 1
    if shown < limit:
        for s in stales[: limit - shown]:
            lines.append("  " + c_info(f"? {s}"))
    # Stage 3 passes that needed the one retry (PyAutoHeart#344): not a tier,
    # but always on the board — recorded, never hidden.
    if not quiet:
        for f in verdict.get("flaky_reasons") or []:
            lines.append("  " + c_meta(f"~ {f}"))
    # A terminal reading STALE gets the door out of it, not just the diagnosis:
    # `fix stale` prints each gap's command and the one plan that clears them
    # all. Suppressed in quiet mode — that line is a shell prompt, not a board.
    if stales and not quiet:
        lines.append("  " + c_meta("→ clear them: pyauto-heart fix stale"))
    return lines


# --- per-format projections --------------------------------------------------
def _render_term(board: Board, verdict: dict, *, quiet: bool) -> str:
    out: list[str] = []
    age_txt = format_age(board.age_seconds, stale=board.stale)
    age_c = c_warn(age_txt) if board.stale else c_meta(age_txt)
    out.append(c_bold("PyAutoHeart dashboard") + "  " + c_meta(f"snapshot {board.ts}  (") + age_c + c_meta(")"))
    if board.stale:
        out.append("  " + c_warn("! board is stale — run `pyauto-heart tick` for fresh numbers"))
    out.append("")
    out.append(f"MONITORING {monitoring_score(board)}/100 — {(board.monitoring or {}).get('status', 'unknown').upper()}")
    out.extend(render_readiness_block(verdict, quiet=quiet))
    out.append("")
    for sec in board.sections:
        out.append(f"{_glyph(sec.state)} {c_info(sec.title.upper())}  {_colour(sec.state, sec.summary)}")
        if not quiet:
            for d in sec.details:
                out.append("    " + _colour(sec.state, d))
    return "\n".join(out)


def _render_oneline(board: Board) -> str:
    word = _VERDICT_WORD.get(board.verdict, "GREEN")
    state = _VERDICT_STATE.get(board.verdict, OK)
    dot = _colour(state, "●")
    if board.verdict == "red":
        tail = f"{len(board.red_reasons)} blockers"
    elif board.verdict == "yellow":
        tail = f"{len(board.yellow_reasons)} warnings"
    elif board.verdict == "stale":
        tail = f"{len(board.stale_reasons)} evidence gap(s)"
    else:
        tail = "all green"
    age = format_age(board.age_seconds, stale=board.stale)
    coloured_word = _colour(state, f"{word} {board.score}")
    return f"PyAuto monitoring {monitoring_score(board)}/100; release {dot} {coloured_word}  {tail}  (tick {age})"


def _shown_reasons(board: Board) -> tuple[str, list[dict]]:
    """The one reason tier a surface displays, structured, worst first."""
    if board.red_reasons:
        return "Blockers", [b for b in board.blockers if b["severity"] == "red"]
    if board.yellow_reasons:
        return "Warnings", [b for b in board.blockers if b["severity"] == "yellow"]
    if board.stale_reasons:
        return ("Evidence gaps (re-run, don't fix)",
                [b for b in board.blockers if b["severity"] == "stale"])
    return "", []


def _md_reason(item: dict) -> str:
    """One reason as markdown: repo linked, failing run linked."""
    text = _md_escape(item["text"])
    if item.get("repo") and item.get("repo_url"):
        rest = _md_escape(item["text"][len(item["repo"]):])
        text = f"[{item['repo']}]({item['repo_url']}){rest}"
    if item.get("run_url"):
        text += f" ([run]({item['run_url']}))"
    return text


def _md_prompts_block(items: list[dict], plan: dict | None = None) -> list[str]:
    """A collapsed block of copyable fix prompts (GitHub's fenced-code copy
    button makes each one one-tap on the web view).

    When the gaps carry a whole-tier ``plan``, it leads: one prompt (and, where
    every gap has one, one command chain) that closes all of them.
    """
    if not items:
        return []
    lines = ["<details>",
             "<summary>📋 fix prompts — copy one into an AI assistant chat</summary>", ""]
    if plan and items[0].get("severity") == "stale":
        lines += ["**Clear every gap in one go:**", "", "```", plan["prompt"], "```", ""]
        if plan.get("command"):
            lines += ["```", plan["command"], "```", ""]
    for it in items:
        if it.get("command"):
            lines += ["```", it["command"], "```", ""]
        lines += ["```", it["prompt"], "```", ""]
    lines += ["</details>", ""]
    return lines


def _render_md(board: Board) -> str:
    word = _VERDICT_WORD.get(board.verdict, "GREEN")
    emoji = _STATE_MD[_VERDICT_STATE.get(board.verdict, OK)]
    age = format_age(board.age_seconds, stale=board.stale)
    lines = [
        f"## {emoji} PyAutoHeart Dashboard — monitoring {monitoring_score(board)}/100; release **{word}**",
        "",
        f"_snapshot `{board.ts}` · {age}_"
        + ("  ⚠️ **stale — run `pyauto-heart tick`**" if board.stale else ""),
        "",
    ]
    for severity, label in (("red", "Blockers"), ("yellow", "Warnings"), ("stale", "Evidence gaps")):
        items = [b for b in board.blockers if b["severity"] == severity]
        if items:
            lines.append(f"**{label}:** " + "; ".join(_md_reason(i) for i in items))
            lines.append("")
            lines += _md_prompts_block(items, board.stale_plan)
    lines += ["| | Check | Status |", "|--|--|--|"]
    for sec in board.sections:
        em = _STATE_MD[sec.state]
        status = _md_escape(sec.summary)
        if sec.observed_ago:
            status += f" · _{_md_escape(sec.observed_ago)}_"
        lines.append(f"| {em} | {sec.title} | {status} |")
    lines.append("")
    lines.append(f"[Dashboard]({PAGES_URL})")
    return "\n".join(lines)


def _render_md_brief(board: Board) -> str:
    """The README strip: one glance, not a wall. It renders under the README's
    own "## Current health" heading, so it carries no heading of its own — a
    single verdict line with the board link inline; blockers/warnings appear
    only when there ARE any (stale evidence gaps and timestamps live on the
    board, not the README — the strip earns extra lines only when something
    needs a human)."""
    word = _VERDICT_WORD.get(board.verdict, "GREEN")
    emoji = _STATE_MD[_VERDICT_STATE.get(board.verdict, OK)]
    lines = [
        f"{emoji} Monitoring {monitoring_score(board)}/100 · release **{word}** · [dashboard →]({PAGES_URL})"
    ]
    if board.verdict in ("red", "yellow"):
        label, items = _shown_reasons(board)
        if items:
            lines += ["", f"**{label}:** "
                      + "; ".join(_md_reason(i) for i in items[:4])]
    return "\n".join(lines)


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def _copy_btn(payload: str, label: str = "copy", face: str = "copy prompt",
              *, icon: bool = False) -> str:
    """Copy a payload with either a named action or an accessible icon."""
    cls = "copy text" if len(face.split()) > 1 else "copy"
    content = _html.escape(face)
    if icon:
        cls = "copy icon"
        # Terminal for commands; clipboard for prompts. SVGs remain decorative:
        # the button itself supplies the accessible name and tooltip.
        path = ('<path d="m5 7 4 5-4 5m7 0h7"/>' if face == "copy command" else
                '<rect x="6" y="5" width="12" height="16" rx="2"/>'
                '<rect x="9" y="3" width="6" height="4" rx="1"/>')
        content = ('<svg viewBox="0 0 24 24" width="20" height="20" '
                   'fill="none" stroke="currentColor" stroke-width="1.8" '
                   'aria-hidden="true" focusable="false">' + path + '</svg>')
        label = f"{face}: {label}"
    return (f"<button class='{cls}' type='button' "
            f"title='{_html.escape(label, quote=True)}' "
            f"aria-label='{_html.escape(label, quote=True)}' "
            f"data-cmd=\"{_html.escape(payload, quote=True)}\">{content}</button>")


def _html_reason(item: dict) -> str:
    """One blocker/warning as html: repo linked, run linked, prompt one tap away."""
    text = _html.escape(item["text"])
    if item.get("repo") and item.get("repo_url"):
        rest = _html.escape(item["text"][len(item["repo"]):])
        text = (f"<a href=\"{_html.escape(item['repo_url'], quote=True)}\">"
                f"{_html.escape(item['repo'])}</a>{rest}")
    if item.get("run_url"):
        text += (f" <a class='out' href=\"{_html.escape(item['run_url'], quote=True)}\">"
                 f"run ↗</a>")
    if item.get("command"):
        text += " " + _copy_btn(item["command"],
                                "copy the command that re-runs this check",
                                "copy command")
    if item.get("prompt"):
        text += " " + _copy_btn(item["prompt"], "copy the fix prompt for an AI assistant chat")
    return f"<li>{text}</li>"


_LEDE = ('Is it safe to release? See what needs attention, then copy a prompt '
         'to work through it in your coding chat.')

# The page-specific shapes the shared sheet has no opinion on: the per-row
# state dot, the evidence list, the stale banner. Written against the theme's
# variables, so this board follows the family accent rather than setting a
# second palette.
_EXTRA_CSS = """
.test-workspace-detail{margin-inline-start:.75rem;padding-inline-start:.75rem;border-inline-start:2px solid var(--line,#888)}
.test-workspace-detail dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.35rem .8rem}
.test-workspace-detail dd{margin:0;overflow-wrap:anywhere}

/* All check categories share one compact disclosure grid. */
.board{border:1px solid var(--line);border-radius:10px;overflow:hidden}
.check-row{position:relative;border-bottom:1px solid var(--line)}
.check-row:last-child{border-bottom:0}
.check{min-width:0;margin:0}
.check > summary{display:grid;grid-template-columns:.8rem .7rem 12rem minmax(0,1fr);
 align-items:center;gap:.65rem;list-style:none;padding:.7rem 7rem .7rem .8rem;min-height:3.3rem;
 box-sizing:border-box}
.check > summary::-webkit-details-marker{display:none}
.check > summary::before{content:"›";font-size:1.3rem;color:var(--muted)}
.check[open] > summary::before{transform:rotate(90deg)}
.check > summary:hover{background:var(--btn)}
.check .dot{width:10px;height:10px;border-radius:50%;background:var(--muted)}
.check-row.ok .dot{background:var(--ok)}
.check-row.warn .dot{background:var(--warn)}
.check-row.fail .dot{background:var(--bad)}
.check .name{font-weight:650;overflow-wrap:normal;white-space:nowrap}
.check .sum{font-weight:400;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.check-row.unobs .name,.check-row.unobs .sum{color:var(--muted)}
.check-body{padding:0 1rem 1rem 3.5rem;min-width:0}
.row-actions{position:absolute;top:0;right:0;display:flex;justify-content:flex-end;gap:.25rem;padding:.25rem .5rem}
body button.copy.icon{display:inline-flex;align-items:center;justify-content:center;
 width:44px;height:44px;min-width:44px;min-height:44px;padding:0}
.copy.icon svg{pointer-events:none}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;
 overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.repo-lines{list-style:none;padding:0}
.repo-lines li{display:flex;gap:1rem;flex-wrap:wrap;margin:.5rem 0}
.repo-lines strong{min-width:12rem}
ul.det{margin:.6rem 0 0;padding-left:1.2rem;color:var(--fg);
 font-size:1rem;white-space:normal;line-height:1.65}
ul.det li{margin:.5rem 0;overflow-wrap:anywhere}
.ago{color:var(--muted)}
/* The out-links carry DATA in their labels — `<repo> run`, and this org's
   longest repo name is 36 characters. `nowrap` made one of those a single
   unbreakable 500px word, which set the summary column's min-content width
   and pushed the whole page sideways on a phone (measured: a 375px viewport
   scrolling to 521px). Nothing is lost by letting them wrap: a short label
   like `run ↗` has no wrap opportunity to take, and a long one should break
   rather than break the page. The shared theme's `overflow-wrap` does the
   rest. */
a.out{font-size:.85rem}
/* CLI noise (M7c): who owns the noise, at a glance. */
.origin{display:inline-block;font-size:.75rem;line-height:1.4;padding:0 .4rem;
 margin-right:.45rem;border:1px solid var(--line);border-radius:6px;color:var(--muted)}
.origin.first_party{border-color:var(--warn);color:var(--warn)}
.stale{background:var(--btn);border:1px solid var(--warn);color:var(--warn);
 padding:.55rem .75rem;border-radius:8px}
.reasons{margin:1.5rem 0}
/* The whole-tier fix line sits between the heading and the gaps it closes, so
   the reader meets it before the per-row ones. */
.plan{margin:.4rem 0 .8rem}
.plan .copy{margin-right:.4rem}
.reasons li{margin:.3rem 0}
.hint{color:var(--muted);font-size:.85em;margin:.5rem 0 0}
footer{margin-top:2rem;color:var(--muted);font-size:.82em}
@media(max-width:48rem){
 .check > summary{grid-template-columns:.8rem .7rem minmax(0,1fr);gap:.45rem}
 .check .sum{grid-column:3;white-space:normal}
 .check .name{white-space:normal}
 .check-body{padding:.2rem .8rem .8rem}
}

"""

_EXTRA_CSS += """
h2,h3{color:var(--fg);border-color:var(--line)}
h2::after{display:none}
summary{cursor:pointer;overflow-wrap:anywhere;white-space:normal;padding:.6rem 0;
 color:var(--fg)}
summary:focus-visible,button:focus-visible{outline:3px solid var(--fg);outline-offset:3px}
body button.copy{min-width:44px;min-height:44px;
 width:auto;height:auto;padding:.55rem .8rem;white-space:normal;font-size:1rem;
 overflow:visible;text-overflow:clip}
.score-value{display:flex;align-items:baseline;gap:.8rem;flex-wrap:wrap}
.score-value strong{font-size:1.5rem;font-variant-numeric:tabular-nums}
.repair{margin:0;min-width:0}
.repair > summary{padding:.85rem 7rem .85rem 1rem;min-height:3.3rem;box-sizing:border-box}
.repair pre{padding:0 1rem 1rem;margin:0}
.prompt-fallback pre,#copy-fallback{white-space:pre-wrap;overflow-wrap:anywhere;
 max-height:24rem;overflow:auto;font-size:1rem;line-height:1.5;user-select:text}
.duration{font-weight:750;font-variant-numeric:tabular-nums;color:var(--fg)}
.state-label{font-size:1rem;font-weight:600}
.entry.fail > b{color:var(--bad)}
.entry.warn > b{color:var(--warn)}
.entry.ok > b{color:var(--ok)}
.entry{color:var(--fg)}
.hint,.ago{font-size:1rem}
.reason-counts{font-weight:600}
#copy-status{min-height:1.5em}
"""

_EXTRA_CSS += """
.timings{margin-top:.8rem;min-width:0}
.timing-card{border:1px solid var(--line);border-radius:10px;padding:1rem;margin:.75rem 0;
 overflow-wrap:anywhere;min-width:0;color:var(--fg)}
.timing-card h4{font:inherit;font-weight:700;color:var(--fg);margin:0 0 .65rem}
.timing-card p{margin:.6rem 0}
.timing-metrics{display:flex;gap:.6rem 1.5rem;flex-wrap:wrap}
.timing-metrics span{display:flex;flex-direction:column}
.timings .duration{color:#075a9c;font-size:1.25rem}
@media(prefers-color-scheme:dark){.timings .duration{color:#7cc9ff}}
.bottlenecks{padding-left:1.3rem}.bottlenecks li{margin:.8rem 0}
.test-name{overflow-wrap:anywhere}
.timing-chart{margin:1rem 0 0;max-width:30rem}.timing-chart svg{display:block;width:100%;height:auto;color:#075a9c}
.timing-chart polyline{fill:none;stroke:currentColor;stroke-width:2}
.timing-chart circle{fill:currentColor}
@media(prefers-color-scheme:dark){.timing-chart svg{color:#7cc9ff}}
.chart-dates{display:flex;justify-content:space-between;gap:1rem;flex-wrap:wrap}
"""

# Heart owns truthful clipboard feedback; the family listener calls this
# override at click time. Never display success after a rejected copy.
_COPY_JS = """
async function copyCmd(b){
  const cmd=b.dataset.cmd, status=document.getElementById('copy-status');
  if(!guardPrompt(cmd,b))return;
  let copied=false;
  try{await navigator.clipboard.writeText(cmd);copied=true;}
  catch(e){
    const t=document.createElement('textarea');t.value=cmd;
    t.style.position='fixed';t.style.opacity='0';document.body.appendChild(t);
    try{t.select();copied=document.execCommand('copy')===true;}
    catch(e){copied=false;}finally{t.remove();b.focus();}
  }
  status.textContent=copied?'Copied. Paste into your coding chat or terminal.':
    'Copy failed. Select and copy the text below.';
  const fallback=document.getElementById('copy-fallback');
  fallback.hidden=copied;
  if(!copied){fallback.textContent=cmd;fallback.focus();}
}
"""


def _html_entries(entries: list[dict]) -> str:
    rows = []
    for entry in entries:
        e = lambda value: _html.escape(str(value or ""))
        impact = ("Release blocker" if entry.get("release_severity") == "red" else
                  "Release evidence needed" if entry.get("release_severity") == "stale" else
                  "Release warning" if entry.get("affects_release") else "Advisory")
        if entry.get("state") == OK:
            impact = "Passing"
        action = entry.get("action") or {}
        button = (_copy_btn(action["payload"], action.get("label", "copy"),
                            "copy command" if action.get("kind") == "command" else "copy prompt")
                  if action.get("payload") else "")
        evidence = entry.get("evidence")
        link = (f' <a href="{e(evidence)}">evidence ↗</a>'
                if isinstance(evidence, str) and evidence.startswith(("https://", "http://")) else "")
        row = (f'<li class="entry {e(entry.get("state"))}"><strong>{e(entry.get("subject"))}</strong>'
                    f' · <b>{impact}</b><br>{e(entry.get("reason"))}{link} {button}'
                    f'<details><summary>Observation source</summary>{e(entry.get("source"))}'
                    f' · {e(entry.get("observed_at") or "time unknown")}</details></li>')
        rows.append(row)
    return '<ul class="det">' + ''.join(rows) + '</ul>'


def monitoring_score(board: Board) -> int:
    return board.monitoring["score"] if board.monitoring else board.score


def _html_monitoring(board: Board) -> str:
    if not board.monitoring:
        return ""
    findings = board.monitoring["findings"]
    rows = []
    for item in findings:
        action = item.get("action") or {}
        button = _copy_btn(action["payload"], "inspect finding") if action.get("payload") else ""
        rows.append(f'<li><b>{_html.escape(item["subject"])} [{item["status"]}]</b>: '
                    f'{_html.escape(item["summary"])} {button}'
                    f'<br><small>{_html.escape(item["id"])} · {_html.escape(item["source"])} · '
                    f'{_html.escape(str(item["observed_at"] or "time unknown"))}</small></li>')
    return (f'<details><summary>All monitoring findings ({len(findings)})</summary>'
            f'<ul>{"".join(rows) or "<li>Every applicable check has fresh green evidence.</li>"}</ul></details>')


def _html_score(board: Board) -> str:
    if board.penalties is None:
        body = "This older verdict did not record a breakdown. Refresh Heart evidence to see it."
    else:
        labels = {"lib_ci": "Library CI failure", "lib_branch": "Library checkout on another branch",
                  "lib_dirty": "Uncommitted library source", "lib_behind": "Library checkout behind origin",
                  "ws_ci": "Required workspace CI failure", "validation_failed": "Release validation failed",
                  "validation_absent": "Missing release validation", "install_unknown": "Missing install verification",
                  "test_unknown": "Missing workspace test report", "test_failing": "Workspace validation not passing",
                  "open_pr": "Aging open PRs"}
        rows = []
        for penalty in board.penalties:
            key = str(penalty.get("key", "unknown"))
            label = _html.escape(labels.get(key, key.replace("_", " ")))
            rows.append(f"<li>{label}: <strong>−{_as_int(penalty.get('points'))}</strong> "
                        f"({_as_int(penalty.get('count'))} × {_as_int(penalty.get('weight'))}, "
                        f"cap {_as_int(penalty.get('cap'))})</li>")
        body = ("Start at 100; subtract these capped penalties, with a floor of 0. "
                "The verdict is determined by the reasons, not the score.<ul>" +
                ("".join(rows) or "<li>No penalties recorded.</li>") + "</ul>")
    release = f'<details class="score"><summary>Release readiness score: {board.score}/100</summary>{body}</details>'
    if not board.monitoring:
        return release
    m = board.monitoring
    rows = "".join(f"<li>{_html.escape(p['key'])}: −{p['points']} ({p['count']} unresolved observations; family cap 10)</li>" for p in m["penalties"])
    return (f'<details class="score"><summary>Why this monitoring score: {m["score"]}/100</summary>'
            'Start at 100. Each family deducts its worst unresolved status: red 10, yellow 5, missing or expired evidence 2; '
            'summary and individual rows are charged once per family, with a total floor of 0. '
            '100 requires fresh green evidence for every applicable check. Explicit permanent exclusions are listed separately.'
            f'<ul>{rows or "<li>No monitoring penalties.</li>"}</ul></details>' + release)


def _html_actions(board: Board) -> str:
    plans = []
    if board.stale_plan:
        plans.append(("Refresh all missing evidence", board.stale_plan))
    rows = []
    for label, plan in plans:
        button = _copy_btn(plan["prompt"], label, icon=True)
        rows.append(
            '<div class="check-row repair-row">'
            f'<details class="prompt-fallback repair"><summary>{_html.escape(label)}</summary>'
            f'<pre tabindex="0">{_html.escape(plan["prompt"])}</pre></details>'
            f'<div class="row-actions">{button}</div></div>')
    return ('<div class="board repair-actions">' + ''.join(rows) + '</div>'
            '<p id="copy-status" role="status" aria-live="polite"></p>'
            '<pre id="copy-fallback" tabindex="-1" hidden></pre>')


def _render_html(board: Board) -> str:
    from heart.resources import render as render_resources
    resource_html = render_resources(board.resource_catalogue, board.resource_repos, now=board.resource_now) if board.resource_catalogue is not None else ""
    word = _VERDICT_WORD.get(board.verdict, "GREEN")
    age = format_age(board.age_seconds, stale=board.stale)
    rows = []
    for sec in board.sections:
        cls = _STATE_HTML[sec.state]
        actions, links = [], []
        for link in sec.links:
            links.append(f'<a class="out" href="{_html.escape(str(link.get("url", "")), quote=True)}">'
                         f'{_html.escape(str(link.get("label", "link")))} ↗</a>')
            if link.get("prompt"):
                links.append(_copy_btn(str(link["prompt"]),
                                       str(link.get("label", sec.title)), icon=True))
        if sec.action and sec.action.get("payload"):
            payload = str(sec.action["payload"])
            actions.append(_copy_btn(payload, str(sec.action.get("label", sec.title)),
                                     "copy command" if payload.startswith("pyauto-heart ")
                                     else "copy prompt", icon=True))
        if not actions:
            prompt = (f'Use the health skill. Review the Heart dashboard category "{sec.title}". '
                      f'Current summary: {sec.summary}. Inspect the latest evidence; '
                      'refresh missing or expired observations before proposing repairs. '
                      'Route confirmed repairs through the development workflow. '
                      'This is not approval to merge or release.')
            actions.append(_copy_btn(prompt, sec.title, icon=True))
        if sec.timing_html:
            details = sec.timing_html
        elif sec.entries and sec.key not in ("libraries", "workspaces"):
            details = _html_entries(sec.entries)
        else:
            if sec.key in ("libraries", "workspaces"):
                items = []
                for line in sec.details:
                    name, _, reason = line.partition(" ")
                    items.append(f'<li><strong>{_html.escape(name)}</strong>'
                                 f'<span>{_html.escape(reason.strip())}</span></li>')
                details = '<ul class="repo-lines">' + ''.join(items) + '</ul>'
                if sec.entries:
                    details += ('<details><summary>Observation sources and actions</summary>'
                                + _html_entries(sec.entries) + '</details>')
            else:
                items = "".join(f"<li>{d}</li>" for d in
                                (sec.detail_html or [_html.escape(d) for d in sec.details]))
                details = f'<ul class="det">{items}</ul>' if items else ''
        if sec.observed_ago:
            details = f'<p class="ago">{_html.escape(sec.observed_ago)}</p>' + details
        if links:
            details += '<p>' + ' · '.join(links) + '</p>'
        if not details:
            details = '<p>No further observations recorded.</p>'
        state_label = {OK: "Passing", WARN: "Warning", FAIL: "Needs attention",
                       INFO: "Information", UNOBS: "Not observed here"}[sec.state]
        rows.append(
            f'<div class="check-row {cls}"><details class="check" '
            f'id="check-{_html.escape(sec.key, quote=True)}">'
            f'<summary><span class="dot" aria-hidden="true"></span>'
            f'<span class="name">{_html.escape(sec.title)}</span>'
            f'<span class="sum" title="{_html.escape(sec.summary, quote=True)}"><span class="sr-only">{state_label}: </span>'
            f'{_html.escape(sec.summary)}</span></summary>'
            f'<div class="check-body">{details}</div></details>'
            f'<div class="row-actions">{"".join(actions)}</div></div>'
        )
    reasons_html = ""
    for severity, label in (("red", "Release blockers"), ("yellow", "Warnings"),
                            ("stale", "Evidence gaps")):
        items = [b for b in board.blockers if b["severity"] == severity]
        if items:
            lis = "".join(_html_reason(i) for i in items[:8])
            if len(items) > 8:
                rest = "".join(_html_reason(i) for i in items[8:])
                lis += (f'<li><details><summary>Show {len(items)-8} more</summary>'
                        f'<ul>{rest}</ul></details></li>')
            hint = ("<p>These checks have not run, have expired, or do not cover the "
                    "current source. Refreshing evidence may reveal failures.</p>"
                    if severity == "stale" else "")
            reasons_html += (f"<div class='reasons' id='reasons-{severity}'><h2>{label} ({len(items)})</h2>"
                             f"{hint}<ul>{lis}</ul></div>")
    stale_html = (
        "<p class='stale'>⚠️ This board is stale — the last tick is older than the "
        "freshness threshold; the numbers may not be current.</p>" if board.stale else ""
    )
    t_ = theme()
    navigation = [
        {"href": "#observed-checks", "label": "Observed checks"},
        {"href": "#score-heading", "label": "Readiness and score"},
    ]
    if board.stale_plan:
        navigation.append({"href": "#resusitate-heading", "label": "Refresh evidence"})
    navigation.extend(
        {"href": f"#reasons-{severity}", "label": label,
         "count": sum(b["severity"] == severity for b in board.blockers)}
        for severity, label in (("red", "Release blockers"), ("yellow", "Warnings"), ("stale", "Evidence gaps"))
        if any(b["severity"] == severity for b in board.blockers)
    )
    hero = t_.hero(BOARD_KEY, "Dashboard", navigation=navigation)
    repo_name = PAGES_URL.rstrip("/").rsplit("/", 1)[-1]
    gh_owner = REPO_OWNERS.get(repo_name)
    work_links = ([{"label": "Open Heart repository", "href":
                    f"https://github.com/{gh_owner}/{repo_name}"}] if gh_owner else [])
    actions = _html_actions(board)
    if board.stale_plan:
        actions = ('<section aria-labelledby="resusitate-heading">'
                   '<h2 id="resusitate-heading">Refresh evidence</h2>' + actions + '</section>')
    panel = t_.orchestration_panel(
        "heart", "Fix Heart systematically", "",
        (board.fix_plan or build_fix_plan(board))["prompt"],
        work_links=work_links, organ="heart",
        refreshed_at=board.refreshed_at,
        refresh_url=(f"https://github.com/{gh_owner}/{repo_name}/actions/workflows/heart-health.yml"
                     if gh_owner else None))
    observed_states = {section.state for section in board.sections}
    observed_status = ("red" if FAIL in observed_states else
                       "yellow" if WARN in observed_states else
                       "stale" if board.stale else
                       "unknown" if UNOBS in observed_states or not observed_states else
                       "green" if OK in observed_states else "unknown")
    return t_.section_layout(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PyAutoHeart Dashboard — {word}</title>
<style>{t_.css(BOARD_KEY)}{_EXTRA_CSS}</style>
</head>
<body>
{hero}
{panel}
{resource_html}
{_html_maintenance()}
<h2 id="observed-checks">Observed checks</h2>
<div class="board">{''.join(rows)}{_html_over_budget(board.performance)}{_html_noise(board.performance)}</div>
<section aria-labelledby="score-heading">
<h2 id="score-heading">Score</h2>
<p class="score-value"><strong>{monitoring_score(board)}/100</strong>
<span>Monitoring: {(board.monitoring or {}).get("status", "unknown").upper()}</span>
<span class="muted">Release readiness: {word}</span></p>
<p class="muted">snapshot {_html.escape(board.ts)} ·
 {age} · <a href="dashboard.md">markdown version</a></p>
{stale_html}
<p class="vantage">{_html.escape(board.vantage)} ·
{_html.escape(board.devbox_observed or ('no dev-box observation attached' if board.vantage == 'cloud snapshot' else 'observed on this dev box'))}</p>
{_html_score(board)}
{_html_monitoring(board)}
<p class="reason-counts">{len(board.red_reasons)} release blockers ·
{len(board.yellow_reasons)} warnings · {len(board.stale_reasons)} evidence gaps</p>
</section>
{actions}
{reasons_html}
{_boards_nav_html()}
<script>{t_.JS}</script><script>{_COPY_JS}</script>
</body></html>
""", {"observed-checks": {"status": observed_status,
       "label": "Observed: " + observed_status, "count": len(board.sections)}})


def to_dict(board: Board) -> dict[str, Any]:
    """The machine surface (fmt='json') the Health Agent + mobile consume."""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "verdict": board.verdict,
        "score": board.score,  # legacy release score; monitoring.score is the headline
        "monitoring": board.monitoring,
        "ts": board.ts,
        "age_seconds": board.age_seconds,
        "stale": board.stale,
        "red_reasons": board.red_reasons,
        "yellow_reasons": board.yellow_reasons,
        # Evidence gaps belong on this surface too: the Health Agent and mobile
        # read it, and a reason that moves from the red axis to the stale one
        # would otherwise vanish from both rather than being re-classified.
        "stale_reasons": board.stale_reasons,
        # Structured, actionable reasons — what the 📋 buttons copy and where
        # they link. The flat lists above stay for v1 consumers.
        "blockers": board.blockers,
        # Every reason with its stable id and evidence, in verdict order (red,
        # yellow, stale). `first_seen` is the cloud history's, so it is empty
        # for a reason only a dev box can observe.
        "reasons_detail": board.reasons_detail,
        # RED ids this reading could not judge. One that is missing above and
        # listed here (itself, or a prefix of it) is not known to be fixed.
        "unobserved": board.unobserved_ids,
        # One payload that closes every current evidence gap (v3). None when
        # nothing is stale — a sibling board renders it, never re-derives it.
        "stale_plan": board.stale_plan,
        "fix_plan": board.fix_plan or build_fix_plan(board),
        "penalties": board.penalties,
        "vantage": board.vantage,
        "devbox_observed": board.devbox_observed,
        "pages_url": PAGES_URL,
        "sections": [
            {
                "key": s.key,
                "title": s.title,
                "state": s.state,
                "summary": s.summary,
                "details": s.details,
                "links": s.links,
                "action": s.action,
                "observed_ago": s.observed_ago,
                "entries": s.entries,
            }
            for s in board.sections
        ],
    }
    # The ⏱ performance block, additive (schema v2 stays v2). Emitted only when
    # something was actually measured — a consumer must be able to tell "no
    # timing observed" from "timing observed, nothing to report", and this is
    # also the block the NEXT render reads back as its own history.
    if board.performance is not None:
        payload["performance"] = board.performance
    return payload


def badge_endpoint(board: Board) -> dict[str, Any]:
    """A shields.io endpoint-badge payload (verdict colour). Auto-updating.

    Publish this as ``badge.json`` next to the Pages board and reference it via
    ``https://img.shields.io/endpoint?url=<pages>/badge.json`` so the README
    badge tracks the live verdict.
    """
    word = _VERDICT_WORD.get(board.verdict, "GREEN")
    return {
        "schemaVersion": 1,
        "label": "health",
        "message": f"Monitoring {(board.monitoring or {}).get('status', 'unknown').upper()} · {monitoring_score(board)}; release {word}",
        "color": _BADGE_COLOR.get((board.monitoring or {}).get("status", board.verdict), "lightgrey"),
    }


# --- the organ-cockpit feed (PyAutoBrain#416) --------------------------------
# One small, schema-pinned document per organ that the Brain's cockpit polls
# (``state.json`` on Pages). It is a PROJECTION of the same Board every other
# surface renders, so the cockpit can never disagree with the Heart's own page;
# the contract (v1) is owned by the Brain (``board/state_schema.json``) and the
# Heart only ever emits it — it never imports the Brain to do so.
STATE_SCHEMA_VERSION = 1
STATE_STATUSES = ("green", "yellow", "red", "stale", "grey")
_STATE_TEXT_MAX = 160


def _iso_z(ts: Any) -> str:
    """``ts`` as ISO-8601 UTC with a ``Z`` suffix, whole seconds.

    The snapshot stamps ``datetime.now(utc).isoformat()`` (``+00:00`` with
    microseconds), and older snapshots may be naive; the contract admits only
    the ``Z`` form, so both are normalised here. An unparseable or empty stamp
    becomes *now* — the moment this feed was written — rather than a non-Z
    string the validator would reject (the status already says grey then).
    """
    t = _parse_ts(ts) if ts else None
    if t is None:
        t = datetime.datetime.now(datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(text: Any, limit: int = _STATE_TEXT_MAX) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def grey_state(headline: str = "no Heart snapshot yet") -> dict[str, Any]:
    """A valid feed for when there is nothing to project (no cache yet).

    The cockpit must always get a document it can render; grey means "unknown",
    never "fine", so an unobserved Heart can not masquerade as green.
    """
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "organ": "heart",
        "repo": "PyAutoHeart",
        "status": "grey",
        "headline": _clip(headline),
        "updated": _iso_z(None),
        "pages_url": PAGES_URL,
        "items": [],
    }


def to_state(board: Board) -> dict[str, Any]:
    """The organ-cockpit feed (fmt='state'): contract v1 of PyAutoBrain#416.

    status is the readiness verdict (anything outside the four tiers is grey);
    the headline is the worst reason, else a clear line worded like the badge;
    items are the structured blockers (each keeping its failing-run link and
    its copy-for-assistant prompt) so the cockpit acts on them without
    re-deriving anything.
    """
    status = board.verdict if board.verdict in STATE_STATUSES[:4] else "grey"
    # build_board defaults a MISSING verdict to green; a board with no snapshot
    # timestamp observed nothing, so the cockpit is told grey, not green.
    if status == "grey" or _parse_ts(board.ts) is None:
        return grey_state()
    first = next((r for rs in (board.red_reasons, board.yellow_reasons,
                               board.stale_reasons) for r in rs), None)
    if board.monitoring:
        headline = f"Release {status.upper()}; monitoring {board.monitoring['status'].upper()} · {monitoring_score(board)}/100 · {len(board.monitoring['findings'])} unresolved"
    elif first is not None:
        headline = str(first)
    else:
        headline = f"Release {status.upper()} · {board.score} — monitoring not assessed"
    items: list[dict[str, Any]] = []
    for b in board.blockers:
        sev = b.get("severity")
        items.append({
            "severity": sev if sev in ("red", "yellow") else "info",
            "text": _clip(b.get("text", "")),
            "url": b.get("run_url") or b.get("repo_url") or None,
            "prompt": b.get("prompt"),
        })
    # blockers already carry the stale reasons (severity "stale" → info); fall
    # back to the flat list only for a verdict whose blockers were not built.
    if not any(b.get("severity") == "stale" for b in board.blockers):
        items += [{"severity": "info", "text": _clip(r), "url": None,
                   "prompt": None} for r in board.stale_reasons]
    if board.monitoring:
        for finding in board.monitoring["findings"]:
            items.append({"severity": finding["status"] if finding["status"] in ("red", "yellow") else "info",
                          "text": _clip(finding["subject"] + ": " + finding["summary"]), "url": None,
                          "prompt": (finding.get("action") or {}).get("payload")})
    state = grey_state()
    state.update(status=status, headline=_clip(headline),
                 updated=_iso_z(board.ts), items=items)
    return state


def render(
    snapshot: dict | None,
    verdict: dict | None,
    validation: dict | None = None,
    *,
    fmt: str = "term",
    unobserved: Sequence[str] = (),
    now: datetime.datetime | None = None,
    quiet: bool = False,
    stale_after: int = STALE_AFTER_SECONDS,
    devbox: dict | None = None,
    resource_catalogue: dict | None = None,
    verdict_rows: Sequence[dict | None] = (),
) -> str:
    """Render the unified board in ``fmt``. Pure: snapshot in → string out."""
    board = build_board(
        snapshot, verdict, validation,
        unobserved=unobserved, now=now, stale_after=stale_after, devbox=devbox,
        resource_catalogue=resource_catalogue, verdict_rows=verdict_rows,
    )
    if fmt == "term":
        return _render_term(board, verdict or {}, quiet=quiet)
    if fmt == "oneline":
        return _render_oneline(board)
    if fmt == "md":
        return _render_md(board)
    if fmt == "md-brief":
        return _render_md_brief(board)
    if fmt == "html":
        return _render_html(board)
    if fmt == "json":
        return json.dumps(to_dict(board), indent=2, sort_keys=True)
    if fmt == "state":
        if not verdict:
            # No readiness verdict computed yet: unknown, never a default green.
            return json.dumps(grey_state("no readiness verdict yet"), indent=2)
        return json.dumps(to_state(board), indent=2)
    raise ValueError(f"unknown dashboard fmt: {fmt!r}")


# --- CLI shell (the only I/O in this module) --------------------------------
def main(argv: list[str] | None = None) -> int:
    """`pyauto-heart dashboard` — render the board from the CACHED snapshot.

    Reads cache only (never ticks) so it is instant. ``--oneline`` degrades
    cleanly to a hint when there is no state, so the venv/shell hook can source
    it without ever erroring or blocking the prompt.
    """
    import argparse
    import os
    import pathlib

    from heart import readiness, state

    ap = argparse.ArgumentParser(prog="pyauto-heart dashboard")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--oneline", action="store_true", help="compact one-line summary (venv/prompt)")
    g.add_argument("--md", action="store_true", help="GitHub-flavoured markdown")
    g.add_argument("--md-brief", action="store_true",
                   help="the README strip: verdict + linked blockers + board link")
    g.add_argument("--html", action="store_true", help="standalone self-contained HTML page")
    g.add_argument("--json", action="store_true", help="the machine surface (Health Agent / mobile)")
    g.add_argument("--badge", action="store_true", help="emit a shields.io endpoint-badge JSON")
    g.add_argument("--state", action="store_true",
                   help="emit the organ-cockpit state.json feed (PyAutoBrain#416 contract v1)")
    ap.add_argument("--cloud", action="store_true",
                    help="mark local-only checks as 'not observed here' (cloud job vantage)")
    ap.add_argument("--devbox", metavar="PATH", default=None,
                    help="published dev-box board JSON to fill unobserved rows "
                         "(default under --cloud: state/devbox_board.json if present)")
    ap.add_argument("--resources", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1] / "resources.json", help="Scientist public resource catalogue")
    ap.add_argument("--quiet", action="store_true", help="suppress drill-down details (term)")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    ap.add_argument("--stale-after", type=int, default=STALE_AFTER_SECONDS,
                    help=f"seconds before the board is flagged stale (default {STALE_AFTER_SECONDS})")
    ns = ap.parse_args(argv)
    if ns.no_color:
        os.environ["NO_COLOR"] = "1"

    fmt = "term"
    for name, label in (("oneline", "oneline"), ("md", "md"),
                        ("md_brief", "md-brief"), ("html", "html"), ("json", "json"),
                        ("state", "state")):
        if getattr(ns, name):
            fmt = label
            break
    if ns.badge:
        fmt = "badge"   # so the no-cache fallback below emits an "unknown" badge

    snapshot = state.load()
    if snapshot is None:
        # No cache. The one-line hook must never error or block the prompt.
        if fmt == "oneline":
            print("PyAuto ○ no fresh state (run `pyauto-heart tick`)")
            return 0
        if fmt == "badge":
            print(json.dumps({"schemaVersion": 1, "label": "health",
                              "message": "unknown", "color": "lightgrey"}))
            return 0
        if fmt == "state":
            # The cockpit must always receive a valid document: grey, not a crash.
            print(json.dumps(grey_state(), indent=2))
            return 0
        print("no cache yet — run `pyauto-heart tick` first", file=sys.stderr)
        return 2

    verdict = readiness.load_verdict()
    validation = snapshot.get("validation_report") or {}
    unobserved = LOCAL_ONLY_FAMILIES if ns.cloud else ()

    # The published dev-box observation (heart/publish.py) fills unobserved
    # rows; on the cloud job it is auto-detected in the checkout.
    import pathlib
    devbox = None
    devbox_path = ns.devbox
    if devbox_path is None and ns.cloud:
        default = pathlib.Path(__file__).resolve().parents[1] / "state" / "devbox_board.json"
        if default.exists():
            devbox_path = str(default)
    if devbox_path:
        try:
            devbox = json.loads(pathlib.Path(devbox_path).read_text())
        except (OSError, ValueError) as e:
            print(f"warning: could not read devbox board {devbox_path}: {e}",
                  file=sys.stderr)

    if ns.badge:
        board = build_board(snapshot, verdict, validation,
                            unobserved=unobserved, stale_after=ns.stale_after)
        print(json.dumps(badge_endpoint(board)))
        return 0

    from heart.resources import load as load_resources
    resource_catalogue = load_resources(ns.resources) if fmt == "html" and ns.resources.is_file() else None
    verdict_rows: Sequence[dict | None] = ()
    if fmt == "json":
        try:
            from heart import verdict_history
            verdict_rows = verdict_history.read(verdict_history.VERDICTS_FILE)
        except Exception as e:  # noqa: BLE001 — history is an extra, never the board
            print(f"warning: could not read the verdict history: {type(e).__name__}: {e}",
                  file=sys.stderr)
    print(render(snapshot, verdict, validation, fmt=fmt, unobserved=unobserved,
                 quiet=ns.quiet, stale_after=ns.stale_after, devbox=devbox, resource_catalogue=resource_catalogue,
                 verdict_rows=verdict_rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
