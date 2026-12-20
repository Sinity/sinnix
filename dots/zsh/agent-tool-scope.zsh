# Re-enter noninteractive tool shells in the tool slice so they have their
# own resource boundary. Interactive shells and queued jobs stay in their
# existing units.
#
# Codex can launch a plain zsh -c with a tool call ID, including when it
# restores a shell snapshot. Keep the login and Claude snapshot entry points.
# Other noninteractive calls (hooks and status lines) stay with the agent.
#
# agent-tool-command marks the shell's PID so the re-entered shell runs
# the command. Sinnix installs it in the system profile.
if [[ ! -o interactive && -r /proc/$$/cgroup &&
      ${AGENT_TOOL_COMMAND_PID:-} != $$ &&
      ( -o login || -n ${CODEX_TOOL_CALL_ID:-} ||
        $ZSH_EXECUTION_STRING == 'source '*/shell-snapshots/snapshot-* ) &&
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
