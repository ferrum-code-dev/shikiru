#!/bin/bash

set -euo pipefail

: "${GATE_JOB:?the name of the gate job}"
: "${UNVERIFIED_PLATFORM:?the platform whose runnerless cancellations are tolerated}"

VERDICTS='
def runnerless:
    .conclusion == "cancelled"
    and ((.runner_id // 0) == 0)
    and ((.runner_name // "") == "")
    and ((.steps // []) | length == 0);
def passed: .conclusion == "success" or .conclusion == "skipped";
def on_platform: .name | contains($platform);
def is_test_shard: .name | startswith("tests (");

[.[] | select(.name != $gate)] as $jobs
| ($jobs | map(select(on_platform and is_test_shard))) as $shards
| ($shards | any(runnerless)) as $shards_unavailable
| ($shards | all(passed or runnerless)) as $shards_explained
| ($jobs | length) as $count
| if $count == 0 then "error\tno jobs\tthe run lists no jobs to judge"
  else
    ($jobs[] | select(passed | not)
    | if on_platform and runnerless then "warning\t\(.name)\tno runner was available, so it was not verified"
      elif .name == $platform and $shards_unavailable and $shards_explained
        then "warning\t\(.name)\ttest shards had no runner, so coverage was not verified"
      else "error\t\(.name)\tended with \(.conclusion)"
      end)
  end
'

verdicts="$(jq -rs --arg gate "$GATE_JOB" --arg platform "$UNVERIFIED_PLATFORM" "$VERDICTS")"

failed=0
while IFS=$'\t' read -r level name detail; do
    printf '::%s title=%s::%s\n' "$level" "$name" "$detail"
    if [[ "$level" == error ]]; then
        failed=1
    fi
done <<<"$verdicts"

exit "$failed"
