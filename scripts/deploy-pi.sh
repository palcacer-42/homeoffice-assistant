#!/usr/bin/env bash
# Deploy the HomeOffice Assistant code to the Pi (NixOS control plane).
#
# The Pi owns the canonical SQLite DB (/srv/homeoffice/homeoffice.db) and
# runs `ho` from /srv/homeoffice/app — code is *not* in the Nix store, so a
# redeploy is an rsync + a remote import/CLI check. DB, config and git stay untouched.
#
# Safety: before running `rsync --delete`, checks whether anyone edited or created
# `.py` / `.sh` / `config.example.json` directly on the Pi since the last deploy
# (`.deploy-manifest.sha256`). If un-pulled Pi edits exist, aborts with exit code 4.
#
#   scripts/deploy-pi.sh                  # verify locally, check Pi drift, rsync, verify remotely
#   scripts/deploy-pi.sh --fast           # skip the local test gates
#   scripts/deploy-pi.sh --dry-run        # show what would change, transfer nothing
#   scripts/deploy-pi.sh --force-overwrite # override Pi drift guard (only if intentional)
#
# Exit codes: 0 ok · 1 local checks failed · 2 remote checks failed · 3 rsync failed · 4 Pi drift detected
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${HOMEOFFICE_PI_HOST:-pi}"
REMOTE_APP="${HOMEOFFICE_PI_APP:-/media/naranja/homeoffice/app}"

# Sandboxed shells cannot open TCP 22 or read ssh keys. The grantd broker keeps an
# out-of-sandbox ControlMaster at ~/.local/state/grant/ssh-pi.sock (start it with
# `grant ssh pi <minutes>`); if it is alive, route every ssh/rsync call through it.
SSH_CMD=(ssh)
GRANT_SOCK="$HOME/.local/state/grant/ssh-pi.sock"
if [ "$HOST" = "pi" ] && [ -S "$GRANT_SOCK" ] \
   && ssh -S "$GRANT_SOCK" -o ConnectTimeout=4 -o BatchMode=yes "$HOST" true 2>/dev/null; then
  SSH_CMD=(ssh -S "$GRANT_SOCK")
  printf '== SSH via grant ControlMaster socket: %s ==\n' "$GRANT_SOCK" >&2
fi
SSH_RSH="${SSH_CMD[*]}"
FAST=0
DRY=""
FORCE_OVERWRITE=0

for arg in "$@"; do
  case "$arg" in
    --fast) FAST=1 ;;
    --dry-run) DRY="--dry-run" ;;
    --force-overwrite) FORCE_OVERWRITE=1 ;;
    -h|--help) sed -n '2,18p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 64 ;;
  esac
done

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }

cd "$REPO"

if [ "$FAST" -eq 0 ]; then
  say "Local gates: compile + unit tests + TUI smoke"
  python3 -m compileall -q homeoffice tests scripts >/dev/null
  python3 -m unittest discover -s tests -q || { echo "unit tests failed" >&2; exit 1; }
  python3 scripts/tui-smoke.py || { echo "TUI smoke failed" >&2; exit 1; }
fi

# Refresh cross-machine Mac git repo snapshot into SHARED/HOMEOFFICE/ (non-fatal)
python3 -m homeoffice.cli dev --snapshot --json >/dev/null 2>&1 || true

say "Reachability: $HOST"
"${SSH_CMD[@]}" -o ConnectTimeout=6 -o BatchMode=yes "$HOST" true || {
  echo "cannot reach $HOST over ssh (try: ssh $HOST true)" >&2
  exit 2
}

say "Drift guard: checking $HOST:$REMOTE_APP for un-pulled Pi edits"
LOCAL_MANIFEST_B64="$(python3 - <<'PY'
import base64, hashlib, json, pathlib
root = pathlib.Path(".").resolve()
out = {}
for p in sorted(root.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(root).as_posix()
    if any(rel.startswith(x) for x in (".git/", "data/", "__pycache__/")) or "/__pycache__/" in rel:
        continue
    if rel in ("config.json", ".DS_Store", ".deploy-manifest.sha256") or rel.endswith((".pyc", ".db", ".db-wal", ".db-shm")):
        continue
    out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
print(base64.b64encode(json.dumps(out).encode("utf-8")).decode("ascii"))
PY
)"

DRIFT_REPORT="$("${SSH_CMD[@]}" -o ConnectTimeout=6 -o BatchMode=yes "$HOST" python3 - "$REMOTE_APP" "$LOCAL_MANIFEST_B64" <<'PY'
import base64, hashlib, json, pathlib, sys

remote_root = pathlib.Path(sys.argv[1])
local_map = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
if not remote_root.is_dir():
    print(json.dumps({"drift": []}))
    sys.exit(0)

manifest_file = remote_root / ".deploy-manifest.sha256"
deployed_map = {}
if manifest_file.is_file():
    for line in manifest_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.strip().split("  ", 1)
        if len(parts) == 2:
            deployed_map[parts[1]] = parts[0]

remote_map = {}
for p in sorted(remote_root.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(remote_root).as_posix()
    if any(rel.startswith(x) for x in (".git/", "data/", "__pycache__/")) or "/__pycache__/" in rel:
        continue
    if rel in ("config.json", ".DS_Store", ".deploy-manifest.sha256") or rel.endswith((".pyc", ".db", ".db-wal", ".db-shm")):
        continue
    remote_map[rel] = hashlib.sha256(p.read_bytes()).hexdigest()

drift = []
for rel, r_hash in sorted(remote_map.items()):
    l_hash = local_map.get(rel)
    if l_hash == r_hash:
        continue
    if l_hash is None:
        # Exists on Pi, absent on Mac — `rsync --delete` would destroy it!
        if not deployed_map or deployed_map.get(rel) != r_hash:
            drift.append(f"NEW_ON_PI: {rel}")
    elif deployed_map and rel in deployed_map and deployed_map[rel] != r_hash:
        # Modified directly on Pi since last deploy!
        drift.append(f"EDITED_ON_PI: {rel}")
    elif not deployed_map:
        # First run without a stamp: refuse to clobber any differing file silently
        drift.append(f"UNSTAMPED_DIFF_ON_PI: {rel}")

print(json.dumps({"drift": drift}))
PY
)"

DRIFT_COUNT="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1])["drift"]; print(len(d)); [print("  !", x, file=sys.stderr) for x in d]' "$DRIFT_REPORT")"
if [ "$DRIFT_COUNT" -gt 0 ] && [ "$FORCE_OVERWRITE" -eq 0 ]; then
  echo "" >&2
  echo "ABORTED: $HOST:$REMOTE_APP has $DRIFT_COUNT un-pulled change(s) that rsync --delete would overwrite!" >&2
  echo "Pull them into $REPO first:" >&2
  echo "  rsync -av --exclude '.git' --exclude '__pycache__' --exclude '*.pyc' --exclude 'data' --exclude 'config.json' --exclude '.DS_Store' --exclude '.deploy-manifest.sha256' --exclude '*.db*' $HOST:$REMOTE_APP/ $REPO/" >&2
  echo "(Or pass --force-overwrite if you intentionally want Mac to overwrite Pi.)" >&2
  exit 4
fi

say "Transfer to $HOST:$REMOTE_APP"
rsync -av --delete $DRY -e "$SSH_RSH" \
  --exclude '.git' \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude 'data' \
  --exclude 'config.json' \
  --exclude '.DS_Store' \
  --exclude '.deploy-manifest.sha256' \
  --exclude '*.db' \
  --exclude '*.db-wal' \
  --exclude '*.db-shm' \
  "$REPO/" "$HOST:$REMOTE_APP/" || exit 3

if [ -n "$DRY" ]; then
  say "Dry run complete (nothing transferred, nothing verified remotely)"
  exit 0
fi

say "Remote verification + deploy stamp"
"${SSH_CMD[@]}" -o ConnectTimeout=6 -o BatchMode=yes "$HOST" bash -s -- "$REMOTE_APP" <<'REMOTE'
set -euo pipefail
cd "$1"
python3 -m compileall -q homeoffice >/dev/null
python3 - <<'STAMP'
import hashlib, pathlib
root = pathlib.Path(".").resolve()
lines = []
for p in sorted(root.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(root).as_posix()
    if any(rel.startswith(x) for x in (".git/", "data/", "__pycache__/")) or "/__pycache__/" in rel:
        continue
    if rel in ("config.json", ".DS_Store", ".deploy-manifest.sha256") or rel.endswith((".pyc", ".db", ".db-wal", ".db-shm")):
        continue
    lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {rel}")
(root / ".deploy-manifest.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
STAMP
python3 -c "import homeoffice.tui, homeoffice.cli, homeoffice.doctor, homeoffice.dev; print('imports ok · stamp written (.deploy-manifest.sha256)')"
if systemctl is-active --quiet homeoffice-serve 2>/dev/null; then
  sudo -n systemctl restart homeoffice-serve 2>/dev/null || true
fi
if command -v ho >/dev/null 2>&1; then
  ho --json status | python3 -c "import json,sys; d=json.load(sys.stdin); c=d['counts']; print('db ok · items', c['total_items'], '· pending AI', c['pending_ai'], '· open tasks', c['open_office_tasks'], '· waiting', c.get('waiting_office_tasks', 0), '· muscle', 'online' if d['muscle'].get('muscle_online') else 'asleep')"
  ho doctor
else
  echo "warning: ho not on PATH on the Pi (NixOS environment.systemPackages)" >&2
fi
REMOTE

say "Timer guard: every enabled homeoffice timer must actually be armed"
# A timer with a malformed OnCalendar is enabled + loaded but never elapses; it
# reports no failure anywhere and the job silently never runs. Both the morning
# shift and the mail import were lost that way on 2026-12-12. Fail the deploy.
"${SSH_CMD[@]}" -o ConnectTimeout=6 -o BatchMode=yes "$HOST" bash -s <<'GUARD'
set -uo pipefail
bad=0; n=0
while read -r unit _; do
  [ -n "$unit" ] || continue
  case "$unit" in *.timer) ;; *) continue ;; esac
  n=$((n + 1))
  act="$(systemctl is-active "$unit" 2>/dev/null || true)"
  nxt="$(systemctl show "$unit" -p NextElapseUSecRealtime --value 2>/dev/null || true)"
  svc="${unit%.timer}.service"
  # Un timer cuyo servicio está EN MARCHA no tiene NEXT: systemd re-arma al
  # terminar. Tratarlo como roto abortaba cada deploy nocturno del research.
  svc_state="$(systemctl show "$svc" -p ActiveState --value 2>/dev/null || true)"
  if [ "$act" = "active" ] && [ -n "$nxt" ]; then
    printf '  ok   %-34s → %s\n' "$unit" "$nxt"
  elif [ "$act" = "active" ] && { [ "$svc_state" = "active" ] || [ "$svc_state" = "activating" ]; }; then
    printf '  ok   %-34s → servicio en marcha (re-arma al terminar)\n' "$unit"
  else
    printf '  BAD  %-34s active=%s next=%s\n' "$unit" "${act:-?}" "${nxt:-none}" >&2
    bad=$((bad + 1))
  fi
done < <(systemctl list-unit-files 'homeoffice*.timer' --state=enabled --no-legend)
if [ "$bad" -ne 0 ]; then
  echo "timer guard FAILED: $bad of $n enabled timer(s) will never fire." >&2
  echo "Usually a malformed OnCalendar (mixed comma list / missing seconds) in configs/nix/nixos-pi/*.nix." >&2
  exit 2
fi
echo "timer guard ok: $n timer(s) armed with a next elapse"
GUARD
GUARD_RC=$?
if [ "$GUARD_RC" -ne 0 ]; then
  echo "deploy aborted: timer guard failed (exit $GUARD_RC)" >&2
  exit 2
fi

say "Done. From any machine: ho tui   (brief: ho · health: ho doctor)"
