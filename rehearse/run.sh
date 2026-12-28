#!/usr/bin/env bash
# run.sh: rehearse a build in throwaway containers, on the lab machine itself.
#
#   run.sh <stage> <tag> <dist owner/repo> <upstream owner/repo> <base tag> <tip sha>
#
#   stage candidate   before the release is promoted: install the build, use it, switch to
#                     official, read and continue the data with official; compare the shape of
#                     what the build wrote with what official writes for the same use.
#   stage published   after promotion (needs the real GitHub release): official -> build with
#                     existing data, previous build -> this build, and the missing-record case.
#   stage lifecycle   the whole life of a device against a SIMULATED GitHub (fakegh.py): fresh
#                     install, official first and round trips, build N -> N+1 through every
#                     update surface (CLI, backend HTTP routes, Desktop hand-off), official
#                     moving ahead, the repository disappearing, unpublished releases. Needs
#                     no GitHub repository: the build comes from HQ_DIST_URL (default
#                     $HERMES_FORK_LAB/dist.git), official from HQ_UPSTREAM_MIRROR (default
#                     $HERMES_FORK_LAB/mirror.git).
#
# Exit 0 only if every check passed. Prints one line per check; the full output of every
# container is in the log file named at the end. See README.md.
#
# Needs: bash, git, curl, python3, rootless podman. This directory must sit next to device/.
# Everything it creates lives under $HERMES_FORK_LAB (default ~/.cache/hermes-fork-lab):
#   rehearse-homes/<run id>/   one fresh HOME per scenario; deleted on success, kept on failure
#   rehearse-logs/<run id>.log the full log; always kept (candidate: plus the two shape files)
#
# Environment:
#   HQ_DIST_URL=<git url>   development: clone the build from here instead of GitHub
#                           (a file:// URL is mounted read-only into the containers)
#   HQ_REHEARSE_READONLY_TOKEN  optional: a GitHub token WITHOUT scopes, passed into the
#                           containers for API lookups (or the first line of
#                           $HERMES_FORK_LAB/github-token). GH_TOKEN / GITHUB_TOKEN of the calling
#                           shell are never passed: the containers run candidate code. Without a
#                           token GitHub allows 60 requests per hour per address; candidate needs
#                           about 15, published about 30.
#   HQ_REHEARSE_ONLY=a,b    development: run only these scenarios
#   HQ_REHEARSE_STOP_BEFORE_SWITCH=1   development: official-to-fork stops before to-fork.sh
#   HQ_UPSTREAM_MIRROR=<bare repo>     lifecycle: the official repository to simulate
set -uo pipefail

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
[ $# -eq 6 ] || usage
STAGE="$1" TAG="$2" DIST="$3" UPSTREAM="$4" BASE="$5" TIP="$6"
# Shadow uses the same simulated GitHub, but exercises the data/shape gate too.
SHADOW=false
if [ "$STAGE" = shadow ]; then SHADOW=true; STAGE=lifecycle; fi
case "$STAGE" in candidate|published|lifecycle) ;; *) usage ;; esac
tag_re='^v(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
repo_re='^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
[[ "$TAG" =~ $tag_re && "$BASE" =~ $tag_re && "$DIST" =~ $repo_re && "$UPSTREAM" =~ $repo_re && "$TIP" =~ ^[0-9a-f]{40}$ ]] || usage

HERE="$(cd "$(dirname "$0")" && pwd -P)"
DEVICE="$(cd "$HERE/.." && pwd -P)/device"
LAB="${HERMES_FORK_LAB:-$HOME/.cache/hermes-fork-lab}"
DIST_URL="${HQ_DIST_URL:-https://github.com/$DIST.git}"
UPSTREAM_URL="https://github.com/$UPSTREAM.git"
if [ "$STAGE" = lifecycle ]; then
  # Nothing on the real GitHub is used: both repositories are local bare repositories that the
  # simulated GitHub serves under their real names.
  DIST_URL="${HQ_DIST_URL:-file://$LAB/dist.git}"
  MIRROR="${HQ_UPSTREAM_MIRROR:-$LAB/mirror.git}"
  case "$DIST_URL" in file://*) DIST_PATH="${DIST_URL#file://}" ;; *) printf 'run.sh: lifecycle needs a file:// HQ_DIST_URL\n' >&2; exit 2 ;; esac
  UPSTREAM_URL="file://$MIRROR"
fi
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$STAGE-$TAG-$$"
RUN_DIR="$LAB/rehearse-homes/$RUN_ID"
LOG_DIR="$LAB/rehearse-logs"
LOG="$LOG_DIR/$RUN_ID.log"
CPUS="${HQ_REHEARSE_CPUS:-4}"
MEMORY="${HQ_REHEARSE_MEMORY:-8g}"
SCENARIO_TIMEOUT=3600
CONTAINERS=()
export GIT_TERMINAL_PROMPT=0   # a missing or private repository must fail, not ask for a password

say() { printf '%s\n' "$*" | tee -a "$LOG"; }
die() { printf 'run.sh: %s\n' "$*" >&2; exit 1; }
for tool in git curl python3 podman; do command -v "$tool" >/dev/null 2>&1 || die "$tool is required on the lab machine"; done
[ -f "$DEVICE/install.sh" ] && [ -f "$DEVICE/to-fork.sh" ] && [ -f "$DEVICE/to-official.sh" ] \
  || die "device/ must sit next to rehearse/ (looked in $DEVICE)"
mkdir -p "$RUN_DIR/host/checks" "$LOG_DIR" || die "cannot create $RUN_DIR"
: > "$LOG"
free_kb="$(df -Pk "$LAB" | awk 'NR == 2 { print $4 }')"
[ "${free_kb:-0}" -gt 10485760 ] || die "less than 10 GB free under $LAB (each scenario needs about 3 GB)"

# The scripts as they are now: a copy, so a later copy by hq cannot change a running rehearsal.
mkdir -p "$RUN_DIR/scripts"
cp -R "$HERE" "$RUN_DIR/scripts/rehearse" && cp -R "$DEVICE" "$RUN_DIR/scripts/device" || die "cannot copy the scripts"

LC_IMAGE=""
cleanup() {
  local name
  for name in ${CONTAINERS[@]+"${CONTAINERS[@]}"}; do podman rm -f "$name" >/dev/null 2>&1 || true; done
  [ -z "$LC_IMAGE" ] || podman rmi -f "$LC_IMAGE" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'say "interrupted"; exit 130' INT TERM

HN=0
host_check() {  # host_check PASS|FAIL|INFO <title> [evidence]
  HN=$((HN + 1))
  local base
  base="$(printf '%s/host/checks/%s-%03d' "$RUN_DIR" "${HOST_GROUP:-preflight}" "$HN")"
  printf '%s\n' "$1" > "$base.status"
  printf '%s\n' "$2" > "$base.title"
  [ -z "${3:-}" ] || printf '%s\n' "$3" > "$base.evidence"
}
tag_refs() { git ls-remote --tags "$1" "refs/tags/$2" "refs/tags/$2^{}" 2>/dev/null | sort -k2; }
peeled() { awk -v t="refs/tags/$1" '$2 == t "^{}" { p = $1 } $2 == t { q = $1 } END { print (p != "" ? p : q) }'; }
wanted() { [ -z "${HQ_REHEARSE_ONLY:-}" ] || case ",$HQ_REHEARSE_ONLY," in *",$1,"*) ;; *) return 1 ;; esac; }

say "Rehearsal: $STAGE $TAG (base $BASE, tip ${TIP:0:12}) from $DIST_URL"
say "Run $RUN_ID, log $LOG"
STARTED_AT="$(date +%s)"
if [ "$STAGE" = lifecycle ]; then
  say "Simulated GitHub: $DIST served from $DIST_PATH, $UPSTREAM from $MIRROR (copies with extra tags)."
elif [ -n "${HQ_DIST_URL:-}" ]; then
  say "Development run: the build is cloned from HQ_DIST_URL, not from GitHub."
fi

# ---- preflight (no container) -----------------------------------------------------------------

if diff <(sed -n '/^# ---- everything below is identical/,$p' "$DEVICE/to-fork.sh") \
        <(sed -n '/^# ---- everything below is identical/,$p' "$DEVICE/to-official.sh") > "$RUN_DIR/host/body.diff" 2>&1 \
   && grep -q '^# ---- everything below is identical' "$DEVICE/to-fork.sh"; then
  host_check PASS "to-fork.sh and to-official.sh share one body"
else
  host_check FAIL "to-fork.sh and to-official.sh share one body" "$(head -n 20 "$RUN_DIR/host/body.diff")"
fi
dist_tag="$(tag_refs "$DIST_URL" "$TAG")"
if [ "$(printf '%s\n' "$dist_tag" | peeled "$TAG")" = "$TIP" ]; then
  host_check PASS "$TAG in the build repository is the commit ${TIP:0:12}"
  TAG_OK=true
else
  host_check FAIL "$TAG in the build repository is the commit ${TIP:0:12}" "git ls-remote $DIST_URL says:
${dist_tag:-(no such tag, or the repository cannot be read)}"
  TAG_OK=false
fi
dist_base="$(tag_refs "$DIST_URL" "$BASE")"
upstream_base="$(tag_refs "$UPSTREAM_URL" "$BASE")"
if [ -n "$upstream_base" ] && [ "$dist_base" = "$upstream_base" ]; then
  host_check PASS "$BASE in the build repository is upstream's tag, object and commit ($(printf '%s\n' "$upstream_base" | peeled "$BASE" | cut -c1-12))"
else
  host_check FAIL "$BASE in the build repository is upstream's tag, object and commit" "build repository:
${dist_base:-(none)}
$UPSTREAM:
${upstream_base:-(none)}"
fi

# ---- containers -------------------------------------------------------------------------------

IMAGE="localhost/hermes-fork-rehearse:$(sha256sum "$HERE/Containerfile" | cut -c1-12)"
ensure_image() {
  podman image exists "$IMAGE" && return 0
  say "Building the container image $IMAGE (first run only)…"
  podman build -t "$IMAGE" -f "$HERE/Containerfile" "$HERE" >> "$LOG" 2>&1
}

SCENARIO_IMAGE="" SCENARIO_SCRIPT=inside.sh EXTRA_RUN_ARGS=()
# Some hosted runners answer api.github.com with 127.0.0.2 from a resolver of their own (127.0.0.100). A container
# gets that answer through podman's DNS forwarder, and there the address is the container itself. The upstream
# resolvers in the same files give the real address. The simulated GitHub sets its names with --add-host instead.
upstream_resolvers() {  # upstream_resolvers <resolv.conf>...: at most three nameservers that are not this machine
  cat "$@" 2>/dev/null | awk '$1 == "nameserver" && $2 !~ /^(127\.|::1$|fe80:)/ && !seen[$2]++ && n++ < 3 { print $2 }'
}
if [ "$STAGE" != lifecycle ]; then
  for server in $(upstream_resolvers /run/systemd/resolve/resolv.conf /etc/resolv.conf); do
    EXTRA_RUN_ARGS+=(--dns "$server")
  done
fi
run_scenario() {  # run_scenario <name> [extra podman args]: one container, fresh HOME, full output to a part log
  local name="$1" container="hfr-$RUN_ID-$1" mounts=()
  shift
  mkdir -p "$RUN_DIR/$name/home"
  case "$DIST_URL" in
    file://*) mounts=(-v "${DIST_URL#file://}:${DIST_URL#file://}:ro") ;;
  esac
  podman run --rm --name "$container" --timeout "$SCENARIO_TIMEOUT" \
    --userns=keep-id --user "$(id -u):$(id -g)" \
    --passwd-entry "tester:*:$(id -u):$(id -g):tester:/home/tester:/bin/bash" --group-entry "tester:x:$(id -g):" \
    --cpus "$CPUS" --memory "$MEMORY" --pids-limit 4096 \
    -v "$RUN_DIR/$name/home:/home/tester" -v "$RUN_DIR/scripts:/scripts:ro" ${mounts[@]+"${mounts[@]}"} \
    -e HOME=/home/tester -e USER=tester -e LANG=C.UTF-8 -e GIT_TERMINAL_PROMPT=0 -w /home/tester \
    -e R_STAGE="$STAGE" -e R_TAG="$TAG" -e R_DIST="$DIST" -e R_UPSTREAM="$UPSTREAM" -e R_BASE="$BASE" -e R_TIP="$TIP" \
    -e R_DIST_URL="${INNER_DIST_URL:-$DIST_URL}" -e R_PREV="${PREV:-}" -e R_STOP_BEFORE_SWITCH="${HQ_REHEARSE_STOP_BEFORE_SWITCH:-}" \
    ${INNER_HQ_DIST_URL:+-e HQ_DIST_URL="$INNER_HQ_DIST_URL"} ${GH_TOKEN:+-e GH_TOKEN="$GH_TOKEN"} \
    ${EXTRA_RUN_ARGS[@]+"${EXTRA_RUN_ARGS[@]}"} \
    "${SCENARIO_IMAGE:-$IMAGE}" bash "/scripts/rehearse/$SCENARIO_SCRIPT" "$name" > "$LOG_DIR/$RUN_ID.$name.part" 2>&1
  printf 'container exit: %s\n' "$?" >> "$LOG_DIR/$RUN_ID.$name.part"
}

SCENARIOS=()
source "$RUN_DIR/scripts/rehearse/lanes.sh" || die "cannot load the rehearsal scheduler"

# GitHub API quota: the updater inside the containers resolves releases through api.github.com
# and fails closed when the hourly limit is spent. Better to say so now than after ten minutes.
INNER_HQ_DIST_URL="${HQ_DIST_URL:-}" INNER_DIST_URL=""
if [ "$STAGE" = lifecycle ]; then
  # Inside the lifecycle containers the build lives where devices look for it: on "GitHub".
  INNER_HQ_DIST_URL="" INNER_DIST_URL="https://github.com/$DIST.git"
fi
# The containers run the candidate's code with network access: they never get the maintainer's
# own token (GH_TOKEN / GITHUB_TOKEN of this shell, often a `gh` login with write access). Only a
# token made for this purpose, without scopes, is passed: $LAB/github-token or
# HQ_REHEARSE_READONLY_TOKEN. The lifecycle stage needs none (its GitHub is simulated).
GH_TOKEN="${HQ_REHEARSE_READONLY_TOKEN:-}"
if [ -z "$GH_TOKEN" ] && [ -r "$LAB/github-token" ]; then GH_TOKEN="$(head -n 1 "$LAB/github-token" | tr -d '[:space:]')"; fi
[ "$STAGE" != lifecycle ] || GH_TOKEN=""
[ "$STAGE" = candidate ] && NEED=20 || NEED=35
QUOTA_OK=true
[ "$STAGE" != lifecycle ] || NEED=0   # every GitHub API call goes to the simulated GitHub
[ "$NEED" -eq 0 ] || quota="$(curl -fsS --connect-timeout 10 --max-time 20 ${GH_TOKEN:+-H "Authorization: Bearer $GH_TOKEN"} https://api.github.com/rate_limit 2>/dev/null \
  | python3 -c 'import json, sys, time
core = json.load(sys.stdin)["resources"]["core"]
print(core["remaining"], core["limit"], max(1, int((core["reset"] - time.time()) / 60) + 1))' 2>/dev/null)" || quota=""
if [ "$NEED" -eq 0 ]; then
  :
elif [ -z "$quota" ]; then
  host_check INFO "could not read the GitHub API quota; if the updater steps fail with 'could not resolve', that is why"
else
  set -- $quota
  if [ "$1" -ge "$NEED" ]; then
    host_check PASS "GitHub API quota: $1 of $2 requests left this hour (about $NEED needed)"
  else
    QUOTA_OK=false
    host_check FAIL "GitHub API quota: about $NEED requests needed" "only $1 of $2 are left for this address; the limit resets in $3 minute(s).
Run again then, or put a GitHub token (no scopes needed) in GH_TOKEN or in $LAB/github-token. Nothing was run."
  fi
fi

# ---- lifecycle: simulated GitHub, throwaway CA, repositories with the extra tags ----------------

LC_SCENARIOS_PAIRS=("lc-a-fresh-fork lc-b-official-first" "lc-c-cli lc-c-http" "lc-c-desktop lc-d-official-moves"
                    "lc-e-fork-gone lc-f-never")

lc_fail() { host_check FAIL "$1" "${2:-}"; return 1; }

lifecycle_prepare() {
  HOST_GROUP=lifecycle
  local gh="$RUN_DIR/gh" tls="$RUN_DIR/scripts/tls" ca="$RUN_DIR/ca" ctx="$RUN_DIR/image" repo
  local who=(-c user.name=hermes-fork-rehearsal -c user.email=rehearsal@invalid)
  command -v openssl > /dev/null 2>&1 || { lc_fail "openssl is available on the lab machine (throwaway CA)"; return 1; }
  [ -d "$MIRROR" ] && [ -d "$DIST_PATH" ] || { lc_fail "both bare repositories exist" "$DIST_PATH $MIRROR"; return 1; }

  # Copies that borrow the objects (alternates): the extra tags below never touch the originals.
  mkdir -p "$gh"
  if [ "$SHADOW" = true ]; then
    # Hardlink immutable objects, not refs or config. Refuse shallow sources:
    # tag-pinned partial clients must be able to fetch every advertised root.
    for repo in "$DIST_PATH" "$MIRROR"; do
      test "$(git -C "$repo" rev-parse --is-shallow-repository)" = false || return 1
    done
    git clone -q --mirror --local "$DIST_PATH" "$gh/fork.git" && git clone -q --mirror --local "$MIRROR" "$gh/official.git" || return 1
    for repo in "$gh/fork.git" "$gh/official.git"; do
      git -C "$repo" config --remove-section remote.origin || return 1
      GIT_NO_LAZY_FETCH=1 git -C "$repo" fsck --connectivity-only --no-dangling || return 1
      test ! -s "$repo/objects/info/alternates" || return 1
    done
  else
    git clone -q --bare --shared "$DIST_PATH" "$gh/fork.git" && git clone -q --bare --shared "$MIRROR" "$gh/official.git" \
      || { lc_fail "copies of the two repositories"; return 1; }
  fi
  for repo in "$gh/fork.git" "$gh/official.git"; do
    # What GitHub allows: partial clones and fetching any reachable commit by its SHA.
    git -C "$repo" config uploadpack.allowFilter true
    git -C "$repo" config uploadpack.allowReachableSHA1InWant true
    git -C "$repo" config uploadpack.allowAnySHA1InWant true
  done
  PREV="$(git -C "$gh/fork.git" tag -l 'v0.0.*' | awk -F. -v n="${TAG##*.}" '$3 + 0 < n + 0' | sort -t. -k3,3n | tail -n 1)"
  [ -n "$PREV" ] || { lc_fail "the build repository has a build older than $TAG (needed for N -> N+1)"; return 1; }
  PREV_SHA="$(git -C "$gh/fork.git" rev-parse "refs/tags/$PREV^{commit}")"
  local top n t sha
  top="$(git -C "$gh/fork.git" tag -l 'v0.0.*' | sed 's/^v0\.0\.//' | sort -n | tail -n 1)"
  n=$((top + 1)); TAG_ONLY="v0.0.$n"; PRERELEASE="v0.0.$((n + 1))"; DRAFT="v0.0.$((n + 2))"
  for t in "$TAG_ONLY" "$PRERELEASE" "$DRAFT"; do
    sha="$(GIT_AUTHOR_NAME=hermes-fork-rehearsal GIT_AUTHOR_EMAIL=rehearsal@invalid GIT_COMMITTER_NAME=hermes-fork-rehearsal \
      GIT_COMMITTER_EMAIL=rehearsal@invalid git -C "$gh/fork.git" commit-tree "$TIP^{tree}" -p "$TIP" \
      -m "rehearsal: $t, a build that must never reach a device")" \
      && git -C "$gh/fork.git" "${who[@]}" tag -a "$t" "$sha" -m "$t" || { lc_fail "rehearsal tag $t"; return 1; }
  done
  # A later official release: the next patch number on the mirror's newest main commit.
  local major minor patch
  IFS=. read -r major minor patch <<< "${BASE#v}"
  patch=$((patch + 1))
  while git -C "$gh/official.git" rev-parse -q --verify "refs/tags/v$major.$minor.$patch" > /dev/null; do patch=$((patch + 1)); done
  NEXT_OFFICIAL="v$major.$minor.$patch"
  NEXT_OFFICIAL_SHA="$(git -C "$gh/official.git" rev-parse refs/heads/main)"
  git -C "$gh/official.git" merge-base --is-ancestor "refs/tags/$BASE" "$NEXT_OFFICIAL_SHA" \
    && [ "$NEXT_OFFICIAL_SHA" != "$(git -C "$gh/official.git" rev-parse "refs/tags/$BASE^{commit}")" ] \
    || { lc_fail "the official mirror's main is newer than $BASE (to stand in for $NEXT_OFFICIAL)"; return 1; }
  git -C "$gh/official.git" "${who[@]}" tag -a "$NEXT_OFFICIAL" "$NEXT_OFFICIAL_SHA" -m "$NEXT_OFFICIAL (rehearsal stand-in)" \
    || { lc_fail "rehearsal tag $NEXT_OFFICIAL"; return 1; }

  # The throwaway CA (its key never enters a container) and the server certificate.
  mkdir -p "$tls" "$ca" "$ctx"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=hermes-fork rehearsal CA $$" \
      -keyout "$ca/ca.key" -out "$tls/ca.crt" -addext "basicConstraints=critical,CA:TRUE" \
      -addext "keyUsage=critical,keyCertSign,cRLSign" -addext "subjectKeyIdentifier=hash" > /dev/null 2>&1 \
    && openssl req -newkey rsa:2048 -nodes -subj "/CN=github.com" -keyout "$tls/server.key" -out "$ca/server.csr" > /dev/null 2>&1 \
    && printf 'subjectAltName=DNS:github.com,DNS:api.github.com,DNS:raw.githubusercontent.com\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature,keyEncipherment\nbasicConstraints=critical,CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' > "$ca/ext" \
    && openssl x509 -req -in "$ca/server.csr" -CA "$tls/ca.crt" -CAkey "$ca/ca.key" -CAcreateserial -days 2 \
      -extfile "$ca/ext" -out "$tls/server.crt" > /dev/null 2>&1 \
    || { lc_fail "throwaway CA and server certificate"; return 1; }
  cp "$HERE/Containerfile.lifecycle" "$ctx/Containerfile" && cp "$tls/ca.crt" "$ctx/ca.crt"
  LC_IMAGE="localhost/hermes-fork-rehearse-lifecycle:$(sha256sum "$tls/ca.crt" | cut -c1-12)"
  podman build -q --build-arg BASE="$IMAGE" -t "$LC_IMAGE" "$ctx" >> "$LOG" 2>&1 \
    || { LC_IMAGE=""; lc_fail "the lifecycle image (rehearsal image + throwaway CA) builds" "$(tail -n 10 "$LOG")"; return 1; }

  # Everything this server does not simulate is relayed to the real hosts (toolchain downloads).
  local host address upstream=""
  for host in github.com api.github.com raw.githubusercontent.com; do
    address="$(getent ahostsv4 "$host" | awk 'NR == 1 { print $1 }')"
    [ -n "$address" ] || { lc_fail "the real $host resolves (for downloads the simulation relays)"; return 1; }
    upstream="$upstream $host=$address"
  done
  SCENARIO_IMAGE="$LC_IMAGE" SCENARIO_SCRIPT=lifecycle.sh
  EXTRA_RUN_ARGS=(--init --add-host github.com:127.0.0.1 --add-host api.github.com:127.0.0.1
    --add-host raw.githubusercontent.com:127.0.0.1 --sysctl net.ipv4.ip_unprivileged_port_start=0
    -v "$MIRROR:$MIRROR:ro" -v "$gh:$gh:ro"
    -e R_PREV_SHA="$PREV_SHA" -e R_NEXT_OFFICIAL="$NEXT_OFFICIAL" -e R_NEXT_OFFICIAL_SHA="$NEXT_OFFICIAL_SHA"
    -e R_TAG_ONLY="$TAG_ONLY" -e R_PRERELEASE="$PRERELEASE" -e R_DRAFT="$DRAFT"
    -e FG_REPOS="$DIST=$gh/fork.git $UPSTREAM=$gh/official.git" -e FG_UPSTREAM="${upstream# }")
  if [ "$SHADOW" = true ]; then
    # Bound server-side packing only. Devices refuse injected Git configuration.
    EXTRA_RUN_ARGS+=(-e HQ_SIM_HOSTED=1)
  fi
  host_check PASS "lab prepared: $DIST = $(basename "$DIST_PATH") + rehearsal tags $TAG_ONLY, $PRERELEASE, $DRAFT; $UPSTREAM = $(basename "$MIRROR") + $NEXT_OFFICIAL on ${NEXT_OFFICIAL_SHA:0:12}; previous build $PREV (${PREV_SHA:0:12}); throwaway CA in image $LC_IMAGE"
}

lc_tidy() {  # keep the checks and small logs of a passed scenario, delete its home (about 3 GB)
  local name home kept
  for name in "$@"; do
    home="$RUN_DIR/$name/home"; kept="$RUN_DIR/$name/kept"
    [ -d "$home/rehearsal/checks" ] || continue
    mkdir -p "$kept" && cp -R "$home/rehearsal/checks" "$kept/"
    if [ -f "$kept/checks/$name.done" ] && ! grep -qx FAIL "$kept"/checks/*.status 2>/dev/null; then   # no pipe: with pipefail, grep -q's early exit made "cat | grep -q" report no match
      cp "$home/rehearsal/fakegh/requests.jsonl" "$kept/fakegh-requests.jsonl" 2>/dev/null
      rm -rf "$home" 2>/dev/null || { chmod -R u+rwX "$home" 2>/dev/null; rm -rf "$home"; }
      say "  $name passed; its home was deleted"
    fi
  done
}

lifecycle_stage() {
  lifecycle_prepare || return 0
  local pair
  for pair in "${LC_SCENARIOS_PAIRS[@]}"; do
    # shellcheck disable=SC2086
    together $pair
    # shellcheck disable=SC2086
    lc_tidy $pair
  done
}

SHAPE_LINES=""
if [ "$QUOTA_OK" = false ]; then
  say "Not enough GitHub API quota; no container was started."
elif [ "$TAG_OK" = true ] && ensure_image; then
  if [ "$SHADOW" = true ]; then
    lifecycle_prepare || die 'shadow repositories not prepared'
    case "${HQ_REHEARSE_ONLY:-}" in
      official-to-fork|lc-c-cli|no-record) together "$HQ_REHEARSE_ONLY" ;;
      fork-then-official,official-base) together fork-then-official; together official-base ;;
      *) die 'unknown shadow scenario' ;;
    esac
  elif [ "$STAGE" = lifecycle ]; then
    lifecycle_stage
  elif [ "$STAGE" = candidate ]; then
    together fork-then-official official-base
  fi
  if [ "$STAGE" = candidate ] || { [ "$SHADOW" = true ] && wanted official-base; }; then
    a="$RUN_DIR/fork-then-official/home/rehearsal/shape.json"
    b="$RUN_DIR/official-base/home/rehearsal/shape.json"
    HOST_GROUP=shape
    if [ -f "$a" ] && [ -f "$b" ]; then
      cp "$a" "$LOG_DIR/$RUN_ID.shape-build.json" && cp "$b" "$LOG_DIR/$RUN_ID.shape-official.json"
      SHAPE_LINES="$(python3 "$HERE/state.py" shapediff "$a" "$b" 2>&1)"
      shape_rc=$?
      { printf '\n=================== shape diff ===================\n'; printf '%s\n' "$SHAPE_LINES"; } >> "$LOG"
      review_id="$(printf '%s\n' "$SHAPE_LINES" | grep '^REVIEW' | sha256sum | cut -c1-12)"
      if [ "$shape_rc" -eq 0 ]; then
        host_check PASS "every table, column, index, version and top-level state file the build wrote, official $BASE writes too ($(printf '%s\n' "$SHAPE_LINES" | tail -n 1))"
      elif [ "$shape_rc" -eq 3 ] && [ "${HQ_REHEARSE_ACCEPT_REVIEW:-}" = "$review_id" ]; then
        host_check PASS "no rule-1 shape failure; the REVIEW lines below were read and accepted (HQ_REHEARSE_ACCEPT_REVIEW=$review_id)"
      elif [ "$shape_rc" -eq 3 ]; then
        host_check FAIL "the build writes keys or values official did not write in this run (REVIEW, not yet accepted)" "Read every REVIEW line under 'Shape differences'. If official reads each one correctly, accept exactly this set:
HQ_REHEARSE_ACCEPT_REVIEW=$review_id (run again with it). A changed set gets a new id.
$(printf '%s\n' "$SHAPE_LINES" | grep '^REVIEW')"
      else
        host_check FAIL "every table, column, index, version and top-level state file the build wrote, official $BASE writes too" "$(printf '%s\n' "$SHAPE_LINES" | grep '^FAIL')"
      fi
    elif wanted fork-then-official && wanted official-base; then
      host_check FAIL "both homes were captured" "missing: $([ -f "$a" ] || echo build-home) $([ -f "$b" ] || echo official-home)"
    fi
  elif [ "$STAGE" = published ]; then
    PREV=""
    number="${TAG##*.}"
    PREV="$(git ls-remote --tags --refs "$DIST_URL" 'refs/tags/v0.0.*' 2>/dev/null | sed 's#.*refs/tags/##' \
      | awk -F. -v n="$number" '$3 + 0 < n + 0' | sort -t. -k3,3n | tail -n 1)"
    HOST_GROUP=published
    if [[ -n ${HQ_REHEARSE_EXPECT_PREV:-} && $PREV != "$HQ_REHEARSE_EXPECT_PREV" ]]; then
      die "expected previous build $HQ_REHEARSE_EXPECT_PREV; found ${PREV:-none}"
    fi
    if [ -n "$PREV" ]; then
      together official-to-fork previous-build no-record
    else
      host_check INFO "no build tag older than $TAG in the build repository: the update from a previous build was not rehearsed"
      together official-to-fork no-record
    fi
  fi
else
  [ "$TAG_OK" = true ] && HOST_GROUP=image host_check FAIL "the container image builds" "$(tail -n 15 "$LOG")"
fi

# ---- report -----------------------------------------------------------------------------------

TOTAL=0 FAILED=0
print_checks() {  # print_checks <label> <checks dir> <file prefix>
  local status file title
  for status in "$2"/"$3"-*.status; do
    [ -f "$status" ] || continue
    file="${status%.status}"
    title="$(cat "$file.title")"
    case "$(cat "$status")" in
      PASS) TOTAL=$((TOTAL + 1)); say "PASS  $1: $title" ;;
      INFO) say "INFO  $1: $title"; [ ! -f "$file.evidence" ] || sed 's/^/        /' "$file.evidence" | tee -a "$LOG" ;;
      *) TOTAL=$((TOTAL + 1)); FAILED=$((FAILED + 1)); say "FAIL  $1: $title"
         [ ! -f "$file.evidence" ] || sed 's/^/        /' "$file.evidence" | tee -a "$LOG" ;;
    esac
  done
}

say ""
say "Report: $STAGE $TAG"
print_checks preflight "$RUN_DIR/host/checks" preflight
print_checks image "$RUN_DIR/host/checks" image
for name in ${SCENARIOS[@]+"${SCENARIOS[@]}"}; do
  checks="$RUN_DIR/$name/home/rehearsal/checks"
  [ -d "$checks" ] || checks="$RUN_DIR/$name/kept/checks"
  print_checks "$name" "$checks" "$name"
  if [ ! -f "$checks/$name.done" ]; then
    TOTAL=$((TOTAL + 1)); FAILED=$((FAILED + 1))
    say "FAIL  $name: the scenario ran to its end"
    say "        it stopped early; the lines above are all that ran. See the scenario's section in the log."
  fi
done
print_checks published "$RUN_DIR/host/checks" published
print_checks lifecycle "$RUN_DIR/host/checks" lifecycle
print_checks shape "$RUN_DIR/host/checks" shape
if [ "$STAGE" = candidate ] && [ -n "$SHAPE_LINES" ]; then
  say ""
  say "Shape differences (home written by the build vs home written by official $BASE, same workload):"
  printf '%s\n' "$SHAPE_LINES" | sed 's/^/  /' | tee -a "$LOG"
fi
[ -n "${SCENARIOS[*]+x}" ] || { TOTAL=$((TOTAL + 1)); FAILED=$((FAILED + 1)); say "FAIL  no scenario ran"; }
[ "$TOTAL" -gt 0 ] && [ -n "${SCENARIOS[*]+x}" ] || rm -rf "$RUN_DIR"   # nothing to inspect

ELAPSED=$(( $(date +%s) - STARTED_AT ))
say ""
say "Time: $((ELAPSED / 60)) min $((ELAPSED % 60)) s"
if [ "$FAILED" -eq 0 ]; then
  say "RESULT: PASS ($TOTAL checks) — $STAGE $TAG"
  cleanup
  rm -rf "$RUN_DIR" 2>/dev/null || { chmod -R u+rwX "$RUN_DIR" 2>/dev/null; rm -rf "$RUN_DIR"; }
  say "Log: $LOG"
  exit 0
fi
say "RESULT: FAIL ($FAILED of $TOTAL checks failed) — $STAGE $TAG"
say "Log: $LOG"
[ ! -d "$RUN_DIR" ] || say "Homes kept for inspection (delete when done): $RUN_DIR"
exit 1
