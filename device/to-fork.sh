#!/usr/bin/env bash
# to-fork.sh: move an existing Hermes install from the official release to the patched build,
# in place. Sessions, profiles, skills and logins are kept;
# each home's config.yaml gets this install's stable channel record, and the update itself
# rebuilds, migrates and restarts as any update does.
#
#   to-fork.sh
#
# It only wraps official commands. By hand it is (REPO = the distribution repository):
#
#   hermes -p default update --set-channel stable && git -C ~/.hermes/hermes-agent remote set-url origin https://github.com/REPO.git && hermes -p default update --yes
#
# (plus `hermes -p NAME update --set-channel stable` once for every named profile on a release before 1.0.0).
#
# The channel is saved BEFORE origin changes: an install that points at a non-official
# repository without that record follows a branch named main instead of the releases.
# It refuses, before changing anything, on: local changes, a second remote or a push URL, a git
# URL rewrite of the target, git location overrides in the environment, a branch or Desktop setting
# naming the tooling branch `tools`, and a release based on an older official release than the
# one installed. Exit 3: the checkout switched but the update still owes a follow-up step.
# It deletes nothing, uninstalls nothing and prunes no tags or branches.
set -euo pipefail

# Where this script moves the install TO (GitHub owner/repo). Override with HERMES_FORK_REPO.
DEFAULT_REPO="Zeus-Deus/hermes-fork"
TARGET_REPO="${HERMES_FORK_REPO:-$DEFAULT_REPO}"
TARGET_NAME="the patched build"
SELF="to-fork.sh"

# ---- everything below is identical in to-fork.sh and to-official.sh ----------------------

TARGET_URL="https://github.com/$TARGET_REPO.git"
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
RELEASE_RE='^v(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'

say() { printf '==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die() { printf '%s: %s\n' "$SELF" "$*" >&2; exit 1; }
valid_tag() { printf '%s' "$1" | grep -Eq "$RELEASE_RE"; }

case "${1:-}" in
  "") ;;
  -h|--help) [ ! -f "$0" ] || sed -n "2,$(grep -n '^set -euo' "$0" | cut -d: -f1)p" "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) die "unknown argument: $1" ;;
esac
printf '%s' "$TARGET_REPO" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' || die "the target must be owner/repo, not '$TARGET_REPO'"
case "$HOME_DIR" in
  */profiles/*) die "HERMES_HOME points at a named profile ($HOME_DIR); unset it and run again" ;;
esac
command -v git >/dev/null 2>&1 || die "git is required"
command -v curl >/dev/null 2>&1 || die "curl is required"
# Git location and config overrides would aim every git command below at another repository,
# work tree or URL than the one checked here.
for var in GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
           GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT; do
  [ -z "${!var:-}" ] || die "$var is set in the environment; unset it and run again. Nothing was changed"
done

sha16() {
  if command -v sha256sum >/dev/null 2>&1; then printf '%s' "$1" | sha256sum | cut -c1-16
  else printf '%s' "$1" | shasum -a 256 | cut -c1-16; fi
}

# The latest published release of a GitHub repository: the API first (it knows drafts and
# prereleases), then the website's redirect, which still answers when the API quota is spent.
latest_release() {
  local repo="$1" body status tag auth=()
  [ -z "${GH_TOKEN:-${GITHUB_TOKEN:-}}" ] || auth=(-H "Authorization: Bearer ${GH_TOKEN:-${GITHUB_TOKEN:-}}")
  body="$(mktemp)"
  status="$(curl -sS -o "$body" -w '%{http_code}' --connect-timeout 10 --max-time 30 \
    -H 'Accept: application/vnd.github+json' ${auth[@]+"${auth[@]}"} \
    "https://api.github.com/repos/$repo/releases/latest" 2>/dev/null)" || status=000
  tag="$(sed -n 's/^[[:space:]]*"tag_name":[[:space:]]*"\([^"]*\)".*/\1/p' "$body" | head -n 1)"
  rm -f "$body"
  if [ "$status" = 200 ] && valid_tag "$tag"; then printf '%s' "$tag"; return 0; fi
  if [ "$status" = 404 ]; then
    printf '%s: %s has no published release (or the repository does not exist).\n' "$SELF" "$repo" >&2
    return 1
  fi
  if [ "$status" = 403 ] || [ "$status" = 429 ]; then
    printf '%s: GitHub refused the release lookup (HTTP %s): the anonymous limit is 60 requests per hour per address. Trying the website instead; set GH_TOKEN to avoid this.\n' "$SELF" "$status" >&2
  fi
  tag="$(curl -fsSI --connect-timeout 10 --max-time 30 "https://github.com/$repo/releases/latest" 2>/dev/null \
    | tr -d '\r' | sed -n 's#^[Ll]ocation:.*/releases/tag/\([^/]*\)$#\1#p' | tail -n 1)"
  if valid_tag "$tag"; then printf '%s' "$tag"; return 0; fi
  printf '%s: could not find the latest release of %s (api.github.com answered HTTP %s). Wait an hour or set GH_TOKEN, then run again.\n' "$SELF" "$repo" "$status" >&2
  return 1
}

# The commit a tag names on a remote (the peeled commit of an annotated tag).
remote_tag_commit() {
  GIT_TERMINAL_PROMPT=0 git ${3:+-C "$3"} ls-remote --tags "$1" "refs/tags/$2" "refs/tags/$2^{}" 2>/dev/null \
    | awk -v t="refs/tags/$2" '$2 == t "^{}" { peeled = $1 } $2 == t { plain = $1 } END { print (peeled != "" ? peeled : plain) }'
}

# 1. The real checkout behind the `hermes` command.
ROOT="${HERMES_INSTALL_DIR:-}"
if [ -z "$ROOT" ]; then
  found="$(command -v hermes 2>/dev/null || true)"
  if [ -n "$found" ]; then
    # The launcher is a two-line wrapper around <checkout>/.hermes/bin/hermes, or a link to it.
    target="$(sed -n 's#^exec[[:space:]]\{1,\}"\{0,1\}\(/[^"[:space:]]*\)/\.hermes/bin/hermes"\{0,1\}[[:space:]].*#\1#p' "$found" 2>/dev/null | head -n 1)"
    if [ -z "$target" ]; then
      real="$(readlink -f "$found" 2>/dev/null || true)"
      case "$real" in */.hermes/bin/hermes) target="${real%/.hermes/bin/hermes}" ;; esac
    fi
    [ -n "$target" ] || target="$("$found" --version 2>/dev/null | sed -n 's/^Install directory: //p' | head -n 1)"
    ROOT="$target"
  fi
fi
ROOT="${ROOT:-$HOME_DIR/hermes-agent}"
[ -d "$ROOT" ] || die "no Hermes install found at $ROOT (set HERMES_INSTALL_DIR to the checkout)"
ROOT="$(cd "$ROOT" && pwd -P)"
LAUNCHER="$ROOT/.hermes/bin/hermes"
[ -x "$LAUNCHER" ] || die "$ROOT has no launcher (.hermes/bin/hermes); is this a Hermes source install?"
[ -e "$ROOT/.git" ] || die "$ROOT is not a git checkout; this script only switches source installs"
git -C "$ROOT" rev-parse --verify HEAD >/dev/null 2>&1 || die "$ROOT is not a usable git checkout"
say "Install: $ROOT"
# Every root-home operation names the default profile: a sticky active profile would otherwise
# receive the write meant for the root home.
hermes_root() { "$LAUNCHER" -p default "$@"; }
INSTALL_ID="$(hermes_root update --install-id 2>/dev/null | tail -n 1)"
[ "$INSTALL_ID" = "$(sha16 "$ROOT")" ] \
  || die "the launcher reports install id '$INSTALL_ID', but $ROOT is $(sha16 "$ROOT"): it belongs to another checkout. Nothing was changed"
# This checkout's record for one home, read with the release's own config reader. Since official
# 1.0.0 one record in the root home serves every profile and a named profile's own entry is ignored;
# older releases read each home's own. The checkout is asked as it is at that moment.
one_record() { grep -q '^def channel_config_path' "$ROOT/hermes_cli/update_channel.py" 2>/dev/null; }
record() {
  local home="$1"
  if one_record; then home=default; fi
  "$LAUNCHER" -p "$home" config get "update.installs.$INSTALL_ID.$2" 2>/dev/null | tail -n 1
}
PROFILES=(default)
for dir in "$HOME_DIR"/profiles/*/; do
  [ -d "$dir" ] && PROFILES+=("$(basename "$dir")")
done
active="$(cat "$HOME_DIR/active_profile" 2>/dev/null || true)"
[ -z "$active" ] || [ "$active" = default ] || note "the active profile is '$active'; every step below names its profile explicitly"

# Before anything is changed: things that would send this install somewhere else than intended.
changes="$(git -C "$ROOT" status --porcelain)"
if [ -n "$changes" ]; then
  printf '%s\n' "$changes" | head -n 20 >&2
  die "the checkout has local changes (above). Commit them elsewhere or move them aside, then run again; nothing was changed"
fi
OLD_URL="$(git -C "$ROOT" config --get remote.origin.url || true)"
[ -n "$OLD_URL" ] || die "the checkout has no remote named origin"
OLD_HEAD="$(git -C "$ROOT" rev-parse HEAD)"
branch="$(git -C "$ROOT" symbolic-ref -q --short HEAD || true)"
[ "$branch" != tools ] && [ -z "$(git -C "$ROOT" rev-parse -q --verify refs/heads/tools 2>/dev/null)" ] \
  || die "the checkout has a branch named tools: that is the distribution repository's tooling branch, never Hermes code. Remove it (git -C $ROOT branch -D tools) and run again; nothing was changed"
for remote in $(git -C "$ROOT" remote); do
  [ "$remote" = origin ] || die "the checkout has a second git remote '$remote' ($(git -C "$ROOT" remote get-url "$remote" 2>/dev/null)). An update could fetch from or push to it; remove it (git -C $ROOT remote remove $remote) and run again. Nothing was changed"
done
[ -z "$(git -C "$ROOT" config --get-all remote.origin.pushurl || true)" ] \
  || die "origin has a separate push URL ($(git -C "$ROOT" config --get-all remote.origin.pushurl | head -n 1)); remove it (git -C $ROOT config --unset-all remote.origin.pushurl) and run again. Nothing was changed"
effective="$(git -C "$ROOT" ls-remote --get-url "$TARGET_URL" 2>/dev/null || true)"
[ "$effective" = "$TARGET_URL" ] \
  || die "a git url.<base>.insteadOf rule rewrites $TARGET_URL to '$effective'; remove it and run again. Nothing was changed"
while read -r _key value; do
  case "$TARGET_URL" in "$value"*) die "a git url.<base>.pushInsteadOf rule ($value) applies to $TARGET_URL; remove it and run again. Nothing was changed" ;; esac
done < <(git -C "$ROOT" config --get-regexp '^url\..*\.pushinsteadof$' 2>/dev/null || true)
desktop_settings="${HERMES_DESKTOP_USER_DATA_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/Hermes}/updates.json"
if [ -f "$desktop_settings" ]; then
  pinned="$(sed -n 's/.*"branch"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$desktop_settings" | head -n 1)"
  [ "$pinned" != tools ] \
    || die "the Desktop app's update setting ($desktop_settings) pins the branch 'tools', the distribution repository's tooling branch. Set the Desktop's update channel to Stable releases (or delete that file) and run again. Nothing was changed"
  [ -z "$pinned" ] || [ "$pinned" = main ] || note "warning: the Desktop app's update setting pins branch '$pinned'; the saved stable channel overrides it, leave the Desktop's channel selector on Stable releases"
fi
marker="$HOME_DIR/.hermes-update-in-progress"
if [ -f "$marker" ] && kill -0 "$(head -n 1 "$marker" 2>/dev/null)" 2>/dev/null; then
  die "another Hermes update is running (PID $(head -n 1 "$marker")); wait for it to finish and run again. Nothing was changed"
fi
[ -z "$(git -C "$ROOT" stash list 2>/dev/null)" ] || note "note: the checkout has stashed changes; they are left as they are"

state() {  # state <label>: the facts a person needs to know where this install stands
  local name
  note "$1: origin $(git -C "$ROOT" config --get remote.origin.url), commit $(git -C "$ROOT" rev-parse --short=12 HEAD), $("$LAUNCHER" --version 2>/dev/null | grep -m 1 '^Hermes Agent v' || echo 'version unreadable')"
  for name in "${PROFILES[@]}"; do note "$1: channel record ($name): $(record "$name" channel || true)"; done
}
state before

# 2. Before anything is changed: is the target there, and which commit is its latest release?
say "Looking up the latest release of $TARGET_REPO"
TAG="$(latest_release "$TARGET_REPO")" || exit 1
WANT="$(remote_tag_commit "$TARGET_URL" "$TAG")"
[ -n "$WANT" ] || die "$TARGET_URL has no tag $TAG; nothing was changed"
note "latest release: $TAG (${WANT:0:12})"

# 3. Save the stable channel in every home that can start an update, BEFORE origin changes.
#    Without the record an install pointed at a fork follows a branch named main, and one
#    pointed at the official repository refuses to move back to an older release.
say "Saving the stable update channel"
for name in "${PROFILES[@]}"; do
  "$LAUNCHER" -p "$name" update --set-channel stable >/dev/null \
    || die "could not save the update channel for profile $name; origin was not changed"
  [ "$(record "$name" channel)" = stable ] && [ "$(record "$name" path)" = "$ROOT" ] \
    || die "the stable channel record for this install ($INSTALL_ID, $ROOT) did not arrive in profile $name; origin was not changed"
  note "profile $name: stable (install $INSTALL_ID)"
done

# 4. Point origin at the target and check the release again through origin itself.
say "Setting origin to $TARGET_URL"
git -C "$ROOT" remote set-url origin "$TARGET_URL"
restore_origin() {
  git -C "$ROOT" remote set-url origin "$OLD_URL"
  die "$1. origin was set back to $OLD_URL; the checkout was not moved"
}
[ "$(git -C "$ROOT" remote get-url origin)" = "$TARGET_URL" ] || restore_origin "origin's effective fetch URL is not $TARGET_URL"
[ "$(remote_tag_commit origin "$TAG" "$ROOT")" = "$WANT" ] || restore_origin "origin does not serve $TAG at ${WANT:0:12}"
# Release tags, create-only: the same fetch every update ends with. A local tag that differs
# from the remote one makes git refuse, and then this stops rather than replace it.
GIT_TERMINAL_PROMPT=0 git -C "$ROOT" fetch --quiet --no-tags origin 'refs/tags/v*:refs/tags/v*' \
  || restore_origin "could not fetch the release tags from origin (a local tag that differs from the remote one is never replaced)"
[ "$(git -C "$ROOT" rev-parse --verify --quiet "refs/tags/$TAG^{commit}")" = "$WANT" ] \
  || restore_origin "the local tag $TAG is not the commit origin serves"
# Never onto an older official base: what a newer release wrote (config version, database) is
# not promised to be readable by older code, and Hermes does not support downgrades. The base of
# a commit is the newest vX.Y.Z tag merged into it, as `hermes --version` derives it.
# v0.0.N tags are builds of the distribution repository, never an official base.
release_base() { git -C "$ROOT" tag --merged "$1" 2>/dev/null | grep -E "$RELEASE_RE" | grep -v '^v0\.0\.' | sort -V | tail -n 1; }
NOW_BASE="$(release_base HEAD || true)"
NEW_BASE="$(release_base "$WANT" || true)"
if [ -n "$NOW_BASE" ] && [ -n "$NEW_BASE" ] && [ "$NOW_BASE" != "$NEW_BASE" ] \
   && [ "$(printf '%s\n%s\n' "$NOW_BASE" "$NEW_BASE" | sort -V | tail -n 1)" = "$NOW_BASE" ]; then
  restore_origin "$TARGET_NAME $TAG is based on official $NEW_BASE, which is older than the $NOW_BASE installed here. Moving would run older code on data $NOW_BASE has already written, and Hermes does not support downgrades. Run $SELF again once a release based on $NOW_BASE or newer is published"
fi

# 5. The normal update does the move.
say "Running hermes -p default update --yes"
UPDATE_LOG="$HOME_DIR/logs/update.log"   # the updater mirrors its output there
log_start="$( { [ -f "$UPDATE_LOG" ] && wc -c < "$UPDATE_LOG"; } || echo 0)"
update_rc=0
hermes_root update --yes || update_rc=$?
[ "$update_rc" -eq 0 ] || die "hermes update failed (exit $update_rc, above). origin now points at $TARGET_URL and the stable channel is saved, so running \`hermes -p default update\` again continues; to go back instead: git -C $ROOT remote set-url origin $OLD_URL && hermes -p default update"

# 6. The end state.
say "Checking the result"
problems=0
bad() { printf '  ✗ %s\n' "$*" >&2; problems=$((problems + 1)); }
ok() { printf '  ✓ %s\n' "$*"; }
head_sha="$(git -C "$ROOT" rev-parse HEAD)"
if [ "$head_sha" = "$WANT" ]; then
  ok "checkout is at $TAG (${WANT:0:12})"
else
  # Was another release promoted between the lookup and the update?
  now_tag="$(latest_release "$TARGET_REPO" 2>/dev/null || true)"
  now_want="$([ -z "$now_tag" ] || remote_tag_commit origin "$now_tag" "$ROOT")"
  if [ -n "$now_want" ] && [ "$head_sha" = "$now_want" ]; then
    ok "checkout is at $now_tag (${now_want:0:12}): the latest release changed from $TAG to $now_tag during the switch"
    TAG="$now_tag" WANT="$now_want"
  else
    bad "checkout is at ${head_sha:0:12}; this script announced $TAG (${WANT:0:12}) and the latest release is now ${now_tag:-unknown} (${now_want:0:12})"
  fi
fi
if [ -z "$(git -C "$ROOT" status --porcelain)" ]; then ok "checkout is clean"; else bad "checkout has local changes after the update"; fi
fetch_url="$(git -C "$ROOT" remote get-url origin)"
if [ "$(git -C "$ROOT" config --get remote.origin.url)" = "$TARGET_URL" ] && [ "$fetch_url" = "$TARGET_URL" ]; then ok "origin = $TARGET_URL (fetch URL)"; else bad "origin fetch URL is $fetch_url"; fi
if [ "$(git -C "$ROOT" remote)" = origin ]; then ok "one git remote"; else bad "git remotes: $(git -C "$ROOT" remote | tr '\n' ' ')"; fi
base="$(release_base "$WANT" || true)"
if [ -n "$base" ]; then
  distance="$(git -C "$ROOT" rev-list --count "refs/tags/$base..$WANT")"
  expected="${base#v}"; [ "$distance" -eq 0 ] || expected="${base#v}+$distance"
  version="$("$LAUNCHER" --version 2>/dev/null | grep -m 1 '^Hermes Agent v' || true)"
  case "$version" in
    "Hermes Agent v$expected "*|"Hermes Agent v$expected."*) ok "$version (base $base, $distance commit(s) on top)" ;;
    *) bad "hermes --version prints '${version:-nothing}', expected v$expected (base $base + $distance)" ;;
  esac
else
  bad "no official release tag is merged into $TAG, so the version cannot be checked"
fi
for name in "${PROFILES[@]}"; do
  [ "$(record "$name" channel)" = stable ] || bad "profile $name lost its stable channel record"
done
state after
[ "$problems" -eq 0 ] || die "$problems check(s) failed (see above)"
owed="$(tail -c +"$((log_start + 1))" "$UPDATE_LOG" 2>/dev/null | sed -n "s/^.*Update follow-up '\([A-Za-z0-9_]*\)' did not finish: .*$/\1/p" | sort -u | tr '\n' ' ' || true)"
if [ -n "$owed" ]; then
  printf '%s: checkout switched to %s; runtime not fully verified: the update still owes: %s(run `hermes -p default update` again to finish them)\n' "$SELF" "$TAG" "$owed" >&2
  exit 3
fi
say "Done: this install now follows $TARGET_NAME ($TARGET_REPO, stable channel)."
one_record || note "A profile created later has no channel record: run $SELF again after creating one."
note "Restart the Desktop app and any gateway that was not restarted by the update."
