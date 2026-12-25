"""tests/test_pytest_cli_noise.py — the CLI-noise pytest plugin (M7a, #385).

`lib-tests.yml@main` loads this plugin into every library's required gate at
once, so the tests pin what makes that safe: a warning is recorded, an ignored
one is not, only `auto*` WARNING+ log records are, a broken hook never changes
the outcome, and the module imports with nothing but stdlib and pytest.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from heart import cli_noise

pytest_plugins = ["pytester"]

HEART = Path(__file__).resolve().parent.parent / "heart"
PLUGIN = "heart.pytest_cli_noise"

SUITE = """
import logging
import warnings

def test_warns():
    warnings.warn("thing 1.2.3 at 0x7fff is deprecated", DeprecationWarning)
    warnings.warn("thing 1.2.4 at 0x7ffe is deprecated", DeprecationWarning)

def test_logs():
    logging.getLogger("autofit.non_linear").warning("search %s slow", 3)
    logging.getLogger("autofit.non_linear").info("not noise")
    logging.getLogger("matplotlib.font_manager").warning("third party")

def test_fails():
    assert 0
"""


def _noise(pytester):
    return json.loads((pytester.path / "test-results" / "cli_noise.json").read_text())


def _run(pytester, *args):
    return pytester.runpytest_inprocess("-p", "no:cacheprovider", *args)


def test_a_warning_and_an_auto_log_record_are_recorded(pytester, monkeypatch):
    monkeypatch.setenv("CLI_NOISE_REPO", "LibRepo")
    pytester.makepyfile(test_suite=SUITE)
    result = _run(pytester, "-p", PLUGIN)
    result.assert_outcomes(passed=2, failed=1, warnings=2)
    data = _noise(pytester)
    assert data["schema"] == "cli_noise/1"
    assert data["python"] == "%d.%d" % sys.version_info[:2]
    assert data["at"] and "error" not in data
    rows = {r["kind"]: r for r in data["records"]}
    assert len(data["records"]) == 2

    warning = rows["warning"]
    # The same warning naming two versions and two addresses: one row, two hits.
    assert warning["count"] == 2
    assert warning["key"] == ("noise:LibRepo:DeprecationWarning:test_suite:"
                              "thing <v> at <addr> is deprecated")
    assert warning["raw_example"] == "thing 1.2.3 at 0x7fff is deprecated"
    assert warning["first_nodeid"] == "test_suite.py::test_warns"
    assert warning["origin"] == "third_party"
    assert set(warning) >= {"key", "repo", "warncls", "module", "msg",
                            "raw_example", "count", "first_nodeid", "origin"}

    log = rows["log"]
    assert log["key"] == "noise:LibRepo:log.WARNING:autofit.non_linear:search <n> slow"
    assert log["origin"] == "first_party"
    assert log["first_nodeid"] == "test_suite.py::test_logs"
    assert log["count"] == 1


def test_xdist_workers_hand_their_rows_to_one_file(pytester, monkeypatch):
    """The same suite, serial and on two workers, records the same rows. Two
    files under `--dist loadfile` put the same log row in both workers."""
    pytest.importorskip("xdist")
    monkeypatch.setenv("CLI_NOISE_REPO", "LibRepo")
    monkeypatch.setenv("PYTHONPATH", str(HEART.parent))
    pytester.makepyfile(test_one=SUITE, test_two=SUITE)

    def rows(*args):
        result = pytester.runpytest_subprocess(
            "-p", "no:cacheprovider", "-p", PLUGIN, *args)
        result.assert_outcomes(passed=4, failed=2, warnings=4)
        data = _noise(pytester)
        assert "error" not in data
        return {r["key"]: (r["kind"], r["count"], r["origin"]) for r in data["records"]}

    serial = rows()
    assert sorted(v[:2] for v in serial.values()) == [
        ("log", 2), ("warning", 2), ("warning", 2)]
    assert rows("-n", "2", "--dist", "loadfile") == serial


def test_an_ignored_warning_is_never_recorded(pytester):
    pytester.makeini("""
        [pytest]
        filterwarnings =
            ignore::UserWarning
    """)
    pytester.makepyfile(test_ignored="""
        import warnings

        def test_it():
            warnings.warn("ignored by the library", UserWarning)
            warnings.warn("kept", FutureWarning)
    """)
    _run(pytester, "-p", PLUGIN).assert_outcomes(passed=1, warnings=1)
    rows = _noise(pytester)["records"]
    assert [r["warncls"] for r in rows] == ["FutureWarning"]


def test_a_dictconfig_in_setup_does_not_lose_the_call_phase_records(pytester):
    """The stack's autouse set_config_path -> conf.instance.push runs a
    dictConfig during setup, which clears the root handlers."""
    pytester.makepyfile(test_dictconfig="""
        import logging
        import logging.config
        import pytest

        @pytest.fixture(autouse=True)
        def reconfigure_logging():
            logging.config.dictConfig({
                "version": 1,
                "disable_existing_loggers": False,
                "root": {"level": "WARNING", "handlers": []},
            })

        def test_it():
            logging.getLogger("autofit.search").warning("after dictConfig")
    """)
    _run(pytester, "-p", PLUGIN).assert_outcomes(passed=1)
    rows = _noise(pytester)["records"]
    assert [r["msg"] for r in rows] == ["after dictConfig"]
    assert rows[0]["first_nodeid"] == "test_dictconfig.py::test_it"


def test_a_record_landing_mid_payload_cannot_drop_the_rows(tmp_path):
    """A background thread's log record mutates the dict while the payload
    is sorted; the payload works from a copy."""
    from types import SimpleNamespace

    from heart import pytest_cli_noise

    config = SimpleNamespace(rootpath=tmp_path,
                             invocation_params=SimpleNamespace(dir=tmp_path))
    recorder = pytest_cli_noise.Recorder(config)
    recorder._add("warning", "UserWarning", "autofit.x", "one", "t::a")

    class Racing(dict):
        def values(self):  # what iterating the live dict raises mid-race
            raise RuntimeError("dictionary changed size during iteration")

    recorder.records = Racing(recorder.records)
    payload = recorder.payload()
    assert [r["msg"] for r in payload["records"]] == ["one"]


def test_the_outcome_and_exit_code_match_a_plain_run(pytester):
    pytester.makepyfile(test_suite=SUITE)
    plain = _run(pytester)
    noisy = _run(pytester, "-p", PLUGIN)
    assert plain.ret == noisy.ret == pytest.ExitCode.TESTS_FAILED
    assert plain.parseoutcomes() == noisy.parseoutcomes()


def test_a_crashing_hook_leaves_the_outcome_unchanged(pytester, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("plugin bug")

    monkeypatch.setattr(cli_noise, "noise_key", boom)
    pytester.makepyfile(test_suite=SUITE)
    result = _run(pytester, "-p", PLUGIN)
    result.assert_outcomes(passed=2, failed=1, warnings=2)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    data = _noise(pytester)
    assert "plugin bug" in data["error"]
    assert data["errors"] >= 3  # two warnings and one log record
    assert data["records"] == []


def test_an_unwritable_output_leaves_the_outcome_unchanged(pytester, monkeypatch):
    blocker = pytester.path / "not_a_dir"
    blocker.write_text("x")
    monkeypatch.setenv("CLI_NOISE_OUT", str(blocker))
    pytester.makepyfile(test_ok="def test_ok():\n    pass\n")
    result = _run(pytester, "-p", PLUGIN)
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.OK


def test_a_green_run_stays_green_and_still_writes_the_file(pytester):
    pytester.makepyfile(test_ok="def test_ok():\n    pass\n")
    result = _run(pytester, "-p", PLUGIN)
    assert result.ret == pytest.ExitCode.OK
    data = _noise(pytester)
    assert data["records"] == [] and "error" not in data


def test_it_loads_as_a_top_level_module_beside_cli_noise(pytester, monkeypatch):
    """The library CI's shape: the two files on PYTHONPATH, `-p pytest_cli_noise`,
    no Heart install."""
    monkeypatch.setenv("PYTHONPATH", str(HEART))
    monkeypatch.setenv("CLI_NOISE_REPO", "Lib")
    pytester.makepyfile(test_suite=SUITE)
    result = pytester.runpytest_subprocess("-p", "pytest_cli_noise",
                                           "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, failed=1, warnings=2)
    data = _noise(pytester)
    assert "error" not in data
    assert {r["kind"] for r in data["records"]} == {"warning", "log"}
    assert all(r["repo"] == "Lib" for r in data["records"])


def test_the_two_files_import_with_nothing_but_the_stdlib(tmp_path):
    for name in ("cli_noise.py", "pytest_cli_noise.py"):
        (tmp_path / name).write_text((HEART / name).read_text())
    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import pytest_cli_noise\n"
        "assert pytest_cli_noise.cli_noise.__name__ == 'cli_noise'\n"
        "assert pytest_cli_noise._IMPORT_ERROR is None\n"
        "assert 'heart' not in sys.modules and 'yaml' not in sys.modules\n"
        "print('ok')\n" % str(tmp_path)
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path,
                          env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"

    tree = ast.parse((HEART / "pytest_cli_noise.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name in sys.stdlib_module_names or name in (
                "__future__", "cli_noise", "pytest"), name
