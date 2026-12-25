# tmux-window-wrap

Optional multi-line tmux status window list (up to 3 rows).

## Window selection

Cached rows resolve the selected window against tmux's current `window_id` at
each client redraw. A window switch therefore updates the highlight, activity
palette, and agent count style together, without waiting for the Python renderer.
Rows that finish rendering out of order cannot restore an old selection or
highlight two different windows. The active-window cache fingerprint still
updates the layout when a selected window must be brought into the three-row
visible area.

The first status row starts one lightweight launcher only when its layout
inputs differ from the last committed render. The key includes window order,
names, activity, client sizes, chrome widths, palettes, and cache generation;
animation frames do not change it. This guard also prevents `refresh-client -S`
from restarting the layout job on every frame, since that command forces `#()`
jobs even when their command text has not changed.

The launcher assigns a session-local request number and schedules
`render --store-rows` through `run-shell -b`. tmux cancels a running `#()` job when
its expanded command changes; keeping Python outside that job lets rendering
finish during held `Option+Shift+</>` movement. The launcher captures the key,
window IDs, and indexes in its tmux command queue before starting Python, so
Python startup does not collapse successive moves into the same later position.
If windows were created or closed meanwhile, the renderer uses the complete
current list.

The render shell stages its arguments with `set --`. A final nested tmux
format expansion checks the deadline again before emitting the `exec`. If tmux
hits its format-expansion deadline, the shell exits after staging the partial
arguments. The renderer does not start, the cached rows remain visible, and
the uncommitted layout key allows the next redraw to retry. This adds no
processes or tmux queries and keeps the captured window order and request
number intact.

The renderer imports the shared activity projection names without loading the
activity evidence detectors. Window records and attached client widths are
read in one tmux command queue; detached sessions still use the supplied width,
and attached sessions use their narrowest client. Both launcher shells use
`exec` to avoid retaining an extra shell process. These changes reduce the
per-movement startup cost without introducing a resident renderer or changing
the layout and request-ordering rules.

Each render builds all rows from one snapshot and publishes them with the
status height in one tmux command queue. Only a request newer than the last
published request can commit, so a slow earlier job cannot restore an old
order or height. The captured layout key is published in the same commit, so a
failed render remains eligible for retry. It uses a hidden session environment
variable. The existing request counters remain intact across configuration
reloads; they advance only when the layout needs rendering, not on animation
frames.
Reordering a window across a row boundary keeps the previous complete layout
visible until its replacement is ready. Independent row jobs could briefly omit
or duplicate a label by mixing old and new layouts.

Both `render --store-rows` and the single-row `render --line N --store-option`
mode store live selection expressions. Plain `render --line N` output retains
the snapshot's selection for standalone callers. Cached rows are written through
`source-file -` on standard input so large animated window lists do not exceed
tmux's command argument size limit.

## Agent count annotations

Window labels show the number of open agent panes as subscript digits when
there are at least two agents. Both busy and idle agents count; shells, file
managers, and browser helpers do not:

```text
1:shell        # no agents; the count stays hidden
2:work         # one agent; the count also stays hidden
3₂:pair         # two agents, even if other panes contain shells or file managers
4₁₂:agents     # twelve agents; multi-digit totals stay exact
```

Each pane contributes at most one agent, so wrappers and nested helper
processes do not inflate the count. Supported command identities are shared
with `pane-agent-status`, including Codex, Claude Code, dsh-TUI, Kimi, Pi, Grok,
Gemini, Antigravity CLI (`agy`), and MiniMax Code (`mcode` / `minimax-code`).
Browser helpers are excluded here.

The animator reuses the activity probe's `list-panes` snapshot and shared
numeric-`tdev` process table to refresh presence whenever the pane set, pane
PID, or foreground command changes, with a five-second fallback poll. It
projects the owning pane PID and current command into `@tmux-window-wrap-agent`
and invalidates cached rows when presence changes.
The renderer only reads this projection; zooming does not hide other panes,
and an old projection is ignored after the owning PID or command changes.

The annotation follows the window index, inherits its style, and participates
in width and wrapping calculations. Busy activity cells remain flush with the
combined index: `▓▓▓2₄:grid` means four open agents, three of which are busy.

The public default is `subscript`. Existing `pane-count` option names remain
the annotation's styling interface. Set the option before sourcing
`conf/tmux-window-wrap.conf` to select a compatibility style or disable the
annotation:

```tmux
set -g @tmux-window-wrap-pane-count-style 'plain'  # 2[4]:grid
set -g @tmux-window-wrap-pane-count-style 'off'    # 2:grid
```

Accepted values are `subscript`, `plain`, and `off`.

### Annotation appearance

The count can use its own tmux text style. Set these personal options before
sourcing `conf/tmux-window-wrap.conf`:

```tmux
set -g @tmux-window-wrap-pane-count-light-style 'fg=#096f8c,nobold,noitalics,nounderscore'
set -g @tmux-window-wrap-pane-count-dark-style 'fg=#4cd8f0,nobold,noitalics,nounderscore'
set -g @tmux-window-wrap-pane-count-active-style 'fg=#103b49,nobold,noitalics,nounderscore'
```

This example uses upright cyan subscripts without a separate background. The
active style gives the count a darker foreground on the selected window's blue
background. An empty active style uses the current light/dark count style;
all three options default to empty, preserving the window's original style.
The renderer resolves the terminal's reported `client_theme` when tmux redraws
each client's status. Light/dark theme hooks refresh the status immediately;
cached rows retain theme and style references instead of freezing one colour.
Theme changes therefore work even if the animation driver has stopped, and
clients sharing a session can use different themes. An unreported client theme
falls back to `@tmux-window-wrap-color-scheme`. Count styling does not add
columns, and the window's text style is restored after the count.

## Agent activity indicators

In the workstation, a gold `*` beside a pane number marks a running turn.
A rose `?` means the agent needs your answer or approval. Idle panes have no
activity badge. The blue pane number indicates keyboard focus.

The session picker displays `? Needs input` and `* Running`. Across sessions,
it lists waiting panes first, then running panes, then the remaining live
sessions. Within each group it prefers the current window.

In the status window list, any window containing at least one live (`!pane_dead`)
pane whose `@tmux-window-wrap-activity` and `@tmux-window-wrap-waiting` both
match `#{pane_current_command}` highlights its tab pill in red without changing
column width or wrapping. An active waiting window uses a solid red tab
(`bg=red`, `fg=colour231`, bold, keeping trailing padding inside the pill to
match active blue tabs); an inactive waiting window uses a theme-aware soft red
pill (`bg=colour52`/`fg=colour224` on dark themes, `bg=colour224`/`fg=colour88`
on light themes, resolved per client when `--client-theme` is active) while
keeping outer spacing outside the pill so adjacent waiting tabs stay visually
separated. On waiting tabs, agent-count annotations and the sync indicator (`▶`)
skip custom count styles and red-arrow overrides so they inherit the waiting
foreground and weight. All `▓` cells on waiting tabs sit immediately after
`#[range=window|idx]` and outside the red pill on the default statusline
background (matching active blue brand tabs and preserving
`@aipane-status-slot-fresh` click/drag hit targets) in native pane order with
unchanged global phase distribution. Each pane's `▓` reflects its own state:
waiting panes use built-in 13-level raised-floor 17° OKLCH red ramps (calibrated
for `bg=default` themes `#FAF4ED` light / `#1F1F28` dark so trough and paused
frames stay legible and cleanly separated from brand tones; no extra tmux
options), while running sibling panes in the same window keep their per-brand
OKLab ramps in `brand` mode (neutral `n` uses the inactive monochrome ramp) or
`@tmux-window-wrap-activity-{light,dark}-inactive` in `mono` mode. Both
`@tmux-window-wrap-layout-key` and `@tmux-window-wrap-render-job` include the
per-pane waiting vector (`w#{P:...}`), and attached-pane waiting transitions
wake the status cache during activity reconciliation so mixed-pane and
multi-waiting changes update immediately.

## Pane identity indicators

Beside the activity badge, each live agent pane shows a compact pure-ASCII
identity chip (`<ai-key>/<model-short>`, e.g. `a/neon`, `c/qwen4`, `c/k3`,
`g/4.7`, `x/astra`, `d/flash`, `k/k3.1`, `m/m4`) before `#{pane_title}` without
background pills or square brackets. When the active model is not yet confirmed,
only the harness key (`a`/`c`/`x`/`g`/`d`/`p`/`k`/`m`) is shown. Identity
persists while an agent is idle and hides automatically as soon as the pane
exits to a shell or dies (guarded by `@aipane-ident-owner ==
#{pane_current_command}`). Full harness name, model display name, raw model ID,
and reasoning `effort` appear in the `⌘⌥P` (`prefix+Q`) session picker columns
and preview pane, and are searchable directly in the filter box.

Each live pane also projects a single-character brand tone code in
`@aipane-ident-tone` derived from its active model family (`lib/agent_tones.py`):
`c` (Claude), `g` (Grok), `x` (OpenAI), `k` (Kimi), `a` (Gemini), `d` (DeepSeek),
`q` (Qwen), `m` (MiniMax), or `n` (neutral, including `glm-*`, `mimo-*`, and
unknown models). When a model is not yet confirmed, single-brand CLIs fall back
to their native brand (`a`/`x`/`g`/`k`/`m`/`d`), while multi-model routers
(`claude`, `pi`) stay neutral (`n`) so tabs do not flash a wrong colour on
startup. In the pane top bar, `@aipane-pane-ident` retains its plain-text value
while the workstation border colours the chip text with the active theme's peak
brand foreground colour (bold when focused or busy/waiting, regular weight when
idle in the background, leaving borders, titles, badges, and pick modes
untouched; `n` stays uncoloured). Controlled via `@aipane-pane-ident-color`
(`auto` default, which disables chip tinting when
`@tmux-window-wrap-activity-color-mode` is `mono`, plus `on` and `off`).

The existing activity probe projects waiting only on changes. It reads
Antigravity's approval flag and matched `ask_question` hook IDs, Claude's
foreground session registry, Codex's unanswered Plan-mode calls, dsh's
live root-session approvals and questions, and MiniMax Code's `PermissionRequest`,
`PreToolUse(ask_user)`, and `#{pane_title}` waiting states. Codex async questions keep the
running badge. Other integrations show `*` for a running turn. A waiting
turn still counts as busy in the window list and restart checks.

Each busy agent pane adds one fixed dark-shade cell before the window index:

```text
18:theme       # no busy agent pane
▓18:theme      # one busy agent pane
▓▓18:theme     # two busy agent panes
▓▓▓18:theme    # three busy agent panes
```

The glyph never changes; only its foreground colour moves through thirteen
perceptual contrast levels. The 24-frame level sequence is
`0 1 ... 11 12 11 ... 2 1`. Every busy pane in the session participates in
one global phase distribution, including panes in different windows. Two
indicators use phases `0/12`, three use `0/8/16`, and four use `0/6/12/18`.
Therefore two running panes start at the widest contrast and follow
`0/12 → 1/11 → ... → 11/1 → 12/0 → 11/1 → ... → 1/11`.
This keeps multiple agent panes distinguishable without synchronizing their
breathing animation.
The animator advances exactly one adjacent level per rendered frame. If a tmux
or theme probe is briefly slow, the current frame lasts slightly longer rather
than skipping levels to catch up, which avoids visible jumps.

AI Tool integrations report state through the canonical
`aipane-activity report busy|idle` command. The older
`tmux-window-wrap activity busy|idle` command remains a compatibility Adapter
to the same module. A report stores the pane's current command in
`@tmux-window-wrap-activity`; a marker is honored only while that command still
owns the pane, so a marker left by an abnormal exit is ignored.
The safety source is a versioned JSON record in
`@tmux-window-wrap-activity-record`. It binds the report to the tmux pane,
server, TTY, and exact Agent process; Codex records also carry the root session,
turn, transcript, and per-pane `CODEX_HOME`, while Kimi records carry the exact
session and per-process `KIMI_CODE_HOME`. The older scalar options remain
display/compatibility projections and are written only after the record.
Every call also records the current command in
`@tmux-window-wrap-activity-reporter`. This lets destructive maintenance tools
distinguish a reported `idle` state from an older Agent process whose state is
unknown; the reporter option does not affect statusline rendering.
Busy reports also store their wall-clock time in
`@tmux-window-wrap-activity-updated-at`. The timestamp prevents an older idle
record from clearing a newly submitted turn.

### Agent Activity Interface

Agent Activity is turn-level: `busy` starts when the user submits a prompt and
ends when the AI Tool completes or fails the turn. New AI Tool integrations
should report this state explicitly through `aipane-activity report
busy|idle`. Hooks and plugins inherit `TMUX_PANE`, so no pane id needs to
appear in model messages.

`lib/agent_activity.py` is the protocol-owning module. Its narrow interface is:

- `report`: accept a lifecycle event and update the pane projection;
- `inspect`: resolve `busy`, `idle`, or `unknown` without writing;
- `reconcile`: require stable authoritative evidence, revalidate under the
  per-pane lock, and repair a stale projection;
- `clear`: explicitly remove projection state after an authorized replacement.

The tmux Adapter only reads and writes projection fields. Identity checks,
timestamps, compare-before-write, rollback, and the two-observation repair rule
stay local to the Agent Activity module. A missing or conflicting read resolves
to `unknown`; repair errors are explicit and never turn `busy` into `idle`.
The status renderer still reads only the cached scalar marker at 10 FPS by default.
Evidence files and databases are inspected only by the lower-frequency probe.

Claude Code agent-team teammates do not receive a user-submitted prompt, even
when each teammate owns a separate tmux pane. The Claude Adapter therefore
marks a teammate busy from `SessionStart(agent_type=...)`, refreshes busy at
`PreToolUse` for later delegated turns, and clears it at `TeammateIdle`.
`SessionStart(source=compact)` is ignored because compaction happens inside an
already-running turn. This preserves one activity cell per actually busy
teammate pane without reading terminal titles.

The Claude Adapter ignores desktop entrypoints (`claude-desktop` and
`claude-desktop-*`). A desktop app launched from a terminal can inherit
`TMUX_PANE`, but its sessions and subagents do not own that pane. Forwarding
their lifecycle hooks would change the launching Agent's activity, including
marking an already-completed Codex turn busy again.

Claude CLI hooks report with `--owner claude`. Agent Activity checks this owner
against the pane's current command under the pane lock, accepting both `claude`
and its native numeric version name. A Claude CLI invoked by Codex or another
Agent inherits `TMUX_PANE`, but its startup, work, and completion events cannot
change the parent pane's record or indicator. An unqualified report remains
available to integrations that manage their own ownership checks.

### Codex launcher and activity

The default Codex launcher includes `-c check_for_update_on_startup=false`.
Besides suppressing the startup update prompt, this explicit CLI config
override makes Codex 0.164 use its embedded app-server. Each pane then owns
the process that executes its lifecycle hooks and supplies `TMUX_PANE`.
Without a CLI config override, Codex may reuse a shared app-server daemon;
that daemon runs hooks with its own inherited tmux environment. After a tmux
restart, it can report to a nonexistent old pane and leave new Codex panes
without activity markers. Even a surviving daemon pane is not the current
TUI's pane, so restarting the shared daemon alone does not fix the binding.

Keep the override in `AIPANE_CODEX_LAUNCH_CMD` customizations. Setting the same
value only in Codex's config file does not prevent daemon reuse. Existing
daemon-backed TUI sessions need to exit after their turns finish and release
the daemon's session writer before resuming through the corrected launcher;
reloading tmux cannot move them. A daemon that retains an idle session can
release it through `thread/archive` followed by `thread/unarchive`, preserving
the session ID and history. The
local-only integration test `tests/test_codex_tmux_launch.py` starts a shared
server with a stale pane, exercises the actual default launcher, and blocks
the prompt in a hook before any model request.

Codex also reports `busy` from `PreToolUse`. This is a deliberate fallback for
`/goal`: goal work can start as an internal `thread_goal_updated -> task_started`
sequence without an ordinary user-message event, so `UserPromptSubmit` does not
cover that entry path.

Codex is a deliberate exception to the usual `Stop -> idle` mapping. A Codex
`Stop` hook may add feedback and make the same turn continue, so reporting idle
there would hide an Agent that is still working. Its existing `notify` wrapper
reports idle only when `agent-turn-complete` matches the record's exact root
session and turn; a late completion from an older turn cannot clear newer work.
`SessionEnd` remains the cleanup fallback. `SessionStart` is restricted to
`startup|resume|clear`, because Codex
also emits it after an in-turn context compaction. The activity command ignores
both an inherited `Stop` idle report and a `SessionStart(source=compact)` idle
report, so already-running Codex processes that loaded older hook configuration
do not regress before their next restart. The notify wrapper resolves each
completing Codex thread through its rollout metadata: subagent completions keep
the parent pane busy and bind the root thread id, while a root completion stays
busy when its goal is still active.

Codex can terminate a failed turn before its legacy notifier runs (for example,
a remote-compaction stream failure). Once per activity probe—not in the animation
render path—the shared resolver checks the exact turn in Codex's read-only
thread-history projection. It uses that projection only when its byte offset has
caught up with the canonical rollout; otherwise it reads a bounded rollout tail.
`completed`, `failed`, and `interrupted` are terminal, while a newer
`inProgress` turn or active goal remains busy. A repair is materialized only
after two identical observations and an identity/revision recheck under the
pane lock. Missing, malformed, locked, mismatched, or unfamiliar evidence is
`unknown` and never clears a busy marker.

`ai-restart` calls the same resolver before showing its plan and again after
confirmation. Resolution is read-only, so `--dry-run` does not repair tmux
options; `unknown` continues to require interactive acknowledgement or
`--force`. This also protects detached panes that have no attached statusline
animator.

Terminal titles are presentation owned by each AI Tool and are not activity
inputs. Versioned hook fragments and plugin source live under
`integrations/`; user-owned Agent configuration only registers those Adapters.

Claude Code also maintains a live session record under
`${CLAUDE_CONFIG_DIR:-~/.claude}/sessions/` with its exact tmux target and
`busy` / `idle` status. The animation probe reconciles a matching Claude
marker against that record. This is a narrow fallback for hard failure paths
such as a context-limit rejection that can return Claude to its prompt without
delivering the expected completion hook. A live record must match the pane's
tmux target, TTY, and Claude version, and its idle timestamp must be at least as
new as the busy marker; stale records therefore cannot clear a later turn.
Native Claude process identity accepts `claude` from `ps` and its numeric
version from tmux (for example, `2.1.301`) as the same command. Reports still
bind to the exact PID and process start time, so the resolver can validate
both ordinary hook transitions and the live-session fallback.

Grok skips both `Stop` and `StopFailure` when a turn is interrupted, refused,
or stopped by its turn limit. The animation probe therefore reconciles a
marked Grok pane with `${GROK_HOME:-~/.grok}/active_sessions.json` and the
session's authoritative `updates.jsonl` stream. The live process, TTY, session
id, and Grok command must agree, and only a `turn_completed` timestamp at least
as new as the busy marker clears it. A previous turn's completion therefore
cannot clear a newly submitted turn. Process identity accepts `grok` and its
versioned executable names as the same AI Tool: macOS can report `grok` in
`ps` while tmux reports `grok-1.0.30-mac`. Structured Grok reports are repaired
after two matching observations and a locked identity recheck; both the record
and its display marker become idle together. Other AI Tools remain
hook/plugin-driven.

### Kimi Code hooks

Kimi Code can drive the pane-local marker through lifecycle hooks in
`~/.kimi-code/config.toml`. Merge
[`integrations/kimi/hooks.toml`](../integrations/kimi/hooks.toml) into that
file. The fragment uses `TurnStarted`, available since Kimi Code 0.32.0, so
slash skills, plugin commands, goal continuations, and other non-user turn
origins are covered. `UserPromptSubmit` is not a complete activity boundary
because Kimi only emits it for turns whose origin is `user`. The turn stays
busy while Kimi waits for permission; permission events do not create a
tool-specific interpretation of Agent Activity.

The helper uses `TMUX_PANE`, which Kimi inherits from tmux. Run `/reload` in an
idle Kimi session or start a new Kimi process after changing the hook
configuration. Outside tmux, the helper is a silent no-op.

Kimi Code 0.39.1 launches global hooks with the session's startup cwd, and its
strict global hook configuration does not accept a per-hook `cwd` override. If
that directory is renamed or removed during a turn, Kimi can persist a
successful `turn.ended` event but fail to spawn the `Stop` hook, leaving the
earlier busy marker behind. For turns whose `TurnStarted` report succeeded, the
animation probe has a narrow fallback: it resolves that report's exact session
through
`${KIMI_CODE_HOME:-~/.kimi-code}/session_index.jsonl`, then requires
`state.json` and the main agent's `wire.jsonl` to agree on a terminal turn newer
than both the report and marker. A later `turn.prompt`, a different/dead Kimi
process, an index deletion, a path outside the Kimi sessions root, or malformed
evidence fails safe and leaves the pane busy. As with Codex, the repair is
written only after two identical probe observations and a locked identity
recheck.

### MiniMax Code hooks

MiniMax Code (`mcode`) drives pane activity and session binding through
`~/.minimax/hooks.json` (template at
[`integrations/mcode/hooks.json`](../integrations/mcode/hooks.json)), which must
set `"enabled": true` and remain a regular file inside `~/.minimax/`. Because
`mcode` strips `TMUX` and `TMUX_PANE` from hook subprocesses,
`bin/aipane-mcode-activity` resolves the enclosing pane synchronously through
ancestor `PPID` → TTY → `tmux list-panes` (`lib/mcode_hook.py`). Subagent hooks
(`agent_id` present) are ignored, and `lib/agent_activity.py` also accepts
`mcode`'s native `#{pane_title}` (`<Status> | <Title> | MCode`) as fallback
reconciliation evidence; see [MiniMax Code integration](mcode-integration.md).

### dsh / dsh-TUI plugin

The native [dsh Adapter](../integrations/dsh/aipane-activity.mjs) reports the
Agent driver's `running` / `idle` transitions. These boundaries cover normal
completion, rejected prompts, failures and cancellation; tool calls, retries
and permission waits remain busy. The pane stays busy while any of the host's
Agents is running, including background subagents and other open sessions.
Creating or finishing another idle session does not clear a running Agent.

Register the plugins once at each installed TUI and Web host profile level;
see [dsh integrations](dsh-integration.md#register-the-profiles). The activity
plugin uses only Node built-ins and the injected `agents` service. Keep its
source in aipane so dsh package upgrades do not replace it.

A profile with `patchReload: live` loads the added entry without restarting
the session. The Adapter reads the existing Agent registry on activation, so
a turn already running is reported immediately. A profile with
`patchReload: startup` needs a restart. For source upgrades on a live host,
use the versioned module URL described in the integration guide.

The host inherits `TMUX_PANE` and calls `~/.local/bin/aipane-activity`.
Reports run asynchronously in order and failed reports retry. An independent
private heartbeat records the host's aggregate state. The animation probe can
repair a missed busy or idle report after two stable observations, with process,
pane and plugin-instance checks under the write lock. Missing or stale
evidence remains unknown. Unloading the current plugin drains its final idle
report; an older instance cannot clear its replacement's state. Outside tmux
the Adapter does nothing; a failed helper does not interrupt dsh. Check the
current pane with `aipane-activity inspect --json`.

While an identity-verified, fresh dsh runtime owns the pane, reports without
that native runtime reference cannot replace its aggregate state. This includes
startup and completion hooks from a tool-launched CLI such as `pi -p`, which
inherits `TMUX_PANE`. Once the dsh process exits, a replacement CLI can claim
the pane normally.

### Pi extension

Pi can report its lifecycle through the installable
[`@async23/pi-tmux-window-wrap`](https://github.com/Async23/pi-packages/tree/main/packages/tmux-window-wrap)
package:

```bash
pi install npm:@async23/pi-tmux-window-wrap
```

Restart Pi after installation, or run `/reload` in an idle session. The
extension marks the pane busy on `agent_start` and clears it on
`agent_settled`, after retries, compaction, and queued follow-ups have
finished. It also clears stale state on session startup and shutdown.

To pulse the current window indicator for 1.2 seconds:

```text
/tmux-window-wrap-test
```

Outside tmux, or when `~/.local/bin/tmux-window-wrap` is unavailable, the
extension is a silent no-op.

For any window with an activity indicator, the normal left padding is omitted
so the indicator begins flush with the preceding window label and index. The
first indicator replaces that omitted padding; additional indicators add one
column each.

Agent Activity depends on each AI Tool's lifecycle hooks or plugin Adapter. The
indicator width is included in wrapping calculations, and a
lightweight driver advances the hidden global environment variable
`TMUX_WINDOW_WRAP_ANIMATION_TICK` every approximately
`100ms` (`10 FPS` by default) while an attached session has a busy agent pane
and a regular client has focus. One full loop takes approximately `2.4s`.
Each frame updates that variable and issues `refresh-client -S` only for
focused, non-suspended terminal clients in one tmux command queue. Control-mode
clients do not keep animation running. Updating a user option with
`set-option` requests a full client redraw in tmux 3.7b; hidden environment
state avoids that redraw and is not exported to child programs.
Window layout stays cached, so each frame is expanded by tmux without
rerunning the Python layout renderer. The cached 24-frame colour lookup uses a
balanced format tree, keeping per-frame expansion depth logarithmic without
changing the frame sequence. The driver advances exactly one palette level per
rendered frame; a slow background probe stretches that frame instead of
skipping a level, which keeps the breathing transition continuous. Only the
current light or dark palette is cached;
a system appearance change updates the cache key and reruns the renderer once.
The fragment does not lower tmux's global `status-interval`.

Activity reconciliation runs once per second, whether busy or idle. Lifecycle
reports still update busy/idle markers and refresh every client immediately;
the probe provides fallback repair and controls animation. When every terminal
client loses focus, frame updates pause within one probe interval, while busy
markers and repair continue. Focus returning resumes the animation within one
probe interval. tmux initializes clients as focused, so terminals without focus
reporting retain animation. Enable `focus-events on` for terminals that support
focus reports; the workstation fragment already does this. Unfocused windows
show a static busy indicator and still receive real activity/layout changes.

`render --animation-variable NAME` selects the tmux format variable used by
cached rows. The older `--animation-option` spelling and JSON
`animation_option` field remain accepted for standalone callers using their
own user options. The public configuration uses the hidden environment
variable.

The running animator reloads when its `bin/tmux-window-wrap` entry point
changes. The next agent scan uses the updated detection rules. Reload
`conf/tmux-window-wrap.conf` once to enable this on an older running animator,
and whenever an upgrade changes the tmux fragment itself.

The animator writes JSON Lines to
`~/.local/state/aipane/tmux-window-wrap-animate.log`, including when launched
without an explicit log argument. `--log-file PATH` and the compatible
`--error-log PATH` select another file. Existing plain-text crash entries can
remain at the beginning of a log until it rotates.

The animator can start before the first tmux session. If that session appears
between an empty pane read and the session check, it retries the activity
snapshot once before treating the read as a fatal error.

Each entry includes a timestamp with timezone, severity, PID, owner token,
tmux socket selector, FPS, and execution stage. Events cover startup, busy/idle
and theme changes, animation pause/resume, ownership handoff, and shutdown with
reason and uptime. Every minute, a heartbeat records the current busy state,
whether frames are animating, and the frame; individual
frames are not logged. tmux failures record the stage, return code, and stderr
without dumping command arguments or pane contents. Activity probe errors are
logged even when the animator can continue; identical errors are repeated at
most once per minute, and recovery is recorded. Unexpected exceptions include
a traceback. Logged failures retain a clean process exit so tmux does not
replace the active pane with its background job error view.

`SIGTERM`, `SIGINT`, and `SIGHUP` produce signal and shutdown entries. A forced
`SIGKILL`, OS crash, or power loss cannot produce a final entry; the last
heartbeat and PID provide the last known state. The logger does not restart a
stopped animator. To restart it and inspect recent events:

```bash
tmux run-shell -b '$HOME/.local/bin/tmux-window-wrap animate --fps 10'
tail -n 20 ~/.local/state/aipane/tmux-window-wrap-animate.log
```

The log rotates before exceeding 1 MiB and retains three backups (`.1` through
`.3`). A sibling `.lock` file serializes writes and rotation during process
handoff. Files are reopened per event, so an outgoing process cannot keep
writing to an obsolete backup. If file creation, writing, or rotation fails,
the diagnostic and event fall back to stderr without stopping the animation.

Four thirteen-colour palettes cover active/inactive windows in light/dark
terminal themes, and brand tones add per-pane colour coding on top:

```tmux
# Brand tone mode: 'brand' (default) colours each busy ▓ by model family;
# 'mono' restores the monochrome palettes below.
set -g @tmux-window-wrap-activity-color-mode 'brand'
# Pane top-bar chip tinting: 'auto' (follows activity mode), 'on', or 'off'.
set -g @aipane-pane-ident-color 'auto'

# Override any of the 8 brand peak anchors (6-digit hex, light / dark):
# codes: c (claude), g (grok), x (openai), k (kimi),
#        a (gemini), d (deepseek), q (qwen), m (minimax)
set -g @aipane-tone-light-c '9E561B'
set -g @aipane-tone-dark-c 'E89A60'
set -g @aipane-tone-light-g '846B12'
set -g @aipane-tone-dark-g 'DFC163'
set -g @aipane-tone-light-x '2D7743'
set -g @aipane-tone-dark-x '7AC986'
set -g @aipane-tone-light-k '0E777A'
set -g @aipane-tone-dark-k '59CCC8'
set -g @aipane-tone-light-a '1A6BA8'
set -g @aipane-tone-dark-a '65B4F0'
set -g @aipane-tone-light-d '4B59A8'
set -g @aipane-tone-dark-d '8E9BF0'
set -g @aipane-tone-light-q '7450A8'
set -g @aipane-tone-dark-q 'B995F0'
set -g @aipane-tone-light-m '99488C'
set -g @aipane-tone-dark-m 'DE8BCE'

# Monochrome fallback palettes (also used for neutral 'n' busy panes in brand mode):
set -g @tmux-window-wrap-activity-light-inactive 'RRGGBB,...'
set -g @tmux-window-wrap-activity-light-active 'RRGGBB,...'
set -g @tmux-window-wrap-activity-dark-inactive 'RRGGBB,...'
set -g @tmux-window-wrap-activity-dark-active 'RRGGBB,...'
```

In `brand` mode (the public default), each running busy pane's `▓` cell uses a
13-step OKLab breathing ramp derived from its brand anchor toward the theme
background (`#FAF4ED` light / `#1F1F28` dark, calibrated for `status-style`
`bg=default`), while neutral (`n`) or unconfirmed busy panes use
`@tmux-window-wrap-activity-{light,dark}-inactive`. Global phase distribution
across all busy panes stays unchanged so colour identifies the brand or waiting
state and phase separates individual panes without adding columns. On any
selected non-waiting window with busy panes in `brand` mode, and on any waiting
window (active or inactive, `brand` or `mono`) with busy panes, `▓` cells sit
right after `#[range=window|idx]` and before the `bg=blue` / `bg=red` / soft-red
pill on the default statusline background so hues stay uncontaminated (while
remaining clickable and keeping `@aipane-status-slot-fresh` intact); selected
windows with no busy panes keep their leading space inside the pill. Waiting
windows keep window-level red tab alert precedence (`bg=red` / soft red pill),
while each waiting pane's `▓` uses the built-in 17° OKLCH red ramp and running
sibling panes in the same window keep their brand (or `mono` inactive) ramps.
Invalid hex overrides in `@aipane-tone-*` fall back safely to the built-in brand
anchors. Idle panes emit `0` in the layout key, so model or tone changes on idle
panes do not spawn statusline renders.

Set personal palettes or tone overrides before sourcing
`conf/tmux-window-wrap.conf` (or update them at runtime). The public fragment
supplies defaults via `set -goq`. Its `render --client-theme` mode resolves both
indicator palettes and count styles per client at redraw time. On macOS the
animation driver checks the system appearance every five seconds and updates
`@tmux-window-wrap-color-scheme` as a fallback for terminals that do not report
a theme. A reported terminal theme always takes precedence, including when the
terminal uses a theme different from the OS. Without terminal theme reports,
automatic switching still requires the animation driver. After each indicator,
the renderer restores the normal window-name foreground colour.

## Agent process detection

`tmux-window-wrap pane-agent-status --pane %N` reports whether a pane's live
process subtree contains an AI Tool. It prints exactly one of `agent`, `none`,
or `unknown`. Detection follows the actual processes owned by that pane, so a
waiting/idle AI Tool remains `agent`, while a stale activity marker or window
name does not create a match. Native aipane tool commands and their common
runtime/package-runner wrappers are recognized.

`conf/tmux-workstation.conf` uses this command for `prefix x` and the window
tab's right-click **Kill** action. Both share the same window-close check:
known non-Agent panes close immediately, while any Agent pane asks for
confirmation in a centered tmux popup. The right-click action checks every pane
in the clicked window; `prefix x` only enters this check for the last pane.
Process or tmux lookup failures return `unknown`, which also requires
confirmation so detector failure cannot silently destroy a window.

## Files

| Path | Role |
|------|------|
| `bin/aipane-doctor` | read-only installation and integration wiring audit |
| `bin/aipane-activity` | canonical Agent Activity CLI |
| `bin/tmux-window-wrap` | status renderer, animator, pane Agent detector, and compatibility Adapter |
| `lib/agent_activity.py` | Agent Activity interface, protocol, tmux Adapter, and private evidence readers |
| `lib/agent_tones.py` | pure-stdlib brand tone classifier, anchor parser, and OKLab 13-step ramp generator |
| `conf/tmux-window-wrap.conf` | Public fragment: `status-format` + lifecycle hooks |
| `tests/test_agent_activity.py` | Interface and evidence behavior tests |
| `tests/test_agent_tones.py` | Brand tone classification and OKLab color-math tests |
| `tests/test_aipane_doctor.py` | installation audit behavior tests |
| `tests/test_tmux_window_wrap.py` | Unit + live tmux tests |
| `tests/test_dsh_activity.mjs` | dsh lifecycle aggregation and report ordering |
| `tests/test_dsh_activity_tmux.py` | dsh Adapter through the real Activity CLI and tmux |

## Install

`AIPANE_ROOT` is wherever you cloned this repo (default install path: `~/.aipane`).

```bash
AIPANE_ROOT="${AIPANE_ROOT:-$HOME/.aipane}"
mkdir -p ~/.local/bin
ln -sf "$AIPANE_ROOT/bin/aipane-doctor" ~/.local/bin/aipane-doctor
ln -sf "$AIPANE_ROOT/bin/aipane-activity" ~/.local/bin/aipane-activity
ln -sf "$AIPANE_ROOT/bin/tmux-window-wrap" ~/.local/bin/tmux-window-wrap
```

Run `aipane-doctor` after installation or after pulling executable/interface
changes. It validates the active checkout and hook entrypoints without writing.

In personal `~/.tmux.conf` (do not inline the fragment):

```tmux
source-file ~/.aipane/conf/tmux-window-wrap.conf
```

Not loaded by `init.zsh`. Symlink the binary; do not copy the script body into `~/.local/bin`.

## Ownership (for humans and agents)

**Canonical source is this repo.** Machine wiring:

1. Symlink binaries → `~/.local/bin/aipane-doctor`,
   `~/.local/bin/aipane-activity`, and `~/.local/bin/tmux-window-wrap`
2. Personal `~/.tmux.conf` only `source-file`s the conf — no inlined `status-format` / wrap hooks

Do **not** commit a full personal `~/.tmux.conf` (prefix, theme, TPM, keybinds).

`conf/tmux-window-wrap.conf` must stay public: no `set -g prefix`, no `@plugin` / tpm.

### When a change belongs here

If the edit touches wrap render/plan/invalidate, `TMUX_WINDOW_WRAP_*` keys, wrap `status-format`, hooks, or tests → update **`bin/` + `conf/` + `tests/` here**.

Personal-only (prefix, splits, colors, plugins, non-wrap status text) → only `~/.tmux.conf`.

### After changes

```bash
python3 tests/test_aipane_doctor.py
python3 tests/test_agent_activity.py
python3 tests/test_tmux_window_wrap.py
node --test tests/test_dsh_activity.mjs
python3 tests/test_dsh_activity_tmux.py
```

Personal `synchronize-panes` bindings should also run:

```tmux
run-shell -b "$HOME/.local/bin/tmux-window-wrap invalidate"
```
