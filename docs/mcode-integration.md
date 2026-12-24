# MiniMax Code (`mcode`)

`ai m` launches the official `@minimax-ai/code` CLI (`mcode`); `ai mx` combines
MiniMax Code and Codex. `AIPANE_MCODE_LAUNCH_CMD` overrides the default `mcode`
command. Single-tool arguments are passed through, for example
`ai m --model minimax/MiniMax-M4`.

Interactive TUI runs do not accept a `--permission` CLI flag (`--permission` applies
only to `mcode exec`) and default to `permissionMode: auto`. For unattended parity
with the other 7 `ai` launchers, set top-level `permissionMode: bypassPermissions` in
`~/.minimax/config.yaml` (or run `/permission full` in the TUI): this keeps built-in
`rm -rf /`/`~` and `mavis-trash` safety guards plus `ask_user` prompts intact, and
`aip-cold-critique`'s `mcode exec --permission smart` overrides it cleanly per
invocation. Avoid `permissionMode: off`, which is incompatible with the TUI status bar
and `/permission` picker in `mcode` 0.8.4.

`mcode --session <id>` requires an already-existing session, so `aipane` does
not pre-allocate launch-time session IDs for `m`. Manual resume (`ai -r m`
or the optional `air m` alias) runs `mcode --session` to open the
native interactive session browser, and exact recovery (`ai-restore`) runs
`mcode --session <id>` (`^mvs_[0-9a-f]{32}$`).

## Pre-launch model picker

Run `./install.sh` in the checkout. To enable the picker, put this in the shell
configuration before sourcing `init.zsh` and start a new shell.

```zsh
export AIPANE_MCODE_LAUNCH_CMD="$HOME/.local/bin/aipane-mcode-launch"
```

Sign in to MiniMax Code before starting a session, including sessions on custom
providers. With PyYAML 6 available to `python3`, `ai m` reads both `provider` and
`custom_provider` from `~/.minimax/config.yaml`. Search by name, full model ID,
provider or billing label. A choice such as `custom_provider:local/org/example`
passes through as a single `--model` value. The picker remembers its last choice
until the native default changes. `AIPANE_MCODE_DEFAULT_MODEL` can pin a preferred
row. Neither action changes the native account or `defaultModel`.

Press `Ctrl+R` to reload the local catalog and billing labels while keeping
the current search. Press `Ctrl+T` to see available effort levels. A search
such as `qwen xh` also opens this view and finds models that declare `xhigh`.
The preview shows the configured effort, context options, output limit,
input types and global compaction threshold when available. Search for
`image` to find models that declare image input. Press `Esc` to clear the
query, return to the main list, then cancel. The text menu accepts a number,
a search phrase or `r` to refresh.

Both views launch the highlighted model with `--model` alone. Effort search
filters the list. Interactive `mcode` 0.9.2 takes `--effort` only in its
`exec` subcommand. To change effort after launch, use the native `/model`
menu, which can persist a new default. The launcher leaves `config.yaml`
and global compaction settings untouched. See the
[comparison of all three launch menus](model-inventory.md#启动菜单能力对照).

Explicit arguments, `ai -r m`, selections from `ai all` and non-interactive
calls bypass the picker.

For local gateway routes shared with Claude Code and Pi, follow the
[model inventory guide](model-inventory.md). Those routes use environment
variables supplied by the launcher. A direct `mcode` invocation inherits only
the variables already in your shell.

## Install

Link the local `mcode` hook and focus entrypoints into `~/.local/bin`:

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin
ln -sf "$AIPANE_ROOT/bin/aipane-mcode-activity" ~/.local/bin/aipane-mcode-activity
ln -sf "$AIPANE_ROOT/bin/aipane-mcode-notify" ~/.local/bin/aipane-mcode-notify
ln -sf "$AIPANE_ROOT/bin/aipane-mcode-focus" ~/.local/bin/aipane-mcode-focus
```

Install the hook configuration at `~/.minimax/hooks.json` (respecting
`MINIMAX_DATA_DIR`) by copying or merging
[`integrations/mcode/hooks.json`](../integrations/mcode/hooks.json):

```bash
mkdir -p ~/.minimax
cp "$AIPANE_ROOT/integrations/mcode/hooks.json" ~/.minimax/hooks.json
```

Two `mcode` hook constraints apply to `~/.minimax/hooks.json`:

1. Top-level `"enabled": true` is mandatory; without it, `mcode` silently skips
   all hooks.
2. `realpath(hooks.json)` must stay inside `~/.minimax/`, so `~/.minimax/hooks.json`
   **must be a regular file** rather than a symlink into an external checkout.
   Point its command entries at `~/.local/bin/aipane-mcode-*` (which symlink to
   this repo).

`mcode` hot-reloads `~/.minimax/hooks.json` automatically. Run `aipane-doctor`
to verify the regular-file check, symlinks, notifier bundle, and notification
deduplication setting.

## Activity, sessions, and process identity

`mcode` overwrites `process.title = "minimax-code"`, erasing CLI arguments from
`ps`, while tmux `#{pane_current_command}` typically reports `node` (or
`minimax-code`/`mcode`). `aipane`'s live process detectors, `tmux-window-wrap`,
`aipane-cleanup`, and recovery checks match `mcode`, `minimax-code`, and
`/@minimax-ai/code` without misclassifying plain `node` processes.

`mcode` strips `TMUX`, `TMUX_PANE`, `AIPANE_*`, and `TERM_PROGRAM` from hook
subprocesses, spawns them detached (`tty=??`), and sends `SIGKILL` to
`-child.pid` immediately after hook exit. `lib/mcode_hook.py` resolves
`(pane_id, tmux_socket)` synchronously by walking the ancestor `PPID` chain to
the enclosing `minimax-code` process's TTY and matching it against
`tmux list-panes`.

`bin/aipane-mcode-activity` translates lifecycle hooks into `aipane-activity`
updates and binds `(pane_id, "m", session_id, cwd)` on `SessionStart` (or first
observed `session_id`):

| No. | Hook event | Activity / binding behavior |
| ---: | --- | --- |
| 1 | `SessionStart` | Mark `idle` and bind active `session_id` and `cwd` |
| 2 | `UserPromptSubmit`, `PostToolUse`, general `PreToolUse` | Mark `busy` |
| 3 | `PermissionRequest`, `PreToolUse` (`matcher: "ask_user"`) | Mark `waiting` (`?` badge) |
| 4 | `Stop` | Mark `idle` |
| 5 | `SessionEnd` | Clear pane activity projection |

Events carrying `agent_id` belong to subagents and are ignored so they do not
overwrite root activity or session bindings. When hooks have not fired yet or
state is stale, `lib/agent_activity.py` also reads `mcode`'s native
`#{pane_title}` (`<Status> | <Title> | MCode`) as reconciliation fallback
evidence.

## Storage and session recovery

Data root resolution follows `MINIMAX_DATA_DIR || MAVIS_DATA_DIR || ~/.minimax`.
MiniMax Code uses dual persistence:

- **SQLite metadata**: `<root>/v2/sqlite/runtime-state.sqlite` (WAL mode,
  opened read-only via `file:...?mode=ro`). `local_runtime_sessions` supplies
  `session_id` (`^mvs_[0-9a-f]{32}$`), `workspace_dir`, `project_workspace_dir`,
  `title`, `status`, `archived`, `visibility`, `session_kind`,
  `parent_session_id`, and `history_relative_dir`.
- **Dated JSONL transcripts**:
  `<root>/v2/sessions/<history_relative_dir>/messages.jsonl` (with sibling
  `manifest.json`, which omits `workspace_dir` and `title`).

User entries in `messages.jsonl` include injected PTC and `<system-reminder>`
preambles; `aipane-sessions` slices clean prompt text using UTF-16
`canonicalTextRange` offsets (falling back to `<system-reminder>` stripping or
SQLite `local_runtime_message_rows`), ignores `role: "custom"` internal
reminders, and flags `session_kind` in `("task", "peek")` or non-empty
`parent_session_id` rows as subagents.

For live panes, `lib/live_sessions.py` prefers hook-recorded activity/binding
records and falls back to non-archived conversation rows in
`local_runtime_sessions` matching the pane `cwd` (preferring a title match
against `#{pane_title}`'s middle segment). `ai-restore` verifies session
durability in `runtime-state.sqlite` (`archived = 0`, with `v2/sessions/`
fallback) before generating `mcode --session <id>`.

## Notifications and click-to-focus

`bin/aipane-mcode-notify` delivers macOS notifications through the dedicated
`UNUserNotificationCenter` bundle `~/Applications/MCode Notifier.app`
(Bundle ID `com.alfheim.mcode-notifier.v2`, executable `Contents/MacOS/mcode-notifier`),
built from shared `native/agent-notifier.m` and `native/icons/mcode.svg`.

| No. | Trigger | Notification |
| ---: | --- | --- |
| 1 | `Stop` | Turn completed; random completion sound (`MCODE_NOTIFY_SOUND` override) |
| 2 | `PermissionRequest` | Approval requested (` · 需要批准`), system default sound |
| 3 | `PreToolUse` (`matcher: "ask_user"`) | User question (` · 等待回答`), system default sound |

Subagent events (`agent_id` present) are ignored. To survive `mcode`'s post-exit
`kill(-child.pid, SIGKILL)` process-group reap without blocking hooks,
`bin/aipane-mcode-notify` resolves `(pane_id, tmux_socket)` synchronously first,
then spawns a detached worker (`start_new_session=True`, new PGID) carrying the
resolved tmux context. The worker executes `Contents/MacOS/mcode-notifier`
directly (never `open --args`) and wires click-to-focus through
`bin/aipane-mcode-focus` (`lib/agent_focus.py`, logging to
`$AIPANE_STATE_DIR/mcode/focus.jsonl`). Atomic deduplication claims live in
`$AIPANE_STATE_DIR/mcode/notifications/`.

Build, authorize, and test the notifier bundle:

```bash
bin/build-mcode-notifier --output '/path/to/.stage.noindex/MCode Notifier.app'
# After installing to ~/Applications/MCode Notifier.app:
"$HOME/Applications/MCode Notifier.app/Contents/MacOS/mcode-notifier" -authorize
"$HOME/Applications/MCode Notifier.app/Contents/MacOS/mcode-notifier" -status
~/.local/bin/aipane-mcode-notify --test-notification
```

If `-status` reports `denied`, enable MCode Notifier in **System Settings → Notifications**.
The test command exits with a nonzero status when delivery fails. On success,
look for a banner titled `MCode 通知验收 · 等待回答` (prefixed with the tmux
coordinates when available). Check its icon and click it to verify the return
to the originating pane.

Preview notification formatting without writing state or sending banners:

```bash
printf '%s\n' '{"hook_event_name":"Stop","session_id":"mvs_0123456789abcdef0123456789abcdef","last_assistant_message":"Preview only"}' |
  MCODE_NOTIFY_DRY_RUN=1 ~/.local/bin/aipane-mcode-notify
```

### Avoiding duplicate Ghostty notifications

MiniMax Code enables built-in TUI OSC 9 notifications by default
(`tui.notifications.when: unfocused`, `method: auto`). When using
`aipane-mcode-notify`, disable the built-in TUI emitter in
`~/.minimax/config.yaml` so Ghostty does not display duplicate banners:

```yaml
tui:
  notifications:
    when: never
```

## Skills and cold critique

- **Native skills discovery**: `mcode` enables external skills
  (`skills.external.enabled: true`, `allowDirectorySymlinksOutsideRoot: true`) by
  default and discovers `~/.agents/skills/` natively without an extra symlink
  directory.
- **Cold critique backend**: `skills/aip-cold-critique` supports `mcode`
  (aliases `minimax`, `minimax-code`) as its 8th CLI backend via
  `mcode exec --permission smart --output-format json --input -` (empty temp
  working directory in `critique` mode; `--cwd` in `scout` mode), probing
  `defaultModel`, `defaultModelThinking.effort`, and provider model lists from
  `config.yaml` with Python stdlib only (never reading API keys).

## Verification

```bash
python3 -m unittest discover -s tests -p 'test_model_*.py'
python3 -m unittest tests.test_mcode_notify tests.test_agent_activity tests.test_agent_sessions tests.test_live_sessions -v
python3 -m unittest discover -s skills/aip-cold-critique/tests -p 'test_*.py' -v
./tests/ai-contracts.zsh
./tests/init-reload.zsh
aipane-sessions list --agent mcode --limit 5
aipane-doctor
```
