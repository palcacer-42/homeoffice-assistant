"""Notifications: Telegram Bot API + clean Markdown exports to the Syncthing Brain."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def send_telegram(cfg: dict[str, Any], text: str) -> dict[str, Any]:
    """Send a Telegram message if credentials exist in env; gracefully skip otherwise."""
    tg = cfg.get("telegram", {})
    if not tg.get("enabled", True):
        return {"sent": False, "reason": "disabled"}

    token = tg.get("bot_token", "")
    chat_id = tg.get("chat_id", "")
    if not token or not chat_id:
        return {"sent": False, "reason": "missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID"}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = _split_message(text, max_len=3800)
    sent_count = 0
    for chunk in chunks:
        payload = urllib.parse.urlencode(
            {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = json.loads(r.read().decode("utf-8", "replace"))
                if not body.get("ok"):
                    return {"sent": False, "reason": f"telegram error: {body}"}
                sent_count += 1
        except urllib.error.URLError as exc:
            return {"sent": False, "reason": str(exc)}
    return {"sent": True, "chunks": sent_count}


def _split_message(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    cur_len = 0
    for line in text.splitlines(keepends=True):
        if cur_len + len(line) > max_len and current:
            chunks.append("".join(current))
            current = [line]
            cur_len = len(line)
        else:
            current.append(line)
            cur_len += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


def write_markdown(path: Path, content: str) -> Path:
    """Write a clean UTF-8 Markdown file cleanly (creating parent dirs)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
