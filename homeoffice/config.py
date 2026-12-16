"""Configuration loader with dynamic Brain path resolution and env overrides."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def detect_brain_shared_dir() -> Path | None:
    """Resolve SHARED/ dynamically via ~/AGENTS.md symlink (canonical fleet rule)."""
    env_dir = os.environ.get("HOMEOFFICE_BRAIN_SHARED")
    if env_dir:
        p = Path(env_dir).expanduser()
        if p.is_dir():
            return p

    agents_link = Path.home() / "AGENTS.md"
    if agents_link.exists():
        resolved = agents_link.resolve()
        # ~/AGENTS.md -> .../Antigravity_Brain/SHARED/AGENTS.md
        if resolved.parent.name == "SHARED" and resolved.parent.is_dir():
            return resolved.parent

    for candidate in (
        Path("/srv/homeoffice/Antigravity_Brain/SHARED"),
        Path.home() / "Antigravity_Brain/SHARED",
        Path.home() / "Desktop/Antigravity_Brain/SHARED",
    ):
        if candidate.is_dir():
            return candidate
    return None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load config.example.json overlaid with user config and environment variables."""
    repo_root = Path(__file__).resolve().parent.parent
    example_path = repo_root / "config.example.json"
    cfg: dict[str, Any] = json.loads(example_path.read_text(encoding="utf-8"))

    chosen_path: Path | None = None
    if config_path:
        chosen_path = Path(config_path).expanduser()
    elif os.environ.get("HOMEOFFICE_CONFIG"):
        chosen_path = Path(os.environ["HOMEOFFICE_CONFIG"]).expanduser()
    elif (repo_root / "config.json").exists():
        chosen_path = repo_root / "config.json"

    if chosen_path and chosen_path.exists():
        user_cfg = json.loads(chosen_path.read_text(encoding="utf-8"))
        cfg = _deep_merge(cfg, user_cfg)

    # Environment overrides (useful for NixOS systemd units without duplicating JSON)
    if os.environ.get("HOMEOFFICE_DB_PATH"):
        cfg["db_path"] = os.environ["HOMEOFFICE_DB_PATH"]
    if os.environ.get("HOMEOFFICE_AI_GATEWAY"):
        cfg["ai_gateway"]["base_url"] = os.environ["HOMEOFFICE_AI_GATEWAY"]
    if os.environ.get("HOMEOFFICE_AI_MODEL"):
        cfg["ai_gateway"]["model"] = os.environ["HOMEOFFICE_AI_MODEL"]
    if os.environ.get("HOMEOFFICE_WEB_PORT"):
        cfg["web"]["port"] = int(os.environ["HOMEOFFICE_WEB_PORT"])
    if os.environ.get("HOMEOFFICE_WEB_USER"):
        cfg["web"]["user"] = os.environ["HOMEOFFICE_WEB_USER"]
    if os.environ.get("HOMEOFFICE_WEB_PASS"):
        cfg["web"]["pass"] = os.environ["HOMEOFFICE_WEB_PASS"]
    # The in-TUI assistant (`p` in `ho tui`) and the file opener (`enter`/`o`)
    for env_key, cfg_key in (
        ("HOMEOFFICE_PI_BIN", "pi_bin"),
        ("HOMEOFFICE_EDITOR", "editor"),
        ("HOMEOFFICE_PI_MODEL", "model"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            cfg.setdefault("agent", {})[cfg_key] = val

    # Resolve paths
    db_path = Path(cfg["db_path"]).expanduser()
    if not db_path.is_absolute():
        db_path = (repo_root / db_path).resolve()
    cfg["db_path"] = str(db_path)

    brain_shared = Path(cfg["brain_shared_dir"]).expanduser() if cfg.get("brain_shared_dir") else detect_brain_shared_dir()
    cfg["brain_shared_dir"] = str(brain_shared) if brain_shared else ""

    output_override = os.environ.get("HOMEOFFICE_OUTPUT_DIR")
    if output_override:
        cfg["output_dir"] = str(Path(output_override).expanduser())
    elif brain_shared:
        cfg["output_dir"] = str(brain_shared / cfg.get("output_subdir", "HOMEOFFICE"))
    else:
        cfg["output_dir"] = str((repo_root / "data/output").resolve())

    # Secrets strictly from env (never stored in Brain or Nix store)
    cfg["telegram"]["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    cfg["telegram"]["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    cfg["ai_gateway"]["api_key"] = os.environ.get("AI_GATEWAY_API_KEY", "").strip()

    return cfg
