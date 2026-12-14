"""`ho view PATH` — page a file in a viewer pane, no editor, no writes.

This is what a Rex pane runs (`ho view <file>`). It deliberately never edits:
the cockpit's job is to *show* the document while the human decides. PDFs are
converted to text on the fly, markdown/plain text go through bat/glow/less, and
anything else is announced instead of being thrown at a random binary.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

TEXT_SUFFIXES = {
    ".md", ".markdown", ".txt", ".log", ".json", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".csv", ".tsv", ".py", ".sh", ".nix", ".sql",
    ".html", ".htm", ".xml", ".rst", ".org", ".tex", ".gpx",
}


def _pager_cmd(path: Path, line: int = 0) -> list[str] | None:
    """Best available read-only viewer on *this* host (Pi has bat, no glow)."""
    target = str(path)
    line_n = max(0, int(line or 0))
    if path.suffix.lower() == ".pdf":
        if shutil.which("pdftotext") and shutil.which("less"):
            return ["sh", "-c", 'pdftotext -layout "$1" - 2>/dev/null | less -R', "sh", target]
        if shutil.which("less"):
            return ["less", "-R", target]
        return None
    if shutil.which("bat"):
        cmd = ["bat", "--style=plain", "--paging=always", "--wrap=auto"]
        if line_n > 0:
            cmd += ["--highlight-line", str(line_n), "--pager", f"less -RF +{line_n}g"]
        return [*cmd, target]
    if shutil.which("batcat"):
        cmd = ["batcat", "--style=plain", "--paging=always", "--wrap=auto"]
        if line_n > 0:
            cmd += ["--highlight-line", str(line_n), "--pager", f"less -RF +{line_n}g"]
        return [*cmd, target]
    if shutil.which("glow") and path.suffix.lower() in (".md", ".markdown"):
        return ["glow", "-p", target]
    if shutil.which("less"):
        cmd = ["less", "-R"]
        if line_n > 0:
            cmd.append(f"+{line_n}g")
        return [*cmd, target]
    return None


_INDEX_NAMES = ("README-invio.md", "README.md", "README.txt", "index.md", "INDEX.md")


def _resolve_target(path: Path) -> Path | None:
    """File target as-is; a directory resolves to its index/README file."""
    if path.is_file():
        return path
    if path.is_dir():
        for name in _INDEX_NAMES:
            cand = path / name
            if cand.is_file():
                return cand
        files = sorted(
            p for p in path.iterdir()
            if p.is_file() and p.suffix.lower() in (TEXT_SUFFIXES | {".pdf"})
        )
        if len(files) == 1:
            return files[0]
    return None


def _print_dir_listing(path: Path) -> int:
    print(f"# {path.name}/\n")
    for p in sorted(path.iterdir(), key=lambda x: (not x.is_file(), x.name.lower())):
        if p.name.startswith("."):
            continue
        if p.is_dir():
            print(f"  {p.name}/")
        else:
            try:
                kb = max(1, p.stat().st_size // 1024)
            except OSError:
                kb = 0
            print(f"  {p.name}  ({kb} KB)")
    print("\nElige un archivo: ho view " + str(path / "…"))
    return 0


def open_path(raw: str, *, cat: bool = False, as_json: bool = False, line: int = 0) -> int:
    path = Path(raw).expanduser()
    if path.is_dir():
        target = _resolve_target(path)
        if target is None:
            return _print_dir_listing(path)
        path = target
    if not path.is_file():
        print(f"view: not a file: {raw}", file=sys.stderr)
        return 1
    if cat or not sys.stdout.isatty():
        try:
            sys.stdout.write(path.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            print(f"view: {exc}", file=sys.stderr)
            return 1
        return 0
    if path.suffix.lower() not in TEXT_SUFFIXES and path.suffix.lower() != ".pdf":
        print(
            f"{path.name}: previsualización de texto no disponible para '{path.suffix}'.\n"
            f"Ábrelo con: open {path}   (o pulsa 'o' otra vez para el editor)",
            file=sys.stderr,
        )
        return 2
    cmd = _pager_cmd(path, line=line)
    if not cmd:
        print(f"view: no viewer found for {path.name}", file=sys.stderr)
        return 1
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:  # pragma: no cover - exec failure is host-specific
        print(f"view: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # `python3 -m homeoffice.view PATH` (Rex panes)
    import argparse

    ap = argparse.ArgumentParser(prog="ho view")
    ap.add_argument("path", nargs="?", default="")
    ap.add_argument("--line", type=int, default=0)
    ns = ap.parse_args()
    sys.exit(open_path(ns.path, line=ns.line))
