#!/usr/bin/env bash
# office-agent.sh — run one HomeOffice shift as a headless pi agent.
#
#   office-agent.sh morning    # 07:40 — build today's TODO list + ho tasks
#   office-agent.sh shift      # every 2h — work given handoffs + one research step
#   office-agent.sh research   # 22:30 — verify/propose new sources
#
# Design (see SHARED/pi/prompts/office/charter.md):
#   - local inference only: the Pi's ai-gateway (:4000) → Mac oMLX / Ryzen Ollama
#   - bounded tools, bounded turns, bounded wall-clock, one run at a time
#   - every run leaves a transcript + one line in SHIFT-LOG.md
#   - the agent never sends anything; approvals are collected as questions
#
# Env overrides: OFFICE_MODEL (default ai-gateway/homecloud-chat:latest)
#                OFFICE_TIMEOUT (default 2700 s)   OFFICE_TOOLS (tool allowlist)
set -uo pipefail

SHIFT="${1:-}"
case "$SHIFT" in
  morning|shift|research) ;;
  *) echo "usage: office-agent.sh morning|shift|research" >&2; exit 64 ;;
esac

SHARED="${HOMEOFFICE_BRAIN_SHARED:-/srv/homeoffice/Antigravity_Brain/SHARED}"
PROMPT_DIR="$SHARED/pi/prompts/office"
CHARTER="$PROMPT_DIR/charter.md"
PROMPT="$PROMPT_DIR/$SHIFT.md"
OUT="$SHARED/HOMEOFFICE/office"
LOG="$OUT/SHIFT-LOG.md"
TODAY="$(date -I)"
STAMP="$(date +%H%M)"
MODEL="${OFFICE_MODEL:-ai-gateway/homecloud-chat:latest}"
# The morning shift is the one artifact the human wakes up to, so it may fall back
# to ONE cloud model when the local muscle (Mac oMLX / Ryzen Ollama) is asleep.
# Day/research shifts stay local-only. Set OFFICE_MORNING_CLOUD=0 to disable.
CLOUD_MODEL="${OFFICE_CLOUD_MODEL:-deepseek/deepseek-flash}"
MORNING_CLOUD="${OFFICE_MORNING_CLOUD:-1}"
CLOUD=0
TIMEOUT="${OFFICE_TIMEOUT:-2700}"
TOOLS="${OFFICE_TOOLS:-read,write,edit,grep,find,ls,bash}"

say() { printf '%s\n' "$*"; }

[ -r "$CHARTER" ] && [ -r "$PROMPT" ] || { echo "office-agent: prompt files missing under $PROMPT_DIR" >&2; exit 66; }
mkdir -p "$OUT/$TODAY" || { echo "office-agent: cannot create $OUT/$TODAY" >&2; exit 67; }

# One shift at a time (a slow morning run must not overlap the 09:05 shift).
LOCK="$OUT/.office-agent.lock"
exec 9>"$LOCK"
if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
  say "office-agent: another shift is still running — skipping $SHIFT at $STAMP"
  exit 0
fi

PI_BIN="${OFFICE_PI_BIN:-$(command -v pi || true)}"
[ -n "$PI_BIN" ] || { echo "office-agent: pi not found on PATH" >&2; exit 68; }

# Morning idempotence: a retry (or a late catch-up) must never overwrite or
# duplicate the plan the human already has. Only the first run of the day writes.
if [ "$SHIFT" = "morning" ] && [ -s "$OUT/TODO-$TODAY.md" ] \
   && [ "$(date -r "$OUT/TODO-$TODAY.md" +%F 2>/dev/null || echo "")" = "$TODAY" ]; then
  say "office-agent: TODO-$TODAY.md already written today — morning shift is done, skipping"
  exit 0
fi

# Local muscle gate: never spend cloud tokens unless this is the morning shift.
MUSCLE="$(ho --json status 2>/dev/null | python3 -c 'import json,sys
try:
    d = json.load(sys.stdin)
    m = d.get("muscle", {})
    print("online" if m.get("muscle_online") else "asleep")
except Exception:
    print("unknown")' 2>/dev/null || echo unknown)"
if [ "$MUSCLE" != "online" ]; then
  if [ "$SHIFT" = "morning" ] && [ "$MORNING_CLOUD" != "0" ]; then
    say "office-agent: local muscle is $MUSCLE — morning uses the cloud fallback ($CLOUD_MODEL) so the day is ready in time"
    MODEL="$CLOUD_MODEL"
    CLOUD=1
  else
    say "office-agent: local AI muscle is $MUSCLE — $SHIFT skipped at $STAMP (no cloud fallback by design)"
    printf '%s | %s | skipped | muscle %s\n' "$(date -Iseconds)" "$SHIFT" "$MUSCLE" >> "$LOG"
    exit 0
  fi
fi

# Housekeeping: transcripts older than 30 days are disposable audit trail.
find "$OUT" -mindepth 2 -maxdepth 2 -name '*.md' -type f -mtime +30 -delete 2>/dev/null || true

TRANSCRIPT="$OUT/$TODAY/$SHIFT-$STAMP.md"
{
  printf '# %s shift — %s\n\nModel: %s · started %s\n\n' "$SHIFT" "$TODAY" "$MODEL" "$(date -Iseconds)"
} > "$TRANSCRIPT"

status="ok"
if command -v timeout >/dev/null 2>&1; then
  RUNNER=(timeout "$TIMEOUT")
else
  RUNNER=()
fi

# El turno compite con Nextcloud, Paperless y Syncthing por el MISMO disco USB
# (2026-12-13: un turno de research dejó el disco con la cola de bloque agotada,
# load 29, y todo el sistema en D-state). Un agente puede esperar; una web no.
# nice bajo la prioridad de CPU y ionice lo deja en best-effort-7 (casi idle) para
# el disco. Si no hay ionice/nice, se ejecuta igual: nunca es un requisito.
NICER=()
if command -v nice >/dev/null 2>&1; then NICER=(nice -n 10); fi
if command -v ionice >/dev/null 2>&1; then NICER+=(ionice -c2 -n7); fi

# Run once with a given model, appending to the transcript. Returns pi's exit code.
run_pi() {
  local model="$1"
  (
    cd "$SHARED" || exit 1
    TERM=dumb NO_COLOR=1 "${RUNNER[@]}" "${NICER[@]}" "$PI_BIN" -p \
      --no-session --no-mcp --no-extensions \
      --model "$model" \
      --tools "$TOOLS" \
      --append-system-prompt "$CHARTER" \
      "$(cat "$PROMPT")"
  ) >> "$TRANSCRIPT" 2>&1
}

# Some local models emit Hermes-style XML instead of native tool calls, loop
# until the output cap, or exit 0 without producing any output / TODO page.
# Treat those as failed attempts so the fallback gets a chance.
bad_output() {
  grep -qE '<tool_call>|Response was truncated' "$TRANSCRIPT" 2>/dev/null && return 0
  if [ "$SHIFT" = "morning" ] && [ ! -s "$OUT/TODO-$TODAY.md" ]; then
    return 0
  fi
  local body_lines
  body_lines="$(tail -n +4 "$TRANSCRIPT" 2>/dev/null | grep -cve '^[[:space:]]*$' || echo 0)"
  [ "$body_lines" -lt 4 ] && return 0
  return 1
}

run_pi "$MODEL"
rc=$?
if [ "$CLOUD" = "1" ]; then
  case "$rc" in
    0) status="ok(cloud)" ;;
    124) status="timeout(cloud)" ;;
    *) status="error($rc,cloud)" ;;
  esac
else
  status="ok"
  case "$rc" in
    0) status="ok" ;;
    124) status="timeout" ;;
    *) status="error($rc)" ;;
  esac
fi

FALLBACK="${OFFICE_FALLBACK_MODEL:-deepseek/deepseek-flash}"
if [ "$FALLBACK" != "$MODEL" ] && { [ "$rc" -ne 0 ] || bad_output; }; then
  reason="exit $rc"; bad_output && reason="malformed tool call / truncated output"
  say "office-agent: $MODEL failed ($reason) — retrying once with $FALLBACK"
  {
    printf '\n\n--- fallback retry: %s (primary failed: %s) ---\n\n' "$FALLBACK" "$reason"
  } >> "$TRANSCRIPT"
  run_pi "$FALLBACK"
  rc=$?
  case "$rc" in
    0) status="ok(fallback)" ;;
    124) status="timeout(fallback)" ;;
    *) status="error($rc,fallback)" ;;
  esac
fi

# One machine line in the shift log (the agent writes its own too — this is the proof).
SUMMARY="$(awk '/^(#{1,3}[[:space:]]*)?\*{0,2}SUMMARY:/{f=1} f' "$TRANSCRIPT" | head -n 6 | tr '\n' ' ' | cut -c1-400)"
[ -n "$SUMMARY" ] || SUMMARY="(no SUMMARY block)"
printf '%s | %s | %s | %s\n' "$(date -Iseconds)" "$SHIFT" "$status" "$SUMMARY" >> "$LOG"

say "office-agent: $SHIFT → $status · transcript $TRANSCRIPT"

# The 07:30 digest writes the newsletter *before* this shift, so the day's plan is
# only in TODO-<today>.md afterwards. Refresh the page once so what the human reads
# over coffee actually contains today's plan. Deterministic, no LLM, cheap.
if [ "$SHIFT" = "morning" ]; then
  ho newsletter >/dev/null 2>&1 || say "office-agent: newsletter refresh failed (non-fatal)"
fi

[ "$rc" -eq 0 ] && exit 0
exit 1
