# Sourced by run.sh; each scenario has its own home, container and log.
together() {  # Keep both lanes busy; the reports are still assembled in argument order.
  local name active=0 lanes=2
  [[ ${HQ_REHEARSE_LANES:-2} != 1 ]] || lanes=1
  for name in "$@"; do
    wanted "$name" || { say "  skipping $name (HQ_REHEARSE_ONLY)"; continue; }
    if (( active == lanes )); then
      wait -n || true   # the final report fails any scenario without its .done marker
      active=$((active - 1))
    fi
    SCENARIOS+=("$name")
    CONTAINERS+=("hfr-$RUN_ID-$name")
    say "  starting $name ($(date +%H:%M:%S))"
    run_scenario "$name" &
    active=$((active + 1))
  done
  wait
  for name in "$@"; do
    [ -f "$LOG_DIR/$RUN_ID.$name.part" ] || continue
    { printf '\n=================== scenario %s ===================\n' "$name"; cat "$LOG_DIR/$RUN_ID.$name.part"; } >> "$LOG"
    rm -f "$LOG_DIR/$RUN_ID.$name.part"
    say "  finished $name ($(date +%H:%M:%S))"
  done
}
