#!/usr/bin/env bash
# url_check.sh — fast offline regex guard against known-bad URL patterns.
#
# Usage: url_check.sh [directory]
# Exits 0 if clean, 1 if any forbidden patterns are found, 2 on usage error,
# 3 if nothing was found but some of the tree could not be scanned: grep's own
# errors are printed as "NOT SCANNED:" lines, because an unread file is not a
# clean one.
#
# Runs on every PR via .github/workflows/url_check.yml in each PyAuto repo.
# For live HTTP checking with an allowlist (weekly cron), see
# url_check_live.sh and url_check_live.py.

set -u

DIR="${1:-.}"

if [ ! -d "$DIR" ]; then
  echo "url_check.sh: not a directory: $DIR" >&2
  exit 2
fi

# Each entry is "pattern|||label". `|||` keeps it grep-safe.
ENTRIES=(
  # --- original three (Binder / wrong-owner / dead-branch) ---
  'mybinder\.org|||mybinder.org URL (Binder is no longer supported — use Colab)'
  'colab\.research\.google\.com/github/Jammy2211/|||Colab URL with Jammy2211 owner (use PyAutoLabs)'
  'colab\.research\.google\.com/github/[^/]+/[^/]+/blob/release/|||Colab URL pinned to /blob/release/ (use /blob/latest-release/, which the release moves to each new tag)'

  # --- Colab URL forms the release bumper cannot maintain ---
  # A /blob/main/ Colab link runs notebooks ahead of the PyPI release. Use
  # /blob/latest-release/, which the release moves to each new workspace tag
  # (PyAutoHands#350); date-tagged links stay valid but go stale.
  'colab\.research\.google\.com/github/PyAutoLabs/(autofit_workspace|autogalaxy_workspace|autolens_workspace|HowToFit|HowToGalaxy|HowToLens)/blob/main/|||Colab URL pinned to /blob/main/ (use /blob/latest-release/ — main runs ahead of the release)'
  # Chapter tutorials live in the HowTo repos; workspace-repo chapter paths are dead.
  'colab\.research\.google\.com/github/PyAutoLabs/(autofit|autogalaxy|autolens)_workspace/blob/[^/]+/notebooks/chapter_|||Colab URL to notebooks/chapter_* in a workspace repo (chapters live in HowToFit/HowToGalaxy/HowToLens)'

  # --- typo ---
  'hhttps://|||hhttps:// typo (should be https://)'

  # --- workspaces moved Jammy2211 → PyAutoLabs ---
  'github\.com/Jammy2211/(autolens_workspace|autogalaxy_workspace|autofit_workspace)|||Jammy2211/<workspace> (use PyAutoLabs/<workspace>)'
  'githubusercontent\.com/Jammy2211/(autolens_workspace|autogalaxy_workspace|autofit_workspace)|||Jammy2211/<workspace> in raw URL (use PyAutoLabs/<workspace>)'

  # --- libraries moved Jammy2211|rhayes777 → PyAutoLabs ---
  'github\.com/Jammy2211/(PyAutoArray|PyAutoLens|PyAutoGalaxy)|||Jammy2211/<library> (use PyAutoLabs/<library>)'
  'githubusercontent\.com/Jammy2211/(PyAutoArray|PyAutoLens|PyAutoGalaxy)|||Jammy2211/<library> in raw URL (use PyAutoLabs/<library>)'
  'github\.com/Jammy2211/(PyAutoFit|PyAutoNerves)|||Jammy2211/(PyAutoFit|PyAutoNerves) (use PyAutoLabs/...)'
  'github\.com/rhayes777/(PyAutoFit|PyAutoNerves|PyAutoGalaxy|PyAutoBuild)|||rhayes777/<lib> (use PyAutoLabs/<lib>)'

  # --- workspace /tree/release/ — same fate as /blob/release/ ---
  'github\.com/PyAutoLabs/(autolens_workspace|autogalaxy_workspace|autofit_workspace)/tree/release/|||workspace /tree/release/ branch removed (use /tree/main/ or a tag)'

  # --- third-party renames surfaced by the audit ---
  'github\.com/joshspeagle/[Nn]autilus|||joshspeagle/nautilus moved (use github.com/johannesulf/nautilus)'
  'www\.sphinx-doc\.org/en/main|||sphinx-doc /en/main is 404 (use /en/master)'
  'github\.com/bokeh/bokeh/blob/main/CODE_OF_CONDUCT\.md|||bokeh CoC moved (use /blob/main/docs/CODE_OF_CONDUCT.md)'
  'github\.com/numfocus/numfocus/blob/main/manual/numfocus-coc\.md|||numfocus CoC moved (use numfocus.org/code-of-conduct)'
  'Fiterence_anti-harassment|||"Fiterence_anti-harassment" typo (Conference_anti-harassment)'
)

found=0
not_scanned=""
grep_err="$(mktemp)"
trap 'rm -f "$grep_err"' EXIT
for entry in "${ENTRIES[@]}"; do
  pattern="${entry%%|||*}"
  label="${entry##*|||}"
  matches=$(LC_MESSAGES=C grep -REn \
    --include='*.rst' --include='*.md' --include='*.ipynb' --include='*.py' \
    "$pattern" "$DIR" 2>"$grep_err")
  # grep: 0 matched, 1 no match, 2 or more an error (it still prints matches).
  if [ "$?" -gt 1 ]; then
    while IFS= read -r line; do
      # A dangling symlink has no text to hold a URL: nothing was missed.
      if [[ "$line" == "grep: "*": No such file or directory" ]]; then
        path="${line#grep: }"; path="${path%: No such file or directory}"
        [[ -L "$path" && ! -e "$path" ]] && continue
      fi
      not_scanned+="$line"$'\n'
    done < "$grep_err"
  fi
  if [ -n "$matches" ]; then
    found=1
    echo ""
    echo "FORBIDDEN: $label"
    echo "$matches"
  fi
done

if [ -n "$not_scanned" ]; then
  echo ""
  printf '%s' "$not_scanned" | sort -u | sed '/^$/d; s/^/NOT SCANNED: /'
fi
if [ "$found" -eq 1 ]; then
  exit 1
fi
if [ -n "$not_scanned" ]; then
  exit 3
fi
exit 0
