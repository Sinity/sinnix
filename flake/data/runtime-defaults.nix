{ lib }:
let
  surfaceType = surface: if surface.manager == "user" then "user" else surface.kind;

  normalizeSurface =
    surface:
    let
      normalized = {
        manager = "system";
        kind = lib.last (lib.splitString "." surface.unit);
        notifyOnFailure = false;
        captures = [ ];
        activation = {
          mode = "direct";
          publicEndpoint = null;
          backendEndpoint = null;
          idleTimeout = null;
          exclusiveResource = null;
        };
        workload = {
          class = "unclassified";
          rationale = "";
          processMatchers = [ ];
        };
        resources = { };
      }
      // surface;
    in
    normalized
    // {
      effectiveResources = lib.filterAttrs (_: value: value != null) normalized.resources;
    };

  # One lane, normalized for the inventory. Split out of captureRows so the
  # shared capture fields are preserved for both surface-owned and standalone
  # lanes. captureRows adds the declared producer binding without guessing
  # a unit for standalone data.
  captureRow =
    capture:
    {
      inherit (capture) name path;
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
      ) (lib.mapAttrs (_: normalizeSurface) surfaces)
    ))
    ++ map (capture: (captureRow capture) // { producer = null; }) standalone;

  observedServiceRows =
    surfaces:
    lib.mapAttrsToList
      (name: surface: {
        inherit name;
        inherit (surface)
          kind
          manager
          unit
          ;
        workload = surface.workload;
        type = surfaceType surface;
        activationMode = surface.activation.mode;
      })
      (
        lib.filterAttrs (_: surface: surface.notifyOnFailure) (lib.mapAttrs (_: normalizeSurface) surfaces)
      );
in
rec {
  # The one emergency ceiling. Every kind of agent work runs below
  # agent.slice: interactive CLIs (agent-cli.slice), their tool commands and
  # MCP servers (agent-tool.slice) and the agentctl job plane
  # (agent-ctl*.slice). At this ceiling the kernel reclaims, swaps and then
  # kills the largest process inside agent work. The swap limit matters as
  # much as the memory one: zram's compressed pages are charged to no
  # cgroup, so without it agent work could fill the swap device the desktop's
  # cold pages live in. docs/resource-control.md gives the measurement the
  # values come from. Nothing else on the host carries a memory, CPU or I/O
  # policy of Sinnix's own.
  #
  # Every other slice here carries no settings and stays declared because
  # switch-to-configuration stops a unit whose definition disappears, and a
  # stopped slice ends everything in it. Removing one of these names is a
  # `boot` activation followed by a reboot, never a `switch`; the switch
  # operation refuses it (flake/activation-guard.py). agent-ctl-work held
  # the queue daemon until it moved out of agent.slice; a daemon started
  # before that move is still in it.
  slices = {
    system = lib.genAttrs [
      "system"
      "user"
      "nix-build"
    ] (_: { });
    user =
      lib.genAttrs [
        "agent-cli"
        "agent-tool"
        "agent-ctl"
        "agent-ctl-work"
        "agent-ctl-shell"
        "app"
        "session"
        "desktop"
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
      // {
        agent = {
          MemoryMax = "16G";
          MemorySwapMax = "3G";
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
      inherit hostname slices;
      units = lib.mapAttrs (_: normalizeSurface) units;
      inherit mounts;
      observedServices = observedServiceRows units;
      captures = captureRows units captures;
    };
}
