#!/usr/bin/env bash
# lifecycle.sh: one lifecycle scenario, run INSIDE a throwaway container by run.sh (stage lifecycle).
#
#   lifecycle.sh <scenario>
#
# Every scenario talks to a simulated GitHub (fakegh.py, started here on 127.0.0.1:443; the
# container resolves github.com, api.github.com and raw.githubusercontent.com to it and trusts
# its throwaway CA). The releases each step publishes are set with fakegh.py, exactly as a
# maintainer would publish them on GitHub. Nothing in Hermes is patched.
#
#   lc-a-fresh-fork        new machine, device/install.sh without --tag
#   lc-b-official-first    official one-liner, data, then to-fork / to-official / to-fork / to-official
#   lc-c-cli               build N -> N+1 with `hermes update --check` / `hermes update --yes`
#   lc-c-http              build N -> N+1 through the backend routes a phone or Desktop calls
#   lc-c-desktop           build N -> N+1 the way the Desktop's update button does it on Linux
#   lc-d-official-moves    official ships v<base+1>: official device updates; to-fork must refuse
#   lc-e-fork-gone         the build repository disappears; to-official still works
#   lc-f-never             prerelease, draft, tag without release, and a new official release
#                          never reach a fork device
#
# Helpers (check, same, workload, report, compare, turn, ...) come from inside.sh.
set -uo pipefail

SCENARIO="${1:?scenario}"
# shellcheck source=inside.sh
source /scripts/rehearse/inside.sh "$SCENARIO"

: "${R_PREV:?}" "${R_PREV_SHA:?}" "${R_NEXT_OFFICIAL:?}" "${R_NEXT_OFFICIAL_SHA:?}"
: "${R_TAG_ONLY:?}" "${R_PRERELEASE:?}" "${R_DRAFT:?}" "${FG_REPOS:?}" "${FG_UPSTREAM:?}"
FORK_URL="https://github.com/$R_DIST.git"
# Observation steps record facts (INFO) instead of verdicts: wrap inside.sh's check().
eval "verdict_check() $(declare -f check | tail -n +2)"
check() {
  if [ -n "${OBSERVE:-}" ] && [ "$1" != INFO ]; then verdict_check INFO "observation ($1): $2" "${3:-}"; else verdict_check "$@"; fi
}
FG="$OUT/fakegh"
SERVE_PORT=9119
DESKTOP_BRANCH_CONFIG="$HOME/.config/Hermes/updates.json"
PASSWORD="rehearsal-password-$RANDOM$RANDOM"
A_TURNS=0 C_TURNS=0

# ---- simulated GitHub -----------------------------------------------------------------------

fg() { local command="$1"; shift; python3 "$R/fakegh.py" "$command" --state "$FG" "$@"; }

hosted_transport_report() {
  local rc events=/sys/fs/cgroup/memory.events peak=/sys/fs/cgroup/memory.peak
  if ! kill -0 "$FG_PID" 2>/dev/null; then
    wait "$FG_PID"; rc=$?
    check FAIL "simulated Git service stopped before the scenario exited" "exit $rc"
  fi
  if [[ -r $events ]]; then
    check INFO "container memory events" "$(<"$events")"
    if grep -Eq '^oom_kill [1-9][0-9]*$' "$events"; then check FAIL "a process was OOM-killed during the scenario"; fi
  fi
  if [[ -r $peak ]]; then check INFO "container peak memory (bytes)" "$(<"$peak")"; fi
}

start_fakegh() {
  step "simulated GitHub"
  local args=() item
  for item in $FG_REPOS; do args+=(--repo "$item"); done
  for item in $FG_UPSTREAM; do args+=(--upstream "$item"); done
  fg init "${args[@]}" || stop_here "the simulated GitHub initialises"
  python3 "$R/fakegh.py" serve --state "$FG" --cert /scripts/tls/server.crt --key /scripts/tls/server.key \
    > "$FG/server.log" 2>&1 &
  FG_PID=$!
  if [[ ${HQ_SIM_HOSTED:-} == 1 ]]; then
    trap hosted_transport_report EXIT
  fi
  local i
  for i in $(seq 1 50); do
    curl -fsS https://api.github.com/rate_limit > /dev/null 2>&1 && break
    sleep 0.2
  done
  curl -fsS https://api.github.com/rate_limit > /dev/null 2>&1 \
    || stop_here "the simulated GitHub answers over TLS" "$(tail_of "$FG/server.log")"
  # Official's latest release is the build's base until a scenario publishes something newer.
  fg release "$R_UPSTREAM" "$R_BASE"
  check PASS "simulated GitHub up: $R_DIST and $R_UPSTREAM served over HTTPS with the throwaway CA"
}

publish() {  # publish <repo> <tag> [--prerelease|--draft|--not-latest]: what the maintainer does on GitHub
  fg release "$@" || stop_here "fakegh release $*"
  printf 'published: %s\n' "$*"
}

fork_requests() { fg count "$R_DIST"; }
all_requests() { fg lines; }

# ---- installs and switches ------------------------------------------------------------------

install_fork_latest() {  # device/install.sh exactly as the README says (no --tag)
  step "install with device/install.sh (no --tag: the latest release of $R_DIST)"
  bash "$DEVICE/install.sh" "${INSTALL_FLAGS[@]}" > "$OUT/install.log" 2>&1
  local rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "device/install.sh (no --tag) completes" "exit $rc
$(tail_of "$OUT/install.log" 30)"
  check PASS "device/install.sh (no --tag) completes"
}

install_official_oneliner() {  # the official one-liner; its script comes from the fake raw host
  step "install official with the official one-liner"
  local rc
  # The real one-liner is `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash`; that
  # host serves the same file as scripts/install.sh on the official main branch (checked byte for
  # byte when this rehearsal was written), which the simulated raw host serves here.
  { curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh \
      | env -u HERMES_REPO_URL -u HERMES_INSTALL_CHANNEL bash -s -- "${INSTALL_FLAGS[@]}"; } > "$OUT/install.log" 2>&1
  rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "the official one-liner installs" "exit $rc
$(tail_of "$OUT/install.log" 30)"
  check PASS "the official one-liner installs ($(version_line))"
}

hermes_pids() { pgrep -f 'hermes_cli\.main' | sort | tr '\n' ' ' | sed 's/ $//'; }

no_survivors() {  # no_survivors <title> <pids from before>
  local pid survivors=""
  for pid in $2; do kill -0 "$pid" 2>/dev/null && survivors="$survivors $pid"; done
  if [ -z "$survivors" ]; then
    check PASS "$1 (Hermes processes before: ${2:-none}; now: $(hermes_pids))"
  else
    check FAIL "$1" "still running:$survivors
$(ps -o pid,lstart,args -p "${survivors# }" 2>/dev/null | cut -c1-200)"
  fi
}

no_pushes() {
  local found
  found="$(fg pushes)"
  if [ -z "$found" ]; then check PASS "$1"; else check FAIL "$1" "$found"; fi
}

switch_with() {  # switch_with <to-fork.sh|to-official.sh> <label>: run the device script, record pids
  local script="$1" label="$2" rc
  step "$label: device/$script"
  SWITCH_PIDS="$(hermes_pids)"
  bash "$DEVICE/$script" > "$OUT/$label.log" 2>&1
  rc=$?
  cat "$OUT/$label.log"
  SWITCH_RC=$rc
  { [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; } || RECORDLESS=""   # the device scripts write every profile's record
}

version_of_sha() {  # base+K of a build commit, from the checkout's tags
  local count base="$R_BASE"
  if [[ $1 == "$R_PREV_SHA" ]]; then
    base=$(git -C "$CHECKOUT" tag --merged "$1" --sort=-version:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !/^v0\.0\./ {print; exit}')
    [[ -n $base ]] || return 1
  fi
  git -C "$CHECKOUT" merge-base --is-ancestor "refs/tags/$base" "$1" || return 1
  count="$(git -C "$CHECKOUT" rev-list --count "refs/tags/$base..$1" 2>/dev/null)" || return 1
  printf '%s+%s' "${base#v}" "$count"
}

RECORDLESS=""   # profiles made after the last device script (an empty profile gets no record)
records_stable() {  # records_stable <when>: default and every named profile
  same "$1: stable channel record: default profile" "$(channel_of "$H/config.yaml")" "stable"
  local dir name
  for dir in "$H"/profiles/*/; do
    [ -d "$dir" ] || continue
    name="$(basename "$dir")"
    case " $RECORDLESS " in
      *" $name "*)
        if one_record; then
          same "$1: profile $name (created empty after the install) is covered by the root home's stable record" "$(channel_of "$dir/config.yaml")" "stable"
        else
          same "$1: profile $name (created empty after the install) has no channel record; the update did not add one" "$(channel_of "$dir/config.yaml")" ""
        fi ;;
      *) same "$1: stable channel record: profile $name" "$(channel_of "$dir/config.yaml")" "stable" ;;
    esac
  done
}

assert_fork_at() {  # assert_fork_at <when> <tag> <sha>
  local when="$1" tag="$2" sha="$3" want line
  same "$when: checkout HEAD is $tag (${sha:0:12})" "$(head_sha)" "$sha"
  line="$(version_line)"
  want="$(version_of_sha "$sha")"
  case "$line" in
    "Hermes Agent v$want "*|"Hermes Agent v$want."*) check PASS "$when: hermes --version reports $want ($line)" ;;
    *) check FAIL "$when: hermes --version reports ${want:-<base>+K}" "it prints: ${line:-(nothing)}" ;;
  esac
  records_stable "$when"
  same "$when: exactly one git remote" "$(remotes)" "origin"
  same "$when: origin is $FORK_URL" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$FORK_URL"
}

official_sha() {  # the commit official's tag names, as the (simulated) official repository serves it
  git ls-remote --tags "$UPSTREAM_URL" "refs/tags/$1" "refs/tags/$1^{}" 2>/dev/null \
    | awk -v t="refs/tags/$1" '$2 == t "^{}" { p = $1 } $2 == t { q = $1 } END { print (p != "" ? p : q) }'
}

assert_official_at() {  # assert_official_at <when> <tag> [norecord: a plain official install writes none]
  local when="$1" tag="$2" line
  same "$when: checkout HEAD is official $tag" "$(head_sha)" "$(official_sha "$tag")"
  line="$(version_line)"
  case "$line" in
    "Hermes Agent v${tag#v} "*) check PASS "$when: hermes --version is the plain official ${tag#v} ($line)" ;;
    *) check FAIL "$when: hermes --version is the plain official ${tag#v}" "it prints: ${line:-(nothing)}" ;;
  esac
  if [ "${3:-}" = norecord ]; then
    same "$when: the official installer saved no channel record (official's default is stable)" "$(channel_of "$H/config.yaml")" ""
  else
    records_stable "$when"
  fi
  same "$when: exactly one git remote" "$(remotes)" "origin"
  same "$when: origin is the official repository" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$UPSTREAM_URL"
}

# ---- data: the same chats, read and continued after every move ------------------------------

data_before() {  # data_before <label> <who>: record what the running code reports; a gateway runs
  settle
  report "$1-before" "$2"
  ensure_gateway
}

ensure_gateway() {  # a device's gateway is running before anything moves (as a service would keep it)
  local i pid
  pid="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("pid") or "")' "$H/gateway_state.json" 2>/dev/null)"
  if [ -n "$pid" ] && [ -e "/proc/$pid" ]; then return 0; fi
  (cd "$HOME" && nohup hermes -p default gateway run --quiet >> "$OUT/gateway-run.log" 2>&1 < /dev/null &)
  for i in $(seq 1 60); do
    sleep 1
    pid="$(python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); print(d.get("pid") if d.get("gateway_state") == "running" else "")' "$H/gateway_state.json" 2>/dev/null)"
    [ -n "$pid" ] && [ -e "/proc/$pid" ] && return 0
  done
  check FAIL "a gateway runs before the move (hermes gateway run)" "$(tail_of "$OUT/gateway-run.log" 15)"
}

data_after() {  # data_after <label> <reader>: same data, both chats continue, intact after a restart
  local label="$1" reader="$2"
  step "$reader reads and continues the chats ($label)"
  report "$label-after" "$reader"
  compare "$label: $reader lists the same sessions in both profiles, with equal titles and transcripts, the same profiles and the skill" \
    "$label-before" "$label-after"
  A_TURNS=$((A_TURNS + 1)); C_TURNS=$((C_TURNS + 1))
  turn "$label: $reader continues the default-profile chat (turn $A_TURNS: the model received every stored turn)" \
    default "alpha $label: continued by $reader" "$A_TURNS" --source cli --resume "$SID_A"
  same "$label: the continued chat kept its session id" "$SID" "$SID_A"
  history_sent "$label: $reader sent exactly the stored transcript of that chat" "$label-before" default "$SID_A" "alpha $label: continued by $reader"
  turn "$label: $reader continues the work-profile chat (turn $C_TURNS)" work "charlie $label: continued by $reader" "$C_TURNS" --source cli --resume "$SID_C"
  history_sent "$label: $reader sent exactly the stored transcript of the profile chat" "$label-before" work "$SID_C" "charlie $label: continued by $reader"
  settle
  stop_hermes
  report "$label-reread" "$reader (fresh process)"
  compare "$label: after a restart the old transcripts are intact and each continued chat grew by one turn" \
    "$label-before" "$label-reread" --grown "$SID_A=2" --grown "$SID_C=2"
}

start_data() {  # start_data <who>: the shared workload; the chats then hold 2 user turns each
  workload "$1"
  A_TURNS=2 C_TURNS=2
  RECORDLESS="notes"   # the workload makes it empty, after any install wrote records
}

# ---- update surface 1: the command line -----------------------------------------------------

cli_check() {  # cli_check <title> up|offer|fail <tag>
  local out rc
  local profile=default
  case "$1" in *"hermes -p later"*) profile=later ;; esac
  out="$(hermes -p "$profile" update --check 2>&1)"
  rc=$?
  printf '%s\n' "$out" > "$OUT/check-$N.log"
  printf '%s\n' "$out"
  case "$2" in
    up) if [ "$rc" -eq 0 ] && grep -q "Up to date with the latest release (stable $3 " <<< "$out"; then check PASS "$1"
        else check FAIL "$1" "exit $rc
$(grep -v '^$' <<< "$out" | tail -n 8)"; fi ;;
    offer) if [ "$rc" -eq 0 ] && grep -q "Selected release available: stable $3 " <<< "$out"; then check PASS "$1"
           else check FAIL "$1" "exit $rc
$(grep -v '^$' <<< "$out" | tail -n 8)"; fi ;;
    fail) if [ "$rc" -ne 0 ] && grep -q "Could not resolve the stable source channel" <<< "$out"; then
            check PASS "$1 (exit $rc: $(grep -m 1 'Could not resolve' <<< "$out" | cut -c1-160))"
          else check FAIL "$1" "exit $rc
$(grep -v '^$' <<< "$out" | tail -n 8)"; fi ;;
  esac
  LAST_OUT="$out"
}

cli_update() {  # cli_update <label>: `hermes update --yes`; sets UPDATE_RC, log in $OUT/<label>.log
  step "hermes update --yes ($1)"
  hermes -p default update --yes > "$OUT/$1.log" 2>&1 < /dev/null
  UPDATE_RC=$?
  cat "$OUT/$1.log"
}

# ---- update surface 2: the backend routes (phone app, Desktop's remote update) --------------

own_ip() { python3 -c 'import socket; print(socket.gethostbyname(socket.gethostname()))'; }

serve_start() {  # the backend the way a phone reaches it: `hermes serve` on the network, password sign-in
  step "start the backend: hermes serve --host 0.0.0.0 (password sign-in)"
  if [ ! -f "$OUT/password-set" ]; then
    printf '%s\n' "$PASSWORD" | hermes dashboard password --username rehearsal --password-stdin > "$OUT/password.log" 2>&1 \
      || stop_here "hermes dashboard password sets the sign-in" "$(tail_of "$OUT/password.log")"
    : > "$OUT/password-set"
  fi
  serve_running || (cd "$HOME" && nohup hermes -p default serve --host 0.0.0.0 --port "$SERVE_PORT" >> "$OUT/serve.log" 2>&1 < /dev/null &)
  BASE_URL="http://$(own_ip):$SERVE_PORT"
  local i
  for i in $(seq 1 120); do
    curl -fsS --max-time 5 "$BASE_URL/api/health" > /dev/null 2>&1 && break
    sleep 1
  done
  curl -fsS --max-time 5 "$BASE_URL/api/health" > /dev/null 2>&1 || { SERVE_UP=false; return 1; }
  serve_login
}

serve_running() { pgrep -f 'hermes_cli\.main.* serve( |$)' > /dev/null; }

serve_login() {  # POST /auth/password-login, as the phone's sign-in form does; keeps the session cookies
  rm -f "$OUT/cookies"
  curl -fsS --max-time 30 -c "$OUT/cookies" -H 'Content-Type: application/json' \
    -d "{\"provider\":\"basic\",\"username\":\"rehearsal\",\"password\":\"$PASSWORD\"}" \
    "$BASE_URL/auth/password-login" > "$OUT/login.json" 2>> "$OUT/serve.log" || { SERVE_UP=false; return 1; }
  SERVE_UP=true
}

api() {  # api GET|POST <path>: one signed-in request; sets API_BODY and API_STATUS (no subshell)
  local method="$1" path="$2" body
  body="$(mktemp)"
  API_STATUS="$(curl -sS --max-time 120 -b "$OUT/cookies" -c "$OUT/cookies" -X "$method" \
    -o "$body" -w '%{http_code}' "$BASE_URL$path" 2>/dev/null)" || API_STATUS=000
  API_BODY="$(cat "$body")"
  rm -f "$body"
}

jget() { python3 -c 'import json, sys
try:
    data = json.loads(sys.stdin.read() or "null")
except ValueError:
    print(""); sys.exit()
for key in sys.argv[1:]:
    data = data.get(key) if isinstance(data, dict) else None
print("" if data is None else json.dumps(data) if isinstance(data, (dict, list, bool)) else data)' "$@"; }

http_check() {  # http_check <title> up|offer|fail <version>
  local out
  api GET '/api/hermes/update/check?force=true'; out="$API_BODY"
  printf '%s\n' "$out" > "$OUT/http-check-$N.json"
  printf 'GET /api/hermes/update/check?force=true -> %s %s\n' "$API_STATUS" "$out" | cut -c1-600
  local available behind version message
  available="$(jget update_available <<< "$out")"; behind="$(jget behind <<< "$out")"
  version="$(jget source_version <<< "$out")"; message="$(jget message <<< "$out")"
  case "$2" in
    up) if [ "$API_STATUS" = 200 ] && [ "$available" = false ] && [ "$behind" = 0 ]; then check PASS "$1 (\"$message\")"
        else check FAIL "$1" "HTTP $API_STATUS: $out"; fi ;;
    offer) if [ "$API_STATUS" = 200 ] && [ "$available" = true ] && [ "$version" = "${3#v}" ]; then
             check PASS "$1 (update_available, source_version $version, channel $(jget channel <<< "$out"))"
           else check FAIL "$1" "HTTP $API_STATUS: $out"; fi ;;
    fail) if [ "$API_STATUS" = 200 ] && [ "$available" = false ] && [ -z "$behind" ]; then check PASS "$1 (\"$message\")"
          else check FAIL "$1" "HTTP $API_STATUS: $out"; fi ;;
  esac
}

http_update() {  # http_update <label>: POST /api/hermes/update and follow the action to its receipt
  local label="$1" out action i status running exit_code receipt started
  step "POST /api/hermes/update ($label)"
  started="$(date +%s)"
  api POST /api/hermes/update; out="$API_BODY"
  printf 'POST /api/hermes/update -> %s %s\n' "$API_STATUS" "$out"
  action="$(jget action_id <<< "$out")"
  HTTP_ACTION="$action"
  if [ "$API_STATUS" != 200 ] || [ "$(jget ok <<< "$out")" != true ] || [ -z "$action" ]; then
    HTTP_UPDATE_RESULT="refused: HTTP $API_STATUS $out"
    return 1
  fi
  HTTP_RESTARTS=0
  for i in $(seq 1 360); do
    sleep 5
    api GET '/api/actions/hermes-update/status?lines=40'; status="$API_BODY"
    if [ "$API_STATUS" = 000 ] || [ "$API_STATUS" = 502 ]; then
      # `hermes update` stops every running `hermes serve`; on a device the service manager (or the
      # Desktop) starts it again. Do the same, sign in again, and keep reading the status.
      if ! pgrep -f 'hermes_cli.* update( |$)' > /dev/null && ! serve_running; then
        HTTP_RESTARTS=$((HTTP_RESTARTS + 1))
        printf '(backend is down; restarting it as a service manager would, restart %s)\n' "$HTTP_RESTARTS"
        serve_start || true
      fi
      continue
    fi
    [ "$API_STATUS" = 401 ] && { serve_login || true; continue; }
    running="$(jget running <<< "$status")"; exit_code="$(jget exit_code <<< "$status")"
    if [ "$running" = false ] && [ -n "$exit_code" ]; then break; fi
  done
  printf '%s\n' "$status" > "$OUT/$label-status.json"
  api GET /api/hermes/update/receipt; receipt="$API_BODY"
  printf '%s\n' "$receipt" > "$OUT/$label-receipt.json"
  HTTP_EXIT="$exit_code"
  HTTP_OUTCOME="$(jget summary outcome <<< "$receipt")"
  HTTP_RECEIPT_ACTION="$(jget summary action_id <<< "$receipt")"
  HTTP_POST_SHA="$(jget summary post_sha <<< "$receipt")"
  HTTP_SECONDS=$(( $(date +%s) - started ))
  printf 'status: %s\nreceipt summary: %s\n' "$(cut -c1-400 <<< "$status")" "$(jget summary <<< "$receipt")"
  tail -n 60 "$H/logs/update.log" 2>/dev/null | cut -c1-240
  HTTP_UPDATE_RESULT="exit $exit_code, receipt outcome ${HTTP_OUTCOME:-none} (action ${HTTP_RECEIPT_ACTION:-none}), post_sha ${HTTP_POST_SHA:-none}, ${HTTP_SECONDS}s, backend restarted ${HTTP_RESTARTS} time(s)"
}

serve_stop() { hermes -p default serve --stop > /dev/null 2>&1 || true; pkill -f 'hermes_cli\.main.* serve( |$)' 2>/dev/null || true; }

# ---- update surface 3: the Desktop's update button on a Linux source install ----------------

desktop_check() {  # desktop_check <title> up|offer|fail <tag>: exactly the Desktop's probe
  # apps/desktop/electron/updater/checkout-source.ts readSourceUpdate(): the install launcher,
  # --run-module hermes_cli.source_check, the Desktop's branch file, --force for "Check now".
  local out
  out="$("$CHECKOUT/.hermes/bin/hermes" --run-module hermes_cli.source_check --install-root "$CHECKOUT" \
    --home "$H" --git "$(command -v git)" --branch-config-path "$DESKTOP_BRANCH_CONFIG" --force 2> "$OUT/desktop-check.err")"
  printf '%s\n' "$out" > "$OUT/desktop-check-$N.json"
  printf 'desktop probe -> %s\n' "$out" | cut -c1-600
  DESKTOP_STATUS="$out"
  local available channel target error
  available="$(jget updateAvailable <<< "$out")"; channel="$(jget channel <<< "$out")"
  target="$(jget targetSha <<< "$out")"; error="$(jget error <<< "$out")"
  case "$2" in
    up) if [ "$available" = false ] && [ "$channel" = stable ] && [ -z "$error" ] && [ "$target" = "$(head_sha)" ]; then
          check PASS "$1 (channel stable, target ${target:0:12} = HEAD)"
        else check FAIL "$1" "$out $(tail_of "$OUT/desktop-check.err" 5)"; fi ;;
    offer) if [ "$available" = true ] && [ "$channel" = stable ] && [ "$(jget sourceVersion <<< "$out")" = "${3#v}" ]; then
             check PASS "$1 (channel stable, sourceVersion ${3#v}, target ${target:0:12})"
           else check FAIL "$1" "$out $(tail_of "$OUT/desktop-check.err" 5)"; fi ;;
    fail) if [ -n "$error" ] && [ "$available" != true ]; then check PASS "$1 (error $error: $(jget message <<< "$out" | cut -c1-140))"
          else check FAIL "$1" "$out"; fi ;;
  esac
}

desktop_apply() {  # desktop_apply <label>: what the button does after its probe (updater/checkout.ts applyBody)
  local label="$1" args script dpid hpid
  step "Desktop update button ($label)"
  desktop_check "$label: the button's own probe (check({ force: true })) is clean" offer "$R_TAG"
  local error channel branch
  error="$(jget error <<< "$DESKTOP_STATUS")"; channel="$(jget channel <<< "$DESKTOP_STATUS")"; branch="$(jget branch <<< "$DESKTOP_STATUS")"
  [ -z "$error" ] || { DESKTOP_RESULT="probe error: $error (no hand-off)"; return 1; }
  if [ -n "$channel" ]; then args=(--channel "$channel"); else args=(--branch "${branch:-main}"); fi
  DESKTOP_TARGET_ARGS="${args[*]}"
  script="$CHECKOUT/scripts/desktop-update/posix.sh"
  [ -f "$script" ] || { DESKTOP_RESULT="no posix.sh: the Desktop would show the manual command"; return 1; }
  # The Desktop process: a stand-in that quits after the hand-off dwell, as the app does.
  sleep 600 &
  dpid=$!
  # Hand-off protocol 2 (updater/checkout.ts planHandoff -> update-marker.ts claimBridgeMarker):
  # the Desktop publishes its bridge marker "<pid>\n<startedAt>\nct:<creation time>\nrun:<id>\n"
  # and passes --handoff-run <id>; posix.sh adopts only that live bridge.
  local started run ct
  started="$(date +%s)"
  run="rehearsal-$started-$RANDOM"
  ct="$(LC_ALL=C awk -v b="$(awk '/^btime /{print $2}' /proc/stat)" -v s="$(awk '{print $22}' "/proc/$dpid/stat")" \
    -v h="$(getconf CLK_TCK)" 'BEGIN{printf "%.3f\n", b + s / h}')"
  printf '%s\n%s\nct:%s\nrun:%s\n' "$dpid" "$started" "$ct" "$run" > "$H/.hermes-update-in-progress"
  printf 'hand-off: /bin/bash %s --install-root %s %s --desktop-pid %s --handoff-run %s --relaunch-cwd %s\n' \
    "$script" "$CHECKOUT" "${args[*]}" "$dpid" "$run" "$HOME"
  HERMES_HOME="$H" HERMES_INSTALL_ROOT="$CHECKOUT" HERMES_UPDATE_STARTED_AT="$started" \
    setsid /bin/bash "$script" --install-root "$CHECKOUT" "${args[@]}" --desktop-pid "$dpid" --handoff-run "$run" \
    --relaunch-cwd "$HOME" > "$OUT/$label-handoff.out" 2>&1 < /dev/null &
  hpid=$!
  sleep 5
  kill "$dpid" 2>/dev/null
  wait "$dpid" 2>/dev/null
  local i
  for i in $(seq 1 360); do
    kill -0 "$hpid" 2>/dev/null || break
    sleep 5
  done
  wait "$hpid" 2>/dev/null
  DESKTOP_RC=$?
  # posix.sh daemonizes itself: wait until the update it started has finished too.
  for i in $(seq 1 360); do
    pgrep -f 'desktop-update/posix.sh' > /dev/null || pgrep -f 'hermes_cli.* update( |$)' > /dev/null || break
    sleep 5
  done
  cut -c1-240 "$OUT/$label-handoff.out" | tail -n 40
  DESKTOP_RUNNING_LINE="$(grep -m 1 'running: ' "$H/logs/desktop-update-handoff.log" 2>/dev/null | sed 's/^[^ ]* //')"
  DESKTOP_RESULT_JSON="$(cat "$H/.hermes-update-result.json" 2>/dev/null)"
  printf 'posix.sh exit %s\n%s\nresult file: %s\n' "$DESKTOP_RC" "$DESKTOP_RUNNING_LINE" "$DESKTOP_RESULT_JSON"
  tail -n 60 "$H/logs/desktop-update-handoff.log" 2>/dev/null | cut -c1-240
  cp "$H/logs/desktop-update-handoff.log" "$OUT/$label-handoff.log" 2>/dev/null
  DESKTOP_RESULT="posix.sh exit $DESKTOP_RC; $DESKTOP_RUNNING_LINE; result $(jget ok <<< "$DESKTOP_RESULT_JSON")"
}

# ---- shared step sequences --------------------------------------------------------------------

after_fork_switch() {  # after_fork_switch <label>
  local label="$1"
  [ "$SWITCH_RC" -eq 0 ] || stop_here "$label: device/to-fork.sh completes" "exit $SWITCH_RC
$(tail_of "$OUT/$label.log" 40)"
  check PASS "$label: device/to-fork.sh completes"
  assert_fork_at "$label" "$R_TAG" "$R_TIP"
  no_sync_lines "$label: no upstream-sync or push lines" "$OUT/$label.log"
  process_handover "$label" "$SWITCH_PIDS"
  cli_check "$label: hermes update --check: up to date on stable $R_TAG" up "$R_TAG"
}

after_official_switch() {  # after_official_switch <label> <official tag>
  local label="$1"
  [ "$SWITCH_RC" -eq 0 ] || stop_here "$label: device/to-official.sh completes" "exit $SWITCH_RC
$(tail_of "$OUT/$label.log" 40)"
  check PASS "$label: device/to-official.sh completes"
  assert_official_at "$label" "$2"
  no_sync_lines "$label: no upstream-sync or push lines" "$OUT/$label.log"
  process_handover "$label" "$SWITCH_PIDS"
  cli_check "$label: hermes update --check: up to date on stable $2" up "$2"
}

fork_device() {  # a device on the build: releases published, device/install.sh, the workload
  publish "$R_DIST" "$R_PREV"
  publish "$R_DIST" "$R_TAG"
  install_fork_latest
  assert_fork_at "fresh install" "$R_TAG" "$R_TIP"
  start_data "the build"
}

# ---- scenarios --------------------------------------------------------------------------------

scenario_a() {
  start_fakegh
  fork_device
  same "fresh install: origin is exactly $FORK_URL" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$FORK_URL"
  if grep -q "\"path\": \"/$R_DIST/$R_TIP/scripts/install.sh\"" "$FG/requests.jsonl"; then
    check PASS "device/install.sh downloaded the installer script by the verified commit ($R_DIST/${R_TIP:0:12}/scripts/install.sh), not by tag name"
  else
    check FAIL "device/install.sh downloaded the installer script by the verified commit" "$(grep raw.githubusercontent "$FG/requests.jsonl" | tail -n 5)"
  fi
  cli_check "hermes update --check: up to date on stable $R_TAG" up "$R_TAG"
  no_pushes "nothing tried to push to GitHub"

  step "device/install.sh refuses installer flags that could override the pin, the home or the stage"
  local flag out rc
  for flag in "-Branch main" "--branch main" "-Commit $R_PREV_SHA" "-Channel stable" "-HermesHome /tmp/x" "--stage clone" "-Stage clone" "--manifest"; do
    # shellcheck disable=SC2086
    out="$(HERMES_HOME="$HOME/never" bash "$DEVICE/install.sh" $flag 2>&1)"; rc=$?
    if [ "$rc" -ne 0 ] && grep -q "is not accepted here" <<< "$out" && [ ! -e "$HOME/never" ]; then
      check PASS "install.sh $flag is refused before anything runs"
    else check FAIL "install.sh $flag is refused before anything runs" "exit $rc: $out"; fi
  done

  step "device/install.sh --tag $R_PREV (an older build) into a second home"
  HERMES_HOME="$HOME/second" bash "$DEVICE/install.sh" --tag "$R_PREV" "${INSTALL_FLAGS[@]}" > "$OUT/install-second.log" 2>&1
  rc=$?
  cat "$OUT/install-second.log"
  if [ "$rc" -eq 0 ] && grep -q "$R_PREV (--tag) is not the published latest stable release (that is $R_TAG)" "$OUT/install-second.log"; then
    check PASS "an explicit --tag that is not the latest release installs and says so: $(grep -m 1 'is not the published latest' "$OUT/install-second.log" | sed 's/^ *//' | cut -c1-160)"
  else
    check FAIL "an explicit --tag that is not the latest release installs and says so" "exit $rc
$(tail_of "$OUT/install-second.log" 15)"
  fi
  same "the second home's checkout is $R_PREV" "$(git -C "$HOME/second/hermes-agent" rev-parse HEAD 2>/dev/null)" "$R_PREV_SHA"
  out="$(HERMES_HOME="$HOME/second" "$HOME/second/hermes-agent/.hermes/bin/hermes" -p default update --check 2>&1)"
  if grep -q "Selected release available: stable $R_TAG " <<< "$out"; then check PASS "that install is offered the latest release $R_TAG"
  else check FAIL "that install is offered the latest release $R_TAG" "$out"; fi
  HERMES_HOME="$HOME/second" "$HOME/second/hermes-agent/.hermes/bin/hermes" -p default gateway stop > /dev/null 2>&1 || true
  finish
}

scenario_b() {
  start_fakegh
  publish "$R_DIST" "$R_PREV"
  publish "$R_DIST" "$R_TAG"
  install_official_oneliner
  assert_official_at "official install" "$R_BASE" norecord
  same "official install: origin is the official repository" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$UPSTREAM_URL"
  start_data official
  refusals_before_switch
  local round who
  for round in 1 2; do
    data_before "to-fork-$round" "official"
    switch_with to-fork.sh "to-fork-$round"
    after_fork_switch "to-fork-$round"
    who="the build"
    [ "$round" -eq 1 ] && who="the build (on chats official wrote)"
    data_after "to-fork-$round" "$who"
    [ "$round" -eq 1 ] && sticky_and_new_profile
    data_before "to-official-$round" "the build"
    switch_with to-official.sh "to-official-$round"
    after_official_switch "to-official-$round" "$R_BASE"
    data_after "to-official-$round" "official"
  done
  same "the sticky active profile is still work after every switch" "$(cat "$H/active_profile" 2>/dev/null)" "work"
  hermes profile use default > /dev/null 2>&1
  no_pushes "nothing tried to push to GitHub in four switches"
  finish
}

refused() {  # refused <title> <expected text> <command...>: refuses, and changes nothing
  local title="$1" text="$2" out rc before_head before_url before_cfg
  shift 2
  before_head="$(head_sha)"; before_url="$(git -C "$CHECKOUT" config --get remote.origin.url)"
  before_cfg="$(cat "$H/config.yaml" "$H"/profiles/*/config.yaml 2>/dev/null | sha256sum)"
  out="$("$@" 2>&1)"; rc=$?
  printf '%s\n' "$out" | tail -n 3
  if [ "$rc" -ne 0 ] && grep -q -- "$text" <<< "$out" && [ "$(head_sha)" = "$before_head" ] \
     && [ "$(git -C "$CHECKOUT" config --get remote.origin.url)" = "$before_url" ] \
     && [ "$(cat "$H/config.yaml" "$H"/profiles/*/config.yaml 2>/dev/null | sha256sum)" = "$before_cfg" ]; then
    check PASS "$title: refused, nothing changed ($(grep -m 1 -- "$text" <<< "$out" | sed 's/^[a-z-]*\.sh: //' | cut -c1-150))"
  else
    check FAIL "$title: refused before changing anything" "exit $rc; HEAD $(head_sha | cut -c1-12) (was ${before_head:0:12}); origin $(git -C "$CHECKOUT" config --get remote.origin.url)
$(tail -n 6 <<< "$out")"
  fi
}

refusals_before_switch() {
  step "to-fork.sh refuses what would send the install somewhere else"
  git -C "$CHECKOUT" remote add upstream https://github.com/NousResearch/hermes-agent.git
  refused "a second remote 'upstream'" "second git remote" bash "$DEVICE/to-fork.sh"
  git -C "$CHECKOUT" remote remove upstream
  git -C "$CHECKOUT" config remote.origin.pushurl "https://github.com/$R_DIST.git"
  refused "origin with a separate push URL" "separate push URL" bash "$DEVICE/to-fork.sh"
  git -C "$CHECKOUT" config --unset-all remote.origin.pushurl
  git config --global "url.https://example.invalid/.insteadOf" "https://github.com/$R_DIST"
  refused "a url.insteadOf rewrite of the build repository" "insteadOf" bash "$DEVICE/to-fork.sh"
  git config --global --remove-section "url.https://example.invalid/"
  refused "GIT_DIR in the environment" "GIT_DIR is set" env GIT_DIR=/tmp bash "$DEVICE/to-fork.sh"
  refused "GIT_WORK_TREE in the environment" "GIT_WORK_TREE is set" env GIT_WORK_TREE=/tmp bash "$DEVICE/to-fork.sh"
  git -C "$CHECKOUT" branch tools HEAD
  refused "a local branch named tools (the tooling branch as an update branch)" "branch named tools" bash "$DEVICE/to-fork.sh"
  git -C "$CHECKOUT" branch -D tools > /dev/null
  mkdir -p "$(dirname "$DESKTOP_BRANCH_CONFIG")"
  printf '{"branch": "tools"}\n' > "$DESKTOP_BRANCH_CONFIG"
  refused "a Desktop update setting that pins the branch tools" "pins the branch 'tools'" bash "$DEVICE/to-fork.sh"
  # What most Desktops have: a stale setting naming main. The stable record overrides it.
  printf '{"branch": "main"}\n' > "$DESKTOP_BRANCH_CONFIG"
  check INFO "the Desktop update setting is now a stale {\"branch\": \"main\"} for the rest of this scenario"
}

sticky_and_new_profile() {
  step "a sticky active profile, and a profile created after the switch"
  hermes profile use work > "$OUT/profile-use.log" 2>&1
  same "sticky active profile set" "$(cat "$H/active_profile" 2>/dev/null)" "work"
  hermes -p default profile create later --no-alias > "$OUT/profile-later.log" 2>&1 || check FAIL "profile later is created" "$(tail_of "$OUT/profile-later.log")"
  if one_record; then
    same "the new profile 'later' is covered by the root home's stable record" "$(channel_of "$H/profiles/later/config.yaml")" "stable"
  else
    same "the new profile 'later' has no channel record yet" "$(channel_of "$H/profiles/later/config.yaml")" ""
  fi
  local out before
  before="$(head_sha)"
  out="$(hermes -p later update --check 2>&1)"
  check INFO "without a record, \`hermes -p later update --check\` on the build says:" "$(grep -v '^$' <<< "$out" | head -n 4 | cut -c1-200)"
  hermes -p later update --yes > "$OUT/later-update.log" 2>&1 < /dev/null
  check INFO "without a record, \`hermes -p later update --yes\` exits $? and says:" "$(grep -v '^$' "$OUT/later-update.log" | grep -i -E 'channel|could not|fail|fetch|branch|up to date' | head -n 6 | cut -c1-200)"
  same "the recordless profile's update did not move HEAD" "$(head_sha)" "$before"
  same "it added no remote" "$(remotes)" "origin"
  no_sync_lines "it printed no upstream-sync or push lines" "$OUT/later-update.log"
  # The supported way to give a new profile its record: run the device script again.
  switch_with to-fork.sh to-fork-again
  if [ "$SWITCH_RC" -eq 0 ]; then check PASS "to-fork.sh run again (already on the build) completes"
  else check FAIL "to-fork.sh run again (already on the build) completes" "exit $SWITCH_RC
$(tail_of "$OUT/to-fork-again.log" 25)"; fi
  same "profile later now has the stable record" "$(channel_of "$H/profiles/later/config.yaml")" "stable"
  assert_fork_at "after to-fork.sh again, sticky profile work active" "$R_TAG" "$R_TIP"
  cli_check "\`hermes -p later update --check\`: up to date on stable $R_TAG" up "$R_TAG"
  same "the sticky active profile is still work" "$(cat "$H/active_profile" 2>/dev/null)" "work"
}

scenario_c() {  # scenario_c cli|http|desktop
  local surface="$1" before
  start_fakegh
  publish "$R_DIST" "$R_PREV"
  install_fork_latest
  assert_fork_at "fresh install while $R_PREV is the latest release" "$R_PREV" "$R_PREV_SHA"
  start_data "the build $R_PREV"
  before="$(head_sha)"
  if [ "$surface" = desktop ]; then
    mkdir -p "$(dirname "$DESKTOP_BRANCH_CONFIG")"
    printf '{"branch": "main"}\n' > "$DESKTOP_BRANCH_CONFIG"
    check INFO "the Desktop keeps a stale update setting {\"branch\": \"main\"} ($DESKTOP_BRANCH_CONFIG)"
  fi

  step "$R_TAG published as a PRERELEASE only"
  publish "$R_DIST" "$R_TAG" --prerelease
  case "$surface" in
    cli)
      cli_check "prerelease: hermes update --check says up to date on $R_PREV" up "$R_PREV"
      cli_update prerelease
      if [ "$UPDATE_RC" -eq 0 ]; then check PASS "prerelease: hermes update --yes completes"; else check FAIL "prerelease: hermes update --yes completes" "exit $UPDATE_RC
$(tail_of "$OUT/prerelease.log" 20)"; fi
      same "prerelease: hermes update --yes did not move HEAD" "$(head_sha)" "$before"
      if grep -q "$R_TAG" "$OUT/prerelease.log"; then check FAIL "prerelease: the update never names $R_TAG" "$(grep -n "$R_TAG" "$OUT/prerelease.log" | head -n 5)"
      else check PASS "prerelease: the update never names $R_TAG"; fi
      ;;
    http)
      serve_start || stop_here "the backend starts and the phone-style sign-in works" "$(tail_of "$OUT/serve.log" 30)
login: $(cat "$OUT/login.json" 2>/dev/null)"
      check PASS "the backend (hermes serve on 0.0.0.0) answers, password sign-in works ($(jget next < "$OUT/login.json"))"
      http_check "prerelease: GET /api/hermes/update/check says up to date" up
      # A client shows no button now; pressing it anyway must change nothing.
      http_update prerelease || true
      check INFO "prerelease: POST /api/hermes/update anyway: $HTTP_UPDATE_RESULT"
      same "prerelease: POST /api/hermes/update did not move HEAD" "$(head_sha)" "$before"
      ;;
    desktop)
      desktop_check "prerelease: the Desktop's update probe offers nothing" up "$R_PREV"
      ;;
  esac
  no_sync_lines "prerelease: no upstream-sync or push lines anywhere" "$H/logs/update.log"

  step "$R_TAG marked as the latest release"
  publish "$R_DIST" "$R_TAG"
  case "$surface" in
    cli)
      cli_check "latest: hermes update --check offers stable $R_TAG" offer "$R_TAG"
      data_before c-update "the build $R_PREV"
      SWITCH_PIDS="$(hermes_pids)"
      cli_update latest
      if [ "$UPDATE_RC" -eq 0 ]; then check PASS "latest: hermes update --yes completes"; else check FAIL "latest: hermes update --yes completes" "exit $UPDATE_RC
$(tail_of "$OUT/latest.log" 30)"; fi
      no_sync_lines "latest: no upstream-sync or push lines" "$OUT/latest.log"
      ;;
    http)
      serve_stop; serve_start || stop_here "the backend restarts" "$(tail_of "$OUT/serve.log" 30)"
      http_check "latest: GET /api/hermes/update/check offers $R_TAG" offer "$R_TAG"
      data_before c-update "the build $R_PREV"
      SWITCH_PIDS="$(hermes_pids)"
      http_update latest
      if [ "$HTTP_EXIT" = 0 ] && [ "$HTTP_OUTCOME" = success ] && [ "$HTTP_RECEIPT_ACTION" = "$HTTP_ACTION" ] && [ "$HTTP_POST_SHA" = "$R_TIP" ]; then
        check PASS "latest: POST /api/hermes/update ran the update to its receipt ($HTTP_UPDATE_RESULT)"
      else
        check FAIL "latest: POST /api/hermes/update ran the update to its receipt" "$HTTP_UPDATE_RESULT"
      fi
      no_sync_lines "latest: no upstream-sync or push lines" "$H/logs/update.log"
      serve_stop
      ;;
    desktop)
      desktop_check "latest: the Desktop's update probe offers $R_TAG" offer "$R_TAG"
      data_before c-update "the build $R_PREV"
      SWITCH_PIDS="$(hermes_pids)"
      desktop_apply latest
      same "latest: the button hands off with the stable channel" "$DESKTOP_TARGET_ARGS" "--channel stable"
      case "$DESKTOP_RUNNING_LINE" in
        *" update --yes "*"--channel stable") check PASS "latest: posix.sh ran \`$(sed 's/^running: //' <<< "$DESKTOP_RUNNING_LINE")\`" ;;
        *) check FAIL "latest: posix.sh ran hermes update on the stable channel" "${DESKTOP_RUNNING_LINE:-(no 'running:' line in the hand-off log)}" ;;
      esac
      if [ "$DESKTOP_RC" -eq 0 ] && [ "$(jget ok <<< "$DESKTOP_RESULT_JSON")" = true ]; then
        check PASS "latest: the hand-off finished and wrote ok:true ($DESKTOP_RESULT)"
      else
        check FAIL "latest: the hand-off finished and wrote ok:true" "$DESKTOP_RESULT
$(tail_of "$OUT/latest-handoff.log" 25)"
      fi
      no_sync_lines "latest: no upstream-sync or push lines" "$OUT/latest-handoff.log"
      ;;
  esac
  assert_fork_at "after the update" "$R_TAG" "$R_TIP"
  [ "$surface" = cli ] && cli_check "afterwards: hermes update --check says up to date" up "$R_TAG"
  [ "$surface" = desktop ] && desktop_check "afterwards: the Desktop's probe offers nothing" up "$R_TAG"
  if [ "$surface" = http ]; then
    serve_start && http_check "afterwards: GET /api/hermes/update/check says up to date" up
    serve_stop
  fi
  process_handover "the update from $R_PREV" "$SWITCH_PIDS"
  no_pushes "nothing tried to push to GitHub"
  data_after c-update "the build $R_TAG"
  finish
}

scenario_d() {
  start_fakegh
  publish "$R_DIST" "$R_PREV"
  install_official_oneliner
  assert_official_at "official install" "$R_BASE" norecord
  start_data official
  data_before d-to-fork official
  # The maintainer promotes $R_TAG while to-fork.sh runs: its lookup sees $R_PREV, the update
  # inside it already finds $R_TAG.
  publish "$R_DIST" "$R_TAG" --after-script-lookup
  switch_with to-fork.sh d-to-fork
  if grep -q "the latest release changed from $R_PREV to $R_TAG during the switch" "$OUT/d-to-fork.log"; then
    check PASS "latest changed between to-fork.sh's lookup and the update: it says so ($(grep -m 1 'latest release changed' "$OUT/d-to-fork.log" | sed 's/^ *//' | cut -c1-160))"
  else
    check FAIL "latest changed between to-fork.sh's lookup and the update: it says so" "$(grep -E 'latest release|checkout is at|✗' "$OUT/d-to-fork.log" | head -n 6)"
  fi
  after_fork_switch d-to-fork
  data_before d-to-official "the build"
  switch_with to-official.sh d-to-official
  after_official_switch d-to-official "$R_BASE"

  step "official publishes $R_NEXT_OFFICIAL"
  publish "$R_UPSTREAM" "$R_NEXT_OFFICIAL"
  cli_check "official device: hermes update --check offers $R_NEXT_OFFICIAL" offer "$R_NEXT_OFFICIAL"
  desktop_check "official device: the Desktop's update probe offers $R_NEXT_OFFICIAL" offer "$R_NEXT_OFFICIAL"
  cli_update d-official-update
  if [ "$UPDATE_RC" -eq 0 ]; then check PASS "official device: hermes update --yes completes"; else check FAIL "official device: hermes update --yes completes" "exit $UPDATE_RC
$(tail_of "$OUT/d-official-update.log" 30)"; fi
  assert_official_at "after the official update" "$R_NEXT_OFFICIAL"
  data_after d-to-official "official $R_NEXT_OFFICIAL"
  local stamp
  stamp="$(python3 -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])) or {}).get("_config_version"))' "$H/config.yaml" 2>/dev/null)"
  check INFO "config.yaml after official $R_NEXT_OFFICIAL: _config_version $stamp"

  step "to-fork.sh while the build's base ($R_BASE) is older than the installed official $R_NEXT_OFFICIAL"
  local before refs_before
  before="$(head_sha)"
  refs_before="$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes | sort)"
  data_before d-refused "official $R_NEXT_OFFICIAL"
  switch_with to-fork.sh d-refused
  if [ "$SWITCH_RC" -ne 0 ] && grep -q "older than" "$OUT/d-refused.log"; then
    check PASS "to-fork.sh refuses, exit $SWITCH_RC: $(grep -m 1 'older than' "$OUT/d-refused.log" | cut -c1-220)"
  else
    check FAIL "to-fork.sh refuses to move an official $R_NEXT_OFFICIAL install to a build based on $R_BASE" "exit $SWITCH_RC
$(tail_of "$OUT/d-refused.log" 25)"
  fi
  same "after the refusal: HEAD did not move" "$(head_sha)" "$before"
  same "after the refusal: origin is still the official repository" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$UPSTREAM_URL"
  same "after the refusal: still exactly one git remote" "$(remotes)" "origin"
  same "after the refusal: no branch was created or moved" "$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes | sort)" "$refs_before"
  cli_check "after the refusal: hermes update --check: up to date on stable $R_NEXT_OFFICIAL" up "$R_NEXT_OFFICIAL"
  data_after d-refused "official $R_NEXT_OFFICIAL"

  # What a person gets who does the switch by hand anyway (the three commands in to-fork.sh's header):
  # recorded as facts, so the report can say what the downgrade does to data 0.23.6 wrote.
  step "observation: the same switch by hand (the commands in to-fork.sh's header)"
  OBSERVE=1
  data_before d-manual "official $R_NEXT_OFFICIAL"
  local rc dir
  {
    hermes update --set-channel stable
    for dir in "$H"/profiles/*/; do [ -d "$dir" ] && hermes -p "$(basename "$dir")" update --set-channel stable; done
    git -C "$CHECKOUT" remote set-url origin "$FORK_URL"
    hermes update --yes < /dev/null
  } > "$OUT/d-manual.log" 2>&1
  rc=$?
  cat "$OUT/d-manual.log"
  check INFO "by hand, \`hermes update --yes\` from official $R_NEXT_OFFICIAL to the build exits $rc; HEAD is now $(head_sha | cut -c1-12) ($(version_line)); lines about the downgrade:" \
    "$(grep -n -i -E 'refus|downgrad|newer|older|config.yaml is at version|predates' "$OUT/d-manual.log" | cut -c1-220 | head -n 8)"
  check INFO "by hand: config.yaml _config_version is now $(python3 -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])) or {}).get("_config_version"))' "$H/config.yaml" 2>/dev/null); the build knows up to $(git -C "$CHECKOUT" grep -h -o '"_config_version": [0-9]*' HEAD -- hermes_cli/config_defaults.py | head -n 1)"
  if [ "$(head_sha)" = "$R_TIP" ]; then
    hermes config check > "$OUT/d-manual-config-check.log" 2>&1
    check INFO "by hand: \`hermes config check\` on the build exits $? and says:" "$(grep -v '^$' "$OUT/d-manual-config-check.log" | cut -c1-200 | head -n 10)"
    data_after d-manual "the build, under data official $R_NEXT_OFFICIAL wrote"
  fi
  OBSERVE=""
  finish
}

scenario_e() {
  start_fakegh
  fork_device
  data_before e-gone "the build"
  local before refs_before n0 n1 t0 out
  before="$(head_sha)"
  refs_before="$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes refs/tags | sort)"

  step "the build repository disappears"
  fg gone "$R_DIST" yes
  check INFO "$R_DIST now answers 404 on api.github.com, github.com and raw, and 401 (Basic challenge) on git smart HTTP, as GitHub does for a deleted repository"

  n0="$(fork_requests)"; t0="$(date +%s)"
  cli_check "repository gone: hermes update --check fails and says why" fail
  cli_update e-cli
  if [ "$UPDATE_RC" -ne 0 ]; then check PASS "repository gone: hermes update --yes fails (exit $UPDATE_RC): $(grep -m 1 -E 'Could not resolve|No update was applied' "$OUT/e-cli.log" | cut -c1-200)"
  else check FAIL "repository gone: hermes update --yes fails" "$(tail_of "$OUT/e-cli.log" 20)"; fi
  n1="$(fork_requests)"
  check INFO "the two CLI commands made $((n1 - n0)) request(s) for $R_DIST in $(( $(date +%s) - t0 ))s"
  [ $((n1 - n0)) -le 20 ] && check PASS "repository gone: no retry loop on the CLI ($((n1 - n0)) requests)" \
    || check FAIL "repository gone: no retry loop on the CLI" "$((n1 - n0)) requests for $R_DIST"

  serve_start || stop_here "the backend starts" "$(tail_of "$OUT/serve.log" 30)"
  n0="$(fork_requests)"
  http_check "repository gone: GET /api/hermes/update/check reports it cannot reach the update source" fail
  http_update e-http || true
  if [ "${HTTP_EXIT:-}" != 0 ] && [ "${HTTP_OUTCOME:-}" != success ]; then
    check PASS "repository gone: POST /api/hermes/update ends in a failed update ($HTTP_UPDATE_RESULT)"
  else
    check FAIL "repository gone: POST /api/hermes/update ends in a failed update" "${HTTP_UPDATE_RESULT:-}"
  fi
  serve_stop
  desktop_check "repository gone: the Desktop's probe reports an error, so the button hands nothing off" fail
  n1="$(fork_requests)"
  [ $((n1 - n0)) -le 40 ] && check PASS "repository gone: no retry loop on the backend or Desktop paths ($((n1 - n0)) requests)" \
    || check FAIL "repository gone: no retry loop on the backend or Desktop paths" "$((n1 - n0)) requests for $R_DIST"
  sleep 20
  n0="$(fork_requests)"; sleep 40; n1="$(fork_requests)"
  same "repository gone: nothing keeps asking for $R_DIST once the commands ended (requests in 40 s)" "$((n1 - n0))" "0"

  same "repository gone: HEAD did not move" "$(head_sha)" "$before"
  same "repository gone: no remote was added" "$(remotes)" "origin"
  same "repository gone: no branch or tag was created or moved" "$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes refs/tags | sort)" "$refs_before"
  same "repository gone: the checkout is still clean" "$(git -C "$CHECKOUT" status --porcelain)" ""
  if hermes --version > /dev/null 2>&1; then check PASS "repository gone: the install still starts"; else check FAIL "repository gone: the install still starts"; fi
  data_after e-gone "the build (repository gone)"

  data_before e-to-official "the build"
  switch_with to-official.sh e-to-official
  after_official_switch e-to-official "$R_BASE"
  data_after e-to-official official
  no_pushes "nothing tried to push to GitHub"
  finish
}

scenario_f() {
  start_fakegh
  fork_device
  local before
  before="$(head_sha)"
  data_before f-never "the build"

  step "what must never reach a device"
  publish "$R_DIST" "$R_PRERELEASE" --prerelease
  publish "$R_DIST" "$R_DRAFT" --draft
  publish "$R_UPSTREAM" "$R_NEXT_OFFICIAL"
  check INFO "published: $R_PRERELEASE as a prerelease, $R_DRAFT as a draft; $R_TAG_ONLY is a tag with no release; official released $R_NEXT_OFFICIAL"
  local latest redirect
  latest="$(curl -fsS "https://api.github.com/repos/$R_DIST/releases/latest" | jget tag_name)"
  redirect="$(curl -fsSI "https://github.com/$R_DIST/releases/latest" | tr -d '\r' | sed -n 's#^[Ll]ocation:.*/releases/tag/##p')"
  same "GitHub's 'latest' (API and website, what device/install.sh and the device scripts read) is still $R_TAG" "$latest $redirect" "$R_TAG $R_TAG"

  cli_check "hermes update --check: up to date on stable $R_TAG" up "$R_TAG"
  if grep -q -E "$R_PRERELEASE|$R_DRAFT|$R_TAG_ONLY|$R_NEXT_OFFICIAL" <<< "$LAST_OUT"; then
    check FAIL "hermes update --check names none of them" "$LAST_OUT"
  else check PASS "hermes update --check names none of them"; fi
  cli_update f-cli
  same "hermes update --yes did not move HEAD" "$(head_sha)" "$before"
  if grep -q -E "$R_PRERELEASE|$R_DRAFT|$R_TAG_ONLY|$R_NEXT_OFFICIAL" "$OUT/f-cli.log"; then
    check FAIL "hermes update --yes names none of them" "$(grep -n -E "$R_PRERELEASE|$R_DRAFT|$R_TAG_ONLY|$R_NEXT_OFFICIAL" "$OUT/f-cli.log" | head)"
  else check PASS "hermes update --yes names none of them"; fi
  serve_start || stop_here "the backend starts" "$(tail_of "$OUT/serve.log" 30)"
  http_check "GET /api/hermes/update/check: up to date" up
  serve_stop
  desktop_check "the Desktop's update probe offers nothing" up "$R_TAG"
  same "HEAD is still $R_TAG" "$(head_sha)" "$R_TIP"
  no_pushes "nothing tried to push to GitHub"
  data_after f-never "the build"
  finish
}

case "$SCENARIO" in
  fork-then-official|official-base|no-record|official-to-fork)
    start_fakegh
    publish "$R_DIST" "$R_TAG"
    case "$SCENARIO" in
      fork-then-official) scenario_fork_then_official ;;
      official-base) scenario_official_base ;;
      no-record) scenario_no_record ;;
      official-to-fork) install_official_latest() { install_official_base; }; scenario_official_to_fork ;;
    esac ;;
  lc-a-fresh-fork) scenario_a ;;
  lc-b-official-first) scenario_b ;;
  lc-c-cli) scenario_c cli ;;
  lc-c-http) scenario_c http ;;
  lc-c-desktop) scenario_c desktop ;;
  lc-d-official-moves) scenario_d ;;
  lc-e-fork-gone) scenario_e ;;
  lc-f-never) scenario_f ;;
  *) echo "lifecycle.sh: unknown scenario $SCENARIO" >&2; exit 2 ;;
esac
