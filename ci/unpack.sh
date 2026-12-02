#!/usr/bin/env bash
# This workspace is a fresh hosted VM. Nothing is pushed from it.
set -euo pipefail
[[ $GITHUB_ACTIONS == true && $BASE =~ ^[0-9a-f]{40}$ && $TIP =~ ^[0-9a-f]{40}$ ]]
[[ $BASE_TAG =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
git init -q
git config user.name Zeus-Deus
git config user.email github.commits@widow.cc
git fetch -q --no-tags --depth=1 https://github.com/NousResearch/hermes-agent.git "refs/tags/$BASE_TAG:refs/tags/$BASE_TAG"
test "$(git rev-parse "$BASE_TAG")" = "$BASE_OBJECT"
test "$(git rev-parse "$BASE_TAG^{commit}")" = "$BASE"
git bundle verify "$RUNNER_TEMP/input/candidate.bundle"
git fetch -q "$RUNNER_TEMP/input/candidate.bundle" refs/heads/candidate:refs/heads/candidate
test "$(git rev-parse candidate)" = "$TIP"
git checkout -q --detach "$TIP"
