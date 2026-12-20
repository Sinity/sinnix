# Scope lifetime and signal delivery need a booted user manager.
{ inputs, ... }:
{
  perSystem =
    { system, sinnixScriptRegistry, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      agentToolCommand = sinnixScriptRegistry.packageSet.agent-tool-command;
      cgroupProbe = pkgs.writeShellScript "cgroup-probe" ''
        cat /proc/self/cgroup
      '';
      # A stand-in for the agent process: it runs tool commands the way an
      # agent does and then stays alive, as the agent's unit.
      agent = pkgs.writeShellScript "fixture-agent" ''
        set -u
        export PATH=/run/current-system/sw/bin:$PATH SHELL=${pkgs.bash}/bin/bash
        out="$XDG_RUNTIME_DIR/atc"
        mkdir -p "$out"
        cd "$out"
        run=agent-tool-command
        # Concurrent commands each get their own scope.
        $run 'cat /proc/self/cgroup > race1' &
        $run 'cat /proc/self/cgroup > race2' &
        wait
        for i in 1 2 3; do
          $run "cat /proc/self/cgroup > seq$i"
        done
        bash -c 'echo $$ > pid.outer; exec agent-tool-command "echo \$\$ > pid.inner"'
        $run 'cg=$(cut -d: -f3 /proc/self/cgroup); cat /sys/fs/cgroup"$cg"/memory.{high,max,swap.max}' > limits
        $run 'exit 7'
        echo $? > status
        $run -- bash -c 'cat /proc/self/cgroup > argv'
        $run 'polylogue internal hook PreToolUse' > hook-command
        $run '/etc/fixture/dots/claude/hooks/probe' > hook-file
        $run -- /etc/fixture/dots/claude/hooks/probe > argv-hook
        $run '/etc/fixture/dots/claude/hooks/probe; true' > compound
        $run 'echo "$AGENT_TOOL_COMMAND_PID $$" > marker'
        export SCOPE_FIXTURE='literal $value'
        export CLAUDE_CODE_SESSION_ID=11111111-1111-4111-8111-111111111111
        export CLAUDE_CODE_TMPDIR="$out/scratch"
        $run 'printf "%s\n" "$PWD" "$SCOPE_FIXTURE" "$TMPDIR" > environment'
        $run 'trap "exit 43" TERM; touch signal-ready; while :; do sleep 0.1; done' &
        command_pid=$!
        until test -e signal-ready; do sleep 0.05; done
        kill -TERM "$command_pid"
        wait "$command_pid"
        echo $? > signal-status
        $run -- setsid ${pkgs.bash}/bin/bash -c 'echo $$ > long.pid; exec sleep 600' &
        $run 'setsid sh -c "echo \$\$ > detached.pid; exec sleep 600" </dev/null >/dev/null 2>&1 &'
        ZDOTDIR=/etc/fixture-zsh ${pkgs.zsh}/bin/zsh -lc 'cat /proc/self/cgroup > zsh-login'
        # This is the non-login shell used by the Codex app server. A
        # reference to a hook in its input must not change placement.
        ZDOTDIR=/etc/fixture-zsh CODEX_TOOL_CALL_ID=fixture ${pkgs.zsh}/bin/zsh -c '
          : "/etc/fixture/dots/claude/hooks/probe"
          cat /proc/self/cgroup > zsh-tool
        '
        # Exceed one command's limit inside the 1 GiB VM. The same agent
        # must be able to launch the next command with its siblings intact.
        $run -- dd if=/dev/zero of=/dev/null bs=384M count=1 status=none
        echo $? > overrun-status
        $run 'cat /proc/self/cgroup > recovered'
        touch ready
        exec sleep infinity
      '';
      # A command cannot run uncontained if the user manager is unreachable.
      agentWithoutManager = pkgs.writeShellScript "fixture-agent-without-manager" ''
        set -u
        export PATH=/run/current-system/sw/bin:$PATH SHELL=${pkgs.bash}/bin/bash
        out="$XDG_RUNTIME_DIR/atc-without-manager"
        mkdir -p "$out/runtime"
        cd "$out"
        export XDG_RUNTIME_DIR="$out/runtime"
        export DBUS_SESSION_BUS_ADDRESS="unix:path=$out/runtime/bus"
        agent-tool-command 'touch command' 2> error
        echo $? > status
        touch ready
      '';
    in
    {
      heavyChecks.agent-tool-command-vm = pkgs.testers.runNixOSTest {
        name = "agent-tool-command";
        nodes.machine = {
          virtualisation.memorySize = 1024;
          virtualisation.cores = 2;
          # Keep a guest-wide OOM fatal, but let the kernel enforce
          # the individual scope's limit. Test VMs normally panic on both.
          boot.kernel.sysctl."vm.panic_on_oom" = 1;
          users.users.fixture = {
            isNormalUser = true;
            uid = 1000;
            linger = true;
          };
          environment.systemPackages = [
            agentToolCommand
            pkgs.zsh
            pkgs.util-linux
            (pkgs.writeShellScriptBin "polylogue" ''
              exec ${cgroupProbe}
            '')
          ];
          environment.etc."sinnix/agentctl.json".text = builtins.toJSON {
            resource_policy = (import ../data/runtime-defaults.nix { inherit (pkgs) lib; }).agentPolicy;
          };
          environment.etc."fixture/dots/claude/hooks/probe".source = cgroupProbe;
          environment.etc."fixture-zsh/.zshenv".text = ''
            source ${../../dots/zsh/agent-tool-scope.zsh}
          '';
        };
        testScript = ''
          import re
          from datetime import timedelta

          start_all()
          machine.wait_for_unit("multi-user.target")
          machine.wait_for_unit("user@1000.service")
          as_user = "runuser -u fixture -- env XDG_RUNTIME_DIR=/run/user/1000"
          user = f"{as_user} systemctl --user"
          out = "/run/user/1000/atc"
          root = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service"
          tool_slice = f"{root}/agent.slice/agent-tool.slice"
          leaf = re.compile(r"^0::/user\.slice/user-1000\.slice/user@1000\.service/agent\.slice/agent-tool\.slice/run-[^/]+\.scope$")

          def read(path):
              return machine.succeed(f"cat {path}").strip()

          def launch(name, program):
              # The outer unit only starts the scope; the agent itself is a
              # scope under agent-cli.slice, as a real one is.
              machine.succeed(
                  f"{as_user} systemd-run --user --quiet --collect --unit={name}-launcher -- "
                  f"${pkgs.systemd}/bin/systemd-run --user --scope --quiet --collect "
                  f"--unit={name} --slice=agent-cli.slice -- {program}"
              )

          with subtest("a command outside agent-cli.slice stays where it is"):
              here = machine.succeed(f"{as_user} agent-tool-command 'cat /proc/self/cgroup'").strip()
              assert "/agent-tool.slice/" not in here, here
              assert machine.succeed(f"{user} list-units --no-legend 'agent-tool-*'").strip() == ""

          with subtest("each of an agent's commands has its own scope"):
              launch("fixture-agent", "${agent}")
              machine.wait_until_succeeds(f"test -e {out}/ready", timeout=timedelta(seconds=60))
              names = ("race1", "race2", "seq1", "seq2", "seq3", "argv",
                       "argv-hook", "compound", "zsh-login", "zsh-tool", "recovered")
              scopes = {read(f"{out}/{name}") for name in names}
              assert len(scopes) == len(names), scopes
              for scope in scopes:
                  assert leaf.match(scope), scope

          with subtest("a runaway command hits its own limit without throttling or swapping"):
              high, maximum, swap = read(f"{out}/limits").splitlines()
              physical = int(read("/proc/meminfo").split()[1]) * 1024
              assert high == "max" and swap == "0", (high, maximum, swap)
              assert 0 < int(maximum) < physical
              assert read(f"{out}/overrun-status") == "137"
              events = dict(line.split() for line in read(f"{tool_slice}/memory.events").splitlines())
              assert int(events["oom_kill"]) == 1, events

          with subtest("a command keeps its PID, status, OOM rank and mark"):
              assert read(f"{out}/pid.outer") == read(f"{out}/pid.inner")
              assert read(f"{out}/status") == "7"
              assert read(f"{out}/signal-status") == "43"
              assert read(f"{out}/environment").splitlines() == [
                  out,
                  "literal $value",
                  f"{out}/scratch/claude-1000/session-tmp/11111111-1111-4111-8111-111111111111",
              ]
              mark, pid = read(f"{out}/marker").split()
              assert mark == pid, (mark, pid)

          with subtest("hooks stay in the agent's unit"):
              for name in ("hook-command", "hook-file"):
                  assert read(f"{out}/{name}").endswith("/agent-cli.slice/fixture-agent.scope"), read(f"{out}/{name}")

          with subtest("systemd collects finished scopes and binds live scopes to the agent"):
              machine.wait_until_succeeds(f"test -s {out}/long.pid && test -s {out}/detached.pid")
              live_pids = [read(f"{out}/long.pid"), read(f"{out}/detached.pid")]
              live_scopes = []
              for pid in live_pids:
                  cgroup = read(f"/proc/{pid}/cgroup")
                  assert leaf.match(cgroup), cgroup
                  scope = cgroup.rsplit("/", 1)[1]
                  props = machine.succeed(f"{user} show {scope} -p BindsTo --value").strip()
                  assert props == "fixture-agent.scope", props
                  machine.succeed(f"test -e {tool_slice}/{scope}/memory.oom.group")
                  live_scopes.append(scope)
              for scope in scopes:
                  finished = scope.rsplit("/", 1)[1]
                  machine.wait_until_fails(f"test -e {tool_slice}/{finished}")

              machine.succeed(f"{user} kill --kill-whom=all fixture-agent.scope")
              for scope, pid in zip(live_scopes, live_pids):
                  machine.wait_until_fails(f"test -e {tool_slice}/{scope}", timeout=timedelta(seconds=30))
                  machine.wait_until_fails(f"test -e /proc/{pid}/cgroup", timeout=timedelta(seconds=30))

          with subtest("a command under an agent fails if its scope cannot be created"):
              launch("fixture-agent-without-manager", "${agentWithoutManager}")
              lone = "/run/user/1000/atc-without-manager"
              machine.wait_until_succeeds(f"test -e {lone}/ready", timeout=timedelta(seconds=60))
              assert read(f"{lone}/status") != "0"
              machine.succeed(f"test ! -e {lone}/command && test -s {lone}/error")
        '';
      };
    };
}
