# HomeOffice Assistant (`ho`)

A lightweight, **local-first, terminal-first** active secretary — a personal
office cockpit that collects leads, mail digests and tasks, triages them with a
local LLM, and lets you **work on any row with an integrated `pi` terminal**
without ever leaving the cockpit.

Built in pure Python 3 with a Pi/always-on control plane + optional local AI
muscle (Ollama / oMLX via an OpenAI-compatible gateway). No cloud required.

```
   ┌───────────────────────────────────────────────────────────────┐
   │  HomeOffice ── TUIOS-style Textual cockpit                    │
   │  ┌────────────┬───────────────────────┬───────────────────┐   │
   │  │ 1 Hoy      │  Selected row         │  docked terminal  │   │
   │  │ 2 Correo   │  full preview, links  │  pi / shell /     │   │
   │  │ 3 AFAM     │  AI summary, actions  │  any command —    │   │
   │  │ 4 BTEB     │                       │  real pty (pyte)  │   │
   │  │ 5 Aperto   │                       │                   │   │
   │  │ 6 Tareas   │                       │  p  open pi       │   │
   │  │ 7 Espina   │                       │  i  toggle        │   │
   │  │ 8 Dev      │                       │  z  zoom          │   │
   │  │ 9 Brain    │                       │                   │   │
   │  └────────────┴───────────────────────┴───────────────────┘   │
   └───────────────────────────────────────────────────────────────┘
```

## Highlights

- **Modern Textual TUI (`ho tui` / `ho desk`)** with a responsive 3-pane
  workspace, command palette, modals and a **real embedded terminal** (pty +
  vendored `pyte`/`wcwidth`) that runs an interactive `pi` session *inside* the
  cockpit.
  - `p` — open `pi` in the docked terminal, seeded with the selected row's
    title, deadline, target and guardrails.
  - `Alt+P` — same, in a floating popup.
  - `i` — show/hide the terminal; `z` zoom; `Esc Esc` back to the cockpit.
  - The terminal is a normal TUI: colours, cursor, history, arrow keys,
    notifications, Ctrl keys — no custom input bar.
- **Classic stdlib `curses` TUI (`ho tui --classic`)** — zero dependencies,
  works over SSH on anything.
- **Desks & collectors** — RSS, HTML-diff watchers, JSON APIs: deterministic,
  no LLM needed. Optional hourly triage through a local `ai-gateway`.
- **Mail digest (metadata only, read-only)** — a local `gws`/Gmail pass keeps
  headers-only caches and writes redacted digests; never sends or labels.
- **Learning ledger (`ho learn`)** — proposals vs. human edits become rules with
  evidence counters; confidence expires; dead sources are dropped.
- **Headless office agent** — bounded `pi -p` shifts (morning plan, handoff
  work, research) with prompt + process guardrails.
- **Project firewall** — a deterministic router keeps two project/desk
  domains separated; unclassified rows are never silently hidden.
- **Everything stays on your machine** — SQLite + Markdown notes, optional
  synced "brain" folder, no telemetry.

## Install

Requirements: Python 3.10+, a terminal. The classic TUI is stdlib-only.

```bash
git clone https://github.com/palcacer-42/homeoffice-assistant.git
cd homeoffice-assistant

# Modern Textual TUI (pyte/wcwidth are vendored in homeoffice/tui_modern/_vendor)
python3 -m venv .venv && . .venv/bin/activate
pip install textual rich

cp config.example.json config.json   # edit paths / profile / sources
python3 -m homeoffice.tui_modern --api-url http://127.0.0.1:4003
```

There is also a single-file client launcher, `scripts/ho-launcher.py`
(installed as `ho`): it forwards CLI calls to a remote control-plane host over
SSH (optional), runs `ho tui` locally, and brokers viewer/agent panes to your
multiplexer via OSC escape requests. Set `HOMEOFFICE_PI_HOST`,
`HOMEOFFICE_API_URL` and `HOMEOFFICE_PI_APP` to taste.

## Everyday commands

```bash
ho                          # bare `ho` on a TTY opens the cockpit; piped → briefing
ho tui                      # explicit cockpit (alias: ho desk) — modern by default
ho tui --classic            # stdlib curses TUI (no dependencies)
ho brief                    # colorized terminal briefing
ho newsletter               # today's morning paper (plan, mail, radar, wins)
ho update                   # collect fresh items + optional LLM triage
ho show 12                  # full item details, AI summary, URL, next action
ho star 12 / approve 12     # mark leads
ho dismiss 12 / applied 12  # archive noise / record an application
ho list --desk academic     # browse a desk
ho project set 42 bteb      # classify a row (same as `c` in the cockpit)
ho task add "…" --project AFAM --due 2026-12-20 --notes "https://…"
ho task list / ho task done 1
ho status                   # DB stats + ai-gateway health
ho serve                    # optional local web dashboard on :4003 (JSON API)
```

## Modern TUI keys

| Key | Action |
|---|---|
| `1 … 9` | Switch workspace tab (Hoy · Correo · AFAM · BTEB · Aperto · Tareas · Espina · Dev · Brain) |
| `Tab` / `h` `l` | Move focus between panes |
| `j` `k` / `↑` `↓` | Move selection |
| `z` | Zoom the focused pane |
| `b` | Toggle the rail |
| `W` | Quick panel / pulse |
| `/` | Search (Ctrl+U clears) |
| `P` / `f` / `t` / `v` | Project scope / filter / sort / show hidden |
| `s` `d` `x` `a` `e` `w` `c` | Star · dismiss · done · annotate · edit · wait · classify |
| `o` / `Enter` | Open target (viewer pane, browser, editor) |
| **`p`** | **Open `pi` in the docked terminal for the selected row** |
| **`Alt+P`** | **Open `pi` in a floating popup** |
| **`i`** | **Show / hide the integrated terminal (pi keeps running)** |
| `r` / `U` / `u` | Reload · undo · live collect + triage |
| `Ctrl+P` / `M` / `:` | Command palette |
| `N` `D` `C` `F` `K` `?` | Newsletter · doctor · chat · docs · contacts · help |
| `q` | Quit |

### How the integrated `pi` terminal works

`homeoffice/tui_modern/terminal.py` allocates a real pseudo-terminal with
`pty.fork()`, feeds its output into a vendored `pyte` screen, and renders it
with Rich/Textual. Input (keys, paste, resize, Ctrl chords) is encoded and
written back to the pty. On `p`, the cockpit writes an `AGENTS.md` context for
the selected row (title, project, due date, notes/target, "never send/publish
without my go" guardrails) and spawns `pi` in that directory — idle, with the
topic in context and no prompt spent until you type.

Configure the agent in `config.json`:

```json
"agent": {
  "pi_bin": "pi",
  "editor": "",
  "model": "",
  "extra_args": [],
  "work_dir": "brain_shared"
}
```

`HOMEOFFICE_PI_BIN`, `HOMEOFFICE_EDITOR`, `HOMEOFFICE_PI_MODEL` override the
same fields.

### Classic TUI keys

`↑ ↓` / `k j` · `Tab` / `1 … 8` · `M` function menu · `P` project focus ·
`c` classify · `[` `]` scroll preview · `/` search · `t` sort · `f` filter ·
`v` hidden · `s` star · `a` approve · `e` applied/edit · `d` dismiss ·
`r` reset · `U` undo · `enter`/`o` open · `p` hand to `pi` · `y` copy URL ·
`n` new task · `x`/space complete · `u` live update · `Ctrl+L` repaint ·
`S`/`Y` spine sync / git snapshot · `?` help · `q` quit.

## Configuration

`config.json` overlays `config.example.json`. Paths are relative to the repo
root. Environment overrides include `HOMEOFFICE_DB_PATH`,
`HOMEOFFICE_AI_GATEWAY`, `HOMEOFFICE_AI_MODEL`, `HOMEOFFICE_WEB_PORT`,
`HOMEOFFICE_BRAIN_SHARED`, `HOMEOFFICE_API_URL`.

Secrets (Telegram token, gateway API key, Gmail auth) are read from the
environment or local auth stores — never stored in the repo or config example.

## Tests

```bash
python3 -m unittest discover -s tests -q
python3 scripts/tui-smoke.py   # headless PTY smoke test of the classic cockpit
```

Textual end-to-end tests (`tests/test_tui_modern.py`) run when `textual` is
installed; otherwise they are skipped.

## Layout

```
homeoffice/
  cli.py, web.py, office.py, db.py     CLI, :4003 JSON API, DB
  desks/                               Academic / Agency / Briefing collectors & triage
  mail.py, newsletter.py, learn.py     digest, morning paper, learning ledger
  panes.py, pidoc.py                   OSC pane requests for multiplexers / docs
  tui.py                               classic stdlib curses cockpit
  tui_modern/                          Textual cockpit
    app.py, modals.py, widgets.py      workspace, palette, forms
    terminal.py                        embedded pty terminal (pyte + wcwidth)
    _vendor/                           vendored pure-Python deps
scripts/                               launcher, deploy, mail digest, smoke tests
nix/                                   example NixOS module (optional)
tests/                                 unittest suite
```

## License

MIT — see [LICENSE](LICENSE).
