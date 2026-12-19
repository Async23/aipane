#!/usr/bin/env zsh

set -eu

ROOT_DIR="${0:A:h:h}"

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
cc() {
  _aipane_cc_invoke "normal" "$@"
}
ccd() {
  _aipane_cc_invoke "danger" --no-account-dir "$@"
}
codexx() {
  codex --yolo --disable plugins "$@"
}
killcc() {
  local script="$AIPANE_ROOT/bin/aipane-cleanup"
  command "$script" ai --verbose "$@"
}
alias geminii='gemini --yolo'
alias oc='opencode'
typeset -g _AIPANE_INIT_LOADED=1
typeset -g _AIPANE_INIT_VERSION=4
typeset -g _AIPANE_CORE_LOADED=1
unset AIPANE_CLAUDE_LAUNCH_CMD

source "$AIPANE_TEST_ROOT/init.zsh"

if (( $+functions[cc] || $+functions[ccd] )); then
  print -u2 "legacy aipane cc/ccd functions survived a version reload"
  exit 1
fi
if (( $+functions[codexx] || $+aliases[geminii] || $+aliases[oc] )); then
  print -u2 "retired AI launcher shortcuts survived a version reload"
  exit 1
fi
if (( $+functions[killcc] )); then
  print -u2 "retired cleanup wrapper survived a version reload"
  exit 1
fi
source "$AIPANE_TEST_ROOT/init.zsh"
if (( $+functions[killcc] )); then
  print -u2 "retired cleanup wrapper returned after a second source"
  exit 1
fi
if [[ "${AIPANE_CLAUDE_LAUNCH_CMD:-}" != "claude --dangerously-skip-permissions" ]]; then
  print -u2 -r -- \
    "current Claude launcher was not loaded: ${AIPANE_CLAUDE_LAUNCH_CMD:-<unset>}"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
cc() {
  print "user-owned-cc"
}
codexx() {
  print "user-owned-codexx"
}
killcc() {
  print "user-owned-killcc"
}
alias geminii='user-gemini-command'
alias oc='user-opencode-command'
typeset -g _AIPANE_INIT_LOADED=1
typeset -g _AIPANE_CORE_LOADED=1

source "$AIPANE_TEST_ROOT/init.zsh"

if (( ! $+functions[cc] )) || [[ "${functions[cc]}" != *"user-owned-cc"* ]]; then
  print -u2 "reload removed a user-owned cc function"
  exit 1
fi
if (( ! $+functions[codexx] )) || [[ "${functions[codexx]}" != *"user-owned-codexx"* ]]; then
  print -u2 "reload removed a user-owned codexx function"
  exit 1
fi
if (( ! $+functions[killcc] )) || [[ "${functions[killcc]}" != *"user-owned-killcc"* ]]; then
  print -u2 "reload removed a user-owned cleanup function"
  exit 1
fi
if [[ "${aliases[geminii]:-}" != "user-gemini-command" ||
      "${aliases[oc]:-}" != "user-opencode-command" ]]; then
  print -u2 "reload removed a user-owned launcher alias"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=3
typeset -g _AIPANE_CORE_VERSION=2
typeset -g AIPANE_DROID_LAUNCH_CMD=droid
unset AIPANE_DSH_LAUNCH_CMD TMUX_PANE
typeset -ga received=()
ai() { droid "$@"; }
droid() { return 99; }
dsh-tui() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
ai d -- --version "two words"

if (( ${#received[@]} != 2 )) ||
   [[ "${received[1]}" != --version || "${received[2]}" != "two words" ]]; then
  print -u2 "reloaded ai d did not launch dsh-TUI with intact arguments"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=5
typeset -g _AIPANE_CORE_VERSION=3
typeset -g AIPANE_CODEX_LAUNCH_CMD="codex --yolo"
unset TMUX_PANE
typeset -ga received=()
codex() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
ai x resume "session with spaces"
if [[ "${(j:|:)received}" != \
      '--yolo|-c|check_for_update_on_startup=false|resume|session with spaces' ]]; then
  print -u2 "reload did not migrate the Codex default with intact resume arguments"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=5
typeset -g _AIPANE_CORE_VERSION=3
typeset -g AIPANE_CODEX_LAUNCH_CMD="custom-codex --custom"
unset TMUX_PANE
typeset -ga received=()
custom-codex() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
ai x "two words"
if [[ "${(j:|:)received}" != '--custom|two words' ]]; then
  print -u2 "reload changed the user-owned Codex launcher"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
unset AIPANE_NO_SESSION_ID
typeset -g _AIPANE_INIT_VERSION=7 _AIPANE_CORE_VERSION=5 _AIPANE_SESSION_VERSION=1
typeset -gA _AIPANE_GOLDCASE=(p 1 g 1 c 1 r 1 q 1)
typeset -g AIPANE_OPENCODE_LAUNCH_CMD=old AIPANE_CURSOR_LAUNCH_CMD=old AIPANE_QWEN_LAUNCH_CMD=old
_aipane_cursor_precreate() { return 99; }
source "$AIPANE_TEST_ROOT/init.zsh"
if (( ${+_AIPANE_GOLDCASE} || $+functions[_aipane_cursor_precreate] ||
      ${+AIPANE_OPENCODE_LAUNCH_CMD} || ${+AIPANE_CURSOR_LAUNCH_CMD} || ${+AIPANE_QWEN_LAUNCH_CMD} )); then
  print -u2 "retired launcher state survived a version reload"
  exit 1
fi
for tool in p g c; do
  _aipane_prepare_launch "$tool"
  [[ -n "$REPLY_SID" && "$REPLY" == *" --session-id $REPLY_SID" ]]
done
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=10
typeset -g _AIPANE_CORE_VERSION=7
unset AIPANE_MCODE_LAUNCH_CMD AIPANE_NO_SESSION_ID TMUX_PANE
typeset -ga received=()
mcode() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
if [[ "${AIPANE_MCODE_LAUNCH_CMD:-}" != "mcode" ]]; then
  print -u2 -r -- "mcode default launcher was not loaded: ${AIPANE_MCODE_LAUNCH_CMD:-<unset>}"
  exit 1
fi
_aipane_prepare_launch m
if [[ -n "$REPLY_SID" || "$REPLY" != "mcode" ]]; then
  print -u2 -r -- "mcode must not pre-allocate --session-id: REPLY=$REPLY REPLY_SID=$REPLY_SID"
  exit 1
fi
ai m -- --session "mvs_0123456789abcdef0123456789abcdef"
if [[ "${(j:|:)received}" != '--session|mvs_0123456789abcdef0123456789abcdef' ]]; then
  print -u2 -r -- "reloaded ai m did not forward arguments intact: ${(j:|:)received}"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=10
typeset -g _AIPANE_CORE_VERSION=7
typeset -g AIPANE_MCODE_LAUNCH_CMD="custom-mcode --mode lightweight"
unset TMUX_PANE
typeset -ga received=()
custom-mcode() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
ai m "two words"
if [[ "${(j:|:)received}" != '--mode|lightweight|two words' ]]; then
  print -u2 "reload changed the user-owned mcode launcher"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=13
typeset -g AIPANE_CODEX_LAUNCH_CMD="codex --test-reload"
unset AIPANE_NO_SESSION_ID TMUX_PANE
typeset -ga received=()
ai() { print -u2 "stale v13 ai"; return 99; }
codex() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
if [[ "${_AIPANE_INIT_VERSION:-}" != "17" ]]; then
  print -u2 -r -- "expected _AIPANE_INIT_VERSION=17 after reload, got ${_AIPANE_INIT_VERSION:-<unset>}"
  exit 1
fi
ai all --help >/dev/null
ai -r --help >/dev/null
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
for removed in "r x" "resume x"; do
  args=("${(s: :)removed}")
  rc=0
  ai "${args[@]}" >"$tmp/out" 2>"$tmp/err" || rc=$?
  if (( rc != 1 )) || [[ -s "$tmp/out" ]] || ! grep -q "unknown tool 'r'" "$tmp/err"; then
    print -u2 -r -- "expected removed form 'ai $removed' to exit 1 with unknown tool 'r', got rc=$rc"
    exit 1
  fi
done
ai -r x "session with spaces"
if [[ "${(j:|:)received}" != '--test-reload|resume|session with spaces' ]]; then
  print -u2 -r -- "reloaded ai -r x did not forward resume arguments intact: ${(j:|:)received}"
  exit 1
fi
ZSH

AIPANE_TEST_ROOT="$ROOT_DIR" zsh -df <<'ZSH'
set -eu
typeset -g _AIPANE_INIT_VERSION=16
typeset -g AIPANE_CODEX_LAUNCH_CMD="codex --test-reload"
unset AIPANE_NO_SESSION_ID TMUX_PANE
typeset -ga received=()
ai() { print -u2 "stale v16 ai"; return 99; }
codex() { received=("$@"); }

source "$AIPANE_TEST_ROOT/init.zsh"
if [[ "${_AIPANE_INIT_VERSION:-}" != "17" ]]; then
  print -u2 -r -- "expected _AIPANE_INIT_VERSION=17 after v16 reload, got ${_AIPANE_INIT_VERSION:-<unset>}"
  exit 1
fi
ai -r x "session with spaces"
if [[ "${(j:|:)received}" != '--test-reload|resume|session with spaces' ]]; then
  print -u2 -r -- "v16->v17 reloaded ai -r x did not forward resume arguments intact: ${(j:|:)received}"
  exit 1
fi
ZSH

print "init reload tests passed"
