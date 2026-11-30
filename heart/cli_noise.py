"""heart/cli_noise.py — the normaliser and key for CLI-noise records (M7a).

One warning, one key, across stack versions. The library unit runs record every
Python warning, and every WARNING-or-above log record from a PyAuto logger,
into ``test-results/cli_noise.json`` (``pytest_cli_noise.py`` writes it). This
module turns one raw record into the stable key the board counts by::

    noise:<repo>:<warncls>:<module>:<normalised msg>

The same jax DeprecationWarning naming 0.4.30 on one run and 0.5.1 on the next
must be ONE key, or every dependency bump looks like a new noise source and the
fixed one never looks fixed. So the message is normalised: first line only,
absolute paths to their basename, hex addresses to ``<addr>``, hex
identifiers and UUIDs (autofit's 32-hex search identifiers among them) to
``<hash>``, compact and ISO timestamps to ``<ts>``, versions (local and dev
suffixes included) to ``<v>`` and other numbers (exponents included) to ``<n>``, long quoted values to ``<str>``,
whitespace collapsed, and the result cut at a word near 120 characters.

STDLIB ONLY, and import-free of the rest of ``heart``: the library CI does not
install the Heart, it sparse-checks-out this file and ``pytest_cli_noise.py``
and puts their folder on PYTHONPATH. Not ``noise.py``: ``heart/noise.py`` is
the git-porcelain classifier, a different thing.
"""

from __future__ import annotations

import re

SCHEMA = "cli_noise/1"

# The PyAuto import packages (framework identity, not instance facts). A
# module whose top-level package is one of these, a PyAuto test package
# (``test_auto*``) or a workspace script is first party; anything else is
# third party.
FIRST_PARTY_PACKAGES = frozenset({
    "autoconf", "autonerves", "autofit", "autoarray", "autogalaxy",
    "autolens", "autocti", "autoreduce", "autohands",
})

SCRIPT = "<script>"
UNKNOWN = "<unknown>"
_DRIVE_RE = re.compile(r"^[A-Za-z]:/")
_BRACKETED_RE = re.compile(r"^<([^\s<>]+)[^<>]*>$")
MAX_MSG = 120
_LONG_QUOTE = 40

_SITE_RE = re.compile(r"^.*/(?:site|dist)-packages/")
_STDLIB_RE = re.compile(r"^.*/lib/python\d+(?:\.\d+)?/")
# An absolute path (POSIX, or a Windows drive) of at least two segments, not
# glued to a preceding word ("and/or", "1/2" stay as they are).
_PATH_RE = re.compile(
    r"(?<![\w.])(?:[A-Za-z]:)?[/\\](?:[^\s'\"():,;\[\]{}<>/\\]+[/\\])+"
    r"([^\s'\"():,;\[\]{}<>/\\]+)"
)
_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
# A hex identifier: 8+ hex characters with at least one letter AND one digit
# (so an English word made of a-f letters is left alone), optionally followed
# by dash groups (a UUID). Bounded by non-alphanumerics, not \b, so
# ``samples_<hash>`` still matches across the underscore.
_HASH_RE = re.compile(
    r"(?<![0-9A-Za-z])(?=[0-9a-f-]*[a-f])(?=[0-9a-f-]*[0-9])"
    r"[0-9a-f]{8,}(?:-[0-9a-f]{4,})*(?![0-9A-Za-z])",
    re.IGNORECASE,
)
# A timestamp: compact (20261129T225004Z) or ISO (2026-11-29T22:50:04.1+00:00).
_TS_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\d{8}T\d{6}(?:\.\d+)?Z?"
    r"|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"(?![0-9A-Za-z])"
)
# A version: v-prefixed (v1.2), three-plus dotted parts (0.4.30, 1.26.4rc1),
# or two parts that carry a NUMBERED pre/dev/post segment (0.1.dev123, 1.2rc1)
# or a local suffix. Any pre/dev/post segments (with or without a dot) and a
# PEP 440 local suffix are part of the version: a setuptools-scm build names a
# new commit on every run, and ``0.1.dev123+gabc1234d`` must be the same
# ``<v>`` as the next one.
#
# A local suffix is accepted only when it looks like one: its first segment is
# a hash (``<hash>``, already replaced), a ``g<hex>`` commit, a ``d<date>``, or
# letters followed by a digit (``cu118``); later segments may also be plain
# digits. So ``1.0+inf``, ``1.0+nan``, ``0.5+1j`` and ``1.2+cpu`` stay numbers
# (``<n>+cpu`` is just as version-stable), and ``1.5b of memory`` is not a beta.
_PRE = r"\.?(?:a|b|rc|dev|post)\d*"
_PRE_NUMBERED = r"\.?(?:a|b|rc|dev|post)\d+"
_LOCAL_SEG = r"(?:<hash>|g[0-9a-f]{7,}|d\d{8}|[A-Za-z]+\d[0-9A-Za-z]*)"
_LOCAL = (r"\+" + _LOCAL_SEG + r"(?:\.(?:" + _LOCAL_SEG + r"|\d+))*"
          r"(?![0-9A-Za-z])")
_VERSION_RE = re.compile(
    r"(?<![\w.])(?:v\d+(?:\.\d+)+|\d+(?:\.\d+){2,}"
    r"|\d+\.\d+(?=" + _PRE_NUMBERED + r"(?![A-Za-z])|" + _LOCAL + r"))"
    r"(?:" + _PRE + r")*(?:" + _LOCAL + r")?(?![\w>])(?!\.\d)"
)
# A number, with an optional exponent, so ``1.2e-05``, ``3e10`` and ``1e-3``
# are all one ``<n>`` (not ``<n>e-<n>`` against ``<n>e10``).
_NUMBER_RE = re.compile(r"(?<![\w.<])\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?!\d)")
_QUOTED_RE = re.compile(
    r"'[^'\n]{%d,}'|\"[^\"\n]{%d,}\"" % (_LONG_QUOTE + 1, _LONG_QUOTE + 1)
)
_WS_RE = re.compile(r"\s+")


def normalise(msg) -> str:
    """The version-stable form of one warning or log message."""
    text = str(msg if msg is not None else "")
    lines = text.strip().splitlines()
    text = lines[0] if lines else ""
    text = _PATH_RE.sub(lambda m: m.group(1), text)
    text = _ADDR_RE.sub("<addr>", text)
    text = _TS_RE.sub("<ts>", text)
    text = _HASH_RE.sub("<hash>", text)
    text = _VERSION_RE.sub("<v>", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _QUOTED_RE.sub("<str>", text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > MAX_MSG:
        cut = text[:MAX_MSG]
        head, sep, _ = cut.rpartition(" ")
        text = head if sep and head else cut
    return text


def _dotted(rel: str) -> str:
    rel = rel.strip("/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    parts = [p for p in rel.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or any(not p.isidentifier() for p in parts):
        return ""
    return ".".join(parts)


def module_of(filename, roots=()) -> str:
    """The dotted module a source file is, or ``<script>``.

    Strips a ``site-packages/`` (or ``dist-packages/``, or stdlib
    ``lib/pythonX.Y/``) prefix, else the longest of ``roots`` (the checkout
    root and the import roots) the file sits under, else everything before
    the first PyAuto package directory. A file outside any package is a
    ``<script>``; the caller keeps its path as evidence.

    A filename that is not an absolute path is not a file at all
    (``<frozen importlib._bootstrap>``, ``<string>``, ``sys``): it becomes
    its bracketed name's first word (``<frozen>``, ``<string>``) or
    ``<unknown>``, and is third party.
    """
    path = str(filename or "").replace("\\", "/")
    if not (path.startswith("/") or _DRIVE_RE.match(path)):
        bracketed = _BRACKETED_RE.match(path.strip())
        return "<%s>" % bracketed.group(1) if bracketed else UNKNOWN
    for regex in (_SITE_RE, _STDLIB_RE):
        if regex.match(path):
            return _dotted(regex.sub("", path, count=1)) or SCRIPT
    norm_roots = []
    for root in roots or ():
        root = str(root or "").replace("\\", "/").rstrip("/")
        # A root of fewer than two segments ("/", "/tmp") would swallow
        # every path on the machine.
        if len([p for p in root.split("/") if p]) >= 2:
            norm_roots.append(root)
    for root in sorted(norm_roots, key=len, reverse=True):
        if path.startswith(root + "/"):
            dotted = _dotted(path[len(root) + 1:])
            if dotted:
                return dotted
    parts = path.split("/")
    for i, part in enumerate(parts[:-1]):
        if part in FIRST_PARTY_PACKAGES:
            dotted = _dotted("/".join(parts[i:]))
            if dotted:
                return dotted
    return SCRIPT


def origin(module) -> str:
    """``first_party`` (a PyAuto package, its tests, or a workspace script)
    or ``third_party``."""
    module = str(module or "")
    if module == SCRIPT:
        return "first_party"
    if module.startswith("<"):  # <frozen>, <string>, <unknown>: not a file
        return "third_party"
    top = module.split(".", 1)[0]
    if top in FIRST_PARTY_PACKAGES or top.startswith("test_auto"):
        return "first_party"
    return "third_party"


def noise_key(repo, warncls, module, msg) -> str:
    return "noise:%s:%s:%s:%s" % (
        repo or "unknown", warncls or "Warning", module or SCRIPT,
        normalise(msg),
    )
