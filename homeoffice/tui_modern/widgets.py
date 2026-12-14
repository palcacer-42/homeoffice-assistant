"""Lightweight, zero-bloat interactive widgets for the TUIOS-style cockpit."""

from __future__ import annotations

from textual.message import Message
from textual.widgets import Static


class WidgetClicked(Message):
    """Message emitted when a RailItem, CompactTab, or ActionChip is clicked."""

    def __init__(self, control_id: str) -> None:
        super().__init__()
        self.control_id = control_id


class _ClickableStatic(Static):
    def on_click(self) -> None:
        self.post_message(WidgetClicked(self.id or ""))


class RailItem(_ClickableStatic):
    """Left-aligned sidebar rail entry with crisp hover/active states and right-aligned counts."""


class CompactTab(_ClickableStatic):
    """Ultra-compact 1-line workspace pill used in the top bar on narrow screens."""


class ActionChip(_ClickableStatic):
    """Uniform, 1-line contextual toolbar chip above the detail Markdown pane."""
