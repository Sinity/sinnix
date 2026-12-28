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
  # One best-effort claim for the compositor and desktop shell together.
  # The same claim on each ancestor is shared, never added across levels.
  desktopProtection.MemoryLow = "2%";

  # Who the kernel kills first when the whole machine runs out: agent jobs,
  # tool commands and units agents start, then agent CLIs, then everything
  # else (the user manager's default, 200). scripts/agent-tool-command,
  # scripts/agent-systemd-run and agentctl's run.py carry the work value.
  agentOomScoreAdjust = {
    cli = 500;
    work = 800;
  };

  poolSlices = lib.mapAttrs' (pool: _: lib.nameValuePair "agent-ctl-${pool}" { });

  # Removing an active slice stops everything inside it. The activation
  # guard refuses that switch. Retire active slices with boot and a reboot.
  # A retired, inactive slice has no processes to stop.
  slices = {
    system = {
      system = { };
      user = desktopProtection;
      nix-build = { };
    };
    user =
      lib.genAttrs [
        "agent-cli"
        "agent-tool"
        "agent-ctl"
        # The retired normal pool still has an active slice. Keep its
        # definition until a boot without that pool (activation guard).
        "agent-ctl-normal"
        # Long-lived services agents use (the gateway's MCP server, the
        # devkit database): inside agent.slice, excluded from pressure relief.
        "agent-service"
        "desktop-shell"
        "background"
        "nix-build"
      ] (_: { })
      // {
        app = { };
        session = desktopProtection;
        desktop = desktopProtection;
        # Yield to other runnable work only under contention.
        agent.CPUWeight = 20;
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
      pools ? { },
    }:
    {
      schema = "sinnix-runtime-inventory-v2";
      slices = slices // {
        user = slices.user // poolSlices pools;
      };
      inherit
        hostname
        units
        mounts
        ;
      observedServices = observedServiceRows units;
      captures = captureRows units captures;
    };
}
