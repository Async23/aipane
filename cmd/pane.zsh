#!/usr/bin/env zsh
# Command: ai

_aipane_pane_help() {
  cat <<EOH
Usage:
  ai [--new|-n] [--layout|-l <layout>] <tools_string> [tool_args...]
  ai [--new|-n] [--layout|-l <layout>] all [--days <N>] [--full] [--refresh] [--include-hidden]
  ai [--new|-n] -r <tool> [session-id]

Tools:
  c  Claude Code   (${AIPANE_CLAUDE_LAUNCH_CMD})
  x  Codex         (${AIPANE_CODEX_LAUNCH_CMD})
  d  dsh-TUI       (${AIPANE_DSH_LAUNCH_CMD})
  g  Grok          (${AIPANE_GROK_LAUNCH_CMD})
  p  Pi             (${AIPANE_PI_LAUNCH_CMD})
  k  Kimi Code     (${AIPANE_KIMI_LAUNCH_CMD})
  a  Antigravity   (${AIPANE_AGY_LAUNCH_CMD})
  m  MiniMax Code  (${AIPANE_MCODE_LAUNCH_CMD})

Notes:
  Single-tool calls run in the current pane unless --new or --layout is used.
  Tool arguments are supported only for single-tool calls.
  Use -- before tool arguments that look like ai options.
  Use -r before the tool key to resume a session. Omit the ID to pick one.
  Use 'ai all' to pick recently used (or exact) agent + model combos and launch them in panes.

Examples:
  ai cxdg
  ai all
  ai --new all
  ai cxp
  ai cxp --layout main-right
  ai -l columns cxp
  ai x resume 019e680c-d2bd-71a2-9a9a-8cf78a2d8da1
  ai --new x resume 019e680c-d2bd-71a2-9a9a-8cf78a2d8da1
  ai -r x
  ai -r x 019e680c-d2bd-71a2-9a9a-8cf78a2d8da1
  ai --new -r g
  ai x -- --help
  ai --new cxdg
  ai cc
  ai p
  ai g
  ai k
EOH
}

_aipane_resume_help() {
  cat <<'EOH'
Usage:
  ai [--new|-n] -r <tool> [session-id]

Tools:  x Codex  c Claude Code  d dsh-TUI  g Grok
        p Pi  k Kimi Code  a Antigravity  m MiniMax Code

Omit the ID to choose a session. Supply an ID to resume it directly.
--new opens the resumed session in a new tmux window.
EOH
}

# Resume flag for each tool: the single source of truth shared with
# bin/aipane-resume. Usage: _aipane_resume_option <tool> <id_count>
_aipane_resume_option() {
  case "$1" in
    x) REPLY=resume ;;
    c|d|g) REPLY=--resume ;;
    p)
      REPLY=--resume
      (( $2 > 0 )) && REPLY=--session
      ;;
    k|m) REPLY=--session ;;
    a) REPLY=--conversation ;;
    *) return 1 ;;
  esac
  return 0
}

# Validate, pick a session when needed, then launch through ai's raw
# passthrough. Usage: _aipane_resume_launch <label> <new_window> <tool> [id]
# Returns 2 for bad arguments, the picker's status (1 or 130) when no session
# was chosen, and the launch status otherwise. Nothing is launched and no tmux
# window is created before validation and selection succeed.
_aipane_resume_launch() {
  local label="$1" new_window="$2" tool="$3" option selected
  shift 3

  if [[ "$tool" != [xcdgpkam] ]]; then
    print -u2 -r -- "${label}: unknown tool '${tool}' (valid: c/x/d/g/p/k/a/m)"
    return 2
  fi
  if (( $# > 1 )); then
    print -u2 -r -- "${label}: expected at most one session ID"
    return 2
  fi
  if (( $# )) && [[ -z "${1//[[:space:]]/}" || "$1" == -* || "$1" == *[[:cntrl:]]* ]]; then
    print -u2 -r -- "${label}: expected a session ID"
    return 2
  fi

  _aipane_resume_option "$tool" "$#" || return 2
  option="$REPLY"

  # Antigravity also checks explicit IDs before --new can create a window.
  if [[ "$tool" == a || ( "$tool" == [dg] && $# == 0 ) ]]; then
    selected="$(AIPANE_RESUME_CMD="$label" command python3 "$AIPANE_ROOT/lib/resume_picker.py" "$tool" "$@")" || return $?
    set -- "$selected"
  fi

  if (( new_window )); then
    ai --new "$tool" -- "$option" "$@"
  else
    ai "$tool" -- "$option" "$@"
  fi
}

# Only recognize resume before the tool key. In `ai g -r ID`, -r belongs to Grok.
# Values of --layout/-l are skipped so `ai -l rows x` stays a normal launch.
_aipane_resume_requested() {
  while (( $# > 0 )); do
    case "$1" in
      --) return 1 ;;
      --layout|-l) shift ;;
      -r) return 0 ;;
      -*) ;;
      *) return 1 ;;
    esac
    (( $# > 0 )) && shift
  done
  return 1
}

# Strict parser for `ai [--new|-n] -r [--new|-n] <tool> [session-id]`.
# Every rejection exits 2 with stdout left empty.
_aipane_resume_cli() {
  local new_window=0 seen_cmd=0 have_tool=0 tool=""
  local -a rest

  while (( $# > 0 )); do
    if (( have_tool )); then
      rest+=("$1")
    else
      case "$1" in
        --new|-n)
          new_window=1
          ;;
        --help|-h)
          _aipane_resume_help
          return 0
          ;;
        --layout|-l|--layout=*)
          print -u2 "ai: --layout cannot be combined with resume"
          _aipane_resume_help >&2
          return 2
          ;;
        -r)
          if (( seen_cmd )); then
            print -u2 "ai: specify resume only once"
            _aipane_resume_help >&2
            return 2
          fi
          seen_cmd=1
          ;;
        -*)
          print -u2 -r -- "ai: unknown flag '$1' for resume"
          _aipane_resume_help >&2
          return 2
          ;;
        *)
          tool="$1"
          have_tool=1
          ;;
      esac
    fi
    shift
  done

  if (( ! have_tool )); then
    print -u2 "ai: resume requires a tool"
    _aipane_resume_help >&2
    return 2
  fi
  if [[ "$tool" != [xcdgpkam] ]]; then
    print -u2 -r -- "ai: unknown resume tool '${tool}' (valid: c/x/d/g/p/k/a/m)"
    _aipane_resume_help >&2
    return 2
  fi
  if (( ${#rest[@]} > 1 )); then
    print -u2 "ai: resume accepts at most one session ID"
    _aipane_resume_help >&2
    return 2
  fi

  _aipane_resume_launch ai "$new_window" "$tool" "${rest[@]}"
}

_aipane_all_help() {
  cat <<'EOH'
Usage:
  ai [--new|-n] [--layout|-l <layout>] all [--days <N>] [--full] [--refresh] [--include-hidden]

Single-screen, history-first launcher across all installed AI CLIs (c/x/d/g/p/k/a/m):
  - Opens with recently used (agent, route, model) combos ranked by local history
    (plus one default entry for any installed agent with no recent sessions).
  - Tab / Shift+Tab multi-selects (Space filters); Enter launches directly.
  - Ctrl+G toggles 1 most-used combo per installed agent for instant launch.
  - Ctrl+T switches between recent and full catalog (preserving selections & query).
  - Ctrl+O manually enters an unlisted `<tool>[:route] <model_id>` combo.
  - Ctrl+R refreshes catalogs and rescans history; Esc clears/returns/cancels.

Options:
  -n, --new              Open in a new tmux window (or detached session outside tmux)
  -l, --layout <layout>  auto, main-left, main-right, columns, rows, or N,M,...
      --days <N>         History lookback window in days (default: 30)
      --full             Start directly in the full exact-catalog view
      --refresh          Refresh remote/CLI model catalogs and rescan history
      --include-hidden   Include hidden or disabled models from local caches/configs
  -h, --help             Show this help message
EOH
}

# Recognize `all` only before the positional tools string (skipping -l/--layout and --days values).
_aipane_all_requested() {
  while (( $# > 0 )); do
    case "$1" in
      --) return 1 ;;
      --layout|-l|--days) shift ;;
      all) return 0 ;;
      -*) ;;
      *) return 1 ;;
    esac
    (( $# > 0 )) && shift
  done
  return 1
}

_aipane_max_panes_for_area() {
  local w="$1" h="$2" cw="${3:-0}" ch="${4:-0}" layout="${5:-}"
  local min_w="$AIPANE_MIN_PANE_WIDTH" min_h="$AIPANE_MIN_PANE_HEIGHT"
  local max_c=$(( (w + 1) / (min_w + 1) ))
  local max_r=$(( (h + 1) / (min_h + 1) ))
  local best=1 n cols rows
  local -a parts

  if (( w <= 0 || h <= 0 )); then
    REPLY=0
    return 0
  fi

  case "$layout" in
    main-left|left|main-right|right)
      if _aipane_grid_fits "$w" "$h" 2 2; then
        REPLY=3
        return 0
      fi
      REPLY=-1
      return 1
      ;;
    columns|cols|col)
      if (( h < min_h || max_c < 1 )); then
        REPLY=1
      else
        REPLY="$max_c"
      fi
      return 0
      ;;
    rows|row)
      if (( w < min_w || max_r < 1 )); then
        REPLY=1
      else
        REPLY="$max_r"
      fi
      return 0
      ;;
  esac

  if [[ "$layout" == *","* ]]; then
    local sum=0 max_v=0 v
    parts=("${(@s:,:)layout}")
    for v in "${parts[@]}"; do
      (( sum += v ))
      (( v > max_v )) && max_v="$v"
    done
    if (( sum == 1 )) || _aipane_grid_fits "$w" "$h" "${#parts[@]}" "$max_v"; then
      REPLY="$sum"
      return 0
    fi
    REPLY=-1
    return 1
  fi

  if (( max_c < 1 || max_r < 1 )); then
    REPLY=1
    return 0
  fi

  local cap=$(( max_c * max_r ))
  for (( n = 2; n <= cap; n++ )); do
    if _aipane_grid_for_pane "$n" "$w" "$h" "$cw" "$ch"; then
      parts=("${(s: :)REPLY}")
      cols="${parts[1]}"
      rows="${parts[2]}"
      if _aipane_grid_fits "$w" "$h" "$cols" "$rows"; then
        best="$n"
      fi
    fi
  done
  REPLY="$best"
  return 0
}

_aipane_validate_layout_syntax() {
  local layout="$1"
  local -a parts
  local v sum=0
  case "$layout" in
    ""|auto|main-left|left|main-right|right|columns|cols|col|rows|row)
      return 0
      ;;
  esac
  if [[ "$layout" == *","* ]]; then
    parts=("${(@s:,:)layout}")
    for v in "${parts[@]}"; do
      if [[ "$v" != <-> ]] || (( v <= 0 )); then
        print -u2 "ai: invalid layout '${layout}' (use positive column counts, e.g. 1,2)"
        return 2
      fi
      (( sum += v ))
    done
    return 0
  fi
  print -u2 "ai: unknown layout '${layout}' (valid: auto/main-left/main-right/columns/rows or custom like 1,2)"
  return 2
}

_aipane_all_cli() {
  local new_window=0 seen_cmd=0 do_refresh=0 include_hidden=0 open_full=0
  local layout_spec="" days_spec=""

  while (( $# > 0 )); do
    case "$1" in
      --new|-n)
        new_window=1
        ;;
      --refresh)
        do_refresh=1
        ;;
      --include-hidden)
        include_hidden=1
        ;;
      --full)
        open_full=1
        ;;
      --days=*)
        days_spec="${1#*=}"
        ;;
      --days)
        shift
        if (( $# == 0 )); then
          print -u2 "ai: --days requires a positive integer"
          _aipane_all_help >&2
          return 2
        fi
        days_spec="$1"
        ;;
      --help|-h)
        _aipane_all_help
        return 0
        ;;
      --layout=*)
        if [[ -n "$layout_spec" ]]; then
          print -u2 "ai: expected one layout"
          return 2
        fi
        layout_spec="${1#*=}"
        ;;
      --layout|-l)
        if [[ -n "$layout_spec" ]]; then
          print -u2 "ai: expected one layout"
          return 2
        fi
        shift
        if (( $# == 0 )); then
          print -u2 "ai: --layout requires a value"
          _aipane_all_help >&2
          return 2
        fi
        layout_spec="$1"
        ;;
      all)
        if (( seen_cmd )); then
          print -u2 "ai: specify 'all' only once"
          _aipane_all_help >&2
          return 2
        fi
        seen_cmd=1
        ;;
      -*)
        print -u2 -r -- "ai: unknown flag '$1' for all"
        _aipane_all_help >&2
        return 2
        ;;
      *)
        print -u2 -r -- "ai: unexpected argument '$1' for all"
        _aipane_all_help >&2
        return 2
        ;;
    esac
    shift
  done

  _aipane_validate_layout_syntax "$layout_spec" || return 2
  if [[ -n "$days_spec" ]] && { [[ "$days_spec" != <-> ]] || (( days_spec < 1 )); }; then
    print -u2 -r -- "ai: --days requires a positive integer (got '$days_spec')"
    return 2
  fi

  if [[ ! -t 0 || ! -t 1 || ! -t 2 ]]; then
    print -u2 "ai all: requires an interactive terminal (TTY)"
    return 2
  fi

  local max_panes=0
  if [[ -n "${TMUX:-}" ]]; then
    local info w=0 h=0 cw=0 ch=0 border_pos="off"
    local -a info_parts target_opt=()
    if (( new_window )); then
      if info="$(tmux display-message -p '#{window_width} #{window_height} #{window_cell_width} #{window_cell_height} #{pane-border-status}' 2>/dev/null)"; then
        info_parts=("${(s: :)info}")
        w="${info_parts[1]:-0}"
        h="${info_parts[2]:-0}"
        cw="${info_parts[3]:-0}"
        ch="${info_parts[4]:-0}"
        border_pos="${info_parts[5]:-off}"
        if [[ "$border_pos" == "top" || "$border_pos" == "bottom" ]] && (( h > 1 )); then
          (( h-- ))
        fi
      fi
    else
      [[ -n "${TMUX_PANE:-}" ]] && target_opt=(-t "$TMUX_PANE")
      if info="$(tmux display-message "${target_opt[@]}" -p '#{pane_width} #{pane_height} #{window_cell_width} #{window_cell_height} #{window_zoomed_flag}' 2>/dev/null)"; then
        info_parts=("${(s: :)info}")
        if [[ "${info_parts[5]:-0}" != "1" ]]; then
          w="${info_parts[1]:-0}"
          h="${info_parts[2]:-0}"
          cw="${info_parts[3]:-0}"
          ch="${info_parts[4]:-0}"
        fi
      fi
    fi
    if (( w > 0 && h > 0 )); then
      if ! _aipane_max_panes_for_area "$w" "$h" "$cw" "$ch" "$layout_spec"; then
        if (( new_window )); then
          print -u2 "ai: window (${w}x${h}) is too small for layout '${layout_spec}' (min ${AIPANE_MIN_PANE_WIDTH}x${AIPANE_MIN_PANE_HEIGHT} per pane)"
        else
          print -u2 "ai: current pane (${w}x${h}) is too small for layout '${layout_spec}' (min ${AIPANE_MIN_PANE_WIDTH}x${AIPANE_MIN_PANE_HEIGHT} per pane); use --new to create a new window"
        fi
        return 1
      fi
      max_panes="$REPLY"
    fi
  fi

  local -a py_args=(--max-panes "$max_panes")
  [[ -n "$days_spec" ]] && py_args+=(--days "$days_spec")
  (( open_full )) && py_args+=(--full)
  (( do_refresh )) && py_args+=(--refresh)
  (( include_hidden )) && py_args+=(--include-hidden)

  local selected_raw rc=0
  selected_raw="$(
    command env \
      AIPANE_CLAUDE_LAUNCH_CMD="$AIPANE_CLAUDE_LAUNCH_CMD" \
      AIPANE_CODEX_LAUNCH_CMD="$AIPANE_CODEX_LAUNCH_CMD" \
      AIPANE_DSH_LAUNCH_CMD="$AIPANE_DSH_LAUNCH_CMD" \
      AIPANE_GROK_LAUNCH_CMD="$AIPANE_GROK_LAUNCH_CMD" \
      AIPANE_PI_LAUNCH_CMD="$AIPANE_PI_LAUNCH_CMD" \
      AIPANE_KIMI_LAUNCH_CMD="$AIPANE_KIMI_LAUNCH_CMD" \
      AIPANE_AGY_LAUNCH_CMD="$AIPANE_AGY_LAUNCH_CMD" \
      AIPANE_MCODE_LAUNCH_CMD="$AIPANE_MCODE_LAUNCH_CMD" \
      AIPANE_STATE_DIR="${AIPANE_STATE_DIR:-}" \
      AIPANE_MIN_PANE_WIDTH="$AIPANE_MIN_PANE_WIDTH" \
      AIPANE_MIN_PANE_HEIGHT="$AIPANE_MIN_PANE_HEIGHT" \
      python3 "$AIPANE_ROOT/lib/all_launcher.py" "${py_args[@]}"
  )" || rc=$?
  if (( rc != 0 )); then
    return "$rc"
  fi

  local -a tools=() commands=() sids=() lines=() fields=() item_args=()
  local rec tool
  lines=("${(@f)selected_raw}")
  for rec in "${lines[@]}"; do
    [[ -z "$rec" ]] && continue
    fields=("${(@ps:\x1f:)rec}")
    tool="${fields[1]}"
    if [[ "$tool" != [cxdgpkam] ]]; then
      print -u2 -r -- "ai all: invalid tool '${tool}' returned by picker"
      return 1
    fi
    item_args=("${fields[@]:1}")
    _aipane_prepare_launch "$tool" "${item_args[@]}" || return 1
    # Only profile-based Codex picks need opt-in, per-process gateway credentials.
    # A registry record must never contain the key or a command expanding it.
    if [[ "$tool" == x && "${item_args[1]:-}" == --profile &&
          -f "${AIPANE_MODELS_CONFIG:-$HOME/.config/aipane/models.json}" ]]; then
      local route_launcher="$AIPANE_ROOT/lib/codex_route.py"
      REPLY="python3 ${(q)route_launcher} ${(q)item_args[2]} $REPLY"
    fi
    tools+=("$tool")
    commands+=("$REPLY")
    sids+=("$REPLY_SID")
  done

  local pane_count="${#tools[@]}"
  if (( pane_count == 0 )); then
    return 130
  fi

  if (( pane_count == 1 && new_window == 0 )) && [[ -z "$layout_spec" ]]; then
    _aipane_registry_record "${TMUX_PANE:-}" "${tools[1]}" "${sids[1]}" "${commands[1]}"
    eval "${commands[1]}"
    return $?
  fi

  # Skip the interactive 3-pane layout prompt after the picker;
  # users can still pass -l/--layout explicitly.
  if [[ -z "$layout_spec" ]]; then
    layout_spec="auto"
  fi

  _aipane_ensure_tmux || return 1
  local tmux_mode="$REPLY"
  if [[ "$tmux_mode" == "window" && "$new_window" -eq 0 ]]; then
    tmux_mode="here"
  fi

  typeset -ga _aipane_dispatch_tools=("${tools[@]}")
  typeset -ga _aipane_dispatch_commands=("${commands[@]}")
  typeset -ga _aipane_dispatch_sids=("${sids[@]}")
  _aipane_dispatch_tmux_commands "$tmux_mode" "$layout_spec"
}

_aipane_command_with_args() {
  local base="$1"
  shift
  local -a args

  args=("$@")
  REPLY="$base"
  if (( ${#args[@]} > 0 )); then
    REPLY+=" ${(j: :)${(@q)args}}"
  fi
}

_aipane_agy_command() {
  local dir="${PWD:A}" home_dir="${HOME:A}" option value
  local -a inherited
  local -A explicit_dirs
  local i

  # A positional argument selects a subcommand. Skip values of session options
  # so that, for example, the prompt in `-p models` stays a session argument.
  for (( i = 1; i <= $#; i++ )); do
    option="${argv[i]%%=*}"
    case "$option" in
      -h|--help|--version|[^-]*)
        _aipane_command_with_args "$AIPANE_AGY_LAUNCH_CMD" "$@"
        return
        ;;
      -p|-i|-r|--add-dir|--agent|--aipane-route|--conversation|--resume|--effort|--input-format|--json-schema|\
      --log-file|--mode|--model|--output-format|--print|--print-timeout|--project|\
      --prompt|--prompt-interactive|--route|--settings)
        if [[ "${argv[i]}" == *=* ]]; then
          value="${argv[i]#*=}"
        else
          (( ++i ))
          value="${argv[i]-}"
        fi
        if [[ "$option" == --add-dir && -n "$value" ]]; then
          explicit_dirs[${value:A}]=1
        fi
        ;;
    esac
  done

  while [[ "$dir" != "$home_dir" && "$dir" == "${home_dir%/}/"* ]]; do
    dir="${dir:h}"
    if [[ -d "$dir/.agents/skills" && -z "${explicit_dirs[$dir]-}" ]]; then
      inherited+=(--add-dir "$dir")
    fi
  done
  _aipane_command_with_args "$AIPANE_AGY_LAUNCH_CMD" "${inherited[@]}" "$@"
}

_aipane_tool_command() {
  local tool="$1"
  shift

  case "$tool" in
    c)
      _aipane_command_with_args "$AIPANE_CLAUDE_LAUNCH_CMD" "$@"
      ;;
    x)
      _aipane_command_with_args "$AIPANE_CODEX_LAUNCH_CMD" "$@"
      ;;
    d)
      _aipane_command_with_args "$AIPANE_DSH_LAUNCH_CMD" "$@"
      ;;
    g)
      _aipane_command_with_args "$AIPANE_GROK_LAUNCH_CMD" "$@"
      ;;
    p)
      _aipane_command_with_args "$AIPANE_PI_LAUNCH_CMD" "$@"
      ;;
    k)
      _aipane_command_with_args "$AIPANE_KIMI_LAUNCH_CMD" "$@"
      ;;
    a)
      _aipane_agy_command "$@"
      ;;
    m)
      _aipane_command_with_args "$AIPANE_MCODE_LAUNCH_CMD" "$@"
      ;;
    *)
      print -u2 "ai: internal error: unknown tool '${tool}'"
      return 1
      ;;
  esac
}

_aipane_layout_spec_for_count() {
  local pane_count="$1"
  local layout="$2"
  local pane_w="${3:-0}"
  local pane_h="${4:-0}"
  local cell_w="${5:-0}"
  local cell_h="${6:-0}"
  local -a parts per_col
  local cols rows sum value

  case "$layout" in
    ""|auto)
      _aipane_grid_for_pane "$pane_count" "$pane_w" "$pane_h" "$cell_w" "$cell_h" || return 1
      return 0
      ;;
    main-left|left)
      if (( pane_count != 3 )); then
        print -u2 "ai: layout '${layout}' requires exactly 3 panes"
        return 1
      fi
      REPLY="2 2 1 2"
      return 0
      ;;
    main-right|right)
      if (( pane_count != 3 )); then
        print -u2 "ai: layout '${layout}' requires exactly 3 panes"
        return 1
      fi
      REPLY="2 2 2 1"
      return 0
      ;;
    columns|cols|col)
      cols="$pane_count"
      rows=1
      per_col=()
      for (( value = 1; value <= pane_count; value++ )); do
        per_col+=(1)
      done
      REPLY="$cols $rows ${(j: :)per_col}"
      return 0
      ;;
    rows|row)
      REPLY="1 $pane_count $pane_count"
      return 0
      ;;
  esac

  if [[ "$layout" == *","* ]]; then
    parts=("${(@s:,:)layout}")
    cols="${#parts[@]}"
    rows=0
    sum=0

    for value in "${parts[@]}"; do
      if [[ "$value" != <-> ]] || (( value <= 0 )); then
        print -u2 "ai: invalid layout '${layout}' (use positive column counts, e.g. 1,2)"
        return 1
      fi
      (( sum += value ))
      (( value > rows )) && rows="$value"
    done

    if (( sum != pane_count )); then
      print -u2 "ai: layout '${layout}' has ${sum} panes, expected ${pane_count}"
      return 1
    fi

    REPLY="$cols $rows ${(j: :)parts}"
    return 0
  fi

  print -u2 "ai: unknown layout '${layout}' (valid: auto/main-left/main-right/columns/rows or custom like 1,2)"
  return 1
}

_aipane_select_three_pane_layout() {
  local -a tools
  local choice
  local first second third

  tools=("$@")
  first="${tools[1]}"
  second="${tools[2]}"
  third="${tools[3]}"

  print "Select layout for 3 panes:"
  print
  print "  [1] main-left"
  print "      +-------+-------+"
  print "      |       |   ${second}   |"
  print "      |   ${first}   +-------+"
  print "      |       |   ${third}   |"
  print "      +-------+-------+"
  print
  print "  [2] main-right"
  print "      +-------+-------+"
  print "      |   ${first}   |       |"
  print "      +-------+   ${third}   |"
  print "      |   ${second}   |       |"
  print "      +-------+-------+"
  print
  print "  [3] columns"
  print "      +-------+-------+-------+"
  print "      |   ${first}   |   ${second}   |   ${third}   |"
  print "      +-------+-------+-------+"
  print
  print "  [4] rows"
  print "      +-------+"
  print "      |   ${first}   |"
  print "      +-------+"
  print "      |   ${second}   |"
  print "      +-------+"
  print "      |   ${third}   |"
  print "      +-------+"
  print

  while true; do
    read -r "choice?Choose [1]: " < /dev/tty || return 1
    choice="${choice:-1}"
    case "$choice" in
      1) REPLY="main-left"; print; return 0 ;;
      2) REPLY="main-right"; print; return 0 ;;
      3) REPLY="columns"; print; return 0 ;;
      4) REPLY="rows"; print; return 0 ;;
      *) print "Invalid selection: ${choice}" ;;
    esac
  done
}

_aipane_pane_cleanup_failed_build() {
  local mode="$1" window_id="$2" session_name="$3"
  shift 3
  local pane

  if [[ "$mode" == "window" && -n "$window_id" ]]; then
    tmux kill-window -t "$window_id" >/dev/null 2>&1 || true
  elif [[ "$mode" == "session" && -n "$session_name" ]]; then
    tmux kill-session -t "$session_name" >/dev/null 2>&1 || true
  else
    for pane in "$@"; do
      tmux kill-pane -t "$pane" >/dev/null 2>&1 || true
    done
  fi
}

_aipane_pane_build_and_run_tmux() {
  local mode="$1"
  local pane_count="$2"
  local cols="$3"
  local rows="$4"
  local -a rows_per_col commands col_tops pane_ids created_panes target_opt
  local new_info window_id root_pane expected v
  local c r needed_rows anchor new_pane
  local i
  shift 4

  rows_per_col=("${@:1:$cols}")
  shift "$cols"
  commands=("$@")

  if (( ${#commands[@]} != pane_count )); then
    print -u2 "ai: internal error: expected ${pane_count} commands, got ${#commands[@]}"
    return 1
  fi

  expected=0
  for v in "${rows_per_col[@]}"; do
    (( expected += v ))
  done
  if (( expected != pane_count )); then
    print -u2 "ai: internal error: layout mismatch (expected ${pane_count} panes, got ${expected})"
    return 1
  fi

  if [[ "$mode" == "here" ]]; then
    [[ -n "${TMUX_PANE:-}" ]] && target_opt=(-t "$TMUX_PANE")
    new_info="$(tmux display-message "${target_opt[@]}" -p '#{window_id} #{pane_id}')" || return 1
  elif [[ "$mode" == "window" ]]; then
    new_info="$(tmux new-window -c "$PWD" -P -F '#{window_id} #{pane_id}')" || return 1
  elif [[ "$mode" == "session" ]]; then
    typeset -g _aipane_session="ai-$$"
    new_info="$(tmux new-session -d -s "$_aipane_session" -c "$PWD" -P -F '#{window_id} #{pane_id}')" || return 1
  else
    print -u2 "ai: internal error: unknown tmux mode '${mode}'"
    return 1
  fi

  window_id="${new_info%% *}"
  root_pane="${new_info#* }"

  if (( pane_count == 1 )); then
    pane_ids=("$root_pane")
  else
    local root_dims pane_w pane_h
    root_dims="$(tmux display-message -t "$root_pane" -p '#{pane_width} #{pane_height}')" || {
      _aipane_pane_cleanup_failed_build "$mode" "$window_id" "${_aipane_session:-}"
      return 1
    }
    pane_w="${root_dims%% *}"
    pane_h="${root_dims#* }"

    if ! _aipane_grid_fits "$pane_w" "$pane_h" "$cols" "$rows"; then
      _aipane_pane_cleanup_failed_build "$mode" "$window_id" "${_aipane_session:-}"
      if [[ "$mode" == "here" ]]; then
        print -u2 "ai: current pane (${pane_w}x${pane_h}) is too small for ${cols}x${rows} layout (min ${AIPANE_MIN_PANE_WIDTH}x${AIPANE_MIN_PANE_HEIGHT} per pane); use --new to create a new window"
      else
        print -u2 "ai: window (${pane_w}x${pane_h}) is too small for ${cols}x${rows} layout (min ${AIPANE_MIN_PANE_WIDTH}x${AIPANE_MIN_PANE_HEIGHT} per pane)"
      fi
      return 1
    fi

    # Split columns and rows strictly inside root_pane using exact cell counts
    # so sibling panes in the same window keep their geometry untouched.
    col_tops=("$root_pane")
    local rem_w="$pane_w" rem_cols="$cols" col_w right_w
    for (( c = 2; c <= cols; c++ )); do
      col_w=$(( (rem_w - (rem_cols - 1)) / rem_cols ))
      right_w=$(( rem_w - col_w - 1 ))
      new_pane="$(tmux split-window -h -d -c "$PWD" -l "$right_w" -P -F '#{pane_id}' -t "${col_tops[c-1]}")" || {
        _aipane_pane_cleanup_failed_build "$mode" "$window_id" "${_aipane_session:-}" "${created_panes[@]}"
        return 1
      }
      col_tops+=("$new_pane")
      created_panes+=("$new_pane")
      rem_w="$right_w"
      (( rem_cols-- ))
      sleep 0.05
    done

    pane_ids=()
    local rem_h rem_rows row_h bottom_h
    for (( c = 1; c <= cols; c++ )); do
      needed_rows="${rows_per_col[c]}"
      anchor="${col_tops[c]}"
      pane_ids+=("$anchor")
      if (( needed_rows > 1 )); then
        rem_h="$pane_h"
        rem_rows="$needed_rows"
        for (( r = 2; r <= needed_rows; r++ )); do
          row_h=$(( (rem_h - (rem_rows - 1)) / rem_rows ))
          bottom_h=$(( rem_h - row_h - 1 ))
          new_pane="$(tmux split-window -v -d -c "$PWD" -l "$bottom_h" -P -F '#{pane_id}' -t "$anchor")" || {
            _aipane_pane_cleanup_failed_build "$mode" "$window_id" "${_aipane_session:-}" "${created_panes[@]}"
            return 1
          }
          pane_ids+=("$new_pane")
          created_panes+=("$new_pane")
          anchor="$new_pane"
          rem_h="$bottom_h"
          (( rem_rows-- ))
          sleep 0.05
        done
      fi
    done
  fi

  if (( ${#pane_ids[@]} != pane_count )); then
    _aipane_pane_cleanup_failed_build "$mode" "$window_id" "${_aipane_session:-}" "${created_panes[@]}"
    print -u2 "ai: internal error: expected ${pane_count} panes, found ${#pane_ids[@]}"
    return 1
  fi

  # Expose the resolved pane ids (column-major, aligned with commands[]) so the
  # caller can record pane→session bindings. See lib/session.zsh.
  typeset -ga _aipane_result_panes=("${pane_ids[@]}")

  # Send commands to pane 2..N first, then pane 1 (so focus ends on the first pane).
  for (( i = 2; i <= pane_count; i++ )); do
    tmux send-keys -t "${pane_ids[i]}" "${commands[i]}" Enter || return 1
  done
  tmux send-keys -t "${pane_ids[1]}" "${commands[1]}" Enter || return 1
  tmux select-pane -t "${pane_ids[1]}" || return 1

  (( rows > 0 )) || true # keep rows in the signature for parity with the old backend
}

# Launch pre-prepared commands from _aipane_dispatch_{tools,commands,sids} into tmux.
_aipane_dispatch_tmux_commands() {
  local _tmux_mode="$1"
  local _layout_spec="$2"
  local -a tools=("${_aipane_dispatch_tools[@]}")
  local -a commands=("${_aipane_dispatch_commands[@]}")
  local -a sids=("${_aipane_dispatch_sids[@]}")
  local pane_count="${#tools[@]}"
  local -a rows_per_col grid_spec_parts
  local cols rows i

  local _target_w=0 _target_h=0 _cell_w=0 _cell_h=0 _was_zoomed=0 _zoom_pane=""
  if (( pane_count > 1 )); then
    if [[ "$_tmux_mode" == "here" ]]; then
      local -a _target_opt=()
      [[ -n "${TMUX_PANE:-}" ]] && _target_opt=(-t "$TMUX_PANE")
      local _here_info _zoom_flag
      _here_info="$(tmux display-message "${_target_opt[@]}" -p '#{pane_id} #{window_zoomed_flag} #{pane_width} #{pane_height} #{window_cell_width} #{window_cell_height}')" || return 1
      local -a _here_parts=("${(s: :)_here_info}")
      _zoom_pane="${_here_parts[1]}"
      _zoom_flag="${_here_parts[2]}"
      _target_w="${_here_parts[3]}"
      _target_h="${_here_parts[4]}"
      _cell_w="${_here_parts[5]:-0}"
      _cell_h="${_here_parts[6]:-0}"
      if [[ "$_zoom_flag" == "1" ]]; then
        tmux resize-pane -Z -t "$_zoom_pane" || return 1
        _was_zoomed=1
        _here_info="$(tmux display-message -t "$_zoom_pane" -p '#{pane_width} #{pane_height}')" || {
          tmux resize-pane -Z -t "$_zoom_pane" >/dev/null 2>&1 || true
          return 1
        }
        _target_w="${_here_info%% *}"
        _target_h="${_here_info#* }"
      fi
    elif [[ "$_tmux_mode" == "window" ]]; then
      local _win_info _border_pos
      if _win_info="$(tmux display-message -p '#{window_width} #{window_height} #{window_cell_width} #{window_cell_height} #{pane-border-status}' 2>/dev/null)"; then
        local -a _win_parts=("${(s: :)_win_info}")
        _target_w="${_win_parts[1]:-0}"
        _target_h="${_win_parts[2]:-0}"
        _cell_w="${_win_parts[3]:-0}"
        _cell_h="${_win_parts[4]:-0}"
        _border_pos="${_win_parts[5]:-off}"
        if [[ "$_border_pos" == "top" || "$_border_pos" == "bottom" ]] && (( _target_h > 1 )); then
          (( _target_h-- ))
        fi
      fi
    fi
  fi

  if ! _aipane_layout_spec_for_count "$pane_count" "${_layout_spec:-auto}" "$_target_w" "$_target_h" "$_cell_w" "$_cell_h"; then
    (( _was_zoomed )) && tmux resize-pane -Z -t "$_zoom_pane" >/dev/null 2>&1 || true
    return 1
  fi
  grid_spec_parts=("${(s: :)REPLY}")
  cols="${grid_spec_parts[1]}"
  rows="${grid_spec_parts[2]}"
  rows_per_col=("${grid_spec_parts[@]:2}")

  if [[ "$_tmux_mode" == "here" ]] && (( cols > 1 || rows > 1 )); then
    if ! _aipane_grid_fits "$_target_w" "$_target_h" "$cols" "$rows"; then
      (( _was_zoomed )) && tmux resize-pane -Z -t "$_zoom_pane" >/dev/null 2>&1 || true
      print -u2 "ai: current pane (${_target_w}x${_target_h}) is too small for ${cols}x${rows} layout (min ${AIPANE_MIN_PANE_WIDTH}x${AIPANE_MIN_PANE_HEIGHT} per pane); use --new to create a new window"
      return 1
    fi
  fi

  typeset -ga _aipane_result_panes=()
  if ! _aipane_pane_build_and_run_tmux \
    "$_tmux_mode" "$pane_count" "$cols" "$rows" \
    "${rows_per_col[@]}" \
    "${commands[@]}"; then
    (( _was_zoomed )) && tmux resize-pane -Z -t "$_zoom_pane" >/dev/null 2>&1 || true
    return 1
  fi

  # Record pane→session bindings (pane_ids are column-major, aligned with commands/tools/sids).
  if (( ${#_aipane_result_panes[@]} == pane_count )); then
    for (( i = 1; i <= pane_count; i++ )); do
      _aipane_registry_record "${_aipane_result_panes[i]}" "${tools[i]}" "${sids[i]}" "${commands[i]}"
    done
  fi

  if [[ "$_tmux_mode" == "session" ]]; then
    tmux attach -t "$_aipane_session"
  fi
}

ai() {
  local _new_window=0
  local _layout_spec=""
  local tools_str=""
  local -a tools commands tool_args sids
  local pane_count i
  local ch

  if _aipane_resume_requested "$@"; then
    _aipane_resume_cli "$@"
    return $?
  fi

  if _aipane_all_requested "$@"; then
    _aipane_all_cli "$@"
    return $?
  fi

  while (( $# > 0 )); do
    case "$1" in
      --)
        shift
        if [[ -z "$tools_str" ]]; then
          print -u2 "ai: -- must follow the tools string"
          _aipane_pane_help
          return 1
        fi
        tool_args+=("$@")
        break
        ;;
      --new|-n)
        _new_window=1
        ;;
      --help|-h)
        _aipane_pane_help
        return 0
        ;;
      --layout=*)
        if [[ -n "$_layout_spec" ]]; then
          print -u2 "ai: expected one layout"
          return 1
        fi
        _layout_spec="${1#*=}"
        ;;
      --layout|-l)
        if [[ -n "$_layout_spec" ]]; then
          print -u2 "ai: expected one layout"
          return 1
        fi
        shift
        if (( $# == 0 )); then
          print -u2 "ai: --layout requires a value"
          _aipane_pane_help
          return 1
        fi
        _layout_spec="$1"
        ;;
      -*)
        if [[ -n "$tools_str" ]]; then
          tool_args+=("$1")
        else
          print -u2 "ai: unknown flag '$1'"
          _aipane_pane_help
          return 1
        fi
        ;;
      *)
        if [[ -n "$tools_str" ]]; then
          tool_args+=("$1")
        else
          tools_str="$1"
        fi
        ;;
    esac
    shift
  done

  if [[ -z "$tools_str" ]]; then
    _aipane_pane_help
    return 1
  fi

  for (( i = 1; i <= ${#tools_str}; i++ )); do
    ch="${tools_str[i]}"
    case "$ch" in
      c|x|d|g|p|k|a|m) tools+=("$ch") ;;
      *)
        print -u2 "ai: unknown tool '${ch}' (valid: c/x/d/g/p/k/a/m)"
        return 1
        ;;
    esac
  done

  pane_count="${#tools[@]}"

  if (( ${#tool_args[@]} > 0 && pane_count != 1 )); then
    print -u2 "ai: tool arguments are only supported with a single tool"
    print -u2 "ai: use one tool like 'ai x resume ...' or omit extra arguments for multi-pane launches"
    return 1
  fi

  if (( pane_count == 1 && _new_window == 0 )) && [[ -z "$_layout_spec" ]]; then
    _aipane_prepare_launch "${tools[1]}" "${tool_args[@]}" || return 1
    local _cmd="$REPLY" _sid="$REPLY_SID"
    _aipane_registry_record "${TMUX_PANE:-}" "${tools[1]}" "$_sid" "$_cmd"
    eval "$_cmd"
    return $?
  fi

  if [[ -z "$_layout_spec" && "$pane_count" -eq 3 ]]; then
    if [[ -t 0 && -t 1 ]]; then
      _aipane_select_three_pane_layout "${tools[@]}" || return 1
      _layout_spec="$REPLY"
    else
      _layout_spec="auto"
    fi
  fi

  _aipane_ensure_tmux || return 1
  local _tmux_mode="$REPLY"
  if [[ "$_tmux_mode" == "window" && "$_new_window" -eq 0 ]]; then
    _tmux_mode="here"
  fi

  for ch in "${tools[@]}"; do
    _aipane_prepare_launch "$ch" "${tool_args[@]}" || return 1
    commands+=("$REPLY")
    sids+=("$REPLY_SID")
  done

  typeset -ga _aipane_dispatch_tools=("${tools[@]}")
  typeset -ga _aipane_dispatch_commands=("${commands[@]}")
  typeset -ga _aipane_dispatch_sids=("${sids[@]}")
  _aipane_dispatch_tmux_commands "$_tmux_mode" "$_layout_spec"
}
