#!/usr/bin/env bash
# mail-triage-mac.sh — metadata-only Gmail + BTEB triage on the Mac.
#
# Why here: `gws` (Gmail) and `bteb-mail` (IONOS IMAP) are authenticated only on this Mac.
# Privacy contract (see homeoffice/mail.py): full per-message metadata stays in
# ~/.local/state/ho-mail (0700/0600). What enters the Brain is:
#   MAIL-<day>.md / .json       Gmail digest & sidecar (metadata only)
#   MAIL-BTEB-<day>.md / .json  BTEB digest & sidecar (metadata only)
#
# Installed by: launchd ~/Library/LaunchAgents/com.palcacer.homeoffice-mail.plist.
set -uo pipefail

REPO="${HOMEOFFICE_REPO:-$HOME/Projects/homeoffice-assistant}"
BRAIN_SHARED="${HOMEOFFICE_BRAIN_SHARED:-$HOME/Antigravity_Brain/SHARED}"
STATE="${HO_MAIL_STATE_DIR:-$HOME/.local/state/ho-mail}"
DAYS="${HO_MAIL_DAYS:-14}"
BTEB_DAYS="${HO_BTEB_MAIL_DAYS:-120}"
TODAY="$(date +%F)"

# launchd starts with a minimal PATH — add the nix profile where gws lives.
export PATH="$HOME/.nix-profile/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

mkdir -p "$STATE/digest" "$BRAIN_SHARED/HOMEOFFICE/mail" || exit 1
LOG="$STATE/mail-triage.log"

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "$(date -Iseconds) error: python3 not found" >> "$LOG"; exit 1; }

# 1. Gmail triage (serialized single gws process; config.json provides self_emails & project rules)
"$PY" "$REPO/scripts/mail_digest.py" --days "$DAYS" \
  --out "$STATE/digest/MAIL-$TODAY.md" >/dev/null 2>>"$LOG"
rc=$?

gmail_ok=0
bteb_ok=0
if [ -s "$STATE/digest/MAIL-$TODAY.md" ]; then
  for f in "MAIL-$TODAY.md" "MAIL-$TODAY.json"; do
    [ -s "$STATE/digest/$f" ] || continue
    cp "$STATE/digest/$f" "$BRAIN_SHARED/HOMEOFFICE/mail/$f"
    chmod 0644 "$BRAIN_SHARED/HOMEOFFICE/mail/$f"
  done
  gmail_ok=1
  echo "$(date -Iseconds) ok rc=$rc → HOMEOFFICE/mail/MAIL-$TODAY.{md,json}" >> "$LOG"
else
  echo "$(date -Iseconds) failed rc=$rc (no Gmail digest written)" >> "$LOG"
fi

# 2. BTEB mailbox triage (read-only local IMAP sync + German metadata-only digest, non-fatal)
BTEB_SCRIPT="$BRAIN_SHARED/pi/skills/professional-secretary/scripts/mail-refresh-bteb.sh"
if [ -f "$BTEB_SCRIPT" ] && [ -f "$HOME/.config/bteb-mail/config.json" ]; then
  if bash "$BTEB_SCRIPT" --days "$BTEB_DAYS" >/dev/null 2>>"$LOG"; then
    bteb_ok=1
    echo "$(date -Iseconds) ok bteb → HOMEOFFICE/mail/MAIL-BTEB-$TODAY.{md,json}" >> "$LOG"
  else
    echo "$(date -Iseconds) warn bteb refresh failed (non-fatal)" >> "$LOG"
  fi
fi

# 3. Push the fresh sidecar(s) into the Pi SQLite immediately — a direct work mail
#    must never wait for the 6-hourly fallback timer. Retry because the Pi's
#    Syncthing/Nextcloud client may need a few seconds to receive the file.
#    Idempotent (dedupes by thread id), so extra attempts are harmless.
if { [ "$gmail_ok" -eq 1 ] || [ "$bteb_ok" -eq 1 ]; } && command -v ssh >/dev/null 2>&1; then
  for attempt in 1 2 3 4 5; do
    sleep 5
    out="$(ssh -o BatchMode=yes -o ConnectTimeout=5 pi 'ho mail --import-latest' 2>&1)"
    irc=$?
    if [ "$irc" -eq 0 ]; then
      echo "$(date -Iseconds) pi-import try=$attempt ok: $(printf '%s' "$out" | tail -n 1)" >> "$LOG"
      break
    fi
    echo "$(date -Iseconds) pi-import try=$attempt rc=$irc: $(printf '%s' "$out" | tail -n 1)" >> "$LOG"
  done
fi

[ "$gmail_ok" -eq 1 ] && exit 0
exit 1
