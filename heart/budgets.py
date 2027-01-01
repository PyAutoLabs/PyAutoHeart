"""heart/budgets.py — absolute timing budgets for the ⏱ performance rows.

Every other timing check in Heart flags a row only when it gets slower than its
OWN baseline. A test that has always taken 30 s is therefore never flagged, and
"speed up the slow tests" has no source. This module gives each published
timing row an absolute budget on top of that drift state:

* **four kinds** — ``unit`` (one test), ``script`` (one smoke script on one
  python leg), ``gate`` (one tracked workflow's p50) and ``import`` (one
  library's fresh-process import). Each kind's budget lives in the
  ``budgets:`` block of ``config/repos.yaml``; ``null`` switches a kind off.
* **a stable id per row** (``row_id``) — the same key Heart already matches
  baselines on. It carries no run id and is never truncated, so the same test
  on the same leg has the same id every day.
* **test files with their own limit** — ``unit_test_files`` gives a test file, or
  a folder of them, another limit than ``unit_test_s``, with a ``reason``.
* **hysteresis** — a row ENTERS ``over_budget`` above its budget and LEAVES it
  only below ``leave_factor`` × budget. In between it keeps the state the
  previously published board gave it (``prev_states_of``), so a row that
  jitters around its budget does not flip in and out of the set every day.
* **bounded carry for unmeasured rows** — a row that was ``over_budget`` and
  has no measurement in today's read (absent from the top-N, or a missing
  figure) stays ``over_budget`` with ``carried: true`` for up to
  ``absent_reads`` consecutive reads (``carry_absent`` for rows with no row at
  all), then leaves. No carry forever.
* **exemptions with reasons** — the release-execution workflows are never
  flagged (release execution is human-only), and any other row can be exempted
  by id, but only with a ``reason``: an exemption nobody can explain is a
  config error, not a silent pass.

The budget record is a SEPARATE field (``row["budget"]``) beside the drift
``state``: the drift consumers (monitoring, readiness, the Brain board) see no
change, and an over-budget row is advisory — it never moves the readiness
verdict.
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any

HEART_HOME = Path(__file__).resolve().parents[1]
CONFIG_PATH = HEART_HOME / "config" / "repos.yaml"

# kind -> its budget key in the `budgets:` block.
KIND_KEYS = {
    "unit": "unit_test_s",
    "script": "script_s",
    "gate": "gate_s",
    "import": "import_s",
}

RELEASE_EXECUTION_REASON = "release execution is human-only"

OVER = "over_budget"
WITHIN = "within"
EXEMPT = "exempt"

# Fallback when config/repos.yaml has no `budgets:` block; kept in sync with
# the YAML, except `unit_test_files` and `gate_limits`: repo names belong in the config only.
DEFAULT_BUDGETS: dict[str, Any] = {
    "unit_test_s": 5.0,
    "unit_test_files": [],
    "script_s": 60.0,
    "gate_s": 480.0,
    "gate_limits": [],
    "import_s": 2.5,
    "leave_factor": 0.8,
    "absent_reads": 3,
    "release_execution": [
        "PyAutoBrain/Nightly Release",
        "PyAutoHands/PyAuto Release",
        "PyAutoHeart/Release Integrate",
    ],
    "exempt": [],
}

_NUMERIC_KEYS = ("unit_test_s", "script_s", "gate_s", "import_s", "leave_factor")
_EXEMPT_KEYS = {"id", "reason", "since"}
_UNIT_FILE_KEYS = {"repo", "path", "limit_s", "reason"}
_GATE_LIMIT_KEYS = {"repo", "workflow", "limit_s", "reason"}
ID_PREFIXES = ("unit:", "import:", "script:", "gate:")


def normalise_exempt_id(raw: Any) -> str:
    """An exemption id in its canonical row-id form, or raise.

    It must start with ``unit:``, ``import:``, ``script:`` or ``gate:``. As a
    convenience a bare ``<repo>/<workflow>`` (no ``:``) means that gate. Any
    other shape matches no row and would exempt nothing silently, so it is a
    config error.
    """
    text = str(raw or "").strip()
    if text.startswith(ID_PREFIXES):
        return text
    if "/" in text and ":" not in text:
        return f"gate:{text}"
    raise BudgetConfigError(
        f"budgets.exempt id {text!r} is not a row id: it must start with "
        "unit:, import:, script: or gate: (or be a bare <repo>/<workflow> gate)")


class BudgetConfigError(ValueError):
    """The ``budgets:`` block is malformed. Raised, never swallowed."""


# --- config ------------------------------------------------------------------
def _number(key: str, value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BudgetConfigError(f"budgets.{key} must be a number or null, got {value!r}")
    if value <= 0:
        raise BudgetConfigError(f"budgets.{key} must be positive, got {value!r}")
    return float(value)


def _own_limits(block_key: str, keys: set[str], name_key: str, entries: Any) -> list[dict[str, Any]]:
    """A checked list of rows with their own limit: each a repo, a name, a limit and a reason."""
    entries = entries or []
    if not isinstance(entries, list):
        raise BudgetConfigError(f"budgets.{block_key} must be a list")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(entries):
        where = f"budgets.{block_key}[{i}]"
        if not isinstance(item, dict):
            raise BudgetConfigError(f"{where} must be a mapping")
        if set(item) != keys:
            raise BudgetConfigError(
                f"{where} must have exactly the keys {', '.join(sorted(keys))}")
        for key in ("repo", name_key, "reason"):
            if not isinstance(item[key], str) or not item[key].strip():
                raise BudgetConfigError(f"{where}.{key} must be a non-empty string")
        limit = _number(f"{block_key}[{i}].limit_s", item["limit_s"])
        if limit is None:
            raise BudgetConfigError(f"{where}.limit_s must be a number")
        if any((e["repo"], e[name_key]) == (item["repo"], item[name_key]) for e in out):
            raise BudgetConfigError(f"{where} repeats {item['repo']} {item[name_key]}")
        out.append({**item, "limit_s": limit})
    return out


def _unit_test_files(entries: Any) -> list[dict[str, Any]]:
    """The checked ``unit_test_files`` list: test files with their own limit."""
    out = _own_limits("unit_test_files", _UNIT_FILE_KEYS, "path", entries)
    for i, item in enumerate(out):
        if not item["path"].endswith((".py", "/")):
            raise BudgetConfigError(
                f"budgets.unit_test_files[{i}].path {item['path']!r} must be one .py file, "
                "or a folder ending in /")
    return out


def _gate_limits(entries: Any) -> list[dict[str, Any]]:
    """The checked ``gate_limits`` list: workflows with their own limit."""
    return _own_limits("gate_limits", _GATE_LIMIT_KEYS, "workflow", entries)


def validate(block: Any) -> dict[str, Any]:
    """A raw ``budgets:`` mapping -> the full, defaulted budgets dict.

    Every key present must be known; a numeric key is a positive number or
    ``null`` (that kind switched off); every exemption names an ``id`` and a
    non-empty ``reason``. Anything else raises ``BudgetConfigError`` — a typo
    in this block must fail the check loudly, never silently budget nothing.
    """
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_BUDGETS.items()}
    if block is None:
        return out
    if not isinstance(block, dict):
        raise BudgetConfigError("budgets must be a mapping")
    unknown = sorted(set(block) - set(DEFAULT_BUDGETS))
    if unknown:
        raise BudgetConfigError(f"unknown budgets key(s): {', '.join(map(str, unknown))}")
    for key in _NUMERIC_KEYS:
        if key in block:
            out[key] = _number(key, block[key])
    if "absent_reads" in block:
        n = block["absent_reads"]
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise BudgetConfigError(
                f"budgets.absent_reads must be a non-negative integer, got {n!r}")
        out["absent_reads"] = n
    leave = out["leave_factor"]
    if leave is None or not 0 < leave <= 1:
        raise BudgetConfigError(f"budgets.leave_factor must be in (0, 1], got {leave!r}")
    if "release_execution" in block:
        rel = block["release_execution"] or []
        if not isinstance(rel, list) or not all(
                isinstance(r, str) and "/" in r for r in rel):
            raise BudgetConfigError(
                "budgets.release_execution must be a list of '<repo>/<workflow>' strings")
        out["release_execution"] = list(rel)
    if "unit_test_files" in block:
        out["unit_test_files"] = _unit_test_files(block["unit_test_files"])
    if "gate_limits" in block:
        out["gate_limits"] = _gate_limits(block["gate_limits"])
    if "exempt" in block:
        exempt = block["exempt"] or []
        if not isinstance(exempt, list):
            raise BudgetConfigError("budgets.exempt must be a list")
        checked = []
        for i, item in enumerate(exempt):
            if not isinstance(item, dict):
                raise BudgetConfigError(f"budgets.exempt[{i}] must be a mapping")
            bad = sorted(set(item) - _EXEMPT_KEYS)
            if bad:
                raise BudgetConfigError(
                    f"budgets.exempt[{i}] has unknown key(s): {', '.join(map(str, bad))}")
            if not str(item.get("id") or "").strip():
                raise BudgetConfigError(f"budgets.exempt[{i}] has no id")
            if not str(item.get("reason") or "").strip():
                raise BudgetConfigError(
                    f"budgets.exempt[{i}] ({item.get('id')}) has no reason")
            checked.append({"id": normalise_exempt_id(item["id"]),
                            "reason": str(item["reason"]),
                            **({"since": str(item["since"])} if item.get("since") else {})})
        out["exempt"] = checked
    return out


def load_budgets(config_path: Path | str = CONFIG_PATH) -> dict[str, Any]:
    """The ``budgets:`` block of ``config/repos.yaml``, validated and defaulted.

    An unreadable or absent config degrades to the defaults (the thresholds
    loaders' rule); a PRESENT but malformed block raises.
    """
    try:
        import yaml

        cfg = yaml.safe_load(Path(config_path).read_text()) or {}
    except Exception:
        cfg = {}
    block = cfg.get("budgets") if isinstance(cfg, dict) else None
    return validate(block)


# --- identity ----------------------------------------------------------------
def row_id(kind: str, repo: str, name: str, python: str = "") -> str:
    """The stable id of one timing row.

    ``unit:<repo>:<nodeid>:<python>``, ``import:<repo>:<package>:<python>``,
    ``script:<repo>:<entry>:<python>`` and ``gate:<repo>/<workflow>`` — the
    keys Heart already matches baselines on. No run id, never truncated.
    """
    if kind == "gate":
        return f"gate:{repo}/{name}"
    return f"{kind}:{repo}:{name}:{python}"


def _covers(entry: dict[str, Any], rid: str) -> bool:
    prefix = f"unit:{entry['repo']}:{entry['path']}"
    return rid.startswith(prefix if prefix.endswith("/") else prefix + "::")


def budget_s(rid: str, kind: str, budgets: dict[str, Any]) -> float | None:
    """The limit of one row: its kind's, or that of its test file or workflow if it has one.

    The longest matching path wins, so a file can differ from its folder. A kind
    which is switched off stays off for every file and workflow.
    """
    budget = _as_float(budgets.get(KIND_KEYS.get(kind, "")))
    if budget is not None and kind == "gate":
        return next((e["limit_s"] for e in budgets.get("gate_limits") or []
                     if _gate_row(e) == rid), budget)
    if budget is None or kind != "unit":
        return budget
    own = [e for e in budgets.get("unit_test_files") or [] if _covers(e, rid)]
    return max(own, key=lambda e: len(e["path"]))["limit_s"] if own else budget


def _gate_row(entry: dict[str, Any]) -> str:
    return row_id("gate", entry["repo"], entry["workflow"])


def gate_limit_list(budgets: dict[str, Any],
                    seen_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """The board's list of workflows with their own limit, each with ``matched``."""
    return [{**e, "matched": _gate_row(e) in (seen_ids or ())}
            for e in budgets.get("gate_limits") or []]


def unit_file_list(budgets: dict[str, Any],
                   seen_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """The board's list of test files with their own limit, each with ``matched``."""
    return [{**e, "matched": any(_covers(e, rid) for rid in seen_ids or ())}
            for e in budgets.get("unit_test_files") or []]


def exemptions(budgets: dict[str, Any]) -> dict[str, str]:
    """``{row id: reason}`` for every exempt row (release execution first)."""
    out = {row_id("gate", *entry.split("/", 1)): RELEASE_EXECUTION_REASON
           for entry in budgets.get("release_execution") or []}
    for item in budgets.get("exempt") or []:
        out[str(item["id"])] = str(item["reason"])
    return out


def exempt_list(budgets: dict[str, Any],
                seen_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """The board's ``performance.budget_exempt``: ``[{id, reason, matched}]``.

    ``matched`` says whether any row in today's read has that id, so an
    exemption that matches nothing (a stale or mistyped id) is visible.
    """
    seen = seen_ids or set()
    return [{"id": k, "reason": v, "matched": k in seen}
            for k, v in exemptions(budgets).items()]


# --- previous state ----------------------------------------------------------
def prev_states_of(prev_board: Any) -> dict[str, dict[str, Any]]:
    """``{row id: previous budget record}`` out of a previously published board.

    Read from every row the board carries with an ``id`` and a ``budget``
    (gates, script rows, unit tests, imports) and from ``over_budget`` itself.
    Anything unexpected degrades to no previous state: a publish gap costs the
    hysteresis for a day (band rows start ``within``), never a render.
    """
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(prev_board, dict):
        return out
    perf = prev_board.get("performance")
    if not isinstance(perf, dict):
        return out
    rows: list[Any] = list(perf.get("gates") or [])
    scripts = perf.get("scripts")
    if isinstance(scripts, dict):
        rows += list(scripts.get("rows") or [])
    unit = perf.get("unit")
    if isinstance(unit, dict):
        rows += list(unit.get("tests") or []) + list(unit.get("imports") or [])
    for row in rows:
        if (isinstance(row, dict) and row.get("id")
                and isinstance(row.get("budget"), dict)):
            out[str(row["id"])] = dict(row["budget"])
    for item in perf.get("over_budget") or []:
        if isinstance(item, dict) and item.get("id"):
            out[str(item["id"])] = {
                "state": OVER, "since": item.get("since"),
                "absent_reads": item.get("absent_reads") or 0,
                "budget_s": item.get("budget_s"),
                "last_measured_at": item.get("last_measured_at"),
            }
    return out


def prev_over_items(prev_board: Any) -> list[dict[str, Any]]:
    """The previous board's ``performance.over_budget`` items, whole."""
    perf = prev_board.get("performance") if isinstance(prev_board, dict) else None
    items = perf.get("over_budget") if isinstance(perf, dict) else None
    return [dict(i) for i in (items or []) if isinstance(i, dict) and i.get("id")]


def carry_absent(
    prev_board: Any, kind: str, present_ids: set[str], budgets: dict[str, Any],
) -> list[dict[str, Any]]:
    """Over-budget items of ``kind`` that have NO row in today's read.

    Each previous ``over_budget`` item of this kind whose id is absent today is
    carried with ``carried: true`` and ``absent_reads`` incremented, for at most
    ``budgets["absent_reads"]`` consecutive reads; after that it leaves. An
    exempt id, or a kind with no budget, is never carried.
    """
    return carry_items(prev_over_items(prev_board), kind, present_ids, budgets)


def carry_items(
    items: list[dict[str, Any]], kind: str, present_ids: set[str],
    budgets: dict[str, Any],
) -> list[dict[str, Any]]:
    """``carry_absent`` over an explicit list of previous ``over_budget`` items.

    Also used by the dashboard when a kind's whole producer rollup is missing
    today (``present_ids`` empty): every previous item of that kind is carried.
    """
    if _as_float(budgets.get(KIND_KEYS.get(kind, ""))) is None:
        return []
    limit = int(budgets.get("absent_reads") or 0)
    exempt = exemptions(budgets)
    out = []
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        rid = str(item["id"])
        if item.get("kind") != kind or rid in present_ids or rid in exempt:
            continue
        k = int(item.get("absent_reads") or 0) + 1
        if k > limit:
            continue
        out.append({**item, "carried": True, "absent_reads": k,
                    "last_measured_at": item.get("last_measured_at")})
    return out


# --- assessment --------------------------------------------------------------
def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def median(values: list[Any]) -> float | None:
    nums = [v for v in (_as_float(x) for x in values) if v is not None and v > 0]
    return statistics.median(nums) if nums else None


def assess(
    rid: str,
    kind: str,
    measured_s: Any,
    prev: Any,
    budgets: dict[str, Any],
    today: str = "",
    measured_at: str = "",
) -> dict[str, Any] | None:
    """The budget record of one row, or ``None`` when its kind has no budget.

    Pure. ``prev`` is the previous board's budget record for the same id (or
    ``None``). ``{state, budget_s, leave_s, measured_s, since[, reason]}``:

    * ``exempt`` — the id is a release-execution workflow or on the exempt list;
    * ``over_budget`` — ``measured_s > budget``;
    * in the band ``leave × budget <= measured_s <= budget`` the previous state
      holds (``within`` when there is none, or when it was judged against
      another limit);
    * no measurement today: a previously ``over_budget`` row stays over with
      ``carried: true`` for up to ``absent_reads`` consecutive reads, then
      leaves; any other row is ``within``;
    * ``within`` otherwise.

    ``since`` is carried forward while the state is unchanged, else ``today``.
    ``last_measured_at`` is ``measured_at`` (or ``today``) when measured, else
    the previous record's.
    """
    budget = budget_s(rid, kind, budgets)
    if budget is None:
        return None
    leave = round(budget * float(budgets.get("leave_factor") or 1.0), 3)
    measured = _as_float(measured_s)
    measured = round(measured, 3) if measured is not None else None
    record: dict[str, Any] = {"budget_s": budget, "leave_s": leave, "measured_s": measured}
    reason = exemptions(budgets).get(rid)
    if reason is not None:
        return {"state": EXEMPT, **record, "since": None, "reason": reason}

    prev = prev if isinstance(prev, dict) else {}
    prev_state = prev.get("state") if prev.get("state") in (OVER, WITHIN) else None
    if measured is None:
        k = int(prev.get("absent_reads") or 0) + 1
        if prev_state == OVER and k <= int(budgets.get("absent_reads") or 0):
            return {"state": OVER, **record, "since": prev.get("since") or today or None,
                    "carried": True, "absent_reads": k,
                    "last_measured_at": prev.get("last_measured_at")}
        return {"state": WITHIN, **record,
                "since": prev.get("since") if prev_state == WITHIN and prev.get("since") else (today or None),
                "last_measured_at": prev.get("last_measured_at")}
    record["last_measured_at"] = measured_at or today or None
    if leave <= measured <= budget:
        same_limit = prev.get("budget_s") in (None, budget)
        state = (prev_state if same_limit else None) or WITHIN
    elif measured > budget:
        state = OVER
    else:
        state = WITHIN
    since = prev.get("since") if (prev_state == state and prev.get("since")) else (today or None)
    return {"state": state, **record, "since": since}
