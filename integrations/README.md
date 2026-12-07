# Agent Activity integrations

`aipane-activity report busy|idle` is the canonical Agent Activity Interface.
`tmux-window-wrap activity busy|idle` remains a compatibility Adapter. Each
AI Tool integration in this directory is an Adapter from that tool's lifecycle
events to this Interface.

Agent Activity is turn-level: a submitted turn is `busy` until it completes,
fails, is interrupted, or its session ends. The command inherits `TMUX_PANE`
from the AI Tool process, so hook configuration does not need a pane id.

Claude Code activity is translated by `bin/aipane-claude-activity`. Regular
turns start at `UserPromptSubmit`; agent-team teammates instead start with a
`SessionStart` payload containing `agent_type`, and reused teammates may first
become observable at `PreToolUse`. `TeammateIdle` clears their pane when the
delegated turn finishes. An in-turn `SessionStart(source=compact)` preserves
the existing marker.

The Claude Code fragment also registers desktop notification hooks. Install
the notification entrypoint as described in
[Agent Notifications](../docs/agent-notifications.md#claude-code).

If a hard Claude failure returns to the prompt without delivering its terminal
hook, the Agent Activity module reconciles the marker with Claude Code's live
session registry. The registry target, process, version, status, and status
timestamp must all agree, so this fallback does not infer activity from
terminal titles or process CPU usage.

Grok does not emit `Stop` or `StopFailure` for interrupted, refused, or
turn-limit outcomes. Its Adapter still reports ordinary hook transitions, and
the Agent Activity module reconciles a missing terminal transition from Grok's
active session registry and authoritative `turn_completed` update. The live
process, TTY, session id, command, and timestamp must agree before a marker is
cleared; an older completion cannot override a newer prompt.

Codex completion is handled by `bin/aipane-codex-notify`, not its `Stop` hook.
Another Codex `Stop` hook can ask the current turn to continue, so `Stop` is not
a reliable completion boundary. `UserPromptSubmit` starts normal turns;
`PreToolUse` is a fallback for internal `/goal` turns that do not pass through a
normal user-message event. Both hooks persist Codex's exact root session, turn,
transcript, and `CODEX_HOME` in the pane's versioned activity record. The notify
wrapper forwards its original `turn-id`; only a completion matching that exact
root turn may clear the report. Subagent completions inherit the same
`TMUX_PANE`, but they neither clear the parent's busy state nor replace its root
binding. A root completion clears activity only when no active goal will
continue the work. `SessionStart` only clears on `startup|resume|clear`; the
`compact` source occurs inside an already-running turn and must preserve busy.

If Codex exits a failed turn before legacy notify runs, the shared Agent
Activity resolver reconciles the record against the caught-up read-only thread
history, falling back to the canonical rollout tail when that projection lags.
Terminal evidence must be newer than the busy report, the Agent/pane identity
must still match, and two stable status probes are required before the display
projection is repaired. Any missing or inconsistent evidence remains
`unknown`; it is never guessed idle.

Kimi Code starts activity from `TurnStarted`, available since Kimi Code 0.32.0.
`UserPromptSubmit` only covers turns whose origin is `user`; slash skills,
plugin commands, goal continuations, and other non-user origins bypass it even
though the Agent is running. Terminal lifecycle events clear the marker.

MiniMax Code (`mcode`) loads user hooks from `~/.minimax/hooks.json` (template:
[`mcode/hooks.json`](mcode/hooks.json)). The file must include top-level
`"enabled": true` and stay a regular file inside `~/.minimax/` (do not symlink
it to an external repo). Because `mcode` strips `TMUX`/`TMUX_PANE` from hook
subprocesses and reaps `-child.pid` after hook exit, `bin/aipane-mcode-activity`
and `bin/aipane-mcode-notify` resolve `(pane_id, tmux_socket)` synchronously via
ancestor `PPID` → TTY → `tmux list-panes` (`lib/mcode_hook.py`), and desktop
delivery runs in a `start_new_session=True` worker. Set
`tui.notifications.when: never` in `~/.minimax/config.yaml` to avoid duplicate
Ghostty OSC 9 notifications; see [MiniMax Code integration](../docs/mcode-integration.md).

The JSON and TOML files are mergeable configuration fragments; do not replace
an existing user configuration wholesale.
After updating registrations, run `aipane-doctor` to verify that their local
entrypoints resolve to the active aipane checkout.

Pi's Agent Activity remains owned by the separately versioned
`@async23/pi-tmux-window-wrap` package. `pi/aipane-bind.ts` has a different job:
Pi can replace its active session during `/new`, `/resume`, or `/fork` without
changing the process argv, so this Adapter records the new session id on every
`session_start` event. Symlink it into Pi's global extension directory and use
`/reload` to activate it in an existing Pi process.

| AI Tool | Integration source | User-owned registration point |
|---|---|---|
| Claude Code | `claude/hooks.json` | `~/.claude/settings.json` |
| Codex | `codex/hooks.json` | `~/.codex/hooks.json` |
| dsh / dsh-TUI | [`dsh/cordis.patch.yml`](dsh/cordis.patch.yml) | [activity, notifications, session binding, and Web setup](../docs/dsh-integration.md) |
| Grok | `grok/hooks.json` | `~/.grok/hooks/*.json` |
| Kimi Code | `kimi/hooks.toml` | `~/.kimi-code/config.toml` |
| Pi | `pi/aipane-bind.ts` | `~/.pi/agent/extensions/` |
| Antigravity CLI | [`antigravity/`](../docs/antigravity-integration.md) | `~/.gemini/config/hooks.json` and CLI `statusLine` |
| MiniMax Code (`mcode`) | [`mcode/hooks.json`](mcode/hooks.json) ([guide](../docs/mcode-integration.md)) | `~/.minimax/hooks.json` (regular file with `"enabled": true`) |

Pi uses `@async23/pi-tmux-window-wrap` separately for Agent Activity.
