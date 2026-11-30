# memory-stall-killer: when the whole machine stalls on memory, kill the
# newest unit of agent work, whole, then wait for its memory to come back
# (pkgs/memory-stall-killer/memory-stall-killer.c holds the mechanism).
#
# It fires on the machine-wide thrash of file pages that this host's
# freezes showed (refaults and I/O pressure with zram full), and on a fast
# machine-wide memory stall with little memory available. Neither a group
# throttled at its own ceiling nor heavy streaming disk work nor zram full
# of cold pages alone fires it. docs/resource-control.md has the history
# and flake/tests/memory-stall-vm.nix measures it.
{
  mkServiceModule,
  lib,
  pkgs,
  ...
}@args:
let
  package = pkgs.callPackage ../../pkgs/memory-stall-killer/pkg.nix { };
in
mkServiceModule {
  name = "memory-stall-killer";
  defaultOnDesktop = true;
  description = "Kill the newest agent job, tool command or Nix build when the machine stalls on memory";
  surface = {
    unit = "memory-stall-killer.service";
    resourceClass = "critical";
    notifyOnFailure = true;
  };
  configFn =
    { config, ... }:
    let
      runtimeInventory = config.sinnix.runtime.inventory;
      uid = toString config.users.users.${config.sinnix.user.name}.uid;
      agentSlice = "/user.slice/user-${uid}.slice/user@${uid}.service/agent.slice";
      # Agent jobs: every top pool slice of the job plane except pueued's
      # (agent-ctl-work: the queue itself) and measurements'
      # (agent-ctl-measure: a run cannot be repeated without losing it).
      jobPools = lib.subtractLists [ "agent-ctl-work.slice" "agent-ctl-measure.slice" ] (
        lib.unique (
          map (
            name: "agent-ctl-${lib.head (lib.splitString "-" (lib.removePrefix "agent-ctl-" name))}.slice"
          ) (lib.filter (lib.hasPrefix "agent-ctl-") (lib.attrNames runtimeInventory.slices.user))
        )
      );
      # Tool commands: the per-agent command units' leaves (one per command)
      # and the one-command fallback scopes, not the MCP and database
      # services that share agent-tool.slice. Builds: builds run inside
      # nix-daemon.service, so the daemon and every running build die
      # together. The interactive sessions (agent-cli.slice) are never
      # candidates.
      parents =
        map (pool: "${agentSlice}/agent-ctl.slice/${pool}") jobPools
        ++ [
          "${agentSlice}/agent-tool.slice/agent-tool-*.service"
          "${agentSlice}/agent-tool.slice/run-*.scope"
          "/nix.slice/nix-build.slice"
        ];
      arguments =
        lib.concatMap (parent: [
          "--parent"
          parent
        ]) parents
        ++ [
          # The thrash this host froze in (08-27, 10-18, 10-27, 11-15,
          # 11-16, 11-23): zram full, file refaults of 20,000-125,000
          # pages/s, I/O "full" 70-90%, memory pressure only 1-12%. Over
          # 11-15 to 11-26 (77,443 telemetry samples) refaults ran at a
          # median of 4,000-5,600 pages/s and I/O full at 25-36% in normal
          # use, so each figure alone is ordinary here; together, held for
          # 10 s with free swap at most 15%, they first held at 17:01 local
          # on 11-15, two hours and twenty minutes before that freeze ended
          # in a typed reboot.
          "--thrash-refaults"
          "20000"
          "--thrash-io-percent"
          "50"
          "--thrash-swap-free-percent"
          "15"
          "--thrash-seconds"
          "10"
          # A fast memory stall: every task stalled for 300 ms within 2 s.
          # In the minute before the 30 November kill, windows held at most
          # about 80 ms of full stall until 00:17:14, then 160-600 ms up to
          # the 00:17:31 kill. 2 s is the shortest window the kernel accepts.
          "--stall-ms"
          "300"
          "--window-ms"
          "2000"
          # ...with at most 10% (3.2 GiB) available, which 30 November
          # crossed at about 00:17:27. At 20% it fired on the host in normal
          # heavy use (6.1 GiB available, 30 November 05:0x, dry run).
          "--available-percent"
          "10"
          # A group needs this much anonymous memory plus swap, so a new
          # `sleep` or client is never the victim for being new.
          "--min-mib"
          "256"
          # On 30 November the freed memory showed up two seconds after the
          # first victim died, and killing every 0.1 s meanwhile took three
          # bystanders.
          "--settle"
          "3"
        ];
    in
    {
      systemd.services.memory-stall-killer = {
        description = "Kill the newest agent job, tool command or Nix build when the machine stalls on memory";
        wantedBy = [ "multi-user.target" ];
        serviceConfig = {
          ExecStart = lib.escapeShellArgs ([ (lib.getExe package) ] ++ arguments);
          Restart = "always";
          RestartSec = "1s";
          # The kernel's own killer must never take the killer.
          OOMScoreAdjust = -1000;
        }
        // lib.sinnix.mkRuntimeServiceConfig {
          inherit runtimeInventory;
          unit = "memory-stall-killer.service";
        };
      };
    };
} args
