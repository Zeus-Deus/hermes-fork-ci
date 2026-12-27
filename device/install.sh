#!/usr/bin/env bash
# install.sh: put the patched Hermes build on a machine that has no Hermes yet.
#
#   install.sh [--tag vX.Y.Z] [--desktop] [installer flags, see below]
#
# It only wraps official commands. By hand it is (TAG = the latest release tag of REPO, SHA = the
# commit that tag names):
#
#   curl -fsSL https://raw.githubusercontent.com/REPO/SHA/scripts/install.sh | HERMES_REPO_URL=https://github.com/REPO.git bash -s -- --branch TAG && ~/.hermes/hermes-agent/.hermes/bin/hermes -p default update --set-channel stable
#
# What it does, in order:
#   1. finds the latest published release of the distribution repository, or takes --tag (and
#      says so when that tag is not the published latest release);
#   2. resolves the tag to its commit on the repository and downloads the official installer
#      script from that exact commit;
#   3. runs it pointed at the distribution repository and pinned to the tag with --branch;
#   4. saves the "stable" update channel in the default profile, so `hermes update` and the
#      update button follow the distribution repository's latest release from then on;
#   5. checks the result: the commit, the origin fetch URL, one git remote, this install's channel
#      record, and the version <official base>+<commits on top of it>.
#
# Installer flags passed through: --skip-setup, --non-interactive, --skip-browser (--no-playwright),
# --skip-computer-use, --verbose, --desktop (= --include-desktop), --dir PATH. Anything else is
# refused: it could override the pinned build, the home or the installer stage. Another home: set
# HERMES_HOME (never a named profile's directory).
# Never --channel: with a non-official repository the official installer asks the official
# repository for the tag name and would install unpatched code.
# Exit 3: installed, but the install still owes a follow-up step (it says which).
#
# Already have Hermes on this machine? Use to-fork.sh instead: it keeps the install in place.
set -euo pipefail

# The distribution repository (GitHub owner/repo). Override with HERMES_FORK_REPO.
DEFAULT_REPO="Zeus-Deus/hermes-fork"

REPO="${HERMES_FORK_REPO:-$DEFAULT_REPO}"
# Rehearsal only: clone from this git URL instead of GitHub (--tag is then required).
CLONE_URL="${HQ_DIST_URL:-https://github.com/$REPO.git}"
TAG=""
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
INSTALL_DIR="${HERMES_INSTALL_DIR:-}"
EXTRA=()
RELEASE_RE='^v(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'

say() { printf '==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
valid_tag() { printf '%s' "$1" | grep -Eq "$RELEASE_RE"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --tag) [ $# -ge 2 ] || die "--tag needs a value"; TAG="$2"; shift 2 ;;
    --desktop|--include-desktop|-IncludeDesktop) EXTRA+=(--include-desktop); shift ;;
    --skip-setup|--non-interactive|-NonInteractive|--skip-browser|--no-playwright|-SkipBrowser|\
    --skip-computer-use|-SkipComputerUse|--verbose|-Verbose) EXTRA+=("$1"); shift ;;
    --dir) [ $# -ge 2 ] && [ -n "$2" ] && [ "${2#-}" = "$2" ] || die "--dir needs a path"; INSTALL_DIR="$2"; EXTRA+=("$1" "$2"); shift 2 ;;
    -h|--help) [ ! -f "$0" ] || sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "$1 is not accepted here (it could override the pinned build, the home or the installer stage). Allowed: --tag, --desktop, --skip-setup, --non-interactive, --skip-browser, --skip-computer-use, --verbose, --dir (another home: set HERMES_HOME)" ;;
  esac
done
INSTALL_DIR="${INSTALL_DIR:-$HOME_DIR/hermes-agent}"

printf '%s' "$REPO" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' || die "HERMES_FORK_REPO must be owner/repo, not '$REPO'"
command -v git >/dev/null 2>&1 || die "git is required"
command -v curl >/dev/null 2>&1 || die "curl is required"
for var in GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
           GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT; do
  [ -z "${!var:-}" ] || die "$var is set in the environment; unset it and run again"
done
case "$HOME_DIR" in */profiles/*) die "HERMES_HOME points at a named profile ($HOME_DIR); unset it and run again" ;; esac
if [ -e "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
  die "$INSTALL_DIR already exists. This script is for a machine without Hermes; switch an existing install in place with to-fork.sh"
fi
effective="$(git ls-remote --get-url "$CLONE_URL" 2>/dev/null || true)"
[ "$effective" = "$CLONE_URL" ] || die "a git url.<base>.insteadOf rule rewrites $CLONE_URL to '$effective'; remove it and run again"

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
    printf 'install.sh: %s has no published release (or the repository does not exist).\n' "$repo" >&2
    return 1
  fi
  if [ "$status" = 403 ] || [ "$status" = 429 ]; then
    printf 'install.sh: GitHub refused the release lookup (HTTP %s): the anonymous limit is 60 requests per hour per address. Trying the website instead; set GH_TOKEN to avoid this.\n' "$status" >&2
  fi
  tag="$(curl -fsSI --connect-timeout 10 --max-time 30 "https://github.com/$repo/releases/latest" 2>/dev/null \
    | tr -d '\r' | sed -n 's#^[Ll]ocation:.*/releases/tag/\([^/]*\)$#\1#p' | tail -n 1)"
  if valid_tag "$tag"; then printf '%s' "$tag"; return 0; fi
  printf 'install.sh: could not find the latest release of %s (api.github.com answered HTTP %s). Wait an hour, set GH_TOKEN, or pass --tag.\n' "$repo" "$status" >&2
  return 1
}

if [ -z "$TAG" ]; then
  [ -z "${HQ_DIST_URL:-}" ] || die "HQ_DIST_URL is set: pass --tag (there is no release list to ask)"
  say "Looking up the latest release of $REPO"
  TAG="$(latest_release "$REPO")" || exit 1
  note "latest published release: $TAG"
else
  valid_tag "$TAG" || die "'$TAG' is not a release tag (expected vX.Y.Z)"
  if [ -z "${HQ_DIST_URL:-}" ]; then
    latest="$(latest_release "$REPO" 2>/dev/null || true)"
    if [ "$latest" = "$TAG" ]; then
      note "$TAG (--tag) is the published latest release"
    else
      note "warning: $TAG (--tag) is not the published latest stable release (that is ${latest:-unknown}). The install is pinned to $TAG now; its first \`hermes update\` moves it to the latest release."
    fi
  else
    note "$TAG (--tag) from $CLONE_URL: there is no release list to compare it with"
  fi
fi
valid_tag "$TAG" || die "'$TAG' is not a release tag (expected vX.Y.Z)"

say "Checking that $TAG exists on $CLONE_URL"
refs="$(GIT_TERMINAL_PROMPT=0 git ls-remote --tags "$CLONE_URL" "refs/tags/$TAG" "refs/tags/$TAG^{}")" \
  || die "could not read tags from $CLONE_URL"
WANT="$(printf '%s\n' "$refs" | awk -v t="refs/tags/$TAG" '$2 == t "^{}" { peeled = $1 } $2 == t { plain = $1 } END { print (peeled != "" ? peeled : plain) }')"
printf '%s' "$WANT" | grep -Eq '^[0-9a-f]{40}$' || die "$CLONE_URL has no tag $TAG"
note "$TAG is commit $WANT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
INSTALLER="$WORK/install.sh"
say "Fetching the official installer script from commit ${WANT:0:12} ($TAG)"
if [ -z "${HQ_DIST_URL:-}" ]; then
  # By commit, not by tag name: the bytes that run are those of the commit verified above.
  curl -fsSL --retry 4 --retry-connrefused --connect-timeout 10 --max-time 120 \
    "https://raw.githubusercontent.com/$REPO/$WANT/scripts/install.sh" -o "$INSTALLER" \
    || die "could not download scripts/install.sh at $WANT from $REPO"
else
  git init -q "$WORK/src"
  git -C "$WORK/src" fetch -q --depth 1 "$CLONE_URL" "refs/tags/$TAG" || die "could not fetch $TAG from $CLONE_URL"
  [ "$(git -C "$WORK/src" rev-parse 'FETCH_HEAD^{commit}')" = "$WANT" ] || die "$TAG moved while it was being read"
  git -C "$WORK/src" show "$WANT:scripts/install.sh" > "$INSTALLER" || die "$TAG has no scripts/install.sh"
  rm -rf "$WORK/src"
fi
head -n 1 "$INSTALLER" | grep -q '^#!' && grep -q 'HERMES_REPO_URL' "$INSTALLER" \
  || die "what was downloaded is not the Hermes installer"

say "Running the official installer: $CLONE_URL at $TAG into $INSTALL_DIR"
LOG="$HOME_DIR/logs/install.log"
log_start="$( { [ -f "$LOG" ] && wc -c < "$LOG"; } || echo 0)"
# HERMES_INSTALL_CHANNEL would switch the installer to its own release lookup (see the header).
# The pin comes last, after the (allowlisted) flags.
# Its output is also kept, to find follow-up steps the install still owes (setup prompts read
# /dev/tty, so this changes only colours and verbosity).
set +e
env -u HERMES_INSTALL_CHANNEL HERMES_REPO_URL="$CLONE_URL" HERMES_HOME="$HOME_DIR" \
  bash "$INSTALLER" ${EXTRA[@]+"${EXTRA[@]}"} --branch "$TAG" 2>&1 | tee "$WORK/installer.out"
installer_rc="${PIPESTATUS[0]}"
set -e
[ "$installer_rc" -eq 0 ] || die "the official installer failed (its log: $LOG). What it created under $HOME_DIR stays; fix the cause, delete $INSTALL_DIR and run this script again"

[ -d "$INSTALL_DIR" ] || die "the installer finished but $INSTALL_DIR is missing"
INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"
LAUNCHER="$INSTALL_DIR/.hermes/bin/hermes"
[ -x "$LAUNCHER" ] || die "the installer finished but $LAUNCHER is missing"
hermes_at() { HERMES_HOME="$HOME_DIR" "$LAUNCHER" "$@"; }
INSTALL_ID="$(hermes_at -p default update --install-id | tail -n 1)"
[ "$INSTALL_ID" = "$(sha16 "$INSTALL_DIR")" ] \
  || die "the launcher reports install id '$INSTALL_ID', but $INSTALL_DIR is $(sha16 "$INSTALL_DIR")"
# This install's record for one home, read with the release's own config reader. Since official
# 1.0.0 one record in the root home serves every profile and a named profile's own entry is ignored;
# older releases read each home's own.
one_record() { grep -q '^def channel_config_path' "$INSTALL_DIR/hermes_cli/update_channel.py" 2>/dev/null; }
record() {
  local home="$1"
  if one_record; then home=default; fi
  hermes_at -p "$home" config get "update.installs.$INSTALL_ID.$2" 2>/dev/null | tail -n 1
}
PROFILES=(default)
for dir in "$HOME_DIR"/profiles/*/; do
  [ -d "$dir" ] && PROFILES+=("$(basename "$dir")")
done
say "Saving the stable update channel"
for name in "${PROFILES[@]}"; do
  hermes_at -p "$name" update --set-channel stable > /dev/null || die "could not save the update channel for profile $name"
done

say "Checking the result"
problems=0
bad() { printf '  ✗ %s\n' "$*" >&2; problems=$((problems + 1)); }
ok() { printf '  ✓ %s\n' "$*"; }
head_sha="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
if [ "$head_sha" = "$WANT" ]; then ok "checkout is at $TAG (${WANT:0:12})"; else bad "checkout is at ${head_sha:0:12}, but $TAG is ${WANT:0:12}"; fi
remotes="$(git -C "$INSTALL_DIR" remote | tr '\n' ' ' | sed 's/ $//')"
if [ "$remotes" = origin ]; then ok "one git remote"; else bad "git remotes are '$remotes', expected only origin"; fi
fetch_url="$(git -C "$INSTALL_DIR" remote get-url origin 2>/dev/null || true)"
if [ "$fetch_url" = "$CLONE_URL" ] && [ "$(git -C "$INSTALL_DIR" config --get remote.origin.url)" = "$CLONE_URL" ]; then
  ok "origin = $CLONE_URL (fetch URL)"
else
  bad "origin fetch URL is '$fetch_url', expected $CLONE_URL"
fi
for name in "${PROFILES[@]}"; do
  if [ "$(record "$name" channel)" = stable ] && [ "$(record "$name" path)" = "$INSTALL_DIR" ]; then
    ok "stable channel saved for this install ($INSTALL_ID) in profile $name"
  else
    bad "no stable channel record for this install ($INSTALL_ID) in profile $name"
  fi
done
base="$(git -C "$INSTALL_DIR" tag --merged "$WANT" | grep -E "$RELEASE_RE" | grep -v '^v0\.0\.' | sort -V | tail -n 1 || true)"
version="$(hermes_at --version 2>/dev/null | grep -m 1 '^Hermes Agent v' || true)"
if [ -z "$base" ]; then
  bad "version reads '${version:-nothing}': no official release tag is merged into $TAG (the base tag is missing from $REPO)"
else
  distance="$(git -C "$INSTALL_DIR" rev-list --count "refs/tags/$base..$WANT")"
  expected="${base#v}"; [ "$distance" -eq 0 ] || expected="${base#v}+$distance"
  case "$version" in
    "Hermes Agent v$expected "*|"Hermes Agent v$expected."*) ok "$version (base $base, $distance commit(s) on top)" ;;
    *) bad "hermes --version prints '${version:-nothing}', expected v$expected (base $base + $distance)" ;;
  esac
fi
[ "$problems" -eq 0 ] || die "the install finished but $problems check(s) failed (see above)"
owed="$({ cat "$WORK/installer.out"; tail -c +"$((log_start + 1))" "$LOG" 2>/dev/null; } | sed -n "s/^.*Update follow-up '\([A-Za-z0-9_]*\)' did not finish: .*$/\1/p" | sort -u | tr '\n' ' ' || true)"
if [ -n "$owed" ]; then
  printf 'install.sh: installed %s; runtime not fully verified: the install still owes: %s(run `hermes -p default update` to finish them)\n' "$TAG" "$owed" >&2
  exit 3
fi
say "Done. Updates from now on: \`hermes update\` or the update button."
one_record || note "A profile created later has no channel record: run to-fork.sh once after creating one."
