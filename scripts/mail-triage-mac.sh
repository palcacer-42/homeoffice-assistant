#!/usr/bin/env bash
# mail-triage-mac.sh — daily metadata-only Gmail triage on the Mac (06:20).
#
# Why here: `gws` is authenticated only on this Mac, so the Pi cannot read Gmail.
# Privacy contract (see homeoffice/mail.py): full per-message metadata stays in
# ~/.local/state/ho-mail (0700/0600). What enters the Brain is:
#   MAIL-<day>.md    human digest (sender, subject, one derived action line)
#   MAIL-<day>.json  metadata-only sidecar (no bodies, no snippets) which the Pi
#                    imports on its own collect/digest timers, so the cockpit's
#                    MAIL desk fills without a manual `ho mail --import-latest`.
#
# Installed by: launchd com.homeoffice.mail (see nix/quarantine or the
# plist in ~/Library/LaunchAgents). Safe to run by hand any time.
set -uo pipefail

REPO="${HOMEOFFICE_REPO:-$HOME/Projects/homeoffice-assistant}"
BRAIN_SHARED="${HOMEOFFICE_BRAIN_SHARED:-$HOME/Antigravity_Brain/SHARED}"
STATE="${HO_MAIL_STATE_DIR:-$HOME/.local/state/ho-mail}"
DAYS="${HO_MAIL_DAYS:-14}"
TODAY="$(date +%F)"

# launchd starts with a minimal PATH — add the nix profile where gws lives.
export PATH="$HOME/.nix-profile/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

mkdir -p "$STATE/digest" "$BRAIN_SHARED/HOMEOFFICE/mail" || exit 1
LOG="$STATE/mail-triage.log"

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "$(date -Iseconds) error: python3 not found" >> "$LOG"; exit 1; }

# Classify on the Mac (gws lives here), never touch a DB: the canonical SQLite DB
# is on the Pi, which imports the metadata-only sidecar with `ho mail --import-latest`.
"$PY" "$REPO/scripts/mail_digest.py" --days "$DAYS" \
  --out "$STATE/digest/MAIL-$TODAY.md" >/dev/null 2>>"$LOG"
rc=$?

if [ -s "$STATE/digest/MAIL-$TODAY.md" ]; then
  for f in "MAIL-$TODAY.md" "MAIL-$TODAY.json"; do
    [ -s "$STATE/digest/$f" ] || continue
    cp "$STATE/digest/$f" "$BRAIN_SHARED/HOMEOFFICE/mail/$f"
    chmod 0644 "$BRAIN_SHARED/HOMEOFFICE/mail/$f"
  done
  echo "$(date -Iseconds) ok rc=$rc → HOMEOFFICE/mail/MAIL-$TODAY.{md,json}" >> "$LOG"
  exit 0
fi

echo "$(date -Iseconds) failed rc=$rc (no digest written)" >> "$LOG"
exit 1
