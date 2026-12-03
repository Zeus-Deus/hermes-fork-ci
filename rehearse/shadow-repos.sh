#!/usr/bin/env bash
set -euo pipefail
# The installer does a tag-pinned partial clone, not a shallow clone. A
# shallow server can reject the unrelated default branch during lazy fetches.
# Fetch real, complete histories once; local clones hardlink immutable objects.
upstream=$1 dist_url=$2 off=$3 dist=$4 bundle=$5
prev=$6 prev_object=$7 tag=$8
[[ ! -e $off && ! -e $dist ]] || { printf 'shadow fixtures require fresh destinations\n' >&2; exit 1; }
git init --bare -q -b main "$off"
git -C "$off" fetch -q --no-tags "$upstream" "refs/tags/$BASE_TAG:refs/tags/$BASE_TAG"
test "$(git -C "$off" rev-parse "$BASE_TAG")" = "$BASE_OBJECT"
test "$(git -C "$off" rev-parse "$BASE_TAG^{commit}")" = "$BASE"
git -C "$off" update-ref refs/heads/main "$BASE"
git clone -q --bare --local "$off" "$dist"
git -C "$dist" symbolic-ref HEAD refs/heads/tools
git -C "$dist" update-ref -d refs/heads/main "$BASE"
git -C "$dist" config --remove-section remote.origin
# Devices see a manager branch and release tags, never an application main.
# Refuse to simulate a different branch layout from the real distribution.
heads=$(git ls-remote --heads "$dist_url")
[[ $heads =~ ^([0-9a-f]{40})[[:space:]]refs/heads/tools$ ]]
manager=${BASH_REMATCH[1]}
git -C "$dist" fetch -q --no-tags "$dist_url" refs/heads/tools:refs/heads/tools
test "$(git -C "$dist" rev-parse tools)" = "$manager"
test "$(git -C "$dist" rev-parse "$BASE_TAG")" = "$BASE_OBJECT"
# Only the fake server's later, never-installed official tag needs this descendant.
next=$(git -C "$off" -c user.name=Zeus-Deus -c user.email=github.commits@widow.cc commit-tree "$BASE^{tree}" -p "$BASE" -m 'Simulated later stable release')
git -C "$off" update-ref refs/heads/main "$next" "$BASE"
git -C "$dist" fetch -q "$bundle" refs/heads/candidate
test "$(git -C "$dist" rev-parse FETCH_HEAD)" = "$TIP"
git -C "$dist" fetch -q --no-tags "$dist_url" "refs/tags/$prev:refs/tags/$prev"
test "$(git -C "$dist" rev-parse "$prev")" = "$prev_object"
# The previous build may be based on an older official release. Devices fetch
# that mirrored tag to identify the installed version before the update.
refs=$(git ls-remote --tags --refs "$dist_url" 'refs/tags/v*')
while read -r oid ref; do
  [[ $ref =~ ^refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$ && $ref != refs/tags/v0.0.* ]] || continue
  test "$(git ls-remote --refs "$upstream" "$ref")" = "$(printf '%s\t%s' "$oid" "$ref")"
  git -C "$dist" fetch -q --no-tags "$dist_url" "$ref:$ref"
  test "$(git -C "$dist" rev-parse "$ref")" = "$oid"
done <<< "$refs"
git -C "$dist" tag "$tag" "$TIP"
