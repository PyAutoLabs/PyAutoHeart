#!/usr/bin/env bash
# heart/checks/repo_state.sh — per-repo branch + dirty + behind/ahead check.
#
# Runs `git fetch` (cheap) and porcelain queries in parallel across all
# polled repos. Writes one JSON file per repo at
# $HEART_PER_REPO_DIR/<name>.repo_state.json and prints a one-line
# coloured summary per repo to stdout (for the daemon log).
#
# A git command that FAILS is not a clean result. `error` names what failed (no
# git output in it: that carries local paths, and the sidecar is published) and
# the count it could not make is null, never 0.

set -u
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../_common.sh"

check_one_repo() {
  local owner_name="$1"
  local group="$2"
  local name="${owner_name##*/}"
  local repo_path
  repo_path="$(heart_repo_path "$name")" || return 1

  if [[ ! -e "$repo_path/.git" ]]; then
    heart_write_json "$HEART_PER_REPO_DIR/$name.repo_state.json" "$(printf '{"name":"%s","present":false,"group":"%s"}' "$name" "$group")"
    heart_log WARN "$(c_warn "$name") — repo missing on disk"
    return
  fi

  local branch porcelain ahead behind upstream read_error=""
  local -a unread_flags=()
  branch="$(git -C "$repo_path" branch --show-current 2>/dev/null)"
  branch="${branch:-(detached)}"
  if ! porcelain="$(git -C "$repo_path" status --porcelain 2>/dev/null)"; then
    porcelain=""
    unread_flags+=(--status-unread)
    read_error="git status failed"
  fi
  upstream="$(git -C "$repo_path" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo "")"

  # Fetch silently before computing ahead/behind so the numbers are fresh.
  local fetched=1
  git -C "$repo_path" fetch --quiet origin 2>/dev/null || fetched=0

  # `main` is judged against origin/main even when no upstream is configured (or
  # the configured one is gone). Any other branch without one has nothing to be
  # behind: its counts are null, and the branch itself is what gets reported.
  if [[ -z "$upstream" && "$branch" == "main" ]]; then
    if git -C "$repo_path" rev-parse --verify --quiet refs/remotes/origin/main >/dev/null 2>&1; then
      upstream="origin/main"
    else
      read_error+="${read_error:+; }no upstream and no origin/main to compare with"
      [[ "$fetched" -eq 0 ]] && read_error+="; git fetch failed"
    fi
  fi

  if [[ -n "$upstream" ]]; then
    local counts
    if counts="$(git -C "$repo_path" rev-list --left-right --count "$upstream"...HEAD 2>/dev/null)"; then
      behind="${counts%%[[:space:]]*}"
      ahead="${counts##*[[:space:]]}"
      if [[ "$fetched" -eq 0 ]]; then
        read_error+="${read_error:+; }git fetch failed"
        # Behind the last fetched ref is behind; level with it proves nothing.
        [[ "$behind" -eq 0 ]] && behind=""
      fi
    else
      behind=""; ahead=""
      read_error+="${read_error:+; }git rev-list against $upstream failed"
    fi
  else
    behind=""; ahead=""
  fi

  local ts
  ts="$(date -Iseconds)"

  # Delegate sidecar construction + dirty classification to heart.noise.
  # It splits the porcelain into real source drift vs regenerated-artifact
  # noise and prints "<real> <noise>" back for the log summary below.
  local counts_line dirty_real dirty_noise
  counts_line="$(printf '%s' "$porcelain" | PYTHONPATH="$HEART_HOME" python3 -m heart.noise \
      --name "$name" --group "$group" --branch "$branch" \
      --ahead "$ahead" --behind "$behind" --upstream "$upstream" --ts "$ts" \
      --error "$read_error" ${unread_flags[@]+"${unread_flags[@]}"} \
      --out "$HEART_PER_REPO_DIR/$name.repo_state.json" 2>/dev/null)" \
    || read_error+="${read_error:+; }repo_state record not written"
  dirty_real="${counts_line%% *}"; dirty_real="${dirty_real:-0}"
  dirty_noise="${counts_line##* }"; dirty_noise="${dirty_noise:-0}"

  # One-line summary. Only real drift drives the glyph; generated noise is
  # shown dimmed so a workspace full of regenerated artifacts isn't yellow.
  local glyph dirty_str noise_str ahead_str behind_str branch_str error_str=""
  if [[ -n "$read_error" ]]; then error_str=" $(c_warn "UNREAD") $(c_meta "$read_error")"; fi
  ahead="${ahead:-0}"; behind="${behind:-0}"
  if [[ -z "$read_error" && "$dirty_real" -eq 0 && "$ahead" -eq 0 && "$behind" -eq 0 && "$branch" == "main" ]]; then
    glyph="$(glyph_ok)"
    branch_str="$(c_meta "$branch")"
    dirty_str=""; ahead_str=""; behind_str=""
  else
    glyph="$(glyph_warn)"
    if [[ "$branch" != "main" ]]; then branch_str="$(c_warn "$branch")"; else branch_str="$(c_meta main)"; fi
    if [[ "$dirty_real" -gt 0 ]]; then dirty_str=" $(c_warn "dirty=$dirty_real")"; else dirty_str=""; fi
    if [[ "$ahead"  -gt 0 ]]; then ahead_str=" $(c_warn "ahead=$ahead")"; else ahead_str=""; fi
    if [[ "$behind" -gt 0 ]]; then behind_str=" $(c_warn "behind=$behind")"; else behind_str=""; fi
  fi
  if [[ "$dirty_noise" -gt 0 ]]; then noise_str=" $(c_meta "+$dirty_noise gen")"; else noise_str=""; fi
  printf '%s %s %s%s%s%s%s%s\n' "$glyph" "$(c_info "$name")" "$branch_str" "$dirty_str" "$noise_str" "$ahead_str" "$behind_str" "$error_str"
}

check_repo_state_all() {
  heart_state_dir
  heart_log INFO "$(c_info "repo_state: scanning $(load_repos_yaml | wc -l) repos")"
  local -a repo_pids=()
  local repo_pid failed=0
  while read -r line; do
    [[ -z "$line" ]] && continue
    local owner_name group
    owner_name="${line%% *}"
    group="${line##* }"
    check_one_repo "$owner_name" "$group" &
    repo_pids+=("$!")
  done < <(load_repos_yaml)
  for repo_pid in "${repo_pids[@]}"; do
    wait "$repo_pid" || failed=1
  done
  if [[ "$failed" -ne 0 ]]; then
    heart_log WARN "repo_state: checkout resolution/check failed"
    return 1
  fi
  heart_log OK "$(c_ok "repo_state: done")"
}

# Allow running standalone.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  check_repo_state_all
fi
