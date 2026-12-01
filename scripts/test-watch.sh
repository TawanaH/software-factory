#!/usr/bin/env bash
# Runs watch.sh against fake gh, t3 and pgrep binaries and checks when it wakes the dispatcher.
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/factory/scripts" "$tmp/factory/factory/repos"
cp "$src"/scripts/watch.{sh,graphql,jq} "$tmp/factory/scripts/"
echo "# acme/widgets" > "$tmp/factory/factory/repos/widgets.md"
root="$tmp/factory"
export XDG_STATE_HOME="$tmp/state" FIXTURE="$tmp/fixture.json" SENDS="$tmp/sends" DISPATCHER_STATUS=completed
: > "$SENDS"

printf '#!/usr/bin/env bash\nexit 0\n' > "$tmp/bin/pgrep"
printf '#!/usr/bin/env bash\ncat "$FIXTURE"\n' > "$tmp/bin/gh"
cat > "$tmp/bin/t3" <<'FAKE'
#!/usr/bin/env bash
case "$2" in
  list) jq -n --arg s "$DISPATCHER_STATUS" '[{threadId: "d1", title: "Factory dispatcher", status: $s}]' ;;
  send) echo "$3" >> "$SENDS" ;;
esac
FAKE
chmod +x "$tmp/bin/"*

snapshot() {
  jq -n --arg label "$1" --arg issue_at "$2" --arg pr_at "$3" '{data: {repository: {
    issues: {nodes: [{number: 5, updatedAt: $issue_at, labels: {nodes: [{name: $label}]}}]},
    pullRequests: {nodes: [{number: 50, headRefName: "factory/issue-5", baseRefName: "dev", updatedAt: $pr_at,
      commits: {nodes: [{commit: {oid: "abc", statusCheckRollup: {state: "SUCCESS"}}}]}}]}}}}' > "$FIXTURE"
}

failures=0
expect() {
  local name=$1 want=$2
  PATH="$tmp/bin:$PATH" "$root/scripts/watch.sh" > /dev/null
  local got
  got=$(wc -l < "$SENDS")
  : > "$SENDS"
  if [[ "$got" -eq "$want" ]]; then echo "ok   $name"; else echo "FAIL $name: wanted $want wakes, got $got"; failures=$((failures + 1)); fi
}

snapshot factory:pr-open t1 t1
expect "first run wakes" 1
expect "nothing changed stays quiet" 0

snapshot factory:pr-open t1 t2
expect "owner comment on a pr-open PR wakes" 1

snapshot factory:in-progress t3 t3
expect "label moving to in-progress wakes" 1
snapshot factory:in-progress t4 t4
expect "worker activity on an in-progress issue stays quiet" 0

snapshot factory:pr-open t5 t5
expect "worker finishing (back to pr-open) wakes" 1

snapshot factory:pr-open t5 t6
DISPATCHER_STATUS=running expect "change while the dispatcher runs does not wake" 0
expect "the change is woken once the dispatcher is done" 1

DISPATCHER_STATUS=interrupted expect "interrupted pass is retried (1)" 1
DISPATCHER_STATUS=interrupted expect "interrupted pass is retried (2)" 1
DISPATCHER_STATUS=interrupted expect "interrupted pass is retried (3)" 1
DISPATCHER_STATUS=interrupted expect "retries stop after 3" 0
expect "a completed pass resets the retries" 0
DISPATCHER_STATUS=failed expect "a later failure is retried again" 1

exit $((failures > 0))
