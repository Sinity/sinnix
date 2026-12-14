{ lib }:
let
  surfaceType = surface: if surface.manager == "user" then "user" else surface.kind;

  # One lane, normalized for the inventory. Split out of captureRows so the
  # shared capture fields are preserved for both surface-owned and standalone
  # lanes. captureRows adds the declared producer binding without guessing
  # a unit for standalone data.
  captureRow =
    capture:
    {
      inherit (capture) name path;
    }
    // lib.optionalAttrs (capture.committedEnvelope or false) {
      committedEnvelope = true;
    }
    // lib.optionalAttrs ((capture.producerOutcome or null) != null) {
      inherit (capture) producerOutcome;
    }
    // lib.optionalAttrs ((capture.producerProgressPath or null) != null) {
      inherit (capture) producerProgressPath;
    }
    // lib.optionalAttrs ((capture.cadenceSeconds or null) != null) {
      expectedCadenceSeconds = capture.cadenceSeconds;
    }
    // lib.optionalAttrs (capture.eventDriven or false) {
      expectedCadence = "event-driven";
    }
    // lib.optionalAttrs ((capture.staleAfterSeconds or null) != null) {
      expectedStaleAfterSeconds = capture.staleAfterSeconds;
    }
    // lib.optionalAttrs ((capture.requiredPayloadFields or [ ]) != [ ]) {
      inherit (capture) requiredPayloadFields;
    }
    // lib.optionalAttrs ((capture.livenessProbe or null) != null) {
      inherit (capture) livenessProbe;
    };

  captureRows =
    surfaces: standalone:
    (lib.concatLists (
      lib.mapAttrsToList (
        name: surface:
        map (
          capture:
          (captureRow capture)
          // {
            producer = {
              surface = name;
              inherit (surface) unit manager;
            };
          }
        ) surface.captures
      ) surfaces
    ))
    ++ map (capture: (captureRow capture) // { producer = null; }) standalone;

  observedServiceRows =
    surfaces:
    lib.mapAttrsToList (name: surface: {
      inherit name;
      inherit (surface)
        kind
        manager
        unit
        ;
      type = surfaceType surface;
      activationMode = surface.activation.mode;
    }) (lib.filterAttrs (_: surface: surface.notifyOnFailure) surfaces);
in
rec {
  # Memory protection and priority (docs/resource-control.md gives each
  # number's measurement). Under memory pressure the kernel reclaims first
  # from what is unprotected: agent work (agent.slice) and file cache. A
  # protection counts only if every ancestor carries one; with
  # memory_recursiveprot a parent's protection that its children do not
  # claim explicitly is shared among them by use. The user tree's protection
  # is therefore the sum of the user slices' own, declared on user.slice
  # here and on user-<uid>.slice and user@<uid>.service in
  # modules/profiles/workstation.nix.
  userSliceMemoryLowMiB = {
    # The operator's applications and the Polylogue daemon, which claims
    # 6 GiB of this on its own unit (hosts/sinnix-prime/default.nix).
    app = 10240;
    # Compositor, Xwayland, PipeWire.
    session = 1024;
    # Desktop shell.
    desktop = 512;
  };
  userTreeMemoryLowMiB = lib.foldl' (sum: mib: sum + mib) 0 (lib.attrValues userSliceMemoryLowMiB);
  # PostgreSQL (1 GiB of shared buffers) and the Sinex daemon, shared by use.
  systemSliceMemoryLowMiB = 2560;
  # Who the kernel kills first when the whole machine runs out: agent jobs,
  # tool commands and units agents start, then agent CLIs, then everything
  # else (the user manager's default, 200). scripts/agent-tool-command,
  # scripts/agent-systemd-run and agentctl's run.py carry the work value.
  agentOomScoreAdjust = {
    cli = 500;
    work = 800;
  };

  # systemd-oomd kills the cgroup under one of these slices with the most
  # reclaim once the slice has stalled on memory for 80% of 60 s. Only
  # disposable agent work is watched: tool commands and the build pools.
  # Agent CLIs, agent-run services (agent-service.slice), measurements,
  # system builds and the desktop are never candidates
  # (modules/profiles/workstation.nix). At 60% of 30 s it killed the agent
  # gateway, the devkit database and a measurement within minutes.
  agentOomKill = {
    ManagedOOMMemoryPressure = "kill";
    ManagedOOMMemoryPressureLimit = "80%";
    ManagedOOMMemoryPressureDurationSec = "60s";
  };
  # Pools whose jobs oomd may kill. A measurement must not die from its
  # neighbours' pressure, and service and system-build jobs are not
  # disposable.
  agentOomKillPools = [
    "codex"
    "bulk"
    "normal"
    "interactive"
    "shell-quick"
    "shell-long"
    "background"
    "compile"
  ];
  # The drive holding agent worktrees, target directories and scratch.
  agentDrive = "/mnt/nvme-1tb";

  # Removing an active slice stops everything inside it. The activation
  # guard refuses that switch. Retire active slices with boot and a reboot.
  # A retired, inactive slice has no processes to stop.
  slices = {
    system = {
      system.MemoryLow = "${toString systemSliceMemoryLowMiB}M";
      user.MemoryLow = "${toString userTreeMemoryLowMiB}M";
      nix-build = { };
    };
    user =
      lib.genAttrs [
        "agent-cli"
        "agent-tool"
        "agent-ctl"
        "agent-ctl-shell"
        # Long-lived services agents use (the gateway's MCP server, the
        # devkit database): inside the agent ceiling, never oomd's victims.
        "agent-service"
        "desktop-shell"
        "background"
        "nix-build"
      ] (_: { })
      // lib.genAttrs (map (pool: "agent-ctl-${pool}") [
        "codex"
        "bulk"
        "normal"
        "interactive"
        "shell-quick"
        "shell-long"
        "background"
        "compile"
        "measure"
        "system-build"
      ]) (_: { })
      // lib.genAttrs (map (pool: "agent-ctl-${pool}") agentOomKillPools) (_: agentOomKill)
      // lib.mapAttrs (
        name: mib:
        {
          MemoryLow = "${toString mib}M";
        }
        # The session and the operator's applications get their reads from
        # the agent drive first: io.latency throttles agent.slice, their
        # sibling, when their latency target is missed. io.weight would need
        # io.cost, which costs throughput on these drives (CPU and I/O).
        // lib.optionalAttrs (name == "app" || name == "session") {
          IODeviceLatencyTargetSec = "${agentDrive} 25ms";
        }
      ) userSliceMemoryLowMiB
      // {
        # Agent work uses idle cores and yields 5:1 to its siblings, the
        # operator's applications and session.
        agent = {
          CPUWeight = 20;
          # The siblings' MemoryLow is best effort under global reclaim.
          # Bound the agent subtree separately (docs/resource-control.md).
          # MemoryHigh throttles and reclaims the subtree before it reaches
          # the hard cap, where it otherwise thrashes without an OOM kill.
          MemoryHigh = "13G";
          MemoryMax = "16G";
          MemorySwapMax = "3G";
        };
        # Commands agents run directly (builds that bypass agentctl's pools)
        # yield CPU and I/O to the job plane and agent CLIs. No MemoryHigh of
        # their own: throttling at 8 GiB raised pressure until oomd killed;
        # agent.slice's 13 GiB throttle bounds them.
        agent-tool = agentOomKill // {
          CPUWeight = 50;
          IOWeight = 50;
        };
      };
  };

  # An agent CLI puts its outermost process in agent-cli.slice unless it is
  # already inside a declared accounting boundary. These are those
  # boundaries: agent-cli.slice is the interactive plane, and agent-ctl.slice
  # is every unit a job's command runs in — each pool slice and the per-task
  # unit that carries its cancellation reap. Naming the outer slice
  # rather than each pool keeps a new pool from launching an agent that
  # escapes its job's cancellation. An agent started from a
  # tool command (agent-tool.slice) moves to agent-cli.slice like one started
  # from a terminal, and so does one started in the queue daemon's own unit
  # (a bare `pueue add`), which is outside agent.slice.
  agentContainedSlices = [
    "agent-cli.slice"
    "agent-ctl.slice"
  ];
  # Shell `case` pattern matched against /proc/self/cgroup. The separators
  # are load-bearing: "agent-ctl-normal.slice" begins with "agent-ctl"
  # without being agent-ctl.slice.
  agentContainedCasePattern = lib.concatMapStringsSep "|" (
    slice: ''*"/${slice}/"*''
  ) agentContainedSlices;

  mkInventory =
    {
      hostname ? "",
      units ? { },
      mounts ? [ ],
      captures ? [ ],
    }:
    {
      schema = "sinnix-runtime-inventory-v2";
      inherit
        hostname
        slices
        units
        mounts
        ;
      observedServices = observedServiceRows units;
      captures = captureRows units captures;
    };
}
