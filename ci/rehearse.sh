#!/usr/bin/env bash
set -euo pipefail
[[ $GITHUB_ACTIONS == true && $BUILD =~ ^v0\.0\.[1-9][0-9]*$ ]]
test "$(podman info --format '{{.Host.Security.Rootless}}')" = true
export HERMES_FORK_LAB="$RUNNER_TEMP/simulation"
export HQ_UPSTREAM_MIRROR="$HERMES_FORK_LAB/official.git"
export HQ_DIST_URL="file://$HERMES_FORK_LAB/dist.git"
mkdir -p "$HERMES_FORK_LAB"
(cd "$RUNNER_TEMP/controller" && python3 -m unittest -q rehearse.test_transport)
if [[ $MODE == latest || $MODE == add ]]; then
  prev=$BUILD; prev_object=$SEED_OBJECT; tag=v0.0.$((${BUILD##*.}+1))
else
  prev=v0.0.1; prev_object=35ae6c2e7a11475c215b41d9a4c8799d8b9355a0; tag=v0.0.2
fi
bash "$RUNNER_TEMP/controller/rehearse/shadow-repos.sh" \
  https://github.com/NousResearch/hermes-agent.git https://github.com/Zeus-Deus/hermes-fork.git \
  "$HQ_UPSTREAM_MIRROR" "${HQ_DIST_URL#file://}" "$RUNNER_TEMP/input/candidate.bundle" "$prev" "$prev_object" "$tag"
export HQ_REHEARSE_CPUS=3 HQ_REHEARSE_MEMORY=10g
bash "$RUNNER_TEMP/controller/rehearse/run.sh" shadow "$tag" Zeus-Deus/hermes-fork NousResearch/hermes-agent "$BASE_TAG" "$TIP"