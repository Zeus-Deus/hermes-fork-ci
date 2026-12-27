#!/usr/bin/env bash
# inside.sh: one rehearsal scenario, run INSIDE a throwaway container by run.sh.
#
#   inside.sh <scenario>
#
# Scenarios (see README.md for what each one proves):
#   fork-then-official   candidate: install the build, use it, switch to official, read and continue
#   official-base        candidate: the same workload on a plain official install of the base tag
#   official-to-fork     published: official install with data, switch to the build
#   previous-build       published: install the previous build, update to this one
#   no-record            published: a build install whose channel record was never written
#
# The scripts are mounted read-only at /scripts; HOME is a fresh directory. Results go to
# $HOME/rehearsal: one status/title/evidence triple per check, reports and the shape capture.
set -uo pipefail

SCENARIO="${1:?scenario}"
R=/scripts/rehearse
DEVICE=/scripts/device
OUT="$HOME/rehearsal"
H="$HOME/.hermes"
CHECKOUT="$H/hermes-agent"
MODEL_PORT=8399
MODEL_LOG="$OUT/model-requests.jsonl"
SKILL=rehearsal-skill
INSTALL_FLAGS=(--skip-setup --skip-browser --skip-computer-use)
: "${R_TAG:?}" "${R_DIST:?}" "${R_UPSTREAM:?}" "${R_BASE:?}" "${R_TIP:?}" "${R_DIST_URL:?}"
UPSTREAM_URL="https://github.com/$R_UPSTREAM.git"
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$OUT/checks" "$HOME/work"
cd "$HOME"

N=0
check() {  # check PASS|FAIL|INFO <title> [evidence]
  N=$((N + 1))
  local base
  base="$(printf '%s/checks/%s-%03d' "$OUT" "$SCENARIO" "$N")"
  printf '%s\n' "$1" > "$base.status"
  printf '%s\n' "$2" > "$base.title"
  [ -z "${3:-}" ] || printf '%s\n' "$3" > "$base.evidence"
  printf '[%s] %s\n' "$1" "$2"
  [ -z "${3:-}" ] || printf '%s\n' "$3" | sed 's/^/        /'
}
same() {  # same <title> <actual> <wanted>
  if [ "$2" = "$3" ]; then check PASS "$1"; else check FAIL "$1" "expected: $3
actual:   $2"; fi
}
step() { printf '\n### %s (%s)\n' "$*" "$(date -u +%H:%M:%S)"; }
tail_of() { tail -n "${2:-25}" "$1" 2>/dev/null | cut -c1-300; }
finish() { : > "$OUT/checks/$SCENARIO.done"; step "scenario $SCENARIO finished"; exit 0; }
stop_here() { check FAIL "$1" "${2:-}"; step "scenario $SCENARIO stopped early: later checks did not run"; exit 0; }

# ---- an unreachable GitHub ---------------------------------------------------------------------

# Official releases up to 1.1.1 look the stable release up once, so one refused connection ends the
# update before anything moves. That says nothing about the build: such a step is run again.
github_unreachable() {  # github_unreachable <log>: the updater stopped because api.github.com could not be reached
  grep -qE 'Could not resolve the stable source channel: (Connection to api\.github\.com failed|api\.github\.com did not answer|GitHub is having trouble)' "$1"
}
network_facts() {  # what this container sees of api.github.com, for the report. No credentials.
  printf 'at %s\n' "$(date -u +%H:%M:%S)"
  grep '^nameserver' /etc/resolv.conf
  python3 - <<'EOF'
import socket
try:
    found = sorted({(a[0], a[4][0]) for a in socket.getaddrinfo("api.github.com", 443, type=socket.SOCK_STREAM)})
except OSError as exc:
    found = []
    print("lookup failed:", exc)
for family, address in found:
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        try:
            s.connect((address, 443))
            print(address, "connects")
        except OSError as exc:
            print(address, exc)
EOF
}
updater_step() {  # updater_step <log> <command...>: its exit status; at most 4 tries, only while GitHub is unreachable
  local log="$1" try rc
  shift
  for try in 1 2 3 4; do
    rc=0
    "$@" > "$log" 2>&1 || rc=$?
    if [ "$try" -eq 4 ] || ! github_unreachable "$log"; then break; fi
    check INFO "the updater could not reach api.github.com (try $try of 4); running the step again" "$(network_facts 2>&1)"
    sleep $((try * 20))
  done
  return "$rc"
}

# ---- installs ---------------------------------------------------------------------------------

official_installer_from() {  # official_installer_from <git url> <owner/repo> <tag> -> path of scripts/install.sh at that tag
  local dest="$OUT/installer-$3.sh"
  case "$1" in
    https://github.com/*) curl -fsSL --retry 4 --retry-connrefused --connect-timeout 10 --max-time 120 "https://raw.githubusercontent.com/$2/$3/scripts/install.sh" -o "$dest" || return 1 ;;
    *) rm -rf "$OUT/installer-src" && git init -q "$OUT/installer-src" \
         && git -C "$OUT/installer-src" fetch -q --depth 1 "$1" "refs/tags/$3" \
         && git -C "$OUT/installer-src" show FETCH_HEAD:scripts/install.sh > "$dest" || return 1
       rm -rf "$OUT/installer-src" ;;
  esac
  printf '%s' "$dest"
}

install_build() {  # install_build <tag>: the build, with device/install.sh
  step "install $1 with device/install.sh"
  bash "$DEVICE/install.sh" --tag "$1" "${INSTALL_FLAGS[@]}" > "$OUT/install.log" 2>&1
  local rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "device/install.sh --tag $1 completes" "exit $rc
$(tail_of "$OUT/install.log")"
  check PASS "device/install.sh --tag $1 completes"
}

install_official_base() {  # plain official install of the base tag, same flags, same channel record
  step "install official $R_BASE with the official installer"
  local installer rc
  installer="$(official_installer_from "$UPSTREAM_URL" "$R_UPSTREAM" "$R_BASE")" \
    || stop_here "the official installer script of $R_BASE downloads"
  env -u HERMES_REPO_URL -u HERMES_INSTALL_CHANNEL bash "$installer" --branch "$R_BASE" "${INSTALL_FLAGS[@]}" > "$OUT/install.log" 2>&1
  rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "the official installer installs $R_BASE" "exit $rc
$(tail_of "$OUT/install.log")"
  "$CHECKOUT/.hermes/bin/hermes" update --set-channel stable
  check PASS "the official installer installs $R_BASE"
}

install_official_latest() {  # what a device has today: the official one-liner
  step "install official (latest stable) with the official installer"
  local rc
  curl -fsSL --retry 4 --retry-connrefused --connect-timeout 10 --max-time 120 https://hermes-agent.nousresearch.com/install.sh -o "$OUT/installer-official.sh" \
    || stop_here "the official installer downloads"
  env -u HERMES_REPO_URL -u HERMES_INSTALL_CHANNEL bash "$OUT/installer-official.sh" "${INSTALL_FLAGS[@]}" > "$OUT/install.log" 2>&1
  rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "the official installer completes" "exit $rc
$(tail_of "$OUT/install.log")"
  check PASS "the official installer completes ($(version_line))"
}

# ---- facts about the install ------------------------------------------------------------------

version_line() { hermes --version 2>/dev/null | grep -m 1 '^Hermes Agent v' || true; }
head_sha() { git -C "$CHECKOUT" rev-parse HEAD; }
remotes() { git -C "$CHECKOUT" remote | tr '\n' ' ' | sed 's/ $//'; }
gateway_pids() { pgrep -f 'hermes_cli.main .*gateway run' | sort | tr '\n' ' ' | sed 's/ $//'; }
# Since official 1.0.0 one record in the root home serves every profile and a named profile's own
# entry is ignored; older releases read each home's own.
one_record() { grep -q '^def channel_config_path' "$CHECKOUT/hermes_cli/update_channel.py" 2>/dev/null; }
channel_of() {  # channel_of <config.yaml>: this install's saved channel as the release reads it for that home, or nothing
  local file="$1"
  case "$file" in "$H"/profiles/*) if one_record; then file="$H/config.yaml"; fi ;; esac
  python3 - "$file" "$(hermes update --install-id 2>/dev/null | tail -n 1)" <<'EOF'
import sys, yaml
try:
    config = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
except OSError:
    config = {}
record = ((config.get("update") or {}).get("installs") or {}).get(sys.argv[2]) or {}
print(record.get("channel") or "")
EOF
}

expected_build_version() {  # <base version>+<K>, K = commits between the base tag and the tip
  local count
  count="$(git -C "$CHECKOUT" rev-list --count "refs/tags/$R_BASE..$R_TIP" 2>/dev/null)" || return 1
  printf '%s+%s' "${R_BASE#v}" "$count"
}

assert_build() {  # assert_build <when>: HEAD, version, channel, remotes of an install of the build
  local when="$1" want line
  same "$when: checkout HEAD is the tip of $R_TAG" "$(head_sha)" "$R_TIP"
  line="$(version_line)"
  if want="$(expected_build_version)"; then
    case "$line" in
      "Hermes Agent v$want "*|"Hermes Agent v$want."*) check PASS "$when: hermes --version reports $want ($line)" ;;
      *) check FAIL "$when: hermes --version reports $want" "it prints: ${line:-(nothing)}
tags merged into HEAD: $(git -C "$CHECKOUT" tag --merged HEAD | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 5 | tr '\n' ' ')" ;;
    esac
  else
    check FAIL "$when: hermes --version reports ${R_BASE#v}+K" "the base tag $R_BASE is not in the clone, so K cannot be counted; it prints: $line"
  fi
  same "$when: the install's channel record is stable" "$(channel_of "$H/config.yaml")" "stable"
  same "$when: exactly one git remote" "$(remotes)" "origin"
}

# ---- the fake model and the workload ----------------------------------------------------------

start_model() {
  pgrep -f "fake_model.py --port $MODEL_PORT" >/dev/null && return 0
  python3 "$R/fake_model.py" --port "$MODEL_PORT" --log "$MODEL_LOG" > "$OUT/model.out" 2>&1 &
  local i
  for i in $(seq 1 50); do
    curl -fsS "http://127.0.0.1:$MODEL_PORT/v1/models" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  stop_here "the fake model endpoint starts" "$(tail_of "$OUT/model.out")"
}

chat() {  # chat <profile> <text> [chat flags]: one non-interactive turn; sets CHAT_RC, ANSWER, SID
  local profile="$1" text="$2"
  shift 2
  # Always name the profile: a sticky active profile must not redirect a "default" chat.
  (cd "$HOME/work" && hermes -p "$profile" chat -q "$text" -Q "$@") > "$OUT/chat.out" 2> "$OUT/chat.err" </dev/null
  CHAT_RC=$?
  ANSWER="$(grep -m 1 '^reply ' "$OUT/chat.out" || true)"
  SID="$(sed -n 's/^session_id: //p' "$OUT/chat.err" | tail -n 1)"
  cat "$OUT/chat.out" "$OUT/chat.err" | cut -c1-300
}

turn() {  # turn <title> <profile> <text> <expected turn number> [chat flags]
  local title="$1" profile="$2" text="$3" number="$4"
  shift 4
  chat "$profile" "$text" "$@"
  if [ "$CHAT_RC" -eq 0 ] && [ "$ANSWER" = "reply $number to: $text" ] && [ -n "$SID" ]; then
    check PASS "$title"
  elif [ "$CHAT_RC" -eq 0 ] && [ "${ANSWER#"reply $number to: $text"}" != "$ANSWER" ] && [ -n "$SID" ]; then
    # The answer echoes the user turn as the model received it: the build appended something.
    check PASS "$title"
    check INFO "the running build appended a note to that user turn before sending it:" "${ANSWER#"reply $number to: $text"}"
  else
    check FAIL "$title" "exit $CHAT_RC; expected answer: reply $number to: $text
stdout: $(tail_of "$OUT/chat.out" 8)
stderr: $(tail_of "$OUT/chat.err" 12)"
    local home="$H"
    [ "$profile" = default ] || home="$H/profiles/$profile"
    check INFO "diagnostics for that failed chat (profile $profile)" "active_profile: $(cat "$H/active_profile" 2>/dev/null || echo none)
gateway_state.json: $(head -c 600 "$home/gateway_state.json" 2>/dev/null || echo missing)
gateway.pid: $(head -c 300 "$home/gateway.pid" 2>/dev/null || echo missing)
processes: $(ps -eo pid,ppid,etimes,args 2>/dev/null | grep -E 'hermes|gateway' | grep -v grep | cut -c1-200)
gateway.log: $(tail -n 15 "$home/logs/gateway.log" 2>/dev/null | cut -c1-240)
errors.log: $(tail -n 10 "$home/logs/errors.log" 2>/dev/null | cut -c1-240)"
  fi
}

workload() {  # workload <who>: the scripted use every scenario starts from. Sets SID_A, SID_B, SID_C.
  local who="$1" ok=true key
  step "workload, written by $who"
  start_model
  for key in "model.provider custom" "model.base_url http://127.0.0.1:$MODEL_PORT/v1" "model.default rehearsal-model" "model.api_key rehearsal-not-a-key"; do
    # shellcheck disable=SC2086
    hermes -p default config set $key || ok=false
  done
  [ "$ok" = true ] || stop_here "$who: config points at the fake model endpoint"
  # A custom skill, written before the first chat so every chat's stored prompt already lists it.
  mkdir -p "$H/skills/$SKILL"
  printf -- '---\nname: %s\ndescription: Use when rehearsing. A marker skill written during the rehearsal.\n---\n\n# Rehearsal skill\n\nMarker 4711.\n' "$SKILL" > "$H/skills/$SKILL/SKILL.md"
  turn "$who: new chat in the default profile" default "alpha one: what is the first answer" 1 --source cli
  SID_A="$SID"
  turn "$who: the same chat continued (the model receives the first turn again)" default "alpha two: and the second" 2 --source cli --resume "$SID_A"
  same "$who: the continued chat kept its session id" "$SID" "$SID_A"
  turn "$who: a one-shot chat" default "bravo: a one-shot question" 1
  SID_B="$SID"
  if hermes -p default sessions rename "$SID_A" "Rehearsal renamed chat"; then check PASS "$who: chat renamed"; else check FAIL "$who: chat renamed"; fi
  if hermes profile create work --clone --no-alias > "$OUT/profile.log" 2>&1 && hermes profile create notes --no-alias >> "$OUT/profile.log" 2>&1; then
    check PASS "$who: named profiles created (work: cloned, notes: empty)"
  else
    check FAIL "$who: named profiles created" "$(tail_of "$OUT/profile.log")"
  fi
  turn "$who: new chat in profile work" work "charlie one: a question in the work profile" 1 --source cli
  SID_C="$SID"
  turn "$who: profile chat continued" work "charlie two: and one more" 2 --source cli --resume "$SID_C"
  printf 'SID_A=%s\nSID_B=%s\nSID_C=%s\n' "$SID_A" "$SID_B" "$SID_C" > "$OUT/ids.env"
}

report() {  # report <label> <who>: what the running build itself reports -> $OUT/report-<label>.json
  local log="$OUT/report-$1.log"
  if python3 "$R/state.py" collect --out "$OUT/report-$1.json" --profiles default,work --skill "$SKILL" > "$log" 2>&1; then
    check PASS "$2 reports its sessions, transcripts, profiles and skills ($(tail -n 1 "$log"))"
  else
    check FAIL "$2 reports its sessions, transcripts, profiles and skills" "$(tail_of "$log")"
  fi
}

settle() {  # titles are written a moment after a turn: wait until two reports in a row agree
  local i
  python3 "$R/state.py" collect --out "$OUT/settle-a.json" --profiles default,work > /dev/null 2>&1
  for i in 1 2 3 4 5 6; do
    sleep 2
    python3 "$R/state.py" collect --out "$OUT/settle-b.json" --profiles default,work > /dev/null 2>&1
    cmp -s "$OUT/settle-a.json" "$OUT/settle-b.json" && break
    mv "$OUT/settle-b.json" "$OUT/settle-a.json"
  done
  rm -f "$OUT/settle-a.json" "$OUT/settle-b.json"
}

await_housekeeping() {
  # The gateway records a result-compaction mark in each store it holds open, on a 60 s housekeeping
  # tick. Capture both builds after that tick, or the comparison depends on which side of it a leg
  # ended. Bounded and never a verdict: without the mark the capture goes ahead and shapediff decides.
  local i
  for i in $(seq 1 45); do
    python3 - "$H/state.db" "$H/profiles/work/state.db" <<'PY' && return 0
import sqlite3, sys
for path in sys.argv[1:]:
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        row = db.execute("SELECT 1 FROM state_meta WHERE key='gateway.admission.result_compaction.v1'").fetchone()
        db.close()
    except sqlite3.Error:
        row = None
    if row is None:
        sys.exit(1)
PY
    sleep 2
  done
  check INFO "no housekeeping mark in both stores after 90 s; the home is captured as it is"
}

shape() {
  await_housekeeping
  if python3 "$R/state.py" shape --home "$HOME" --out "$OUT/shape.json" > "$OUT/shape.log" 2>&1; then
    check PASS "shape of the home captured ($(head -n 1 "$OUT/shape.log"))"
  else
    check FAIL "shape of the home captured" "$(tail_of "$OUT/shape.log")"
  fi
}

compare() {  # compare <title> <before label> <after label> [state.py compare flags]
  local title="$1" before="$OUT/report-$2.json" after="$OUT/report-$3.json" result
  shift 3
  if result="$(python3 "$R/state.py" compare "$before" "$after" "$@" 2>&1)"; then check PASS "$title"; else check FAIL "$title" "$result"; fi
}

history_sent() {  # history_sent <title> <report label> <profile> <session> <text>
  local result
  if result="$(python3 "$R/state.py" sent --log "$MODEL_LOG" --report "$OUT/report-$2.json" --profile "$3" --session "$4" --text "$5" 2>&1)"; then
    check PASS "$1"
  else
    check FAIL "$1" "$result"
  fi
}

stop_hermes() {  # end every Hermes process so the next command starts from the code on disk
  local i
  # -p default: with a sticky active profile, a bare `gateway stop` parks THAT profile
  # (gateway.parked), and its chats then fail with "Gateway connection timed out".
  hermes -p default gateway stop > /dev/null 2>&1 || true
  for i in $(seq 1 30); do
    pgrep -f 'hermes_cli\.main' > /dev/null || return 0
    [ "$i" -ne 10 ] || pkill -f 'hermes_cli\.main' || true
    sleep 0.5
  done
  pkill -9 -f 'hermes_cli\.main' || true
}

read_and_continue() {
  # read_and_continue <reader> <writer> <written label>: the reader build lists and exports what
  # the writer build wrote, continues two of its chats, starts a new one, restarts, reads again.
  local reader="$1" writer="$2" written="$3" slug="${1// /-}"
  step "$reader reads what $writer wrote"
  report "read-by-$slug" "$reader"
  compare "$reader lists the same sessions in both profiles, with equal titles and transcripts, the same profiles and the skill" "$written" "read-by-$slug"

  step "$reader continues chats $writer wrote"
  turn "$reader continues a chat written by $writer (third turn: the model received both stored turns)" default "alpha three: continued by $reader" 3 --source cli --resume "$SID_A"
  same "$reader: the continued chat kept its session id" "$SID" "$SID_A"
  history_sent "$reader sent exactly the stored transcript of that chat to the model" "$written" default "$SID_A" "alpha three: continued by $reader"
  turn "$reader continues the chat written by $writer in profile work" work "charlie three: continued by $reader" 3 --source cli --resume "$SID_C"
  history_sent "$reader sent exactly the stored transcript of the profile chat to the model" "$written" work "$SID_C" "charlie three: continued by $reader"
  turn "$reader starts a new chat" default "delta: a new chat by $reader" 1 --source cli
  settle

  step "fresh process: stop every Hermes process, read everything again"
  stop_hermes
  same "no Hermes process is left before the re-read" "$(pgrep -f 'hermes_cli\.main' | tr '\n' ' ')" ""
  report "reread-by-$slug" "$reader (fresh process)"
  compare "after a restart: old transcripts intact, the two continued chats grew by one turn each, one new chat" \
    "$written" "reread-by-$slug" --grown "$SID_A=2" --grown "$SID_C=2" --new default=1
}

process_handover() {  # process_handover <when> <Hermes pids before the move>: old code gone, new gateway healthy
  local when="$1" before="$2" pid survivors="" state
  if [ -z "$before" ]; then
    check FAIL "$when: a Hermes process of the previous code was running before the move (else 'none survived' proves nothing)" "no hermes_cli.main process was running"
  else
    for pid in $before; do kill -0 "$pid" 2>/dev/null && survivors="$survivors $pid"; done
    if [ -z "$survivors" ]; then
      check PASS "$when: no Hermes process of the previous code survived (before: $before)"
    else
      check FAIL "$when: no Hermes process of the previous code survived" "still running:$survivors
$(ps -o pid,lstart,args -p "${survivors# }" 2>/dev/null | cut -c1-200)"
    fi
  fi
  state="$(python3 - "$H/gateway_state.json" "$(head_sha)" "$before" <<'PY'
import json, os, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError) as error:
    print(f"no readable gateway_state.json ({error})"); sys.exit(1)
pid, sha, state = data.get("pid"), data.get("code_sha"), data.get("gateway_state")
alive = isinstance(pid, int) and os.path.exists(f"/proc/{pid}")
problems = [p for p, bad in (("not running", not alive), (f"state {state}", state != "running"),
            (f"code {str(sha)[:12]} is not HEAD", sha != sys.argv[2]),
            ("same process as before", str(pid) in sys.argv[3].split())) if bad]
print(f"gateway pid {pid}, {state}, code {str(sha)[:12]}" + ("" if not problems else ": " + ", ".join(problems)))
sys.exit(1 if problems else 0)
PY
)"
  if [ $? -eq 0 ]; then check PASS "$when: a new gateway runs the new code ($state)"
  else check FAIL "$when: a new gateway runs the new code" "$state"; fi
}

no_sync_lines() {  # no_sync_lines <title> <log>: the fork-sync code must never have run
  local found
  found="$(grep -n -E 'Fetching upstream|Syncing fork|Adding upstream|Pushing|force-with-lease' "$2" || true)"
  if [ -z "$found" ]; then check PASS "$1"; else check FAIL "$1" "$found"; fi
}

# ---- scenarios --------------------------------------------------------------------------------

scenario_fork_then_official() {
  install_build "$R_TAG"
  assert_build "fresh install"
  workload "the build"
  settle
  report written "the build"
  shape

  step "switch to official with device/to-official.sh"
  local before_pids rc tag peeled line
  before_pids="$(pgrep -f 'hermes_cli\.main' | sort | tr '\n' ' ' | sed 's/ $//')"
  updater_step "$OUT/to-official.log" bash "$DEVICE/to-official.sh"
  rc=$?
  cat "$OUT/to-official.log"
  [ "$rc" -eq 0 ] || stop_here "device/to-official.sh completes" "exit $rc
$(tail_of "$OUT/to-official.log" 40)"
  check PASS "device/to-official.sh completes"
  tag="$(git -C "$CHECKOUT" describe --tags --exact-match HEAD 2>/dev/null || true)"
  peeled="$(git ls-remote --tags "$UPSTREAM_URL" "refs/tags/$tag" "refs/tags/$tag^{}" 2>/dev/null | awk -v t="refs/tags/$tag" '$2 == t "^{}" { p = $1 } $2 == t { q = $1 } END { print (p != "" ? p : q) }')"
  if [ -n "$tag" ] && [ "$peeled" = "$(head_sha)" ]; then
    check PASS "the checkout is now the official release $tag ($(head_sha | cut -c1-12), as $R_UPSTREAM serves it)"
  else
    check FAIL "the checkout is now an official release" "HEAD $(head_sha), exact tag '${tag:-none}', $R_UPSTREAM serves that tag at '${peeled:-nothing}'"
  fi
  if [ "$R_STAGE" = lifecycle ]; then same "read-back uses the pinned official base" "$tag" "$R_BASE"; fi
  [ "$tag" = "$R_BASE" ] || check INFO "official's latest release is $tag, newer than the build's base $R_BASE: the read-back below is against $tag"
  line="$(version_line)"
  case "$line" in
    "Hermes Agent v${tag#v} "*) check PASS "hermes --version is the plain official version ($line)" ;;
    *) check FAIL "hermes --version is the plain official version ${tag#v}" "it prints: ${line:-(nothing)}" ;;
  esac
  same "origin is the official repository" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "$UPSTREAM_URL"
  same "still exactly one git remote" "$(remotes)" "origin"
  same "stable channel record: default profile" "$(channel_of "$H/config.yaml")" "stable"
  same "stable channel record: profile work" "$(channel_of "$H/profiles/work/config.yaml")" "stable"
  same "stable channel record: profile notes (had none before the switch)" "$(channel_of "$H/profiles/notes/config.yaml")" "stable"
  no_sync_lines "the update printed no upstream-sync or push lines" "$OUT/to-official.log"
  process_handover "the switch to official" "$before_pids"

  read_and_continue official "the build" written
  finish
}

scenario_official_base() {
  install_official_base
  same "official install: checkout HEAD is $R_BASE" "$(head_sha)" "$(git -C "$CHECKOUT" rev-parse "refs/tags/$R_BASE^{commit}")"
  workload official
  settle
  report written official
  shape
  finish
}

scenario_official_to_fork() {
  install_official_latest
  workload official
  settle
  report written official
  shape
  if [ -n "${R_STOP_BEFORE_SWITCH:-}" ]; then
    check INFO "stopped before the switch (development run): to-fork.sh and everything after it did not run"
    finish
  fi

  step "switch to the build with device/to-fork.sh"
  local rc out
  updater_step "$OUT/to-fork.log" env HERMES_FORK_REPO="$R_DIST" bash "$DEVICE/to-fork.sh"
  rc=$?
  cat "$OUT/to-fork.log"
  [ "$rc" -eq 0 ] || stop_here "device/to-fork.sh completes" "exit $rc
$(tail_of "$OUT/to-fork.log" 40)"
  check PASS "device/to-fork.sh completes"
  assert_build "after to-fork.sh"
  same "origin is the distribution repository" "$(git -C "$CHECKOUT" config --get remote.origin.url)" "https://github.com/$R_DIST.git"
  updater_step "$OUT/check.log" hermes update --check
  out="$(cat "$OUT/check.log")"
  printf '%s\n' "$out"
  if grep -q "Update channel: stable" <<< "$out" && grep -q "Up to date with the latest release (stable $R_TAG" <<< "$out"; then
    check PASS "hermes update --check: up to date on stable $R_TAG"
  else
    check FAIL "hermes update --check: up to date on stable $R_TAG" "$out"
  fi
  no_sync_lines "the update printed no upstream-sync or push lines" "$OUT/to-fork.log"
  same "stable channel record: profile work" "$(channel_of "$H/profiles/work/config.yaml")" "stable"
  same "stable channel record: profile notes" "$(channel_of "$H/profiles/notes/config.yaml")" "stable"

  read_and_continue "the build" official written
  finish
}

scenario_previous_build() {
  : "${R_PREV:?}"
  local prev_sha out rc
  install_build "$R_PREV"
  prev_sha="$(git -C "$CHECKOUT" rev-parse "refs/tags/$R_PREV^{commit}")"
  same "previous build $R_PREV installed" "$(head_sha)" "$prev_sha"
  step "hermes update from $R_PREV"
  updater_step "$OUT/check.log" hermes update --check
  out="$(cat "$OUT/check.log")"
  printf '%s\n' "$out"
  if grep -q "Selected release available: stable $R_TAG" <<< "$out"; then
    check PASS "hermes update --check on $R_PREV offers stable $R_TAG"
  else
    check FAIL "hermes update --check on $R_PREV offers stable $R_TAG" "$out"
  fi
  updater_step "$OUT/update.log" hermes update --yes
  rc=$?
  cat "$OUT/update.log"
  if [ "$rc" -eq 0 ]; then check PASS "hermes update --yes completes"; else check FAIL "hermes update --yes completes" "exit $rc
$(tail_of "$OUT/update.log" 40)"; fi
  assert_build "after the update from $R_PREV"
  no_sync_lines "the update printed no upstream-sync or push lines" "$OUT/update.log"
  updater_step "$OUT/check.log" hermes update --check
  out="$(cat "$OUT/check.log")"
  if grep -q "Up to date with the latest release (stable $R_TAG" <<< "$out"; then
    check PASS "hermes update --check afterwards: up to date on stable $R_TAG"
  else
    check FAIL "hermes update --check afterwards: up to date on stable $R_TAG" "$out"
  fi
  finish
}

scenario_no_record() {
  step "install $R_TAG with the official installer only: no channel record is written"
  local installer rc before refs_before out
  installer="$(official_installer_from "$R_DIST_URL" "$R_DIST" "$R_TAG")" || stop_here "the installer script of $R_TAG downloads"
  env -u HERMES_INSTALL_CHANNEL HERMES_REPO_URL="$R_DIST_URL" bash "$installer" --branch "$R_TAG" "${INSTALL_FLAGS[@]}" > "$OUT/install.log" 2>&1
  rc=$?
  cat "$OUT/install.log"
  [ "$rc" -eq 0 ] || stop_here "install by tag without a channel record completes" "exit $rc
$(tail_of "$OUT/install.log")"
  same "the install has no channel record" "$(channel_of "$H/config.yaml")" ""
  same "the install is at the tip of $R_TAG" "$(head_sha)" "$R_TIP"
  before="$(head_sha)"
  refs_before="$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes | sort)"

  step "hermes update --check without a record"
  out="$(hermes update --check 2>&1)"
  rc=$?
  printf '%s\n' "$out"
  check INFO "without a record, hermes update --check exits $rc and prints:" "$(printf '%s\n' "$out" | grep -v '^$' | cut -c1-220 | head -n 12)"
  same "update --check did not move HEAD" "$(head_sha)" "$before"

  step "hermes update --yes without a record"
  hermes update --yes > "$OUT/update.log" 2>&1
  rc=$?
  cat "$OUT/update.log"
  check INFO "without a record, hermes update --yes exits $rc and prints:" "$(grep -v '^$' "$OUT/update.log" | cut -c1-220 | head -n 25)"
  same "update --yes did not move HEAD" "$(head_sha)" "$before"
  same "update --yes added no remote" "$(remotes)" "origin"
  same "update --yes created or moved no branch" "$(git -C "$CHECKOUT" for-each-ref --format='%(refname) %(objectname)' refs/heads refs/remotes | sort)" "$refs_before"
  no_sync_lines "update --yes printed no upstream-sync or push lines" "$OUT/update.log"
  same "the checkout is still clean" "$(git -C "$CHECKOUT" status --porcelain)" ""
  if hermes --version > /dev/null 2>&1; then check PASS "the install still starts"; else check FAIL "the install still starts"; fi
  finish
}

# Sourced by lifecycle.sh for the helpers above: then it dispatches its own scenarios.
[ "${BASH_SOURCE[0]}" = "$0" ] || return 0
case "$SCENARIO" in
  fork-then-official) scenario_fork_then_official ;;
  official-base) scenario_official_base ;;
  official-to-fork) scenario_official_to_fork ;;
  previous-build) scenario_previous_build ;;
  no-record) scenario_no_record ;;
  *) echo "inside.sh: unknown scenario $SCENARIO" >&2; exit 2 ;;
esac
