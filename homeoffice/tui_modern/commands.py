"""Fuzzy Command Palette provider (`Ctrl+P`, `Space`, `:`, `M`) for HomeOffice."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from rich.text import Text
from textual.command import DiscoveryHit, Hit, Hits, Provider

if TYPE_CHECKING:
    from .app import HomeOfficeModernApp


class HomeOfficeCommandProvider(Provider):
    """Discoverable, bilingual (ES/EN) command palette over all cockpit actions."""

    def _entries(self) -> list[tuple[str, str, Callable[[], None]]]:
        app: HomeOfficeModernApp = self.app  # type: ignore[assignment]
        return app.palette_commands()

    async def discover(self) -> Hits:
        for title, help_text, fn in self._entries():
            yield DiscoveryHit(Text(title), fn, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for title, help_text, fn in self._entries():
            score = matcher.match(f"{title} {help_text}")
            if score > 0:
                yield Hit(score, matcher.highlight(title), fn, help=help_text)
