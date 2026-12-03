#!/usr/bin/env bash
# Trusted host pre/postflight only. The container step receives no GitHub token.
set -euo pipefail
[[ $GITHUB_REPOSITORY == Zeus-Deus/hermes-fork-ci && $GITHUB_REF == refs/heads/tools ]]
[[ $GITHUB_EVENT_NAME == workflow_dispatch && $REQUEST_ID =~ ^[0-9a-f]{32}$ ]]
build='^v0\.0\.[1-9][0-9]*$'
[[ $TAG =~ $build && $PREVIOUS =~ $build && $TAG != "$PREVIOUS" ]]
[[ $BASE =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
[[ $TIP =~ ^[a-f0-9]{40}$ && $TAG_OBJECT =~ ^[a-f0-9]{40}$ ]]
case "$STAGE" in
  candidate) prerelease=true; latest=$PREVIOUS ;;
  published) prerelease=false; latest=$TAG ;;
  *) exit 1 ;;
esac
api() { gh api "repos/Zeus-Deus/hermes-fork/$1"; }
api "git/ref/tags/$TAG" | jq -e --arg sha "$TAG_OBJECT" '.object.type == "tag" and .object.sha == $sha' >/dev/null
base_sha=$(gh api "repos/NousResearch/hermes-agent/commits/$BASE" --jq .sha)
[[ $base_sha =~ ^[a-f0-9]{40}$ ]]
api "git/tags/$TAG_OBJECT" | jq -e --arg tip "$TIP" --arg tag "$TAG" --arg base "Base: $BASE $base_sha" '
  .tag == $tag and .object.type == "commit" and .object.sha == $tip and
  ([.message | split("\n")[] | select(startswith("Base: "))] == [$base])' >/dev/null
api "releases/tags/$TAG" | jq -e --arg tag "$TAG" --argjson pre "$prerelease" '
  .tag_name == $tag and .draft == false and .prerelease == $pre' >/dev/null
api "releases/tags/$PREVIOUS" | jq -e --arg tag "$PREVIOUS" '
  .tag_name == $tag and .draft == false and .prerelease == false' >/dev/null
api releases/latest | jq -e --arg tag "$latest" '.tag_name == $tag and .draft == false and .prerelease == false' >/dev/null
printf 'Verified live %s: %s (%s -> %s), base %s, previous %s, latest %s.\n'   "$STAGE" "$TAG" "$TAG_OBJECT" "$TIP" "$BASE" "$PREVIOUS" "$latest"
