#!/usr/bin/env bash
# Wakes the dispatcher thread when something the dispatcher can act on changes on GitHub.
set -euo pipefail

pgrep -x t3code >/dev/null || exit 0

root="$(cd "$(dirname "$0")/.." && pwd)"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/software-factory"
fingerprint_file="$state_dir/fingerprint"
retries_file="$state_dir/retries"
max_retries=3
mkdir -p "$state_dir"

shopt -s nullglob
snapshot=""
for config in "$root"/factory/repos/*.md; do
  repo=$(sed -n '1s/^# //p' "$config")
  [[ "$repo" == */* ]] || { echo "no owner/name heading in $config" >&2; exit 1; }
  snapshot+=$(gh api graphql -F owner="${repo%/*}" -F name="${repo#*/}" -F query=@"$root/scripts/watch.graphql" | jq -r -f "$root/scripts/watch.jq")
done
fingerprint=$(printf '%s' "$snapshot" | sha256sum | cut -d' ' -f1)

dispatcher=$(t3 thread list --project "$root" --json | jq -c '[.[] | select(.title == "Factory dispatcher")]')
[[ $(jq length <<<"$dispatcher") -eq 1 ]] || { echo "expected one 'Factory dispatcher' thread, found $(jq length <<<"$dispatcher")" >&2; exit 1; }
status=$(jq -r '.[0].status' <<<"$dispatcher")

changed=0
[[ -f "$fingerprint_file" && "$(cat "$fingerprint_file")" == "$fingerprint" ]] || changed=1

case "$status" in
  preparing|queued|starting|running|waiting)
    [[ $changed -eq 0 ]] || echo "change seen; dispatcher is $status, retrying next minute"
    exit 0 ;;
  interrupted|failed|cancelled|rolled_back)
    retries=$(cat "$retries_file" 2>/dev/null || echo 0)
    if [[ $changed -eq 0 && $retries -lt $max_retries ]]; then
      changed=1
      echo $((retries + 1)) > "$retries_file"
      echo "last pass $status; retry $((retries + 1)) of $max_retries"
    fi ;;
  *)
    rm -f "$retries_file" ;;
esac

[[ $changed -eq 1 ]] || exit 0

t3 thread send "$(jq -r '.[0].threadId' <<<"$dispatcher")" "Follow $root/factory/dispatcher.md and do one pass." >/dev/null
printf '%s' "$fingerprint" > "$fingerprint_file"
echo "change seen; woke the dispatcher"
