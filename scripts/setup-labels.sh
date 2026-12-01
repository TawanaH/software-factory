#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 <owner/repo>" >&2
  exit 2
fi
repo=$1

labels=(
  "factory|0e8a16|Queue this issue for the factory"
  "factory:in-progress|fbca04|A factory worker is on this issue"
  "factory:pr-open|1d76db|Factory PR is open with green CI, waiting for review"
  "factory:blocked|b60205|Factory is stuck: see the latest comment, then re-add factory"
)

for entry in "${labels[@]}"; do
  IFS='|' read -r name color description <<<"$entry"
  gh label create "$name" --repo "$repo" --color "$color" --description "$description" --force
done

want=$(printf '%s\n' "${labels[@]}" | cut -d'|' -f1 | sort)
have=$(gh label list --repo "$repo" --limit 1000 --json name --jq '.[].name' | grep '^factory' | sort)
if [[ "$want" != "$have" ]]; then
  echo "label check failed on $repo; expected:" >&2
  echo "$want" >&2
  echo "found:" >&2
  echo "$have" >&2
  exit 1
fi
echo "factory labels ready on $repo"
