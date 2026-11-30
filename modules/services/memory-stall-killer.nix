# memory-stall-killer: the machine's one user-space out-of-memory handler.
# When the whole machine stalls for want of memory it kills, whole, the
# newest unit of agent work, or if none qualifies the largest unprotected
# group, then waits for its memory to come back
# (pkgs/memory-stall-killer/memory-stall-killer.c holds the mechanism). The
# kernel's own out-of-memory killer remains underneath.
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
  description = "Kill the newest agent work, or else the largest unprotected group, when the machine stalls on memory";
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
      # services that share agent-tool.slice. Builds: each in its own cgroup
      # under nix-daemon.service (use-cgroups, build-policy.nix); the
      # daemon's own cgroup holds too little memory to qualify. The interactive sessions (agent-cli.slice) are never
      # candidates.
      userManager = "/user.slice/user-${uid}.slice/user@${uid}.service";
      # When no agent work qualifies, the largest group anywhere else is the
      # victim, except in these subtrees, which the machine or its data
      # cannot do without. The browser is not here: outside agent work it
      # is the usual culprit, and ending its unit is what a person would do.
      protected = [
        # PID 1.
        "/init.scope"
        # systemd's own services: the journal, logins, devices, DNS, time.
        "/system.slice/systemd-*.service"
        # The system bus.
        "/system.slice/dbus-broker.service"
        # The graphical login and the text consoles, the ways back in.
        "/system.slice/greetd.service"
        "/system.slice/system-getty.slice"
        # Observing and regaining control: this program, sshd, the keyboard
        # remapper, below and the telemetry collector.
        "/system.slice/system-critical.slice"
        # The live record (Sinex's database, daemon and NATS; Polylogue's
        # live daemon; the session producer): killed mid-write, it loses data.
        "/live.slice"
        "${userManager}/live.slice"
        # Capture producers: an interrupted append loses records.
        "/system.slice/sinex-capture-*.service"
        "/system.slice/sinnix-capture-*.service"
        "${userManager}/background.slice/sinnix-capture-*.service"
        # The login session and the user manager itself.
        "/user.slice/user-${uid}.slice/session-*.scope"
        "${userManager}/init.scope"
        # The compositor, audio, portals and the session bus.
        "${userManager}/session.slice"
        # The desktop shell and the status hub it shows.
        "${userManager}/desktop.slice"
        "${userManager}/app.slice/sinnix-hub-server.service"
        # The terminals the owner types in.
        "${userManager}/app.slice/app-graphical.slice/*kitty*"
      ];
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
        ++ lib.concatMap (path: [
          "--protect"
          path
        ]) protected
        ++ [
          # The thrash this host froze in (11-15, 11-16, 11-23 16:12):
          # file pages re-read from disk with swap nearly full. Replayed
          # over below's per-second record of 1-30 November (60 s windows),
          # no single figure separates those freezes from healthy heavy
          # days: in the freezes refaults ran 22,000-94,000 pages/s (10th
          # percentile) against up to 183,000 (99th) on days without any
          # firing; I/O full, free swap and blocked tasks overlap as well.
          # The conjunction below held for 11.7-59 min on end in each
          # freeze and for at most 4.2 min on any other day (11-06; 3.6 on
          # 11-24, 3.5 on 11-09, 1.1 the night of 11-29), so it must hold for
          # 7 min: 1.7 times the longest healthy run and 1/1.7 of the
          # shortest freeze run.
          "--thrash-seconds"
          "60"
          "--thrash-refaults"
          "40000"
          "--thrash-io-percent"
          "60"
          "--thrash-swap-free-percent"
          "25"
          "--thrash-blocked"
          "20"
          "--thrash-hold"
          "420"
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
          # Whatever the cause, at most 3% (about 1 GiB) available: the
          # kernel's own killer is seconds away, and it would choose by
          # score. On 30 November 1.9 GiB was available at the 00:17:31
          # kill; in the VM check the kernel struck at 0-30 MiB.
          "--floor-available-percent"
          "3"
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
        description = "Kill the newest agent work, or else the largest unprotected group, when the machine stalls on memory";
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
