# Noninteractive agent tool commands must not share the coordinator's
# memory.high. Re-enter the same shell with its original argv outside the
# agent's unit before executing the command. Interactive shells and queued
# job lanes stay put.
#
# Only tool commands move: Claude Code's Bash commands, which begin by sourcing
# its shell snapshot, and Codex's, which run as login shells. Hooks and status
# lines also arrive as `zsh -c` from the agent's unit, but they run on every
# tool call and hold no meaningful memory; moving them would add a second
# shell start to every call.
#
# agent-tool-command marks the shell's PID so the re-entered shell runs
# the command. Sinnix installs it in the system profile.
if [[ ! -o interactive && -r /proc/$$/cgroup &&
      ${AGENT_TOOL_COMMAND_PID:-} != $$ &&
      ( -o login || $ZSH_EXECUTION_STRING == 'source '*/shell-snapshots/snapshot-* ) &&
      "$(</proc/$$/cgroup)" == */agent-cli.slice/* &&
      -x /run/current-system/sw/bin/agent-tool-command ]]; then
  () {
    local -a shell_argv
    shell_argv=("${(@0)$(</proc/$$/cmdline)}")
    # /proc cmdline terminates its final argument with NUL.
    [[ ${shell_argv[-1]} == '' ]] && shell_argv[-1]=()
    exec /run/current-system/sw/bin/agent-tool-command -- "${shell_argv[@]}"
  }
fi
