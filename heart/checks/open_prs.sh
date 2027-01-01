#!/usr/bin/env bash
# heart/checks/open_prs.sh — open PR count + titles per repo via gh.
#
# Reads each repo's open pulls over REST and pipes them to
# `heart.checks.open_prs`, which writes $HEART_PER_REPO_DIR/<name>.open_prs.json
# and prints a line coloured by count and PR age:
#
#   0 open                  → green
#   1+ open, all < 7 days   → cyan (just informational)
#   1+ open, any >= 7 days  → yellow (stale review)
#   1+ open, any >= 30 days → red   (very stale)
#   could not read          → yellow "PRs UNAVAILABLE", never "0 open"
#
# `gh api` rather than `gh pr list` on purpose: `gh pr` goes through GraphQL,
# which cloud sessions refuse (HTTP 403) while REST works. The old
# `|| echo '[]'` turned that refusal into "0 open" on every repo at once.

set -u
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../_common.sh"

check_one_repo_prs() {
  local owner_name="$1"
  local group="$2"
  local name="${owner_name##*/}"

  local raw err rc fetch_error=""
  err="$(mktemp)"
  raw="$(gh api --paginate "repos/$owner_name/pulls?state=open&per_page=100" 2>"$err")"
  rc=$?
  if [[ $rc -ne 0 ]]; then
    # One line, so it fits the sidecar and the log. A read that failed part-way
    # through its pages is a failed read: the pages it did get are dropped.
    fetch_error="$(tr '\n' ' ' <"$err" | cut -c1-200)"
    [[ -z "${fetch_error// }" ]] && fetch_error="gh api exited $rc"
    raw=""
  fi
  rm -f "$err"

  printf '%s' "$raw" | PYTHONPATH="$HEART_HOME" python3 -m heart.checks.open_prs \
    --name "$name" --group "$group" --ts "$(date -Iseconds)" \
    --fetch-error="$fetch_error" \
    --out "$HEART_PER_REPO_DIR/$name.open_prs.json"
}

check_open_prs_all() {
  heart_state_dir
  heart_log INFO "$(c_info "open_prs: scanning $(load_repos_yaml | wc -l) repos via gh")"
  while read -r line; do
    [[ -z "$line" ]] && continue
    local owner_name group
    owner_name="${line%% *}"
    group="${line##* }"
    check_one_repo_prs "$owner_name" "$group" &
  done < <(load_repos_yaml)
  wait
  heart_log OK "$(c_ok "open_prs: done")"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  check_open_prs_all
fi
