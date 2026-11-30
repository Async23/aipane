# aipane

A zsh toolkit and Agent Skills suite for daily AI CLI workflows: tmux pane orchestration for multiple AI tools, process cleanup, an optional **Ghostty + tmux workstation** (Cmd key bridge, broadcast, multi-line window list), and a collection of Chinese `aipane-*` Agent Skills.

[中文文档 / Chinese README](README_CN.md) | [Agent Skills Index](skills/README.md) | [Recovery Runtime](docs/recovery-runtime.md)

## Architecture & Engineering Highlights

`aipane` treats multi-CLI AI workflows as a stateful systems problem rather than a bundle of shell aliases:

```text
  7 AI CLIs (Claude Code / Codex / dsh-TUI / Grok / Pi / Kimi / Antigravity)
        │
        ▼
  Lifecycle & Evidence Adapters (integrations/ + lib/agent_activity.py)
        │  fast tmux marker projection vs. verified runtime evidence (busy / idle / unknown)
        ▼
  Orchestration, Recovery & Lookup
    ├── ai / tmux workstation  : pane layout, per-pane broadcast, spatial session pick
    ├── ai-restart + executor  : versioned SHA-256 sealed plan, single-writer conflict checks,
    │                            persistent pending-intent ledger, atomic release rollback
    ├── aipane-sessions        : zero-index local session lookup/search/export across 7 tools
    └── aipane-cleanup         : safe dry-run / age-gated orphan MCP & Chromium cleanup
```

- **Evidence-backed activity state ([`lib/agent_activity.py`](lib/agent_activity.py), [`integrations/`](integrations/README.md))**: separates fast tmux UI markers from authoritative runtime evidence across 7 heterogeneous CLIs (`busy` / `idle` / `unknown`), updating projections only on explicit reconcile/repair paths.
- **Crash-safe restart & single-writer guards ([`lib/recovery_plan.py`](lib/recovery_plan.py), [`docs/recovery-runtime.md`](docs/recovery-runtime.md))**: seals destructive pane restarts into versioned, digest-protected plans, persists recovery intent before pane replacement, enforces pane/socket guards and single-writer session uniqueness, and supports immutable runtime releases with atomic `current`/`previous` rollback (`bin/aipane-release`).
- **Zero-index cross-agent session CLI & standalone Skills ([`bin/aipane-sessions`](bin/aipane-sessions), [`skills/`](skills/README.md))**: queries local transcripts across all 7 coding agents without a background indexer, paired with 7 standalone Chinese workflow skills installable via `npx skills add`.
- **Contract & live-tmux verification ([`tests/`](tests/))**: automated Python, shell, and Node test suites covering activity contracts, sealed recovery plans, retry/pending-intent state machines, release rollback, and live isolated tmux sessions.

## Features

| Command / surface | Description |
|---|---|
| `ai [--new\|-n] [--layout\|-l <layout>] <tools_string> [tool_args...]` | Launch one AI CLI directly or orchestrate multiple CLIs in tmux panes |
| `killmcp [options]` | Clean up stale detached/orphaned MCP helper processes |
| `killrod [options]` | Force-clean matching Rod/Leakless browser processes and Playwright `chrome-headless-shell` processes |
| Optional Ghostty + tmux workstation | Cmd↔tmux key bridge, broadcast, multi-line window list (not loaded by `init.zsh`) |
| `skills/` (`aipane-*`) | 8 Chinese Agent Skills covering session lookup (`aipane-sessions`) and 7 standalone workflow skills (residue audit, cold critique, README governance, writing, Obsidian CLI, etc.) |

> [!WARNING]
> Several `ai` launchers (including `ai c` for Claude Code) disable their tools' approval checks. The cleanup commands terminate processes. Review the command definitions and use `--dry-run` before cleanup when in doubt.

## Install

```bash
git clone https://github.com/Async23/aipane.git ~/.aipane
grep -qxF 'source ~/.aipane/init.zsh' ~/.zshrc 2>/dev/null ||
  printf '\nsource ~/.aipane/init.zsh\n' >> ~/.zshrc
source ~/.zshrc
```

To update an existing installation:

```bash
git -C ~/.aipane pull --ff-only
```

## Dependencies

- macOS and zsh
- Claude Code for the `c` tool in `ai` (optional if you never use `c`)
- tmux for multi-tool `ai` launches, or whenever `--new`/`--layout` is used
- The corresponding optional CLI for each additional `ai` tool: Codex, dsh-TUI (`dsh-tui`), Grok, Pi (`pi`), Kimi Code (`kimi`), or Antigravity CLI (`agy`)

Single-tool calls such as `ai x` run in the current shell and do not require tmux unless `--new` or `--layout` is supplied.

## Optional: Ghostty + tmux workstation

Terminal shell tuned for many AI CLI panes. **Not** loaded by `init.zsh`. Personal font/theme/TPM stay in your home configs; public fragments are only **included**.

| Piece | What it does |
|-------|----------------|
| Ghostty Cmd bridge | `Cmd+S` prefix; one-shot `Cmd+T/W/D/[]/…`; `Cmd+I` renames in a centered popup; `Cmd+Opt+P` opens session & pane picker; `Cmd+Opt+Y` copies current pane's AI session ref (`<agent>:<id>`); `Cmd+Opt+Shift+Y` enters in-place multi-pane session copy pick |
| Shift+Enter | Newline for Codex/other CLIs under tmux (`→` Ctrl+J) |
| tmux workstation | repeated-digit window jump, zoom-aware nav, per-pane broadcast + numeric sync-pick, pane top bar, 256-colour palette, vi copy-mode |
| window-wrap | status window labels wrap up to 3 lines |
| `Y` in copy-mode | optional long screenshot via [tmux-shot](https://github.com/Async23/tmux-shot) |

**Dark theme**

![tmux indexed colour palette popup in dark theme](docs/assets/tmux-colour-palette-dark.png)

**Light theme**

![tmux indexed colour palette popup in light theme](docs/assets/tmux-colour-palette-light.png)

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin
ln -sf "$AIPANE_ROOT/bin/aipane-doctor" ~/.local/bin/aipane-doctor
ln -sf "$AIPANE_ROOT/bin/tmux-rename-window-popup" ~/.local/bin/tmux-rename-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-session-picker" ~/.local/bin/tmux-session-picker
ln -sf "$AIPANE_ROOT/bin/tmux-session-pick" ~/.local/bin/tmux-session-pick
ln -sf "$AIPANE_ROOT/bin/tmux-close-window-popup" ~/.local/bin/tmux-close-window-popup
ln -sf "$AIPANE_ROOT/bin/tmux-colour-palette" ~/.local/bin/tmux-colour-palette
ln -sf "$AIPANE_ROOT/bin/tmux-window-jump" ~/.local/bin/tmux-window-jump
ln -sf "$AIPANE_ROOT/bin/tmux-layout-cycle" ~/.local/bin/tmux-layout-cycle
ln -sf "$AIPANE_ROOT/bin/tmux-pane-sync" ~/.local/bin/tmux-pane-sync
ln -sf "$AIPANE_ROOT/bin/tmux-status-autohide" ~/.local/bin/tmux-status-autohide
ln -sf "$AIPANE_ROOT/bin/aipane-activity" ~/.local/bin/aipane-activity
ln -sf "$AIPANE_ROOT/bin/tmux-window-wrap" ~/.local/bin/tmux-window-wrap
ln -sf "$AIPANE_ROOT/bin/ai-restart" ~/.local/bin/ai-restart
ln -sf "$AIPANE_ROOT/bin/aipane-dsh-tui-pill" ~/.local/bin/aipane-dsh-tui-pill
ln -sf "$AIPANE_ROOT/bin/aipane-sessions" ~/.local/bin/aipane-sessions
```

The rename popup requires `fzf` on `PATH`.

**Ghostty** (`~/.config/ghostty/config`) — personal look + include:

```ini
config-file = /path/to/aipane/conf/ghostty-tmux.conf
```

**tmux** (`~/.tmux.conf`):

```tmux
source-file ~/.aipane/conf/tmux-workstation.conf
source-file ~/.aipane/conf/tmux-window-wrap.conf
```

| Path | Role |
|------|------|
| `conf/ghostty-tmux.conf` | Cmd bridge + Shift+Enter |
| `conf/tmux-workstation.conf` | prefix, binds, broadcast, status chrome |
| `conf/tmux-window-wrap.conf` | multi-line window list |
| `bin/aipane-doctor` | read-only installation and Agent Activity wiring audit |
| `bin/tmux-rename-window-popup` | centered stable-target window rename UI |
| `bin/tmux-session-picker` | interactive AI session & pane picker popup (`Cmd+Opt+P` / `prefix+Q`) |
| `bin/tmux-session-pick` | in-place spatial multi-pane AI session copy pick (`Cmd+Opt+Shift+Y` / `prefix+Y`, `f` toggles `agent:sid` / raw `sid`) |
| `bin/tmux-close-window-popup` | centered stable-target window close confirmation |
| `bin/tmux-colour-palette` | indexed terminal colour palette (`0–255`) |
| `bin/tmux-window-jump` | repeated-digit exact-index window selector |
| `bin/tmux-layout-cycle` | curated 3-way layout cycler with column-major grid for 4+ panes (`prefix Space`) |
| `bin/tmux-pane-sync` | per-pane `synchronize-panes` broadcast & numeric `sync-pick` controller |
| `bin/tmux-status-autohide` | optional per-session statusline auto-hide state machine (`@aipane-status-auto-hide`) |
| `bin/tmux-window-wrap` | renderer CLI |
| `bin/aipane-activity` | Agent Activity CLI |
| `bin/aipane-sessions` | Zero-index local session lookup, search, and export CLI (`list` / `find` / `read`) |
| `skills/aipane-sessions/SKILL.md` | Agent Skill wrapper for `aipane-sessions` |
| `bin/ai-restart` | confirm and seal an exact in-place AI pane restart plan |
| `bin/aipane-restore-executor` | exclusively execute, verify, retry, and persist recovery |
| `lib/recovery_plan.py` | versioned, digest-protected restart plan contract |
| [`integrations/`](integrations/README.md) | Agent lifecycle integrations |
| `tests/test_agent_activity.py` | Agent Activity behavior tests |
| `tests/test_agent_activity_integrations.py` | Agent Activity contract tests |
| `tests/test_restore_executor.py` | verified recovery, retry, and pending-intent tests |
| `tests/test_recovery_plan.py` | sealed recovery plan contract tests |
| `tests/test_tmux_window_jump.py` | window-jump behavior + live tmux tests |
| `tests/test_tmux_window_wrap.py` | window-wrap unit + live tmux tests |
| `tests/test_workstation_fragments.py` | structural tests for conf fragments |
| [`docs/ghostty-tmux-workstation.md`](docs/ghostty-tmux-workstation.md) | install + ownership |
| [`docs/cheatsheet.md`](docs/cheatsheet.md) | key map |
| [`docs/tmux-window-wrap.md`](docs/tmux-window-wrap.md) | wrapping and Agent Activity notes |

Run `aipane-doctor` after installation or after pulling workstation changes.

After editing workstation conf or the wrap renderer:

```bash
python3 "$AIPANE_ROOT/tests/test_aipane_doctor.py"
python3 "$AIPANE_ROOT/tests/test_agent_activity.py"
python3 "$AIPANE_ROOT/tests/test_agent_activity_integrations.py"
python3 "$AIPANE_ROOT/tests/test_tmux_window_jump.py"
python3 "$AIPANE_ROOT/tests/test_workstation_fragments.py"
python3 "$AIPANE_ROOT/tests/test_tmux_window_wrap.py"
```

If Ghostty is already running, reload config with **Cmd+Shift+,** (`reload_config`) so the include is picked up.

## Optional Configuration

Set overrides before sourcing `init.zsh`:

```bash
export AIPANE_CLAUDE_LAUNCH_CMD="claude --dangerously-skip-permissions"
export AIPANE_CODEX_LAUNCH_CMD="codex --yolo -c check_for_update_on_startup=false"
export AIPANE_DSH_LAUNCH_CMD="dsh-tui"
export AIPANE_GROK_LAUNCH_CMD="grok --always-approve"
export AIPANE_PI_LAUNCH_CMD="pi"
export AIPANE_KIMI_LAUNCH_CMD="kimi --auto"
export AIPANE_AGY_LAUNCH_CMD="agy"
```

`ai --help` displays the effective launcher commands after these overrides are loaded.
Keep the Codex CLI config override when customizing its launcher; see
[Codex activity reporting](docs/tmux-window-wrap.md#codex-launcher-and-activity).

For the optional Claude Code model menu and its installation, see
[Claude Code model picker](docs/claude-model-picker.md).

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

Examples:

```bash
ai x                                      # run one tool in the current shell
ai x resume <session-id>                  # forward arguments to one tool
ai x -- --help                            # pass an ai-looking option to the tool
ai --new x resume <session-id>            # run one tool in a new tmux window/session

ai cxdg                                   # one pane per character
ai cxp                                    # interactively choose a 3-pane layout
ai cxp --layout main-right                # skip the 3-pane prompt
ai -l columns cxp
ai --new cxdg
ai cc                                     # duplicate keys launch duplicate tools
```

Available layouts:

- `auto`: aspect-aware grid; skips the 3-pane prompt
- `main-left`, `main-right`: asymmetric layouts that require exactly three panes
- `columns`, `rows`: one column or row per tool
- Custom column counts such as `1,2` or `2,1`; the sum must equal the number of tools

Tool arguments are supported only when the tools string contains one tool. Multi-tool calls with extra arguments are rejected so incompatible arguments are not sent to multiple CLIs.

Inside tmux, pane layouts split the current pane in place without disturbing sibling panes; use `--new` to create a new window instead. Outside tmux, pane launches create a temporary session and attach to it.

## Restart AI Panes

`ai-restart` restarts recoverable AI conversations in their existing tmux panes.
Preview, recovery records, and installation of validated runtime snapshots are documented in
[`Recovery runtime`](docs/recovery-runtime.md).

The macOS completion-notification adapters and their sound overrides are indexed in
[`docs/agent-notifications.md`](docs/agent-notifications.md).

dsh-TUI setup for activity, exact session recovery, notifications, and Web
profile coverage is indexed in [`docs/dsh-integration.md`](docs/dsh-integration.md).

Antigravity CLI activity, exact recovery and notification setup are documented in
[`docs/antigravity-integration.md`](docs/antigravity-integration.md).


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

`skills/` ships 8 Chinese Agent Skills under the unified `aipane-*` namespace. Except for `aipane-sessions` (which wraps the local `aipane-sessions` CLI), the other 7 workflow skills have no dependency on the zsh/tmux/Ghostty workstation and can be installed standalone:

```bash
# Install all skills via the skills CLI
npx skills add Async23/aipane

# Or install a single standalone skill
npx skills add Async23/aipane --skill aipane-cold-critique
```

See [skills/README.md](skills/README.md) for the complete catalog, per-skill dependency matrix, manual copy/symlink instructions, and standalone test commands.

## Project Structure

```text
.
├── init.zsh                 # zsh entrypoint
├── aipane.zsh               # compatibility entrypoint
├── lib/core.zsh
├── lib/agent_activity.py    # shared Agent Activity policy + evidence adapters
├── lib/agent_notifications.py # shared notification adaptation + delivery policy
├── lib/recovery_plan.py     # immutable restart plan contract
├── cmd/                     # ai/pane and kill* commands
├── bin/
│   ├── aipane-cleanup
│   ├── aipane-doctor
│   ├── aipane-activity
│   ├── aipane-claude-activity
│   ├── ai-restart
│   ├── ai-restore
│   ├── aipane-restore-executor
│   ├── rod-cleanup
│   ├── tmux-rename-window-popup
│   ├── tmux-colour-palette
│   ├── tmux-window-jump
│   └── tmux-window-wrap     # optional status-bar renderer
├── conf/                    # optional; not sourced by init.zsh
│   ├── ghostty-tmux.conf
│   ├── tmux-workstation.conf
│   └── tmux-window-wrap.conf
├── integrations/            # AI Tool Agent Activity Adapters
│   ├── antigravity/
│   ├── claude/
│   ├── codex/
│   ├── dsh/
│   ├── grok/
│   ├── kimi/
│   └── pi/
├── skills/                  # aipane-* Agent Skills (see skills/README.md)
├── docs/
│   ├── agent-notifications.md
│   ├── cheatsheet.md
│   ├── ghostty-tmux-workstation.md
│   └── tmux-window-wrap.md
└── tests/
    ├── ai-contracts.zsh
    ├── ai-p-launches-pi.zsh
    ├── aipane-cleanup-modes.sh
    ├── aipane-cleanup-contracts.sh
    ├── init-reload.zsh
    ├── test_ai_restart.py
    ├── test_aipane_doctor.py
    ├── test_agent_activity.py
    ├── test_agent_activity_integrations.py
    ├── test_agent_notification_sounds.py
    ├── test_agent_notifications.py
    ├── test_kimi_notify.py
    ├── test_recovery_plan.py
    ├── test_restore_executor.py
    ├── test_session_restore.py
    ├── test_tmux_window_jump.py
    ├── test_tmux_window_wrap.py
    └── test_workstation_fragments.py
```

## Verification

```bash
zsh -n init.zsh aipane.zsh cmd/*.zsh lib/*.zsh tests/*.zsh
sh -n bin/aipane-cleanup bin/aipane-claude-activity bin/rod-cleanup bin/tmux-colour-palette bin/tmux-rename-window-popup bin/tmux-window-jump tests/*.sh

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

# optional workstation / window-wrap
python3 tests/test_ai_restart.py
python3 tests/test_aipane_doctor.py
python3 tests/test_agent_activity.py
python3 tests/test_agent_activity_integrations.py
python3 tests/test_codex_tmux_launch.py
python3 tests/test_agent_notification_sounds.py
python3 tests/test_agent_notifications.py
python3 tests/test_kimi_notify.py
python3 tests/test_recovery_plan.py
python3 tests/test_session_restore.py
python3 tests/test_restore_executor.py
node --experimental-strip-types --test tests/pi-session-binding.test.mjs
python3 tests/test_tmux_window_jump.py
python3 tests/test_workstation_fragments.py
python3 tests/test_tmux_window_wrap.py
python3 tests/test_skills_cold_critique.py
```

## License

MIT
