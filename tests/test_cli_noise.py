"""tests/test_cli_noise.py — the CLI-noise normaliser and key (M7a, #385).

The key is what the board counts by, so it must survive a stack bump: the same
warning naming two different versions, addresses or paths is ONE key.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from heart import cli_noise
from heart.cli_noise import module_of, noise_key, normalise, origin

HEART = Path(__file__).resolve().parent.parent / "heart"

JAX_0430 = ("jax.tree_map is deprecated: use jax.tree.map (jax v0.4.25 or "
            "newer) instead. Removed in JAX 0.4.30.")
JAX_051 = ("jax.tree_map is deprecated: use jax.tree.map (jax v0.4.26 or "
           "newer) instead. Removed in JAX 0.5.1.")


def test_the_same_jax_warning_across_two_versions_is_one_key():
    a = noise_key("LibRepo", "DeprecationWarning", "jax._src.deprecations",
                  JAX_0430)
    b = noise_key("LibRepo", "DeprecationWarning", "jax._src.deprecations",
                  JAX_051)
    assert a == b
    assert a == ("noise:LibRepo:DeprecationWarning:jax._src.deprecations:"
                 "jax.tree_map is deprecated: use jax.tree.map (jax <v> or "
                 "newer) instead. Removed in JAX <v>.")


def test_addresses_and_paths_do_not_split_keys():
    one = "<Grid object at 0x7f3a2b1c90d0> read /home/runner/work/a/b/config/general.yaml"
    two = "<Grid object at 0x55d1e0aa> read /tmp/pytest-of-x/pytest-3/config/general.yaml"
    assert normalise(one) == normalise(two) == "<Grid object at <addr>> read general.yaml"


def test_two_autofit_identifiers_are_one_key():
    """autofit names every search by a 32-hex identifier; one key per message,
    not one per search (library proof: ~100 keys of count 1 before)."""
    a = noise_key("R", "log.WARNING", "autofit.results.enrich",
                  "fn returned a float for e97671c16b0b1070fb51af9d229d69cd")
    b = noise_key("R", "log.WARNING", "autofit.results.enrich",
                  "fn returned a float for 0a07dba1c2d3e4f5a6b7c8d9e0f1a2b3")
    assert a == b == "noise:R:log.WARNING:autofit.results.enrich:fn returned a float for <hash>"


@pytest.mark.parametrize("raw, want", [
    ("load e97671c16b0b1070fb51af9d229d69cd", "load <hash>"),
    # A digit-led hash is not a number followed by letters.
    ("load 0a07dba1c2d3e4f5a6b7c8d9e0f1a2b3", "load <hash>"),
    ("id F2C1E3A0-1B7D-4C2E-9F00-123456789ABC ok", "id <hash> ok"),
    ("samples_e97671c16b0b1070fb51af9d229d69cd.json", "samples_<hash>.json"),
    # A path whose basename is a hash is still <hash>.
    ("see /out/run/e97671c16b0b1070fb51af9d229d69cd", "see <hash>"),
    ("moved to failed_20261129T225004Z now", "moved to failed_<ts> now"),
    ("at 2026-11-29T22:50:04.12+00:00", "at <ts>"),
    # Words made only of a-f letters, and long plain numbers, are not hashes.
    ("deadbeefcafe decade accessed 12345678", "deadbeefcafe decade accessed <n>"),
    ("first line\nsecond line", "first line"),
    ("took 3.5s over 12 steps", "took <n>s over <n> steps"),
    ("numpy 1.26.4rc1 and v2.0", "numpy <v> and <v>"),
    # Identifiers carrying digits are not numbers; prose slashes are not paths.
    ("float32 vs x64 and/or 1/2", "float32 vs x64 and/or <n>/<n>"),
    ("got '%s' here" % ("x" * 41), "got <str> here"),
    ("got 'short value' here", "got 'short value' here"),
    ("  lots   of\tspace  ", "lots of space"),
    (None, ""),
])
def test_normalise_goldens(raw, want):
    assert normalise(raw) == want


# M7c nits (the M7a review): a setuptools-scm local/dev version is ONE <v>,
# and every exponent shape is ONE <n>.
@pytest.mark.parametrize("raw, want", [
    ("autofit 0.1.dev123+gabc1234d loaded", "autofit <v> loaded"),
    ("pkg 0.1.dev124+gdef5678a.d20261130 ok", "pkg <v> ok"),
    ("pkg 2026.6.1.1.dev100 here", "pkg <v> here"),
    ("torch 2.1.0+cu118 and 1.2+cu118", "torch <v> and <v>"),
    # A `+word` with no digit is not a local version (review nit): stable anyway.
    ("built 1.0.0+local.7 and 1.2+cpu", "built <v>+local.7 and <n>+cpu"),
    ("got 1.0+inf, 1.0+nan and 0.5+1j", "got <n>+inf, <n>+nan and <n>+<n>j"),
    ("used 1.5b of memory", "used <n>b of memory"),
    ("release 1.2rc1 out", "release <v> out"),
    ("tol 1.2e-05", "tol <n>"),
    ("tol 3e10", "tol <n>"),
    ("lr=1E+3 then 2.5e-3", "lr=<n> then <n>"),
])
def test_normalise_m7c_goldens(raw, want):
    assert normalise(raw) == want


def test_local_versions_and_exponents_do_not_split_keys():
    a = noise_key("R", "UserWarning", "m", "pkg 0.1.dev123+gabc1234d tol 1.2e-05")
    b = noise_key("R", "UserWarning", "m", "pkg 0.1.dev124+gdef5678a tol 3e10")
    assert a == b == "noise:R:UserWarning:m:pkg <v> tol <n>"


def test_inf_nan_and_complex_values_are_not_one_version_key():
    keys = {noise_key("R", "RuntimeWarning", "m", f"value {v} seen")
            for v in ("1.0+inf", "1.0+nan", "0.5+1j")}
    assert len(keys) == 3


def test_long_messages_are_cut_at_a_word():
    text = normalise(" ".join(["abcdefghi"] * 30))
    assert len(text) <= cli_noise.MAX_MSG
    assert text.endswith("abcdefghi") and "  " not in text


@pytest.mark.parametrize("filename, roots, want", [
    ("/opt/venv/lib/python3.12/site-packages/jax/_src/deprecations.py", (),
     "jax._src.deprecations"),
    ("/usr/lib/python3/dist-packages/numpy/__init__.py", (), "numpy"),
    ("/usr/lib/python3.12/warnings.py", (), "warnings"),
    ("/w/Repo/Repo/autoconf/conf.py", ("/w/Repo/Repo",), "autoconf.conf"),
    ("/w/Repo/Repo/test_autoconf/test_conf.py", ("/w/Repo/Repo",),
     "test_autoconf.test_conf"),
    # No root given: everything before the first PyAuto package goes.
    ("/w/Repo/Repo/autofit/non_linear/search.py", (),
     "autofit.non_linear.search"),
    # The longest root wins.
    ("/w/a/b/pkg/mod.py", ("/w/a", "/w/a/b"), "pkg.mod"),
    # A one-segment root would swallow everything; it is ignored.
    ("/tmp/pkg/mod.py", ("/tmp",), "<script>"),
    ("/home/u/ws/scripts/my-script.py", (), "<script>"),
    # Not a path at all: not a file, so not a script either.
    ("", (), "<unknown>"),
    ("sys", (), "<unknown>"),
    ("relative/mod.py", (), "<unknown>"),
    ("<frozen importlib._bootstrap>", (), "<frozen>"),
    ("<string>", (), "<string>"),
])
def test_module_of(filename, roots, want):
    assert module_of(filename, roots) == want


@pytest.mark.parametrize("module, want", [
    ("autoconf.conf", "first_party"),
    ("autolens.lens.tracer", "first_party"),
    ("test_autofit.test_x", "first_party"),
    ("<script>", "first_party"),
    ("<frozen>", "third_party"),
    ("<string>", "third_party"),
    ("<unknown>", "third_party"),
    ("jax._src.deprecations", "third_party"),
    ("autograd.numpy", "third_party"),
    ("numpy", "third_party"),
])
def test_origin(module, want):
    assert origin(module) == want


def test_the_key_names_repo_class_module_and_message():
    assert noise_key("R", "UserWarning", "autofit.x", "hi 3") == \
        "noise:R:UserWarning:autofit.x:hi <n>"
    assert noise_key("", "", "", "m").startswith("noise:unknown:Warning:<script>:")


def test_the_module_is_stdlib_only_and_imports_nothing_from_heart():
    """The library CI does not install the Heart: this file is fetched alone."""
    tree = ast.parse((HEART / "cli_noise.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name == "__future__" or name in sys.stdlib_module_names, name
