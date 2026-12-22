# Ghostty + tmux cheatsheet (aipane workstation)

Prefix is **Ctrl-Space**. In Ghostty, **Cmd+S** sends the general tmux prefix;
**Cmd+Opt+P** opens the interactive session & pane picker popup, and **Cmd+Opt+Y**
copies the active pane's current AI session ref (`<agent>:<id>`). Other mapped Cmd shortcuts
also send complete prefix+key chords.

## Ghostty Cmd bridge

| Key | Action |
|-----|--------|
| `Cmd+S` | prefix only |
| `Cmd+Opt+P` | interactive session & pane picker popup (`Enter` jump / resume / copy IDE, `Tab`+`Enter` or `^O`/`Alt+Enter` inject, `^Y` copy, `^F` raw `sid`, `Alt+1..4`/`^T` tabs, `^X` 2-step close, `^/` preview, `^R` refresh) |
| `Cmd+Opt+Y` | copy current pane's AI session ref (`<agent>:<id>`) to clipboard |
| `Cmd+Opt+Shift+Y` | in-place spatial multi-pane AI session copy pick in current window (`1-9`/click/`Space`, `o` others, `a` all, `c` clear, `f` toggle cyan `agent:sid` / magenta raw `sid`, `Enter` copy) |
| `Cmd+Opt+O` | open current pane's last AI reply in a Markdown viewer (`aipane-sessions open --mode last`) |
| `Cmd+Opt+Shift+O` | open current pane's full AI session in a Markdown viewer (`aipane-sessions open --mode session`) |
| `Cmd+Opt+K` | pin current pane's last AI reply to a separate writable snapshot (`aipane-sessions open --mode last --pin`) |
| `Cmd+T` | new window |
| `Cmd+W` | kill pane; centered confirm when the last pane runs an AI Tool |
| `Cmd+Opt+W` | in-place spatial multi-pane close pick in current window (`1-9`/click/`Space`, `Tab`/`Shift+Tab` cursor, `o` others, `s` shells, `a` all, `i` invert, `c` clear, `Enter` close safe subset / arm confirm for AI, unknown, or full window, `y` confirm, `n` back, `Esc`/`q` cancel; last pane falls back to AI-guarded window close) |
| `Cmd+D` / `Cmd+Shift+D` | split L-R / T-B |
| `Cmd+[` / `Cmd+]` | prev / next pane |
| `Cmd+Shift+[` / `]` | prev / next window |
| `Cmd+Opt+[` / `]` | prev / next session in name order |
| `Cmd+I` | centered popup rename window |
| `Cmd+Shift+I` | rename session |
| `Cmd+Shift+Enter` | zoom pane |
| `Cmd+B` | toggle tmux statusline |
| `Cmd+1…9` | select exact index; repeat within 700ms to add 10 |
| `Cmd+0` | select 0 if present, otherwise 10; repeat within 700ms to add 10 |
| `Cmd+Opt+I` | clear active broadcast / 2-pane toggle / 3+ pane numeric sync-pick |
| `Shift+Enter` | newline for AI CLIs (→ Ctrl+J) |

## Pane navigation (zoom-aware)

`prefix` then `h/j/k/l` or `[` / `]`. While zoomed, focus change keeps zoom.

```
         k
         ↑
   h ←   ·   → l
         ↓
         j
```

`-r` on hjkl: hold prefix once, tap directions repeatedly.

## Windows

| Key | Action |
|-----|--------|
| `prefix 1-9` | select exact index; repeat within 700ms to add 10 |
| `prefix 0` / `Cmd+0` | select 0 if present, otherwise 10; repeat within 700ms to add 10 |
| `prefix p` / `n` | prev / next window |
| `prefix ,` / `Cmd+I` | centered popup rename current window |
| `Option+Shift+,` / `Option+Shift+.` (`M-</>`) | reorder window left / right (circular wrap at ends) |
| left-drag status window label onto another label | browser-style reorder (left: insert before target; right: insert after target) |
| `prefix w` | window list (tmux default) |

Window numbering starts at 1. The `Cmd` bindings use the main number row.
Repeated presses are handled by `tmux-window-jump` with a sliding 700ms timeout:

```text
Cmd+1 → 1 → 11 → 21
Cmd+9 → 9 → 19 → 29
Cmd+0 → 10 → 20 → 30   (window 0 absent)
Cmd+0 → 0 → 10 → 20    (window 0 present)
```

Each repeated digit must still include `Cmd` (or the tmux prefix). A different
digit starts a new chain. Ordinary terminal input does not reset the chain,
but switching to another window does. A missing target leaves the current
window selected, reports the failure once, and waits for 700ms of silence
before restarting.

Window `0` is checked only when starting a new chain. Creating or removing it
during a chain does not change the next target: repeats add 10 to the last
selected index. Without the helper, `Cmd+0` still selects `0` if present,
otherwise `10`, but does not advance on repeats.

## Sessions

| Key | Action |
|-----|--------|
| `prefix (` / `)` or `Cmd+Opt+[` / `]` | prev / next session in name order |
| `prefix N` | new session |
| `prefix W` | kill session (confirm) |
| `prefix s` | switch to a session from the list sorted by name |
| `prefix d` | detach |

## Move window / pane

| Key | Action |
|-----|--------|
| `prefix m` | move the current window using the same session order as `prefix s` |
| `prefix S` / `V` | pull a pane here (vertical / horizontal join) |
| `prefix !` | break pane to its own window |
| `prefix >` / `<` | swap pane with next / previous |

In both lists, press the key in parentheses beside the destination.
For example, `(1) + 2` means that pressing `1` selects session `2`.
To move a window by session name, press `prefix .`, type `1:` for session `1`,
and press `Enter`.

## Splits & layout

| Key | Action |
|-----|--------|
| `prefix \|` or `\` | split left-right |
| `prefix -` | split top-bottom |
| `prefix Space` | cycle `main-vertical` (50%) → grid (`tiled` for 3 panes; column-major `cols = ceil(sqrt(n))` grid for 4+ panes via `tmux-layout-cycle`, e.g. `1/2 \| 3/4`) → `even-horizontal` (2 panes: L-R ↔ T-B) |

## Resize (no prefix)

| Key | Action |
|-----|--------|
| `Option+Shift+H/J/K/L` | resize by 2 cells |

Requires Ghostty `macos-option-as-alt = true` (in `ghostty-tmux.conf`).

## Broadcast

Uses per-pane `synchronize-panes` (window-level stays `off`, so new splits never join broadcast and non-synced panes remain freely typeable). Requires tmux with per-pane `synchronize-panes` support (verified on tmux 3.8a).

| Key | Action |
|-----|--------|
| `Cmd+Opt+I` / `prefix B` | clear active sync group (`>= 2` panes) / toggle both panes (2 panes, auto-unzoom) / enter no-popup numeric `sync-pick` (3+ panes) |
| `prefix e` | enter `sync-pick` anytime (keeps existing members when editing mid-broadcast) |

Inside `sync-pick` (draft-only until `Enter`; live sync is untouched while picking):

| Key | Action |
|-----|--------|
| `1`–`9` / left-click pane | toggle that pane in the draft |
| `Space` | toggle current active pane |
| `a` / `i` / `c` / `r` | select all / invert / clear / restore last committed group (`pane_id`) |
| `Enter` | commit draft (`< 2` clears to off; focuses first synced pane if current is outside) |
| `Esc` / `q` / `Ctrl-C` / `Cmd+Opt+I` | cancel draft and restore pre-entry zoom |

Status & borders: in `sync-pick`, pane borders turn yellow, drafted panes show a wide yellow `★ [#P ✓] SELECTED` top banner, and `status-right` displays a yellow `PICK k/n` pill (without recolouring the window-list background). When live broadcast is active (`>= 2` panes), synced panes show red `▶ ▶ ▶` in their top bar and `status-right` shows yellow `SYNC k/n` (or `SYNC(other) k/n` when focused on a solo pane while siblings remain synced); window labels show `▶`. Set `set -g @aipane-sync-badge off` to hide the live `SYNC` / `SYNC(other)` status-right pills while keeping `PICK` hints and the pane/window `▶` markers. A pane manually locked via `tmux select-pane -d` still displays a red-background `OFF` badge in its pane bar.

## Copy mode

```
prefix+v → move → v (or C-v rect) → y (clipboard) or Y (tmux-shot)
```

| # | Key | Action |
|---|-----|--------|
| 1 | `prefix v` | copy-mode with absolute line numbers (tmux 3.7+) |
| 2 | `:120`, Enter | move the cursor to absolute output line 120 |
| 3 | `10k` / `10j` | move up / down 10 lines |
| 4 | `V` | select whole lines; move or use `:number` to extend the selection |
| 5 | `y` | copy to macOS clipboard and exit copy-mode |
| 6 | `Y` | screenshot selection via `tmux-shot-capture` (if installed) |
| 7 | `q` | exit copy-mode |
| 8 | `prefix b` | paste tmux buffer |

For example, `:120`, Enter, `V`, `:125`, Enter, `y` copies output lines
120–125, including both endpoints, without copying the line-number gutter.
The `:` binding aligns the cursor after tmux's native viewport jump, including
targets in the final screen of history. Nonnumeric input leaves the cursor
unchanged; numbers beyond the buffer select its final line.

## Other

| Key | Action |
|-----|--------|
| `prefix P` | indexed colour palette (`0–255`; `q`/`Esc` closes) |
| `prefix T` / `Cmd+B` | toggle tmux statusline across all sessions (persisted across restarts) |
| `prefix Q` / `Cmd+Opt+P` | interactive session & pane picker popup (`Live`/`Active`/`History`/`All`; `Enter` jump or resume, `^O` inject, `^Y` copy, `^X` close) |
| `prefix y` / `Cmd+Opt+Y` | copy current pane's AI session ref (`<agent>:<id>`) to clipboard |
| `prefix Y` / `Cmd+Opt+Shift+Y` | in-place spatial multi-pane AI session copy pick (`1-9`/click/`Space`, `o` others, `a` all, `c` clear, `f` toggle cyan `agent:sid` / magenta raw `sid`, `Enter` copy, `Esc`/`q` cancel) |
| `prefix O` / `Cmd+Opt+O` | open current pane's last AI reply in a Markdown viewer |
| `prefix R` / `Cmd+Opt+Shift+O` | open current pane's full AI session in a Markdown viewer |
| `prefix K` / `Cmd+Opt+K` | pin current pane's last AI reply to a separate writable snapshot |
| `prefix X` / `Cmd+Opt+W` | in-place spatial multi-pane close pick (`1-9`/click/`Space`, `Tab`/`Shift+Tab` cursor, `o` others, `s` shells, `a` all, `i` invert, `c` clear, `Enter` close safe / arm confirm for AI, unknown, or full window, `y` confirm, `n` back, `Esc`/`q` cancel) |
| double-click pane top bar | zoom / unzoom that pane |
| double-click status window label | zoom / unzoom that window's pane |
| right-click pane top bar | pane menu (zoom, copy AI session ref / raw ID, open last reply / full session, pin last reply, clean reader windows without changing focus, split, AI-guarded close) |
| multi-line window list | `tmux-window-wrap` when labels overflow |

Optional statusline auto-hide: set `set -g @aipane-status-auto-hide on` (and optionally `@aipane-status-auto-hide-ms 3000`) to keep the statusline hidden by default, peek on window switch/create/close/rename/reorder, pause countdown while dragging or right-clicking a status tab, and use `Cmd+B` / `prefix T` to pin visible or hide immediately across all sessions (persisted across tmux restarts in `~/.local/state/aipane/statusline-state.json`).

Optional Markdown viewer: by default `prefix O` / `prefix R` (`Cmd+Opt+O` / `Cmd+Opt+Shift+O`) and the pane top bar right-click menu (**Open Last Reply** / **Open Full Session**) reuse fixed live slots (`aipane-last.md` / `aipane-session.md`) and open them with the OS default handler (or `AIPANE_MARKDOWN_APP`). Both modes use a **Turn → (User, Agent) → rebased content** heading hierarchy for clean Markdown Outlines: `--mode last` (**Open Last Reply** and **Pin Last Reply**) renders `# Last Turn · <topic>` → metadata → `---` → `## User` (omitted when no preceding prompt exists) + `## <Agent>` with body headings smart-rebased to `H3–H6`, while `--mode session` (**Open Full Session**) renders `# <Title>` → `## Turn N · <topic>` → sibling `### User` and merged `### <Agent>` sections with body headings rebased to `H4–H6` (leaving fences, HTML comments, and raw `<pre>`/`<script>`/`<style>`/`<textarea>` untouched and auto-closing unclosed blocks at EOF). While a newer turn runs (`P1 → R1 → P2`), `R1` stays paired with `P1`, synthetic wrappers are filtered or cleaned, and media-only prompts render as `*(image)*` / `*(attachment)*`. All reader modes render only the current effective trunk across supported agents so rolled-back, rewound, undone, or branched turns (Codex, Antigravity, Grok, Kimi, Pi, Claude) stay out of the body; run `aipane-sessions open --mode session --include-superseded` to inspect superseded history in folded `<details>` blocks with inner headings neutralized. Use `prefix K` / `Cmd+Opt+K` (**Pin Last Reply**) for an independent snapshot in `pins/`, and **Clean Reader Windows** (`aipane-sessions open --clean`) to close clean managed reader windows without touching personal drafts. Set `set -g @aipane-markdown-app 'Typora'` (or any app name such as `'Visual Studio Code'`) in `~/.tmux.conf` to pin a specific viewer.
