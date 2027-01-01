#!/usr/bin/env bash
# heart/checks/no_run_census.sh — census of every workspace's skipped scripts.
#
# For each polled workspace / workspace_test / HowTo repo this fetches
# `config/build/no_run.yaml` via the contents API (one cheap call per repo) and
# pipes the RAW YAML TEXT to `heart.checks.no_run_census`, which parses it
# line-based — the marker tiers live in `#` comments a YAML load would discard,
# and a bare `- off` entry parses as a YAML boolean (a recorded crash) — and
# writes $HEART_PER_REPO_DIR/<name>.no_run_census.json. A second, aggregate pass
# folds the sidecars into $HEART_STATE_DIR/no_run_census.json.
#
# A repo with no `no_run.yaml` is passed `--missing` and recorded as
# `present: false`. That is honest data, not an error: at least one
# workspace_test repo genuinely has no such file, and inventing an empty census
# for it would read as "nothing skipped here". A read that FAILED (anything but a
# 404 from a repo we can otherwise read) also records `error`, and shows as unread.
#
# Only the groups that HAVE a no_run.yaml are polled (workspaces,
# workspaces_test, howto) — asking a library for one would manufacture a repo
# full of false "missing" rows.
#
# SLOW rows also get the weekly re-time joined on (slice M2): the newest main
# `no-run-retime-<name>` artifact of this repo's re-time workflow, attached by
# `heart.checks.no_run_retime` only within 14 days, and RAL-sized rows marked
# `retime: skipped (<why>)`.
#
# Observer boundary: everything written lives under $HEART_STATE_DIR (plus
# mktemp scratch, cleaned up per repo).

set -u
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../_common.sh"

_NO_RUN_PATH="contents/config/build/no_run.yaml"
_NO_RUN_GROUPS="workspaces workspaces_test howto"

# The weekly re-time (heart/checks/no_run_retime.py, .github/workflows/
# no-run-retime.yml) uploads `no-run-retime-<workspace>` artifacts to THIS
# repo. Its slug comes from the polled-repo registry (or the Actions env), so
# no owner is named here.
_retime_repo() {
  if [[ "${GITHUB_REPOSITORY:-}" == */PyAutoHeart ]]; then
    printf '%s' "$GITHUB_REPOSITORY"
    return 0
  fi
  load_repos_yaml | awk '$1 ~ /\/PyAutoHeart$/ {print $1; exit}'
}

# Fetch the newest MAIN `no-run-retime-<name>` artifact into a scratch dir and
# print the census flags that hand it to Python, or nothing. Selection is
# `smoke_timings.select_artifacts` (main-only, #382) via `no_run_retime select`.
# A failed listing or zip fetch never costs the census row, but it is written
# to `$scratch/retime_error` and handed over as `--retime-error-file`, so the
# sidecar says "fetch failed" instead of looking "not re-timed yet".
_retime_flags() {
  local name="$1" scratch="$2" slug listing id artifact_name errfile
  slug="$(_retime_repo)"
  [[ -z "$slug" ]] && return 0
  listing="$scratch/listing.json"
  errfile="$scratch/retime_error"
  if ! gh api "repos/$slug/actions/artifacts?name=no-run-retime-$name&per_page=30" \
      >"$listing" 2>"$scratch/gh.err"; then
    printf 'retime listing fetch failed: %s\n' "$(tr '\n' ' ' <"$scratch/gh.err" | cut -c1-160)" >"$errfile"
    printf -- '--retime-error-file %s' "$errfile"
    return 0
  fi
  while read -r id artifact_name; do
    [[ -z "$id" ]] && continue
    if gh api "repos/$slug/actions/artifacts/$id/zip" >"$scratch/$id.zip" 2>"$scratch/gh.err" \
       && unzip -o -q "$scratch/$id.zip" -d "$scratch/$id" 2>>"$scratch/gh.err"; then
      :
    else
      printf 'download of %s failed: %s\n' "$artifact_name" "$(tr '\n' ' ' <"$scratch/gh.err" | cut -c1-160)" >>"$errfile"
    fi
    rm -f "$scratch/$id.zip"
  done < <(PYTHONPATH="$HEART_HOME" python3 -m heart.checks.no_run_retime select <"$listing")
  printf -- '--retime-listing %s --retime-downloads %s --retime-repo %s' \
    "$listing" "$scratch" "$slug"
  [[ -s "$errfile" ]] && printf -- ' --retime-error-file %s' "$errfile"
  return 0
}

census_one_repo() {
  local owner_name="$1"
  local group="$2"
  local name="${owner_name##*/}"

  local raw body ts err rc
  err="$(mktemp)"
  # `--jq .content` yields base64 wrapped at 60 columns; strip the newlines
  # before decoding so every base64 implementation accepts it. The decode is a
  # separate step so `rc` is *gh's* exit status, not base64's.
  raw="$(gh api "repos/$owner_name/$_NO_RUN_PATH" --jq '.content' 2>"$err")"
  rc=$?
  body=""
  if [[ $rc -eq 0 && -n "$raw" ]]; then
    body="$(printf '%s' "$raw" | tr -d '\n' | base64 -d 2>/dev/null || true)"
  fi
  ts="$(date -Iseconds)"

  if [[ $rc -ne 0 || -z "$body" ]]; then
    # A 404 is the expected "this repo has none"; anything else is a query we
    # could not make, and the row says so instead of reading "nothing skipped".
    # GitHub also answers 404 for a repo it will not show us, so a 404 counts
    # only when the repo itself can be read (one call, only for these repos).
    local fetch_error=""
    if [[ $rc -eq 0 && -n "$raw" ]]; then
      fetch_error="no_run.yaml content did not decode"
    elif [[ $rc -eq 0 ]]; then
      fetch_error="gh returned no content for no_run.yaml (an empty reply or an empty file)"
    elif ! grep -qi 'HTTP 404' "$err"; then
      fetch_error="$(tr '\n' ' ' <"$err" | cut -c1-160)"
      [[ -z "${fetch_error// }" ]] && fetch_error="gh api exited $rc"
    elif [[ -z "$(gh api "repos/$owner_name" --jq '.full_name' 2>/dev/null)" ]]; then
      fetch_error="HTTP 404, and the repository itself could not be read"
    fi
    [[ -n "$fetch_error" ]] &&
      heart_log WARN "$(c_warn "no_run_census: $name fetch failed: $fetch_error")"
    rm -f "$err"
    PYTHONPATH="$HEART_HOME" python3 -m heart.checks.no_run_census \
      --name "$name" --group "$group" --ts "$ts" --missing \
      --fetch-error="$fetch_error" \
      --out "$HEART_PER_REPO_DIR/$name.no_run_census.json" </dev/null
    return 0
  fi
  rm -f "$err"

  # Only a repo with SLOW rows can have a re-time to join.
  local scratch retime=()
  scratch="$(mktemp -d)"
  if grep -q '#[[:space:]]*SLOW' <<<"$body"; then
    # Word-split on purpose: mktemp paths and the slug carry no spaces.
    # shellcheck disable=SC2207
    retime=($(_retime_flags "$name" "$scratch"))
  fi

  printf '%s' "$body" | PYTHONPATH="$HEART_HOME" python3 -m heart.checks.no_run_census \
    --name "$name" --group "$group" --ts "$ts" "${retime[@]}" \
    --out "$HEART_PER_REPO_DIR/$name.no_run_census.json"
  rm -rf "$scratch"
}

check_no_run_census_all() {
  heart_state_dir
  heart_log INFO "$(c_info "no_run_census: reading config/build/no_run.yaml across the workspace repos")"
  while read -r line; do
    [[ -z "$line" ]] && continue
    local owner_name group
    owner_name="${line%% *}"
    group="${line##* }"
    case " $_NO_RUN_GROUPS " in
      *" $group "*) census_one_repo "$owner_name" "$group" & ;;
      *) continue ;;
    esac
  done < <(load_repos_yaml)
  wait

  PYTHONPATH="$HEART_HOME" python3 -m heart.checks.no_run_census \
    --aggregate --ts "$(date -Iseconds)" \
    --out "$HEART_STATE_DIR/no_run_census.json"

  heart_log OK "$(c_ok "no_run_census: done")"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  check_no_run_census_all
fi
