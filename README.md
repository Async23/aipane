# aipane

[![CI](https://github.com/Async23/aipane/actions/workflows/ci.yml/badge.svg?style=flat-square)](https://github.com/Async23/aipane/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Async23/aipane?style=flat-square)](https://github.com/Async23/aipane/releases/latest)
[![Platform](https://img.shields.io/badge/macOS%20%7C%20zsh%20%2B%20tmux-Cross--OS%20Skills-334155?style=flat-square)](docs/ghostty-tmux-workstation.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

**English** · [简体中文](README_CN.md) · [Agent Skills Index](skills/README.md) · [Ghostty + tmux Workstation](docs/ghostty-tmux-workstation.md) · [Recovery Runtime](docs/recovery-runtime.md)

Multi-agent CLI orchestration, evidence-backed activity state, crash-safe in-place session recovery, zero-index cross-tool transcript search, safe orphan MCP/browser cleanup, an optional **Ghostty + tmux workstation**, and standalone Chinese `aip-*` Agent Skills.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workstation-overview-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workstation-overview-light.svg" />
  <img alt="aipane Ghostty + tmux multi-agent workstation overview (synthetic demo data)" src="docs/assets/workstation-overview-light.svg" width="100%" />
</picture>

## Walkthrough Demo

![Interactive walkthrough of aipane: multi-agent tmux orchestration, per-pane broadcast, zero-index session search, interactive Cmd+Opt+P picker, crash-safe ai-restart recovery, and dry-run cleanup (synthetic demo data)](docs/assets/demo.gif)

## Quick Start (Adopt Progressively)

Pick only the layer you want—nothing touches your `~/.tmux.conf` or Ghostty config unless you explicitly include it:

### 1. Standalone Agent Skills (Any OS, zero shell/tmux setup)

Install the 16 standalone Chinese workflow skills ([aip-quiz](skills/aip-quiz/SKILL.md), [aip-anchor](skills/aip-anchor/SKILL.md), [aip-bye](skills/aip-bye/SKILL.md), [xQc with QC](skills/aip-xqc-with-qc/SKILL.md), `aip-cold-critique`, `aip-postmortem`, `aip-semantic-residue-review`, `aip-first-principles`, `aip-readme-governance`, etc.) into Claude Code, Codex, Cursor, or Antigravity:

```bash
npx skills add Async23/aipane

# Or install a single skill on demand:
npx skills add Async23/aipane --skill aip-cold-critique
```

#### Web search across six providers

Run [`aip-web-search`](skills/aip-web-search/SKILL.md) to see local configuration and available operations offline. Each provider command sends one request to the selected service. The agent chooses when to use another service. Each may charge separately.

Try `aip-web-search deepseek search "RFC 9309" --count 3 --dry-run` to preview the request. Omit `--dry-run` to get the redacted provider payload in `response`, with the original order, repeated links and separate text fields intact.

The diagram shows the five direct connections and the local Antigravity CLI. The Kimi → DeepSeek order only applies to legacy automatic fetches.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="skills/aip-web-search/assets/architecture-dark.png">
  <img src="skills/aip-web-search/assets/architecture-light.png" alt="The skill guides the active agent to run aip-web-search. MiniMax, Kimi, DeepSeek, Codex and Grok receive direct requests. Google uses a local Antigravity agent." width="100%">
</picture>

[Setup and examples](skills/aip-web-search/references/usage.md) · [Provider capabilities](skills/aip-web-search/references/architecture.md)

### 2. CLI & zsh Toolkit (`ai`, `aipane-sessions`, `killmcp`, `killrod`)

Clone once and run the idempotent installer (`--dry-run` previews all planned symlinks and `.zshrc` changes):

```bash
git clone https://github.com/Async23/aipane.git ~/.aipane
~/.aipane/install.sh --zshrc
source ~/.zshrc
```

Try zero-index session discovery across all 8 coding CLIs and preview orphan process cleanup right away:

```bash
aipane-sessions list --limit 10   # list recent Claude/Codex/dsh/Grok/Pi/Kimi/Antigravity/MCode sessions
killmcp --dry-run                 # preview stale/orphaned MCP helper processes
killrod --dry-run                 # preview leftover Rod & Playwright headless Chromium processes
ai cxp --layout main-left         # split 3 panes: Claude Code + Codex + Pi
ai -r x                           # pick a Codex session to resume (any of the 8 tool keys)
```

> [!TIP]
> Want only the standalone binaries (`aipane-sessions`, `aipane-cleanup`, `aipane-doctor`) in `~/.local/bin` without sourcing `init.zsh`? Run `~/.aipane/install.sh` without `--zshrc`. Update anytime via `git -C ~/.aipane pull --ff-only && ~/.aipane/install.sh`.

### 3. Optional Ghostty + tmux Workstation

Add `Cmd` key chords, per-pane input broadcast, multi-line wrapped window tabs with live Agent Activity indicators, and the `Cmd+Opt+P` session picker by including two opt-in fragments—see [Optional: Ghostty + tmux workstation](#optional-ghostty--tmux-workstation).

## Architecture & Engineering Highlights

`aipane` treats multi-CLI AI workflows as a stateful systems problem rather than a bundle of shell aliases:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
  <img alt="aipane systems architecture: 8 AI CLIs, lifecycle and runtime evidence adapters, orchestration, crash-safe recovery, zero-index session lookup, and hygiene/skills" src="docs/assets/architecture-light.svg" width="100%" />
</picture>

- **Evidence-backed activity state ([`lib/agent_activity.py`](lib/agent_activity.py), [`integrations/`](integrations/README.md))**: separates fast tmux UI markers from authoritative runtime evidence across 8 heterogeneous CLIs (`busy` / `idle` / `unknown`), updating projections only on explicit reconcile/repair paths.
- **Crash-safe restart & single-writer guards ([`lib/recovery_plan.py`](lib/recovery_plan.py), [`docs/recovery-runtime.md`](docs/recovery-runtime.md))**: seals destructive pane restarts into versioned, digest-protected plans, persists recovery intent before pane replacement, enforces pane/socket guards and single-writer session uniqueness, and supports immutable runtime releases with atomic `current`/`previous` rollback (`bin/aipane-release`).
- **Zero-index cross-agent session CLI & standalone Skills ([`bin/aipane-sessions`](bin/aipane-sessions), [`skills/`](skills/README.md))**: queries local transcripts across all 8 coding agents without a background indexer, paired with 16 standalone Chinese workflow skills installable via `npx skills add`.
- **Contract & live-tmux verification ([`tests/`](tests/))**: automated Python, shell, and Node test suites covering activity contracts, sealed recovery plans, retry/pending-intent state machines, release rollback, and live isolated tmux sessions.

## Features

| Command / surface | Description |
|---|---|
| `ai [--new\|-n] [--layout\|-l <layout>] <tools_string> [tool_args...]` | Launch one AI CLI directly or orchestrate multiple CLIs in tmux panes |
| `ai [--new\|-n] [--layout\|-l <layout>] all [--days <N>] [--full] [--refresh] [--include-hidden]` | Single-screen history-first launcher: pick recently used (or exact) agent + model combos across installed CLIs and open them in tmux panes |
| `ai [--new\|-n] -r <tool> [session-id]` | Resume a session of any of the 8 AI CLIs by choosing from a list or passing its ID |
| `aipane-sessions <list\|find\|read\|yank\|open>` | Query, search, export, copy, or open local sessions across 8 AI CLIs with zero background indexers |
| `killmcp [options]` | Clean up stale detached/orphaned MCP helper processes |
| `killrod [options]` | Force-clean matching Rod/Leakless browser processes and Playwright `chrome-headless-shell` processes |
| Optional Ghostty + tmux workstation | Cmd↔tmux key bridge, per-pane broadcast, multi-line window list, `Cmd+Opt+P` session picker (not loaded by `init.zsh`) |
| `skills/` (`aip-*`) | 21 Chinese Agent Skills, including 5 workstation companions for session search, CLI upgrades, themes, skill synchronization and skill updates, plus 16 standalone workflows. See the [skills index](skills/README.md). |

> [!WARNING]
> By default, several `ai` launchers (`c`, `x`, `g`, `k`) pass unattended flags (`--dangerously-skip-permissions`, `--yolo`, `--always-approve`, `--auto`), and `kill*` commands terminate matching processes. To keep standard interactive approval prompts enabled, add the safe-mode overrides under [Optional Configuration](#optional-configuration) before `source ~/.aipane/init.zsh`, and run `killmcp --dry-run` / `killrod --dry-run` first when in doubt.

## Dependencies

- macOS and zsh (for `init.zsh` and workstation scripts; standalone `skills/` work on any OS)
- `~/.local/bin` on `PATH` for CLI helpers linked by `./install.sh`
- tmux for multi-tool `ai` launches, or whenever `--new`/`--layout` is used (`fzf` for interactive workstation popups)
- Whichever AI CLIs you actually use: Claude Code (`claude`), Codex (`codex`), dsh-TUI (`dsh-tui`), Grok (`grok`), Pi (`pi`), Kimi Code (`kimi`), Antigravity CLI (`agy`), or MiniMax Code (`mcode`)

Single-tool calls such as `ai x` run in the current shell and do not require tmux unless `--new` or `--layout` is supplied.

## Optional Configuration

Set launcher overrides in `~/.zshrc` **before** `source ~/.aipane/init.zsh`.

To **keep each CLI's default interactive approval prompts enabled** (safe mode):

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude"
export AIPANE_CODEX_LAUNCH_CMD="codex -c check_for_update_on_startup=false"
export AIPANE_GROK_LAUNCH_CMD="grok"
export AIPANE_KIMI_LAUNCH_CMD="kimi"
```

Built-in defaults (can be customized per tool):

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude --dangerously-skip-permissions"
export AIPANE_CODEX_LAUNCH_CMD="codex --yolo -c check_for_update_on_startup=false"
export AIPANE_DSH_LAUNCH_CMD="dsh-tui"
export AIPANE_GROK_LAUNCH_CMD="grok --always-approve"
export AIPANE_PI_LAUNCH_CMD="pi"
export AIPANE_KIMI_LAUNCH_CMD="kimi --auto"
export AIPANE_AGY_LAUNCH_CMD="agy"
export AIPANE_MCODE_LAUNCH_CMD="mcode"
```

`ai --help` displays the effective launcher commands after these overrides are loaded.
Keep `-c check_for_update_on_startup=false` on Codex when customizing its launcher; see
[Codex activity reporting](docs/tmux-window-wrap.md#codex-launcher-and-activity).
For optional pre-launch model pickers, see
[Claude Code model picker](docs/claude-model-picker.md),
[Antigravity CLI](docs/antigravity-integration.md),
[Pi model & thinking picker](docs/pi-model-picker.md), and
[MiniMax Code](docs/mcode-integration.md#pre-launch-model-picker).

`aipane-models` can share a local model inventory across Claude Code, Pi and MiniMax Code.
[Set up the inventory and `ai all` routes](docs/model-inventory.md) to include MiniMax custom providers,
Codex profiles and declared dsh-TUI plugin models. Use `aipane-models sync --dry-run` to preview file changes.

MiniMax Code's TUI has no CLI permission flag and defaults to `auto`; for unattended parity, set `permissionMode: bypassPermissions` in `~/.minimax/config.yaml` (see [MiniMax Code integration](docs/mcode-integration.md)).

## `ai` Launcher

Tool keys and default commands:

| Key | Tool | Default command |
|---|---|---|
| `c` | Claude Code | `claude --dangerously-skip-permissions` |
| `x` | Codex | `codex --yolo -c check_for_update_on_startup=false` |
| `d` | dsh-TUI | `dsh-tui` |
| `g` | Grok | `grok --always-approve` |
| `p` | Pi | `pi` |
| `k` | Kimi Code | `kimi --auto` |
| `a` | Antigravity CLI | `agy` |
| `m` | MiniMax Code | `mcode` |

Examples:

```bash
ai x                                      # run one tool in the current shell
ai x resume <session-id>                  # forward arguments to one tool
ai x -- --help                            # pass an ai-looking option to the tool
ai --new x resume <session-id>            # run one tool in a new tmux window/session

ai -r x                                   # choose a Codex session to resume
ai -r x <session-id>                      # resume a specific Codex session directly
ai -n -r x <session-id>                   # resume it in a new tmux window/session

ai all                                    # pick recently used agent + model combos and launch in panes
ai --new all                              # launch picked panes in a new tmux window
ai all --days 7                           # rank recent combos from the past 7 days (default: 30)
ai all --full                             # open directly in the full exact-catalog view

ai cxdg                                   # one pane per character
ai cxp                                    # interactively choose a 3-pane layout
ai cxp --layout main-right                # skip the 3-pane prompt
ai -l columns cxp
ai --new cxdg
ai cc                                     # duplicate keys launch duplicate tools
```

`ai -r` is the unified resume flag across all eight tools and uses the same launcher settings.
Place `-r` before the tool key. After the key, `ai` passes `-r` to the tool.
Without an ID, dsh, Grok and Antigravity list local CLI sessions for the
current directory, and the other five tools open their native session pickers (`ai -r m` opens
`mcode --session`). For an even shorter command, optionally link
`ln -s "$AIPANE_ROOT/bin/aipane-resume" ~/.local/bin/air` and run `air x` or `air d <session-id>`.

`ai -r a` marks open Antigravity sessions with their tmux coordinates when available and prevents
duplicate launches. The [Antigravity launcher](docs/antigravity-integration.md#manual-resume)
reuses the saved model, effort and route when it can match them.

`ai all` opens a single-screen multi-select menu ranked by your local session history from the past 30 days (`--days N`, cached by file mtime under `$AIPANE_STATE_DIR/all/usage-cache.json`), with one default entry appended for any installed agent that has no recent sessions. Each row is a ready-to-launch `(agent, route, model)` pair: press `Tab` to toggle, `Ctrl+G` to toggle one most-used combo per installed agent, `Ctrl+T` (or `--full`) to switch to the full exact catalog while keeping checked items and your search query, `Ctrl+O` to enter an unlisted `<tool>[:route] <model_id>`, `Ctrl+R` (or `--refresh`) to rescan catalogs and history, `Enter` to launch, and `Esc` to clear the filter, return to the recent view, or cancel (`Ctrl+C` cancels immediately). Reasoning effort stays on each harness's own default (or Antigravity's saved per-family variant), single-tool picker state is never modified, and 3-pane launches skip the extra layout prompt in favor of `auto` unless `--layout` is supplied.

Available layouts:

- `auto`: aspect-aware grid; skips the 3-pane prompt
- `main-left`, `main-right`: asymmetric layouts that require exactly three panes
- `columns`, `rows`: one column or row per tool
- Custom column counts such as `1,2` or `2,1`; the sum must equal the number of tools

Tool arguments are supported only when the tools string contains one tool. Multi-tool calls with extra arguments are rejected so incompatible arguments are not sent to multiple CLIs.

Inside tmux, pane layouts split the current pane in place without disturbing sibling panes; use `--new` to create a new window instead. Outside tmux, pane launches create a temporary session and attach to it.

## Optional: Ghostty + tmux workstation

Terminal shell tuned for many AI CLI panes. **Not** loaded by `init.zsh`. Personal font/theme/TPM stay in your home configs; public fragments are only **included**.

| Piece | What it does |
|-------|----------------|
| Ghostty Cmd bridge | `Cmd+S` prefix; one-shot `Cmd+T/W/D/[]/…`; `Cmd+I` renames in a centered popup; `Cmd+Opt+P` opens session & pane picker; `Cmd+Opt+Y` copies current pane's AI session ref (`<agent>:<id>`); `Cmd+Opt+Shift+Y` enters in-place multi-pane session copy pick; `Cmd+Opt+O` / `Cmd+Opt+Shift+O` / `Cmd+Opt+K` opens the last AI reply / full session in a fixed Markdown slot or pins a separate snapshot; `Cmd+Opt+W` enters in-place multi-pane close pick |
| Shift+Enter | Newline for Codex/other CLIs under tmux (`→` Ctrl+J) |
| tmux workstation | repeated-digit window jump, zoom-aware nav, per-pane broadcast + numeric sync-pick, pane top bar, 256-colour palette (`prefix P`), vi copy-mode |
| window-wrap | status window labels wrap up to 3 lines with subscript agent count & activity pulse |
| `Y` in copy-mode | optional long screenshot via [tmux-shot](https://github.com/Async23/tmux-shot) |

### 1. Link CLI & workstation helpers

```bash
~/.aipane/install.sh
aipane-doctor
```

The rename and session-picker popups require `fzf` on `PATH`.

### 2. Include public config fragments

**Ghostty** (`~/.config/ghostty/config`) — keep your personal font/theme, then include:

```ini
config-file = /Users/YOU/.aipane/conf/ghostty-tmux.conf
```

**tmux** (`~/.tmux.conf`):

```tmux
source-file ~/.aipane/conf/tmux-workstation.conf
source-file ~/.aipane/conf/tmux-window-wrap.conf
```

If Ghostty is already running, reload config with **Cmd+Shift+,** (`reload_config`), and reload tmux with `tmux source-file ~/.tmux.conf`.

| Path | Role |
|---|---|
| `install.sh` | idempotent `~/.local/bin` symlink installer (`--dry-run`, `--zshrc`) |
| `conf/ghostty-tmux.conf` | Cmd bridge + Shift+Enter |
| `conf/tmux-workstation.conf` | prefix, binds, broadcast, status chrome |
| `conf/tmux-window-wrap.conf` | multi-line window list |
| `bin/aipane-doctor` | read-only installation and Agent Activity wiring audit |
| `bin/tmux-rename-window-popup` | centered stable-target window rename UI |
| `bin/tmux-session-picker` | interactive AI session & pane picker popup (`Cmd+Opt+P` / `prefix+Q`) |
| `bin/tmux-session-pick` | in-place spatial multi-pane AI session copy pick (`Cmd+Opt+Shift+Y` / `prefix+Y`, `f` toggles `agent:sid` / raw `sid`) |
| `bin/tmux-close-pick` | in-place spatial multi-pane close pick (`Cmd+Opt+W` / `prefix+X`, 2-step confirm for AI/unknown/full window) |
| `bin/tmux-close-window-popup` | centered stable-target window close confirmation |
| `bin/tmux-colour-palette` | indexed terminal colour palette (`0–255`, screenshots in [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md)) |
| `bin/tmux-window-jump` | repeated-digit exact-index window selector |
| `bin/tmux-layout-cycle` | curated 3-way layout cycler with column-major grid for 4+ panes (`prefix Space`) |
| `bin/tmux-pane-sync` | per-pane `synchronize-panes` broadcast & numeric `sync-pick` controller |
| `bin/tmux-status-autohide` | global persisted statusline toggle & optional auto-hide state machine (`@aipane-status-auto-hide`) |
| `bin/tmux-window-wrap` | renderer CLI |
| `bin/aipane-activity` | Agent Activity CLI |
| `bin/aipane-sessions` | zero-index local session lookup, search, export, and Markdown reader CLI (`list` / `find` / `read` / `yank` / `open`) |
| `skills/aip-sessions/SKILL.md` | Agent Skill wrapper for `aipane-sessions` CLI |
| `bin/ai-restart` | confirm and seal an exact in-place AI pane restart plan |
| `bin/aipane-restore-executor` | exclusively execute, verify, retry, and persist recovery |
| `lib/recovery_plan.py` | versioned, digest-protected restart plan contract |
| [`integrations/`](integrations/README.md) | Agent lifecycle integrations |
| [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md) | full workstation guide, colour palette screenshots, and ownership rules |
| [`docs/cheatsheet.md`](docs/cheatsheet.md) | complete shortcut & mouse map |
| [`docs/tmux-window-wrap.md`](docs/tmux-window-wrap.md) | wrapping and Agent Activity notes |

## Restart AI Panes & Lifecycle Integrations

- **In-place crash-safe restart (`ai-restart`)**: preview, recovery records, and immutable runtime snapshots (`bin/aipane-release`) are documented in [`docs/recovery-runtime.md`](docs/recovery-runtime.md).
- **macOS completion notifications**: native per-agent notifier bundles, click-to-focus tmux pane routing, and sound overrides are indexed in [`docs/agent-notifications.md`](docs/agent-notifications.md).
- **dsh-TUI, Antigravity, MiniMax Code & Pi adapters**: activity, exact session recovery, pre-launch model pickers, and notification setup are documented in [`docs/dsh-integration.md`](docs/dsh-integration.md), [`docs/antigravity-integration.md`](docs/antigravity-integration.md), [`docs/mcode-integration.md`](docs/mcode-integration.md), and [`docs/pi-model-picker.md`](docs/pi-model-picker.md).

## Process Cleanup

The wrappers map to the unified cleanup engine as follows:

```text
killmcp → aipane-cleanup mcp --verbose --session-age 18000
killrod → aipane-cleanup rod --force --verbose
```

Start with a dry run:

```bash
killmcp --dry-run
killrod --dry-run
```

Direct usage:

```bash
./bin/aipane-cleanup [all|rod|mcp] \
  [--all|--force] [--max-age SECONDS] [--orphan-age SECONDS] \
  [--session-age SECONDS] [--dry-run] [--verbose|-v] [--help|-h]
```

The default `all` mode runs Rod and MCP cleanup. `--session-age` applies to MCP helpers under old AI session trees.
In `rod` mode, `--force` selects all matching Rod/Leakless Chromium processes and every matching `ms-playwright/.../chrome-headless-shell` process, regardless of age.

Cleanup actions are logged to `~/logs/aipane-cleanup.log`. Age defaults can be overridden with:

- `AIPANE_ROD_MAX_AGE` (default `300`)
- `AIPANE_MCP_MAX_AGE` (default `21600`)
- `AIPANE_MCP_ORPHAN_MAX_AGE` (default `900`)
- `AIPANE_MCP_SESSION_MAX_AGE` (disabled when unset)
- `AIPANE_TMUX_BIN` (optional explicit tmux path)

## Agent Skills

The [skills index](skills/README.md) lists 16 standalone workflows and 5 workstation companions. Use `aip-skill-sync` to compare agent visibility and link missing skills. Install `aip-skill-update` alongside it to check versions and update skills from their original sources.

```bash
# Install all skills via the skills CLI
npx skills add Async23/aipane

# Or install a single standalone skill
npx skills add Async23/aipane --skill aip-cold-critique
```

See [skills/README.md](skills/README.md) for the complete catalog, per-skill dependency matrix, manual copy/symlink instructions, and standalone test commands.

## Project Structure

```text
.
├── .github/workflows/       # GitHub Actions CI (full macOS suite + Linux cross-platform core)
├── install.sh               # idempotent CLI & workstation symlink installer
├── init.zsh                 # zsh entrypoint
├── aipane.zsh               # compatibility entrypoint
├── lib/                     # Agent Activity, session lookup, notifications & sealed recovery contracts
├── cmd/                     # ai/pane and kill* zsh commands
├── bin/                     # aipane-*, ai-restart, and tmux-* executables
├── conf/                    # optional Ghostty + tmux fragments (not sourced by init.zsh)
├── integrations/            # lifecycle & notification adapters across 8 AI CLIs
├── skills/                  # aip-* Agent Skills (see skills/README.md)
├── scripts/                 # reproducible synthetic SVG & demo GIF generator
├── docs/                    # workstation guide, cheatsheet, recovery runtime, assets & ADRs
└── tests/                   # zsh, POSIX sh, Python, and Node contract + live-tmux suites
```

## Verification

Automated CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the full zsh, POSIX sh, Node, and Python/live-tmux suites on macOS alongside cross-platform core and Agent Skills verification on Linux. Run the full suite locally:

```bash
zsh -n init.zsh aipane.zsh cmd/*.zsh lib/*.zsh tests/*.zsh
sh -n install.sh bin/aipane-cleanup bin/aipane-claude-activity bin/rod-cleanup bin/tmux-colour-palette bin/tmux-rename-window-popup bin/tmux-window-jump tests/*.sh
python3 -m py_compile lib/*.py scripts/generate-media.py

zsh -fc '
  source ./init.zsh
  type ai killmcp killrod
  for retired in codexx geminii oc; do
    (( $+functions[$retired] || $+aliases[$retired] )) && exit 1
  done
  ai --help >/dev/null
'

./tests/init-reload.zsh
./tests/ai-p-launches-pi.zsh
./tests/ai-contracts.zsh
./tests/aipane-cleanup-modes.sh
./tests/aipane-cleanup-contracts.sh

for f in tests/*.mjs; do node --experimental-strip-types --test "$f"; done
# Skill management tests require Python 3.11+ and PyYAML 6
python3 -m unittest discover -s tests -p 'test_*.py'
python3 -m unittest discover -s skills/aip-cold-critique/tests -p 'test_*.py'
```

## License

[MIT](LICENSE)
