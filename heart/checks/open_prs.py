"""heart/checks/open_prs.py — open PR count and age for one repo.

``open_prs.sh`` reads ``GET /repos/{owner}/{repo}/pulls?state=open`` with
``gh api --paginate`` and pipes the pages here. This module writes
``<name>.open_prs.json`` and prints the coloured summary line.

A *failed read* is not *no open PRs*. When the read fails, or what came back is
not a list of pull requests, the sidecar carries ``status="unavailable"``, a
non-empty ``error`` and a null ``open_count``/``max_age_days``: the shape
``ci_status`` uses for a CI query it could not make. It never carries 0.

Sidecar schema::

    {
      "name": "...", "group": "...",
      "open_count": 2,          # null when unavailable
      "max_age_days": 9,        # null when unavailable
      "error": "",              # non-empty => the read itself failed
      "prs": [{"number", "title", "author": {"login"}, "createdAt", "updatedAt"}],
      "ts": "..."
    }
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

HEART_HOME = Path(__file__).resolve().parents[2]

#: Age (days) of the oldest open PR at which the summary line changes colour.
WARN_DAYS, FAIL_DAYS = 7, 30


def parse_pages(text: str) -> tuple[list[dict[str, Any]], str]:
    """Every pull request in ``gh api --paginate`` output, or why there is none.

    ``gh`` prints one JSON array per page, one after the other (newer releases
    join them). Returns ``(pulls, "")`` or ``([], reason)``: empty output is a
    failed read, because a repo with no open PRs answers ``[]``.
    """
    decoder = json.JSONDecoder()
    pulls: list[dict[str, Any]] = []
    text = text.strip()
    if not text:
        return [], "pulls payload was empty"
    while text:
        try:
            page, end = decoder.raw_decode(text)
        except ValueError:
            return [], "pulls payload was not valid JSON"
        if not isinstance(page, list) or not all(isinstance(p, dict) for p in page):
            return [], "pulls payload was not a list of pull requests"
        pulls.extend(page)
        text = text[end:].lstrip()
    return pulls, ""


def _normalize(pull: dict[str, Any]) -> dict[str, Any]:
    """A REST pull in the shape the sidecar has always carried."""
    return {
        "number": pull.get("number"),
        "title": pull.get("title") or "",
        "author": {"login": (pull.get("user") or {}).get("login") or ""},
        "createdAt": pull.get("created_at") or "",
        "updatedAt": pull.get("updated_at") or "",
    }


def _age_days(created: str, now: datetime.datetime) -> int:
    try:
        opened = datetime.datetime.fromisoformat(created.replace("Z", "+00:00"))
        return (now - opened).days
    except (TypeError, ValueError):
        return 0


def build_sidecar(name: str, group: str, payload: str, ts: str, error: str = "",
                  now: datetime.datetime | None = None) -> dict[str, Any]:
    """One repo's sidecar. ``error`` is why the read failed, if it did."""
    pulls: list[dict[str, Any]] = []
    error = error.strip()
    if not error:
        pulls, error = parse_pages(payload)
    if error:
        return {"name": name, "group": group, "status": "unavailable", "error": error,
                "open_count": None, "max_age_days": None, "prs": [], "ts": ts}
    now = now or datetime.datetime.now(datetime.timezone.utc)
    prs = [_normalize(p) for p in pulls]
    return {"name": name, "group": group, "error": "", "open_count": len(prs),
            "max_age_days": max((_age_days(p["createdAt"], now) for p in prs), default=0),
            "prs": prs, "ts": ts}


def summary_line(sidecar: dict[str, Any]) -> str:
    """Coloured one-line summary for the daemon log."""
    from heart.heart_color import (
        c_fail, c_info, c_meta, c_ok, c_warn,
        glyph_fail, glyph_info, glyph_ok, glyph_warn,
    )

    name = c_info(sidecar.get("name", "?"))
    if sidecar.get("error"):
        return f"{glyph_warn()} {name} {c_warn('PRs UNAVAILABLE')} {c_meta(sidecar['error'])}"
    count, age = sidecar["open_count"], sidecar["max_age_days"]
    if not count:
        return f"{glyph_ok()} {name} {c_ok('0 open')}"
    glyph, colour = ((glyph_fail, c_fail) if age >= FAIL_DAYS else
                     (glyph_warn, c_warn) if age >= WARN_DAYS else (glyph_info, c_info))
    return f"{glyph()} {name} {colour(f'{count} open')} {c_meta(f'(oldest {age}d)')}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heart.checks.open_prs")
    ap.add_argument("--name", required=True)
    ap.add_argument("--group", required=True)
    ap.add_argument("--ts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--fetch-error", default="",
                    help="why the read failed; recorded instead of a count")
    ns = ap.parse_args(argv)

    sidecar = build_sidecar(ns.name, ns.group, sys.stdin.read(), ns.ts, ns.fetch_error)
    sys.path.insert(0, str(HEART_HOME))
    from heart import state

    state.atomic_write_json(Path(ns.out), sidecar)
    print(summary_line(sidecar))
    return 0


if __name__ == "__main__":
    sys.exit(main())
