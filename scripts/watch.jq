(.data.repository.issues.nodes | map(select(any(.labels.nodes[]; .name == "factory:in-progress")) | .number)) as $busy
| [
    .data.repository.issues.nodes[]
    | [.number, ([.labels.nodes[].name | select(startswith("factory"))] | sort)]
      + (if (.number | IN($busy[])) then [] else [.updatedAt] end)
  ],
  [
    .data.repository.pullRequests.nodes[]
    | select(.headRefName | startswith("factory/"))
    | (.headRefName | sub("^factory/issue-"; "") | tonumber? // null) as $issue
    | [.number, .baseRefName]
      + (if $issue != null and ($issue | IN($busy[])) then [] else [.updatedAt, .commits.nodes[0].commit.oid, .commits.nodes[0].commit.statusCheckRollup.state] end)
  ]
| tostring
