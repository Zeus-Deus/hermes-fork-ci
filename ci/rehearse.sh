#!/usr/bin/env bash
set -euo pipefail
[[ $GITHUB_ACTIONS == true && $BUILD =~ ^v0\.0\.[1-9][0-9]*$ ]]
test "$(podman info --format '{{.Host.Security.Rootless}}')" = true
export HERMES_FORK_LAB="$RUNNER_TEMP/simulation"
export HQ_UPSTREAM_MIRROR="$HERMES_FORK_LAB/official.git"
export HQ_DIST_URL="file://$HERMES_FORK_LAB/dist.git"
mkdir -p "$HERMES_FORK_LAB"
# Independent bare repositories so alternates on the host are never needed in a container.
off=$HQ_UPSTREAM_MIRROR; dist=${HQ_DIST_URL#file://}
git init --bare -q -b main "$off"; git init --bare -q -b tools "$dist"
dist_url=https://github.com/Zeus-Deus/hermes-fork.git
# Devices see a manager branch and release tags, never an application main.
# Refuse to simulate a different branch layout from the real distribution.
heads=$(git ls-remote --heads "$dist_url")
[[ $heads =~ ^([0-9a-f]{40})[[:space:]]refs/heads/tools$ ]]
manager=${BASH_REMATCH[1]}
git -C "$dist" fetch -q --no-tags --depth=1 "$dist_url" refs/heads/tools:refs/heads/tools
test "$(git -C "$dist" rev-parse tools)" = "$manager"
for repo in "$off" "$dist"; do
  git -C "$repo" fetch -q --no-tags --depth=1 https://github.com/NousResearch/hermes-agent.git "refs/tags/$BASE_TAG:refs/tags/$BASE_TAG"
  test "$(git -C "$repo" rev-parse "$BASE_TAG")" = "$BASE_OBJECT"
done
# Only the fake server's later, never-installed official tag needs this descendant.
next=$(git -c user.name=Zeus-Deus -c user.email=github.commits@widow.cc commit-tree "$BASE^{tree}" -p "$BASE" -m 'Simulated later stable release')
git push -q "$off" "$next:refs/heads/main"
git -C "$dist" fetch -q "$RUNNER_TEMP/input/candidate.bundle" refs/heads/candidate
test "$(git -C "$dist" rev-parse FETCH_HEAD)" = "$TIP"
if [[ $MODE == latest ]]; then prev=$BUILD; tag=v0.0.$((${BUILD##*.}+1)); else prev=v0.0.1; tag=v0.0.2; fi
git -C "$dist" fetch -q --no-tags --depth=128 https://github.com/Zeus-Deus/hermes-fork.git "refs/tags/$prev:refs/tags/$prev"
if [[ $MODE == latest ]]; then test "$(git -C "$dist" rev-parse "$prev")" = "$SEED_OBJECT"; else test "$(git -C "$dist" rev-parse "$prev")" = 35ae6c2e7a11475c215b41d9a4c8799d8b9355a0; fi
git -C "$dist" tag "$tag" "$TIP"
export HQ_REHEARSE_CPUS=3 HQ_REHEARSE_MEMORY=10g
bash "$RUNNER_TEMP/controller/rehearse/run.sh" shadow "$tag" Zeus-Deus/hermes-fork NousResearch/hermes-agent "$BASE_TAG" "$TIP"
