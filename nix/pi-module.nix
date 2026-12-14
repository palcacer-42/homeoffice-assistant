# ============================================================================
# HomeOffice Assistant — Hybrid Pi Control Plane + Floating Mac oMLX / Ryzen
#
# Local-first, terminal-first, zero Telegram, zero Docker, zero pip/venv:
#   - Code & SQLite DB live on /srv/homeoffice/ (off microSD)
#   - Collects 4x/day on the Pi (24/7, pure stdlib Python, ~25 MB RAM, 0 MB idle)
#   - Triage checks ai-gateway (http://127.0.0.1:4000/health) hourly:
#       * When Mac oMLX (including overnight) or Ryzen Ollama is awake, drains
#         the SQLite queue locally and refreshes SHARED/HOMEOFFICE/BRIEFING.md.
#       * When both sleep, exits in ~50 ms with zero Pi CPU burn.
#   - Terminal commands `ho` and `homeoffice` installed system-wide in PATH.
# ============================================================================
{ config, lib, pkgs, ... }:

let
  dataDir = "/srv/homeoffice";
  appDir = "${dataDir}/app";

  commonEnv = [
    "HOME=/home/homeoffice"
    "LC_ALL=C.UTF-8"
    "TZ=Europe/Madrid"
    "PYTHONPATH=${appDir}"
    "HOMEOFFICE_DB_PATH=${dataDir}/homeoffice.db"
    "HOMEOFFICE_BRAIN_SHARED=/srv/homeoffice/Antigravity_Brain/SHARED"
    "HOMEOFFICE_AI_GATEWAY=http://127.0.0.1:4000"
    "HOMEOFFICE_WEB_PORT=4003"
  ];

  hoCli = name: pkgs.writeShellScriptBin name ''
    if [ ! -d ${lib.escapeShellArg appDir} ]; then
      echo "${name}: ${appDir} not found (is /srv/homeoffice mounted?)" >&2
      exit 1
    fi
    export PYTHONPATH=${lib.escapeShellArg appDir}
    export HOMEOFFICE_DB_PATH=${lib.escapeShellArg "${dataDir}/homeoffice.db"}
    export HOMEOFFICE_BRAIN_SHARED="/srv/homeoffice/Antigravity_Brain/SHARED"
    export HOMEOFFICE_AI_GATEWAY="http://127.0.0.1:4000"
    export HOMEOFFICE_WEB_PORT="4003"
    exec ${pkgs.python3}/bin/python3 -m homeoffice.cli "$@"
  '';

  mkJob = { description, args, after ? [ ] }: {
    inherit description;
    wants = [ "srv-homeoffice.mount" "network-online.target" ];
    after = [ "srv-homeoffice.mount" "network-online.target" ] ++ after;
    unitConfig.ConditionPathIsMountPoint = "/srv/homeoffice";
    serviceConfig = {
      Type = "oneshot";
      User = "homeoffice";
      Group = "docker";
      UMask = "0002";
      WorkingDirectory = appDir;
      Environment = commonEnv;
      ExecStart = "${pkgs.python3}/bin/python3 -m homeoffice.cli ${args}";
      StandardOutput = "journal";
      StandardError = "inherit";
      Nice = 10;
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 6;
    };
  };
in
{
  systemd.tmpfiles.rules = [
    "d ${dataDir} 0775 homeoffice docker -"
    "d ${appDir} 0775 homeoffice docker -"
  ];

  environment.systemPackages = [
    (hoCli "ho")
    (hoCli "homeoffice")
  ];

  # 1. Collect (Pi 24/7, zero LLM, ~5 seconds)
  systemd.services.homeoffice-collect = mkJob {
    description = "HomeOffice Assistant — collect Academic/AFAM and Agency sources";
    args = "collect";
  };
  systemd.timers.homeoffice-collect = {
    description = "Run HomeOffice Assistant collector 4x daily";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 06,12,18,22:00:00";
      RandomizedDelaySec = "3m";
      Persistent = true;
    };
  };

  # 2. Triage (hourly probe of ai-gateway :4000; drains locally via Mac oMLX / Ryzen when awake)
  systemd.services.homeoffice-triage = mkJob {
    description = "HomeOffice Assistant — drain AI queue via local Mac oMLX / Ryzen muscle";
    args = "triage --limit 25";
    after = [ "ai-gateway.service" ];
  };
  systemd.timers.homeoffice-triage = {
    description = "Hourly check for awake local AI muscle (Mac oMLX / Ryzen)";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*:20:00";
      Persistent = true;
    };
  };

  # 3. Morning Briefing (Brain Markdown only — zero Telegram)
  systemd.services.homeoffice-digest = mkJob {
    description = "HomeOffice Assistant — refresh Brain Markdown briefings";
    args = "digest";
    after = [ "ai-gateway.service" ];
  };
  systemd.timers.homeoffice-digest = {
    description = "Daily 07:30 HomeOffice morning briefing";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "07:30";
      Persistent = true;
    };
  };
}
