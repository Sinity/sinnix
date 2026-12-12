# ZLE frontend for the per-shell Sinnix assistant. The pipe carries UTF-8
# strings encoded as base64 and an editor identity on each response.
[[ -o interactive && -o zle ]] || return
(( ${+functions[_sinnix_ai_request]} )) && return
zmodload zsh/system || return
autoload -Uz add-zle-hook-widget add-zsh-hook

typeset -gi _sinnix_ai_epoch=0 _sinnix_ai_generation=0 _sinnix_ai_serial=0
typeset -gi _sinnix_ai_read=-1 _sinnix_ai_write=-1 _sinnix_ai_done=0
typeset -gi _sinnix_ai_insert_pending=0
typeset -g _sinnix_ai_seen= _sinnix_ai_wire= _sinnix_ai_id= _sinnix_ai_offer= _sinnix_ai_receipt=

_sinnix_ai_send() {
  (( _sinnix_ai_write >= 0 )) &&
    syswrite -o "$_sinnix_ai_write" -- "$1"$'\n' 2>/dev/null
}

_sinnix_ai_invalidate() {
  if [[ -n $_sinnix_ai_id ]]; then
    _sinnix_ai_send $'cancel\t'"$_sinnix_ai_id" || true
  fi
  _sinnix_ai_id=
  _sinnix_ai_offer=
  _sinnix_ai_done=0
  _sinnix_ai_insert_pending=0
}

_sinnix_ai_sync() {
  if [[ -n ${SINNIX_SHELL_AI_INSERTED:-} && $BUFFER != "$SINNIX_SHELL_AI_INSERTED" ]]; then
    unset SINNIX_SHELL_AI_INSERTED
  fi
  # The undo number distinguishes text edited and then restored within a
  # single input batch, even when redraw sees identical content.
  local seen="${UNDO_CHANGE_NO:-0}:${CURSOR}:${KEYMAP}:${BUFFER}"
  if [[ $_sinnix_ai_seen != "$seen" ]]; then
    _sinnix_ai_seen=$seen
    (( ++_sinnix_ai_generation ))
    _sinnix_ai_invalidate
  fi
  return 0
}

_sinnix_ai_stop() {
  if (( _sinnix_ai_read >= 0 )); then
    zle -F "$_sinnix_ai_read"
    exec {_sinnix_ai_read}<&-
    _sinnix_ai_read=-1
  fi
  if (( _sinnix_ai_write >= 0 )); then
    exec {_sinnix_ai_write}>&-
    _sinnix_ai_write=-1
  fi
  _sinnix_ai_invalidate
  _sinnix_ai_wire=
  _sinnix_ai_receipt=
}

_sinnix_ai_disconnect() {
  local active=${_sinnix_ai_id:-$_sinnix_ai_receipt}
  _sinnix_ai_stop
  if [[ -n $active ]]; then
    zle -M 'Shell AI connection closed'
    zle -R
  fi
  return 0
}

_sinnix_ai_frame() {
  local frame=$1 identity kind encoded decoded preview
  [[ $frame == *$'\t'*$'\t'* ]] || return 0
  identity=${frame%%$'\t'*}
  frame=${frame#*$'\t'}
  kind=${frame%%$'\t'*}
  encoded=${frame#*$'\t'}
  if [[ -n $_sinnix_ai_receipt && $identity == "$_sinnix_ai_receipt" ]]; then
    [[ $kind == status ]] || return 0
  else
    [[ -n $_sinnix_ai_id && $identity == "$_sinnix_ai_id" ]] || return 0
  fi
  case $kind in
    status|withdraw) ;;
    insert) (( _sinnix_ai_insert_pending )) || return 0 ;;
    progress|command|answer|need_context|error)
      (( ! _sinnix_ai_done )) || return 0 ;;
    *) return 0 ;;
  esac
  # Command substitution removes final newlines. Append a sentinel after
  # successful decoding so the entire proposal survives as editor data.
  decoded=$(print -rn -- "$encoded" | command base64 -d 2>/dev/null && print -rn .) || return 0
  decoded=${decoded%.}
  # The runtime checks the typed payload. Recheck display controls here before
  # giving a string to the terminal or editor.
  local printable=${decoded//$'\n'/}
  printable=${printable//$'\t'/}
  [[ $printable != *[[:cntrl:]]* ]] || return 0
  if [[ $identity == "$_sinnix_ai_receipt" ]]; then
    _sinnix_ai_receipt=
  fi
  case $kind in
    withdraw) _sinnix_ai_invalidate ;;
    insert)
      if [[ -n $_sinnix_ai_offer && $decoded == "$_sinnix_ai_offer" ]]; then
        _sinnix_ai_insert
      fi
      return 0 ;;
    command)
      [[ -n $decoded ]] || return 0
      _sinnix_ai_offer=$decoded
      _sinnix_ai_done=1 ;;
    answer|need_context|error) _sinnix_ai_done=1 ;;
  esac
  preview=${decoded//$'\n'/ }
  preview=${preview//$'\t'/ }
  if [[ $kind == command ]]; then
    zle -M "Shell AI · Ctrl-X Ctrl-Y inserts · ${preview[1,180]}"
  else
    zle -M "Shell AI · ${preview[1,240]}"
  fi
  zle -R
}

_sinnix_ai_readable() {
  local chunk frame
  # Readable means bytes are available, not necessarily a complete line. On
  # EOF, sysread still consumes any pending bytes before it reports EOF.
  sysread -i "$1" -t 0 -s 4096 chunk
  case $? in
    0) ;;
    4|5) _sinnix_ai_disconnect; return ;;
    *) [[ -z $2 ]] || _sinnix_ai_disconnect; return 0 ;;
  esac
  _sinnix_ai_wire+=$chunk
  _sinnix_ai_sync
  while [[ $_sinnix_ai_wire == *$'\n'* ]]; do
    frame=${_sinnix_ai_wire%%$'\n'*}
    _sinnix_ai_wire=${_sinnix_ai_wire#*$'\n'}
    if (( $#frame > 16384 )); then
      _sinnix_ai_disconnect
      return
    fi
    _sinnix_ai_frame "$frame"
  done
  if (( $#_sinnix_ai_wire > 16384 )); then
    _sinnix_ai_disconnect
  fi
  return 0
}

_sinnix_ai_start() {
  (( _sinnix_ai_read < 0 )) || return 0
  local runtime=${SINNIX_SHELL_AI_RUNTIME:-sinnix-shell-ai}
  command -v -- "$runtime" >/dev/null || return 1
  setopt localoptions no_monitor
  coproc command "$runtime" 2>/dev/null
  disown %+ 2>/dev/null
  local input output
  exec {input}<&p {output}>&p || return 1
  # Commands entered by the operator must not inherit the coprocess pipe.
  sysopen -r -o cloexec,nonblock -u _sinnix_ai_read "/proc/self/fd/$input" &&
    sysopen -w -o cloexec,nonblock -u _sinnix_ai_write "/proc/self/fd/$output"
  local opened=$?
  exec {input}<&- {output}>&-
  if (( opened )); then
    _sinnix_ai_stop
    return 1
  fi
  zle -F -w "$_sinnix_ai_read" sinnix-shell-ai-readable
}

_sinnix_ai_request() {
  _sinnix_ai_sync
  local mode=${WIDGET#sinnix-shell-ai-} execution=${SINEX_LAST_EXECUTION:--}
  local cwd input
  if [[ -z $BUFFER && $mode == propose ]]; then
    zle -M 'Type a request first'
    return 0
  fi
  # One request fits a Linux PIPE_BUF, so a nonblocking write either sends
  # the entire line or returns immediately. No text is truncated for egress.
  if ! (
    LC_ALL=C
    (( ${#PWD} <= 1024 && ${#BUFFER} <= 1800 ))
  ); then
    zle -M 'Shell AI request is too long'
    return 0
  fi
  [[ $execution =~ "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$" ]] || execution=-
  cwd=$(print -rn -- "$PWD" | command base64 -w0) || return 0
  input=$(print -rn -- "$BUFFER" | command base64 -w0) || return 0
  if ! _sinnix_ai_start; then
    zle -M 'Shell AI runtime unavailable'
    return 0
  fi
  _sinnix_ai_invalidate
  (( ++_sinnix_ai_serial ))
  _sinnix_ai_id="$_sinnix_ai_epoch:$_sinnix_ai_generation:$_sinnix_ai_serial"
  if ! _sinnix_ai_send $'request\t'"$_sinnix_ai_id"$'\t'"$mode"$'\t'"$execution"$'\t'"$cwd"$'\t'"$input"; then
    _sinnix_ai_stop
    zle -M 'Shell AI connection unavailable'
    return 0
  fi
  zle -M 'Shell AI is working · Ctrl-X Ctrl-G cancels'
}

_sinnix_ai_accept() {
  _sinnix_ai_sync
  if [[ -z $_sinnix_ai_offer ]]; then
    zle -M 'No current Shell AI proposal'
    return 0
  fi
  if (( _sinnix_ai_insert_pending )); then
    return 0
  fi
  if _sinnix_ai_send $'insert\t'"$_sinnix_ai_id"; then
    _sinnix_ai_insert_pending=1
    zle -M 'Shell AI · Checking proposal'
  else
    zle -M 'Shell AI connection unavailable'
  fi
}

_sinnix_ai_insert() {
  # Use separate undo boundaries on both sides of the explicit insertion.
  # The regular accept-line widget is never called here.
  zle .split-undo
  BUFFER=$_sinnix_ai_offer
  CURSOR=$#BUFFER
  typeset -g SINNIX_SHELL_AI_INSERTED=$BUFFER
  zle .split-undo
  if _sinnix_ai_send $'accept\t'"$_sinnix_ai_id"; then
    _sinnix_ai_receipt=$_sinnix_ai_id
  else
    zle -M 'Inserted · history acknowledgement unavailable'
  fi
  _sinnix_ai_id=
  _sinnix_ai_offer=
  _sinnix_ai_done=0
  _sinnix_ai_insert_pending=0
  zle -R
}

_sinnix_ai_inspect() {
  _sinnix_ai_sync
  if [[ -z $_sinnix_ai_id ]] || (( ! _sinnix_ai_done )); then
    zle -M 'No current Shell AI result to inspect'
  elif ! _sinnix_ai_send $'inspect\t'"$_sinnix_ai_id"; then
    zle -M 'Shell AI connection unavailable'
  fi
  return 0
}

_sinnix_ai_cancel() {
  _sinnix_ai_invalidate
  zle -M 'Shell AI cleared'
}

_sinnix_ai_begin() {
  unset SINNIX_SHELL_AI_INSERTED
  (( ++_sinnix_ai_epoch ))
  _sinnix_ai_seen=
  _sinnix_ai_invalidate
}

zle -N sinnix-shell-ai-readable _sinnix_ai_readable
zle -N sinnix-shell-ai-insert _sinnix_ai_accept
zle -N sinnix-shell-ai-cancel _sinnix_ai_cancel
zle -N sinnix-shell-ai-inspect _sinnix_ai_inspect
add-zle-hook-widget line-init _sinnix_ai_begin
add-zle-hook-widget line-finish _sinnix_ai_invalidate
add-zle-hook-widget line-pre-redraw _sinnix_ai_sync
add-zle-hook-widget keymap-select _sinnix_ai_sync
add-zsh-hook zshexit _sinnix_ai_stop

for _sinnix_ai_mode in propose ask diagnose repair recall codex claude; do
  zle -N "sinnix-shell-ai-$_sinnix_ai_mode" _sinnix_ai_request
done
for _sinnix_ai_map in emacs viins vicmd; do
  bindkey -M "$_sinnix_ai_map" '^X^A' sinnix-shell-ai-propose
  bindkey -M "$_sinnix_ai_map" '^Xq' sinnix-shell-ai-ask
  bindkey -M "$_sinnix_ai_map" '^Xf' sinnix-shell-ai-diagnose
  bindkey -M "$_sinnix_ai_map" '^Xr' sinnix-shell-ai-repair
  bindkey -M "$_sinnix_ai_map" '^Xl' sinnix-shell-ai-recall
  bindkey -M "$_sinnix_ai_map" '^Xk' sinnix-shell-ai-codex
  bindkey -M "$_sinnix_ai_map" '^Xb' sinnix-shell-ai-claude
  bindkey -M "$_sinnix_ai_map" '^X^P' sinnix-shell-ai-inspect
  bindkey -M "$_sinnix_ai_map" '^X^Y' sinnix-shell-ai-insert
  bindkey -M "$_sinnix_ai_map" '^X^G' sinnix-shell-ai-cancel
done
unset _sinnix_ai_mode _sinnix_ai_map
