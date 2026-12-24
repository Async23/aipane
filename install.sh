#!/bin/sh
# Idempotent installer for aipane CLI & optional workstation entrypoints.
# Links public bin/ helpers into ~/.local/bin without touching personal
# ~/.tmux.conf or Ghostty configs. Pass --zshrc to wire init.zsh into ~/.zshrc.

set -eu

ENTRYPOINT_NAMES="
aipane-models
aipane-mcode-launch
aipane-doctor
aipane-sessions
aipane-cleanup
aipane-activity
aipane-identity
ai-restart
aipane-dsh-tui-pill
tmux-window-wrap
tmux-window-jump
tmux-layout-cycle
tmux-pane-sync
tmux-status-autohide
tmux-session-picker
tmux-session-pick
tmux-close-pick
tmux-rename-window-popup
tmux-close-window-popup
tmux-colour-palette
"

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Links aipane CLI & workstation helpers into ~/.local/bin.
Personal ~/.tmux.conf and Ghostty configs are never modified automatically.

Options:
  --zshrc              Idempotently add 'source <aipane>/init.zsh' to ~/.zshrc
  --zshrc-file <path>  Target zshrc file when using --zshrc (default: ~/.zshrc)
  --bin-dir <dir>      Target directory for symlinks (default: ~/.local/bin)
  --dry-run, -n        Print planned changes without modifying files
  --force, -f          Overwrite non-symlink files or pinned runtime links
  --help, -h           Show this help message
EOF
}

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
AIPANE_ROOT="$SCRIPT_DIR"
HOME_DIR="${HOME:?HOME must be set}"
BIN_DIR="$HOME_DIR/.local/bin"
ZDOT_BASE="${ZDOTDIR:-$HOME_DIR}"
ZSHRC_FILE="$ZDOT_BASE/.zshrc"
WIRE_ZSHRC=0
DRY_RUN=0
FORCE=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --zshrc)
      WIRE_ZSHRC=1
      shift
      ;;
    --zshrc-file)
      [ "$#" -ge 2 ] || { echo "install.sh: --zshrc-file requires a path" >&2; exit 2; }
      ZSHRC_FILE="$2"
      WIRE_ZSHRC=1
      shift 2
      ;;
    --zshrc-file=*)
      ZSHRC_FILE="${1#*=}"
      WIRE_ZSHRC=1
      shift
      ;;
    --bin-dir)
      [ "$#" -ge 2 ] || { echo "install.sh: --bin-dir requires a directory" >&2; exit 2; }
      BIN_DIR="$2"
      shift 2
      ;;
    --bin-dir=*)
      BIN_DIR="${1#*=}"
      shift
      ;;
    --dry-run|-n)
      DRY_RUN=1
      shift
      ;;
    --force|-f)
      FORCE=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "install.sh: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$BIN_DIR" in
  "~/"*) BIN_DIR="$HOME_DIR/${BIN_DIR#~/}" ;;
  "~") BIN_DIR="$HOME_DIR" ;;
esac
case "$ZSHRC_FILE" in
  "~/"*) ZSHRC_FILE="$HOME_DIR/${ZSHRC_FILE#~/}" ;;
esac

if [ ! -f "$AIPANE_ROOT/init.zsh" ] || [ ! -d "$AIPANE_ROOT/bin" ]; then
  echo "install.sh: invalid aipane checkout at $AIPANE_ROOT" >&2
  exit 1
fi

display_path() {
  case "$1" in
    "$HOME_DIR"/*) printf '~/%s' "${1#"$HOME_DIR"/}" ;;
    "$HOME_DIR") printf '~' ;;
    *) printf '%s' "$1" ;;
  esac
}

is_pinned_runtime_link() {
  target_link="$1"
  [ -L "$target_link" ] || return 1
  link_val=$(readlink "$target_link" 2>/dev/null || true)
  case "$link_val" in
    */.local/share/aipane/runtime/current/bin/*)
      [ -e "$target_link" ] && return 0
      ;;
  esac
  return 1
}

if [ ! -d "$BIN_DIR" ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "DRY-RUN mkdir -p $(display_path "$BIN_DIR")"
  else
    mkdir -p "$BIN_DIR"
  fi
fi

linked_count=0
unchanged_count=0
skipped_count=0
errors=0

for name in $ENTRYPOINT_NAMES; do
  src="$AIPANE_ROOT/bin/$name"
  dest="$BIN_DIR/$name"
  shown_dest=$(display_path "$dest")
  shown_src=$(display_path "$src")

  if [ ! -f "$src" ]; then
    echo "FAIL    missing source executable: $shown_src" >&2
    errors=$((errors + 1))
    continue
  fi

  if [ -d "$dest" ] && [ ! -L "$dest" ]; then
    echo "FAIL    $shown_dest is a directory; refusing to replace" >&2
    errors=$((errors + 1))
    continue
  fi

  if [ -L "$dest" ]; then
    current_target=$(readlink "$dest" 2>/dev/null || true)
    if [ "$current_target" = "$src" ]; then
      unchanged_count=$((unchanged_count + 1))
      continue
    fi
    if [ "$FORCE" -eq 0 ] && is_pinned_runtime_link "$dest"; then
      echo "SKIP    $shown_dest (pinned to aipane-release runtime; pass --force to relink)"
      skipped_count=$((skipped_count + 1))
      continue
    fi
  elif [ -e "$dest" ]; then
    if [ "$FORCE" -eq 0 ]; then
      echo "FAIL    $shown_dest exists and is not a symlink (pass --force to overwrite)" >&2
      errors=$((errors + 1))
      continue
    fi
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    echo "DRY-RUN ln -s $shown_src $shown_dest"
  else
    tmp_link="$BIN_DIR/.aipane-tmp-$name.$$"
    rm -f "$tmp_link"
    ln -s "$src" "$tmp_link"
    mv -f "$tmp_link" "$dest"
    echo "LINK    $shown_dest -> $shown_src"
  fi
  linked_count=$((linked_count + 1))
done

if [ "$errors" -gt 0 ]; then
  echo "install.sh: aborted with $errors error(s)" >&2
  exit 1
fi

DEFAULT_CLONE="$HOME_DIR/.aipane"
DEFAULT_CLONE_REAL=""
if [ -d "$DEFAULT_CLONE" ]; then
  DEFAULT_CLONE_REAL=$(CDPATH='' cd -- "$DEFAULT_CLONE" 2>/dev/null && pwd -P || true)
fi

if [ "$AIPANE_ROOT" = "$DEFAULT_CLONE" ] || { [ -n "$DEFAULT_CLONE_REAL" ] && [ "$AIPANE_ROOT" = "$DEFAULT_CLONE_REAL" ]; }; then
  SOURCE_LINE="source ~/.aipane/init.zsh"
else
  case "$AIPANE_ROOT" in
    *"'"*|*' '*|*'	'*|*'"'*|*'$'*|*'\\'*)
      ESCAPED_ROOT=$(printf "%s" "$AIPANE_ROOT" | sed "s/'/'\\\\''/g")
      SOURCE_LINE="source '${ESCAPED_ROOT}/init.zsh'"
      ;;
    *)
      SOURCE_LINE="source $AIPANE_ROOT/init.zsh"
      ;;
  esac
fi

zshrc_already_wired() {
  target_rc="$1"
  [ -f "$target_rc" ] || return 1
  grep -qxF "$SOURCE_LINE" "$target_rc" 2>/dev/null && return 0
  grep -qxF "source $AIPANE_ROOT/init.zsh" "$target_rc" 2>/dev/null && return 0
  grep -qxF "source \"$AIPANE_ROOT/init.zsh\"" "$target_rc" 2>/dev/null && return 0
  grep -qxF "source '$AIPANE_ROOT/init.zsh'" "$target_rc" 2>/dev/null && return 0
  if [ "$SOURCE_LINE" = "source ~/.aipane/init.zsh" ]; then
    grep -qxF 'source "$HOME/.aipane/init.zsh"' "$target_rc" 2>/dev/null && return 0
  fi
  return 1
}

if [ "$WIRE_ZSHRC" -eq 1 ]; then
  shown_rc=$(display_path "$ZSHRC_FILE")
  if zshrc_already_wired "$ZSHRC_FILE"; then
    echo "OK      $shown_rc already sources init.zsh"
  elif [ "$DRY_RUN" -eq 1 ]; then
    echo "DRY-RUN append '$SOURCE_LINE' to $shown_rc"
  else
    rc_parent=$(dirname -- "$ZSHRC_FILE")
    [ -d "$rc_parent" ] || mkdir -p "$rc_parent"
    printf '\n%s\n' "$SOURCE_LINE" >> "$ZSHRC_FILE"
    echo "UPDATE  appended '$SOURCE_LINE' to $shown_rc"
  fi
fi

echo "DONE    linked: $linked_count, unchanged: $unchanged_count, skipped: $skipped_count"

case ":${PATH-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "NOTE    $(display_path "$BIN_DIR") is not on PATH; add: export PATH=\"$(display_path "$BIN_DIR"):\$PATH\""
    ;;
esac

if [ "$WIRE_ZSHRC" -eq 0 ]; then
  echo "NEXT    CLI tools (aipane-sessions, aipane-cleanup, aipane-doctor) are ready in $(display_path "$BIN_DIR")."
  echo "        To also enable zsh commands (ai, killmcp, killrod): ./install.sh --zshrc && source $(display_path "$ZSHRC_FILE")"
else
  echo "NEXT    Reload zsh: source $(display_path "$ZSHRC_FILE")"
fi
echo "        Optional Ghostty + tmux workstation: see docs/ghostty-tmux-workstation.md"
