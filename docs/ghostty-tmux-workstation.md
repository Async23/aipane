# Ghostty + tmux workstation (aipane)

Optional terminal shell for multi-agent CLI work. **Not** loaded by `init.zsh`.

## What you get

| Layer | Feature |
|-------|---------|
| Ghostty | Cmd chords → tmux prefix (`C-Space`); Shift+Enter → newline for AI CLIs |
| tmux | repeated-digit window jump, centered rename popup, 256-colour palette, zoom-aware pane nav, per-pane broadcast + numeric sync-pick, pane top bar, copy-mode `v`/`Y` |
| window-wrap | multi-line status window list (separate conf) |
| tmux-shot | optional; `Y` in copy-mode via [tmux-shot](https://github.com/Async23/tmux-shot) |

## Files

| Path | Role |
|------|------|
| `conf/ghostty-tmux.conf` | Ghostty keybind bridge + Shift+Enter |
| `conf/tmux-workstation.conf` | tmux prefix, binds, broadcast, status chrome |
| `conf/tmux-window-wrap.conf` | multi-line window list |
| `bin/aipane-doctor` | read-only installation and Agent Activity wiring audit |
| `bin/tmux-rename-window-popup` | stable-target window rename UI (requires `fzf`) |
| `bin/tmux-session-picker` | interactive AI session & pane picker popup (requires `fzf`) |
| `bin/tmux-session-pick` | in-place spatial multi-pane AI session copy pick (`Cmd+Opt+Shift+Y` / `prefix+Y`, `f` toggles cyan `agent:sid` / magenta raw `sid`) |
| `bin/tmux-close-pick` | in-place spatial multi-pane close pick (`Cmd+Opt+W` / `prefix+X`; instant close for verified non-AI subsets, 2-step `Enter`+`y` confirm for AI, unknown, or full-window closes) |
| `bin/tmux-close-window-popup` | stable-target close confirmation with mouse and keyboard input |
| `bin/tmux-colour-palette` | indexed terminal colour palette (`0–255`) |
| `bin/tmux-window-jump` | repeated-digit exact-index window selector |
| `bin/tmux-layout-cycle` | curated 3-way layout cycler with column-major grid for 4+ panes (`prefix Space`) |
| `bin/tmux-pane-sync` | per-pane `synchronize-panes` controller & no-popup numeric `sync-pick` |
| `bin/tmux-status-autohide` | global persisted statusline toggle & optional auto-hide state machine (`@aipane-status-auto-hide`) |
| `bin/aipane-activity` | Agent Activity CLI |
| `bin/tmux-window-wrap` | renderer (symlink to `~/.local/bin`) |
| `docs/cheatsheet.md` | key map |

## Install

Link the CLI and workstation helpers into `~/.local/bin` via `./install.sh` (pass `--dry-run` first to preview):

```bash
~/.aipane/install.sh
aipane-doctor
```

The rename and session-picker popups require `fzf` on `PATH`.

<details>
<summary>Manual symlink list (if not using <code>./install.sh</code>)</summary>

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin

ln -sf "$AIPANE_ROOT/bin/aipane-doctor" ~/.local/bin/aipane-doctor
ln -sf "$AIPANE_ROOT/bin/aipane-sessions" ~/.local/bin/aipane-sessions
ln -sf "$AIPANE_ROOT/bin/aipane-cleanup" ~/.local/bin/aipane-cleanup
ln -sf "$AIPANE_ROOT/bin/aipane-activity" ~/.local/bin/aipane-activity
ln -sf "$AIPANE_ROOT/bin/ai-restart" ~/.local/bin/ai-restart
ln -sf "$AIPANE_ROOT/bin/aipane-dsh-tui-pill" ~/.local/bin/aipane-dsh-tui-pill
ln -sf "$AIPANE_ROOT/bin/tmux-window-wrap" ~/.local/bin/tmux-window-wrap
ln -sf "$AIPANE_ROOT/bin/tmux-window-jump" ~/.local/bin/tmux-window-jump
ln -sf "$AIPANE_ROOT/bin/tmux-layout-cycle" ~/.local/bin/tmux-layout-cycle
ln -sf "$AIPANE_ROOT/bin/tmux-pane-sync" ~/.local/bin/tmux-pane-sync
ln -sf "$AIPANE_ROOT/bin/tmux-status-autohide" ~/.local/bin/tmux-status-autohide
ln -sf "$AIPANE_ROOT/bin/tmux-session-picker" ~/.local/bin/tmux-session-picker
ln -sf "$AIPANE_ROOT/bin/tmux-session-pick" ~/.local/bin/tmux-session-pick
ln -sf "$AIPANE_ROOT/bin/tmux-close-pick" ~/.local/bin/tmux-close-pick
ln -sf "$AIPANE_ROOT/bin/tmux-rename-window-popup" ~/.local/bin/tmux-rename-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-close-window-popup" ~/.local/bin/tmux-close-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-colour-palette" ~/.local/bin/tmux-colour-palette
```

</details>

Run `aipane-doctor` after installation and after pulling changes that add or
move workstation executables. It is read-only: missing or misdirected required
symlinks fail the command, while supported compatibility commands are warnings.
For installed dsh TUI and Web profiles, it also checks the effective plugin
composition, helper paths and notification App; see [dsh integrations](dsh-integration.md).

### Ghostty (`~/.config/ghostty/config`)

Keep font/theme personal; include the public fragment:

```ini
# personal font/theme...
config-file = /Users/YOU/.aipane/conf/ghostty-tmux.conf
```

Use an absolute path (or a path Ghostty can resolve). Reload Ghostty config after edits.

`Cmd+S` remains the prefix-only starter for general tmux commands. Pane ID
lookup does not require the two-step sequence: use `Cmd+Opt+P` for its one-shot
popup. `Cmd+I` opens a centered window rename popup prefilled with the current
name; the binding expands and captures `window_id` before the popup opens, so
index renumbering cannot change the target. `Ctrl-Space` also provides direct
access to the tmux prefix. Use `prefix P` to open the complete indexed terminal
colour palette, grouped into ANSI colours, an RGB cube, and grayscale. Scroll
with the arrow keys and press `q` or `Esc` to close it.

**Dark theme (`prefix P`)**

![tmux indexed colour palette popup in dark theme](assets/tmux-colour-palette-dark.png)

**Light theme (`prefix P`)**

![tmux indexed colour palette popup in light theme](assets/tmux-colour-palette-light.png)

### tmux (`~/.tmux.conf`)

```tmux
# optional personal: reload, TPM, etc.
bind r source-file ~/.tmux.conf \; display "Config reloaded!"

source-file ~/.aipane/conf/tmux-workstation.conf
source-file ~/.aipane/conf/tmux-window-wrap.conf

# optional personal plugins last
# run '~/.tmux/plugins/tpm/tpm'
```

Then: `tmux source-file ~/.tmux.conf`

### Agent-aware pane and window close

`prefix x` / `Cmd+W` closes ordinary panes immediately. When the selected pane
is the window's last pane, aipane checks that pane's live process tree first:
an AI Tool opens a centered confirmation popup, a verified non-Agent closes
immediately, and an unavailable or inconclusive detector opens the same popup as
the safe fallback. Press `y` or click **Close window** to close it. Press `n`
or `Esc`, or click **Cancel**, to leave it open. Arrow keys select a row and
Enter chooses it; Enter with no selected row cancels. Mouse clicks always
choose the row under the pointer, even after the keyboard selected another row.
Moving the pointer or clicking outside the popup leaves the popup open. An idle
AI Tool is still an Agent for this decision; the animated activity marker is not
required.

The popup uses Python's standard-library `curses` module through
`tmux-close-window-popup` on the tmux server's `PATH`. If the helper is missing,
the close is cancelled with an installation message. Override its path before
sourcing `tmux-workstation.conf` when needed:

```tmux
set -g @aipane-close-window-popup-command '/absolute/path/to/tmux-close-window-popup'
```

To open a stay-open (`-O`) menu, right-click (or Option/right-click) the
status-left session label (`StatusLeft`), a window tab (`Status`), or a pane
top bar (`Border`) and release the button. Move the pointer onto an item to
highlight it before clicking, or press its displayed key to choose it (`Esc`
or `q` closes the menu). Right-clicking inside a pane body (`Pane`) or empty
window space (`Empty`) keeps tmux's upstream defaults.

Known right-click menu boundaries:

- On a lower vertical split, a pane top bar (`Border`) menu that clamps upward
  against the bottom of the screen is affected by an upstream tmux `menu.c`
  release/selection bug when `-O` is enabled (the release or a slight move
  before release can dismiss or trigger the item under the pointer).
- When `@aipane-status-auto-hide` is `on` and the global state is `hidden`,
  opening the session menu (`StatusLeft`) during a temporary peek does not hold
  the statusline open; press `Cmd+B` (`prefix T`) to pin the statusline if
  needed.
- Because upstream tmux's `-O` mouse handler selects the currently highlighted
  choice rather than recomputing the row under the pointer before choosing,
  move the pointer onto the desired item so it highlights before clicking, or
  press the item's shortcut key directly.

The window tab's right-click menu (including Option/right-click) uses the same
check for **Kill**, and the pane top bar's right-click menu uses the same
last-pane check for **Close**. Because **Kill** closes the entire window, it checks
every pane in that window and asks for confirmation if any pane contains an
AI Tool or cannot be classified. A window containing only verified non-Agent
panes closes immediately. The clicked window remains the target, even when it
is inactive or window indexes change before confirmation.

The default detector is `tmux-window-wrap` on the tmux server's `PATH`. Override
its executable path before sourcing `tmux-workstation.conf` if needed:

```tmux
set -g @aipane-agent-status-command '/absolute/path/to/tmux-window-wrap'
```

For multi-pane cleanup in the current window, `prefix X` / `Cmd+Opt+W` enters
in-place spatial `close-pick` via `tmux-close-pick` (on a 1-pane window it
reuses the AI-guarded window close above; pressing `Cmd+W` / `prefix x` while
picking cancels the draft instead of killing a pane). Borders and selected pane
banners turn red; toggle panes with `1`–`9`, mouse click, or `Tab`/`Shift+Tab` +
`Space`, or use presets `[o]`thers, `[s]`hell (verified non-AI only), `[a]`ll,
`[i]`nvert, and `[c]`lear. Pressing `Enter` closes a verified non-AI subset
immediately, while any selection containing an AI Tool, an unclassified pane, or
every pane in the window enters an inline `CONFIRM` phase where `y` executes and
`n` returns to editing (`Esc`/`q`/`Ctrl-C` cancel). Personal configs can
customize idle border colours via `@aipane-pane-border-idle` and
`@aipane-pane-border-active-idle` and include all picker status pills via
`#{E:@aipane-status-pills}`.

### Open AI replies in a Markdown viewer

Use `Cmd+Opt+O` (`prefix O`) to export the active pane's latest AI assistant
reply—paired with the preceding user prompt when present—to a fixed live slot
(`aipane-last.md`) and open or refresh it in an external viewer, or
`Cmd+Opt+Shift+O` (`prefix R`) to open or refresh the full session conversation
(`aipane-session.md`). Reusing one fixed slot per mode prevents reader windows
from piling up across turns and panes.

Both modes use a unified **Turn → (User, Agent) → rebased content** heading
hierarchy so Markdown viewers (such as Typora) build a clean, collapsible
Outline without reply or prompt headings escaping into sibling levels:

- In `--mode last` (**Open Last Reply** and **Pin Last Reply**), the document
  opens with `# Last Turn` (plus an auto-derived topic), metadata, and `---`,
  followed by sibling `## User` (omitted when no preceding prompt exists) and
  `## <Agent>` (`Claude`, `Codex`, `AGY`, `DSH`, `Grok`, `Kimi`, `MiniMax`,
  `Pi`) sections. Top-level headings inside both User and Agent bodies are
  smart-rebased via rank compression to `H3–H6` (leaving fenced code blocks,
  HTML comments, and raw `<pre>`/`<script>`/`<style>`/`<textarea>` blocks
  untouched, and auto-closing unclosed blocks at message EOF). While a newer
  turn is still running (`P1 → R1 → P2`), the displayed reply `R1` stays paired
  with `P1` rather than the unanswered `P2`. Synthetic or injected user-role
  wrappers are filtered or cleaned (for example, Codex `<skill>` and internal
  context blocks, Claude `<task-notification>` and local commands, Kimi inline
  `<system>` notes, and Pi leading `<skill>` expansions), and media-only
  prompts render as `*(image)*` or `*(attachment)*` instead of falling back to
  an earlier turn.
- In `--mode session` (**Open Full Session**), the document uses
  `# <Session Title>` → `## Turn N · <topic>` → sibling `### User` and
  `### <Agent>` sections, merging multi-chunk assistant output within a turn
  under one `### <Agent>` heading (with inline `*(N tool calls)*` markers) and
  rebasing body headings to `H4–H6`. Under `--include-superseded`, rewound
  history stays in folded `<details>` blocks with inner headings neutralized so
  superseded turns never pollute the Outline.

Both modes display structured Codex follow-up replies as a quoted question
followed by the user's answer. A batch keeps each question next to its answer
in the original order. The first question supplies the turn topic. The reader
keeps the reply timestamp and leaves the source transcript unchanged.

When you want to keep a reply for side-by-side comparison or annotation, press
`Cmd+Opt+K` (`prefix K`)—or choose **Pin Last Reply** (`p`) from the pane top
bar right-click menu—to save an independent snapshot under `pins/`.
To close clean managed reader windows in the configured viewer app on macOS
(skipping edited windows, untitled drafts, unrelated files, and `pins/` unless
`--include-pins` is passed) and prune orphaned legacy cache files, choose
**Clean Reader Windows** (`C`) from the pane top bar right-click menu or run
`aipane-sessions open --clean --app "$app"`.

All actions delegate to `aipane-sessions open` (`--mode last` / `--mode session`
/ `--pin` / `--clean`), and the pane top bar right-click menu invokes them on
any pane without changing focus. By default, reader views show only the current
effective trunk across supported agents—excluding rolled-back, rewound, undone,
or branched turns (Codex, Antigravity, Grok, Kimi, Pi, Claude) from the body and
keeping DSH parallel rewind-forks out of parent sessions; run
`aipane-sessions open --mode session --include-superseded` when you explicitly
want to inspect superseded history in folded blocks.

By default `@aipane-markdown-app` is empty (`''`), so `aipane-sessions open`
falls back to `AIPANE_MARKDOWN_APP` or the OS default `.md` handler. To pin a
specific Markdown viewer (such as Typora or Visual Studio Code), set it in your
personal `~/.tmux.conf` (before or after sourcing `tmux-workstation.conf`):

```tmux
set -g @aipane-markdown-app 'Typora'
```

### Repeated-digit window jump

The workstation sets window `base-index` to `1`. `Cmd+1…9` on the main number
row and direct `prefix 1…9` select the exact tmux window index on the first
press. `Cmd+0` / `prefix 0` selects window `0` if it exists in the current
session, otherwise window `10`. Repeating the same shortcut within 700ms adds
ten to the last selected index: normally `10 → 20 → 30`, or `0 → 10 → 20`
when window `0` exists; the other digits follow `1 → 11 → 21` and `9 → 19 → 29`.
The presence of window `0` is checked only at the start of a chain, so creating
or removing it during repeats does not repeat or skip a target. The timeout
slides after every accepted press. A different digit or an external window
change starts a new chain.

If a target does not exist, tmux stays on the last valid window, displays one
message, and ignores repeats of that digit until 700ms of silence. If
`tmux-window-jump` is not installed, digits `1…9` fall back to one-shot `:=N`;
`0` selects `:=0` if it exists, otherwise `:=10`, without repeat handling.

Override the timeout before sourcing `tmux-workstation.conf`:

```tmux
set -g @tmux-window-jump-timeout-ms 700
```

The default is `700`; an empty, zero, or nonnumeric value also falls back to
`700`.

## Ownership

Canonical sources live in this repo. Personal configs only **include/source** them.

Do not paste large keybind or `status-format` blocks back into home copies.

Not in this package: `pane-col.sh`, company skills, full agent home dirs.

## Related

- [tmux-window-wrap.md](./tmux-window-wrap.md)
- [cheatsheet.md](./cheatsheet.md)

## Verify

```bash
python3 tests/test_aipane_doctor.py
python3 tests/test_tmux_window_jump.py
python3 tests/test_workstation_fragments.py
python3 tests/test_tmux_window_wrap.py
```
