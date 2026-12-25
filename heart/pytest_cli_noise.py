"""heart/pytest_cli_noise.py — record a unit run's CLI noise (M7a).

A pytest plugin, loaded with ``-p pytest_cli_noise``. It records every Python
warning pytest itself records, and every WARNING-or-above log record from an
``auto*`` logger, and at session end writes ``test-results/cli_noise.json``
(schema ``cli_noise/1``) with one row per noise key and a count. That file
rides the existing ``unit-timings-<py>`` artifact of ``lib-tests.yml``.

Three properties make it safe to load into every library's required gate:

* STDLIB + PYTEST ONLY. The library CI does not install the Heart: it
  sparse-checks-out this file and ``cli_noise.py`` beside it, and puts that
  folder on PYTHONPATH, so this is a top-level module importing its sibling.
* IT NEVER CHANGES A TEST OUTCOME. Every hook body is wrapped; a plugin bug is
  written into the file as ``{"error": ...}`` and the run carries on with the
  exit status it would have had without the plugin.
* IT RESPECTS ``filterwarnings``. A warning a library ignores never reaches
  ``pytest_warning_recorded``, by pytest's own design, so it is never recorded.

Log records are taken by a handler on the root logger, not by parsing
``report.caplog``: that is formatted text whose layout each library may
override with ``log_format``. The handler is re-attached (idempotently, and
first) at the start of each test and of its setup, call and teardown phases,
because a library's ``logging.config.dictConfig`` clears root handlers, and
the stack's autouse ``set_config_path`` fixture runs one during setup. One
visible side effect: a test that counts ``logging.getLogger().handlers``
sees one more handler than it would without the plugin.

Under ``pytest-xdist`` only the controller writes the file. It already sees
every warning (xdist forwards them), but log records exist only in the worker
that emitted them, so each worker hands its log rows over in ``workeroutput``
and the controller folds them in.

Prints from passing tests are deliberately out of scope.
"""

from __future__ import annotations

import datetime
import functools
import json
import logging
import os
import sys
from pathlib import Path

import pytest

try:  # imported as heart.pytest_cli_noise (the Heart's own tests)
    from . import cli_noise
except ImportError:  # imported top-level beside cli_noise.py (library CI)
    try:
        import cli_noise
    except Exception as exc:  # pragma: no cover - exercised via the error row
        cli_noise = None
        _IMPORT_ERROR = "cli_noise import failed: %r" % (exc,)
    else:
        _IMPORT_ERROR = None
else:
    _IMPORT_ERROR = None

REPO_ENV = "CLI_NOISE_REPO"
OUT_ENV = "CLI_NOISE_OUT"
FILENAME = "cli_noise.json"
RAW_MAX = 500
_PLUGIN_NAME = "cli_noise_recorder"
_WORKER_KEY = "cli_noise"


MAX_ERRORS = 20


def _note(recorder, text):
    """Remember a plugin error: the first few verbatim, all of them counted."""
    try:
        recorder.n_errors += 1
        if len(recorder.errors) < MAX_ERRORS:
            recorder.errors.append(text)
    except Exception:  # noqa: BLE001
        pass


def _safe(method):
    """Run a hook body; any exception is remembered, never raised."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the whole point
            _note(self, "%s: %r" % (method.__name__, exc))
            return None

    return wrapper


class _LogHandler(logging.Handler):
    def __init__(self, recorder):
        super().__init__(level=logging.WARNING)
        self.recorder = recorder

    def emit(self, record):
        try:
            name = record.name or ""
            if not name.split(".", 1)[0].startswith("auto"):
                return
            self.recorder.add_log(record)
        except Exception as exc:  # noqa: BLE001
            _note(self.recorder, "log handler: %r" % (exc,))

    def handleError(self, record):  # never print a traceback into the run
        pass


class Recorder:
    def __init__(self, config):
        self.errors = [] if _IMPORT_ERROR is None else [_IMPORT_ERROR]
        self.n_errors = len(self.errors)
        self.records = {}
        self.nodeid = ""
        self.config = config
        self.repo = os.environ.get(REPO_ENV) or ""
        self.roots = []
        self.handler = _LogHandler(self)
        self._init(config)

    @_safe
    def _init(self, config):
        inv = str(config.invocation_params.dir)
        if not self.repo:
            self.repo = os.path.basename(str(config.rootpath)) or "unknown"
        roots = [str(config.rootpath), inv]
        roots += [os.path.abspath(p) for p in sys.path if p]
        seen = set()
        self.roots = [r for r in roots if not (r in seen or seen.add(r))]

    def _add(self, kind, warncls, module, msg, nodeid, path=None):
        raw = str(msg if msg is not None else "")
        key = cli_noise.noise_key(self.repo, warncls, module, raw)
        row = self.records.get(key)
        if row is not None:
            row["count"] += 1
            return
        row = {
            "key": key,
            "kind": kind,
            "repo": self.repo,
            "warncls": warncls,
            "module": module,
            "msg": cli_noise.normalise(raw),
            "raw_example": raw.strip()[:RAW_MAX],
            "count": 1,
            "first_nodeid": nodeid or "<session>",
            "origin": cli_noise.origin(module),
        }
        if path is not None:
            row["path"] = path
        self.records[key] = row

    def add_log(self, record):
        level = record.levelname or "WARNING"
        self._add("log", "log." + level, record.name or cli_noise.SCRIPT,
                  record.getMessage(), self.nodeid)

    # ---- hooks -----------------------------------------------------------

    @_safe
    def pytest_warning_recorded(self, warning_message, when, nodeid, location):
        category = getattr(warning_message, "category", None)
        warncls = getattr(category, "__name__", None) or "Warning"
        filename = getattr(warning_message, "filename", "") or ""
        module = cli_noise.module_of(filename, self.roots)
        path = None
        if module == cli_noise.SCRIPT:
            path = "%s:%s" % (filename, getattr(warning_message, "lineno", ""))
        self._add("warning", warncls, module,
                  getattr(warning_message, "message", ""), nodeid, path)

    @_safe
    def pytest_sessionstart(self, session):
        self._attach()

    @_safe
    def pytest_runtest_logstart(self, nodeid, location):
        self.nodeid = nodeid
        self._attach()

    # A fixture's dictConfig in setup (or a test's in call) clears the root
    # handlers; re-attach before every phase, ahead of the test's own code.
    @pytest.hookimpl(tryfirst=True)
    @_safe
    def pytest_runtest_setup(self, item):
        self._attach()

    @pytest.hookimpl(tryfirst=True)
    @_safe
    def pytest_runtest_call(self, item):
        self._attach()

    @pytest.hookimpl(tryfirst=True)
    @_safe
    def pytest_runtest_teardown(self, item, nextitem):
        self._attach()

    @_safe
    def pytest_runtest_logfinish(self, nodeid, location):
        self.nodeid = ""

    def _attach(self):
        root = logging.getLogger()
        if self.handler not in root.handlers:
            root.addHandler(self.handler)

    @_safe
    def pytest_unconfigure(self, config):
        logging.getLogger().removeHandler(self.handler)

    @_safe
    def pytest_sessionfinish(self, session, exitstatus):
        output = getattr(self.config, "workeroutput", None)
        if output is None:
            self.write()
            return
        # An xdist worker: hand over the log rows, write nothing.
        output[_WORKER_KEY] = json.dumps({
            "records": [r for r in self.records.copy().values()
                        if r["kind"] == "log"],
            "errors": self.errors,
            "n_errors": self.n_errors,
        })

    # optionalhook: the hook exists only when xdist is installed.
    @pytest.hookimpl(optionalhook=True)
    @_safe
    def pytest_testnodedown(self, node, error):
        raw = (getattr(node, "workeroutput", None) or {}).get(_WORKER_KEY)
        if raw is None:  # the worker crashed before its session finished
            _note(self, "no noise rows from an xdist worker: %r" % (error,))
            return
        handed = json.loads(raw)
        for row in handed["records"]:
            mine = self.records.get(row["key"])
            if mine is None:
                self.records[row["key"]] = row
            else:
                mine["count"] += row["count"]
        self.errors = (self.errors + handed["errors"])[:MAX_ERRORS]
        self.n_errors += handed["n_errors"]

    def payload(self):
        out = {
            "schema": getattr(cli_noise, "SCHEMA", "cli_noise/1"),
            "repo": self.repo,
            "python": "%d.%d" % sys.version_info[:2],
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            # copy() first: a background thread's log record landing
            # mid-sort must not abort the payload and drop every row.
            "records": sorted(self.records.copy().values(),
                              key=lambda r: r["key"]),
        }
        if self.errors:
            out["error"] = self.errors[0]
            out["errors"] = self.n_errors
        return out

    def write(self):
        target = os.environ.get(OUT_ENV)
        base = Path(str(self.config.invocation_params.dir))
        out_dir = Path(target) if target else base / "test-results"
        if not out_dir.is_absolute():
            out_dir = base / out_dir
        try:
            payload = self.payload()
        except Exception as exc:  # noqa: BLE001
            payload = {"schema": "cli_noise/1", "error": "payload: %r" % (exc,)}
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / FILENAME).write_text(
            json.dumps(payload, sort_keys=True, indent=1) + "\n",
            encoding="utf-8")


def pytest_configure(config):
    try:
        if config.pluginmanager.has_plugin(_PLUGIN_NAME):
            return
        config.pluginmanager.register(Recorder(config), _PLUGIN_NAME)
    except Exception:  # noqa: BLE001 - never break the run over the plugin
        pass
