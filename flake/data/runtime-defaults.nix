{ lib }:
let
  mkClass = description: serviceConfig: {
    inherit description serviceConfig;
  };

  # The user nix-build.slice holds a rebuild's evaluation (2.5-6.4 GiB);
  # pressure killing would terminate it.
  buildSlicePolicy = {
    IOAccounting = true;
    CPUWeight = 20;
    MemoryHigh = "10G";
    MemoryMax = "12G";
    MemorySwapMax = "4G";
  };
  # Builder memory is independent of the jobs that requested the builds.
  # Keep the failure boundary below the two-build C++ incident (9.9 GiB).
  builderSlicePolicy = {
    IOAccounting = true;
    CPUWeight = 20;
    MemoryMax = "8G";
    MemorySwapMax = "0";
  };

  # The desktop's guarantee in MiB (MemoryMin: never reclaimed). Measured
  # 2026-11-02..16: app.slice p50 3.9G p95 4.6G, session 0.9-1.5G, the shell
  # 1.0G. Beyond its guarantee the desktop competes with unprotected memory,
  # which is almost all agent work.
  desktopMemory = rec {
    chromeMin = 3072;
    appMin = 4096;
    compositorMin = 768;
    sessionMin = 1536;
    shellMin = 1024;
    totalMin = appMin + sessionMin + shellMin;
  };

  # Working sets protected under reclaim. The user and system slices carry
  # their children's protections through the cgroup hierarchy.
  memoryProtection = rec {
    postgresql = 2304;
    sinexd = 1024;
    nats = 128;
    polylogue = 1536;
    sessionProducer = 256;
    beadsServe = 4 * 240;
    userLive = polylogue + sessionProducer + beadsServe;
    systemLive = postgresql + sinexd + nats;
    systemServices = 1024;
    systemCritical = 256;
    captureProducers = 512;
  };
  mib = value: "${toString value}M";

  surfaceType = surface: if surface.manager == "user" then "user" else surface.kind;

  normalizeSurface =
    surface:
    let
      normalized = {
        manager = "system";
        kind = lib.last (lib.splitString "." surface.unit);
        resourceClass = "ordinary";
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

  effectiveSurface =
    resourceClasses: surface:
    let
      normalized = normalizeSurface surface;
      classResources = resourceClasses.${normalized.resourceClass}.serviceConfig or { };
    in
    normalized
    // {
      effectiveResources =
        classResources // lib.filterAttrs (_: value: value != null) normalized.resources;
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
          resourceClass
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
  # Read by the Chrome launcher and the Hyprland unit, which claim their
  # share of the desktop guarantee on their own units.
  inherit desktopMemory;
  inherit memoryProtection;

  classes = {
    ordinary = mkClass "Services without shared resource overrides" { };
    critical = mkClass "Services needed to observe or regain control" {
      Slice = "system-critical.slice";
      Nice = -5;
    };
    background = mkClass "Maintenance that should yield to interaction" {
      Nice = 10;
      CPUWeight = 20;
      MemoryHigh = "1G";
      MemoryMax = "3G";
    };
    # Borg needs about 3 GB for caches; no bandwidth caps, because a capped
    # btrfs writer can hold a transaction that interactive writers wait on.
    backup = mkClass "Snapshot and backup jobs" {
      Slice = "background.slice";
      Nice = 10;
      CPUWeight = 20;
      MemoryHigh = "4G";
      MemoryMax = "8G";
    };
    # Live services and the desktop share priority; bulk work uses a lower class.
    live = mkClass "The live record and its database" {
      Slice = "live.slice";
    };
    capture = mkClass "Long-running capture daemons" {
      Nice = 10;
      MemoryHigh = "6G";
      MemoryMax = "8G";
    };
  };

  slices = {
    system = {
      # Input and other critical system services share this accounted ancestor.
      system = {
        IOAccounting = true;
        MemoryLow = mib memoryProtection.systemServices;
      };
      # The live class's system units (Sinex PostgreSQL, sinexd, NATS, the
      # journald capture). Equal to user.slice for the disk; see the live
      # class.
      live = {
        IOAccounting = true;
        CPUWeight = 400;
        # memory.low is limited by every ancestor, so the live units' own
        # protection counts only up to this slice's.
        MemoryLow = mib memoryProtection.systemLive;
      };
      # memory.min and memory.low are limited by every ancestor. This
      # carries the desktop's guarantee (app, session and shell slices) to
      # the root hierarchy; workstation.nix repeats it on user-<uid>.slice
      # and user@<uid>.service.
      user = {
        IOAccounting = true;
        # Give the desktop equal disk weight with live system services.
        MemoryMin = mib desktopMemory.totalMin;
        # The user manager's live and capture slices are protected only
        # within this. With memory_recursiveprot, protection a child does not
        # use passes to its siblings, agent work included, so this equals
        # the budget lines below it and nothing more: at 14G (a soft Low of
        # 12G for the desktop) agent work inherited most of the slack and the
        # kernel reclaimed Chrome beside it.
        MemoryLow = mib (
          desktopMemory.totalMin + memoryProtection.userLive + memoryProtection.captureProducers
        );
      };
      # Individual units set memory limits; the shared slice yields IO.
      background = {
        CPUWeight = 20;
      };
      # The daemon and every build it runs live here (nix-build.slice is
      # its only child), so this weight is the builds' share at the root
      # level. Builds and devshells are agent work and yield to the desktop.
      nix = {
        IOAccounting = true;
      };
      nix-build = builderSlicePolicy;
      system-critical = {
        IOAccounting = true;
        CPUWeight = 400;
        MemoryLow = mib memoryProtection.systemCritical;
      };
    };
    user = {
      # Every kind of agent work runs below this slice: interactive CLIs,
      # their tool commands and MCP servers, and the agentctl job plane.
      # Only work that can run away has a ceiling: the tool slice and the
      # job plane, each within what the protections leave for agent work
      # (docs/resource-control.md). Interactive
      # sessions have none. When the whole machine stalls on memory,
      # memory-stall-killer ends the newest job, tool command or build;
      # if the kernel's own killer has to act, it picks by score: job units
      # 900, tool commands 800, the CLIs 300.
      # No slice under it has a MemoryHigh. Here a MemoryHigh held runaway
      # allocators, and on the CLI slice every session, throttled for
      # minutes to hours without ever reaching a ceiling, while oomd's
      # pressure rule killed bystanders that were being reclaimed (a build,
      # another session's tool command). At a MemoryMax the kernel reclaims
      # and swaps first and then kills the largest of the highest-scored
      # processes at once.
      agent = {
        IOAccounting = true;
        # Yield under contention to desktop apps and sessions (100) and
        # the shell (400).
        CPUWeight = 60;
        TasksMax = 16384;
      };
      # Interactive agents run here; their tools and declared jobs use sibling slices.
      agent-cli = {
        IOAccounting = true;
        # Above the tools and the job plane, so a coordinator stays
        # responsive during a wave.
        CPUWeight = 100;
        # The sessions' measured p95 (all sessions, 3.0G) stays resident, so
        # reclaim inside the budget lands on jobs and tools first.
        MemoryLow = "3G";
        # No ceiling, no swap limit and no MemoryHigh. A MemoryHigh here
        # held every session asleep for 90 minutes while the kernel evicted
        # and re-read the CLIs' own code; a ceiling would kill a session to
        # protect builds. Runaway work is bounded where it runs (the tool
        # slice and the job plane); memory-stall-killer never chooses a
        # session, and the kernel's killer ranks the CLIs last.
        TasksMax = 8192;
      };
      # Tool commands and MCP servers use a sibling slice with its own
      # ceiling, so a runaway command never counts against the sessions.
      agent-tool = {
        IOAccounting = true;
        # Just below agent-cli.slice, so the coordinator wins CPU contention
        # against its own tools.
        CPUWeight = 90;
        # The ceiling ends a runaway command (the largest at score 800).
        MemoryMax = "5G";
        MemorySwapMax = "2G";
        TasksMax = 8192;
      };
      # The live class's user units (the session producer, Polylogue's live
      # daemon): equal to the desktop slices (300) for the disk, far above
      # agent (25); see the live class.
      live = {
        IOAccounting = true;
        CPUWeight = 200;
        MemoryLow = mib memoryProtection.userLive;
      };
      app = {
        IOAccounting = true;
        CPUWeight = 100;
        # Chrome claims part of this guaranteed memory.
        MemoryMin = mib desktopMemory.appMin;
      };
      session = {
        IOAccounting = true;
        CPUWeight = 100;
        # Hyprland (claiming desktopMemory.compositorMin), kitty, PipeWire and
        # the portals need about 0.9 GiB together.
        MemoryMin = mib desktopMemory.sessionMin;
      };
      # systemd creates this dash-hierarchy parent for desktop-shell.slice.
      # Carry the shell policy to its competition with the other user slices.
      desktop = {
        IOAccounting = true;
        CPUWeight = 400;
        MemoryMin = mib desktopMemory.shellMin;
      };
      # The shell has its own memory protection.
      desktop-shell = {
        IOAccounting = true;
        CPUWeight = 400;
        MemoryMin = mib desktopMemory.shellMin;
      };
      backup = {
        IOAccounting = true;
        CPUWeight = 20;
        MemoryHigh = "8G";
        MemoryMax = "12G";
      };
      # The user capture producers and ActivityWatch. Their working set is
      # protected; the ceiling, six times what they use together, ends a
      # leak or a bulk job started here instead of in the job plane.
      background = {
        IOAccounting = true;
        CPUWeight = 20;
        MemoryLow = mib memoryProtection.captureProducers;
        MemoryMax = "3G";
      };
      # The agentctl job plane: pueued (agent-ctl-work.slice) and every pool
      # slice below it. Pueue group limits control concurrency. The memory
      # ceiling contains work that exhausts the slice.
      agent-ctl = {
        IOAccounting = true;
        # Give queued work enough CPU to make progress alongside the desktop.
        CPUWeight = 90;
        MemoryMax = "18G";
        # A job's own cold pages are cheaper to page than its page cache is to
        # re-read.
        MemorySwapMax = "2G";
      };
      agent-ctl-work = {
        IOAccounting = true;
        CPUWeight = 100;
      };
      # Pueue tasks run in pool slices under the plane's ceiling. A pool sets
      # its own memory limit only where it is tighter than the plane's.
      # Codex workers (`codex` operation): light processes, ~136 MB resident
      # each, that spend most of their time waiting on builds in other pools.
      agent-ctl-codex = {
        IOAccounting = true;
        CPUWeight = 100;
        MemoryHigh = "3G";
        MemoryMax = "4G";
        MemorySwapMax = "1G";
      };
      # Bulk work yields to interactive reads.
      agent-ctl-bulk = {
        IOAccounting = true;
        CPUWeight = 20;
      };
      # Focused Cargo test builds, 2-7 GiB each.
      agent-ctl-normal = {
        IOAccounting = true;
        CPUWeight = 50;
      };
      agent-ctl-interactive = {
        IOAccounting = true;
        CPUWeight = 100;
        MemoryHigh = "2G";
        MemoryMax = "4G";
        MemorySwapMax = "512M";
      };
      # The gateway's shell lanes share this parent by slice-name hierarchy.
      # It hosts no pool; it measures both lanes.
      agent-ctl-shell = {
        IOAccounting = true;
        CPUWeight = 100;
      };
      # Quick reads (rg, sed, git status) come first for CPU and IO; a runaway
      # one is killed at its own ceiling.
      agent-ctl-shell-quick = {
        IOAccounting = true;
        CPUWeight = 200;
        MemoryHigh = "3G";
        MemoryMax = "4G";
        MemorySwapMax = "512M";
      };
      # Long commands and agent CLIs launched from ChatGPT.
      agent-ctl-shell-long = {
        IOAccounting = true;
        CPUWeight = 100;
      };
      # Offloads and copies: the lowest I/O weight in the plane, so builds
      # and interactive reads keep the disk while a copy runs.
      agent-ctl-background = {
        IOAccounting = true;
        CPUWeight = 10;
        MemoryHigh = "4G";
        MemoryMax = "6G";
        MemorySwapMax = "512M";
      };
      # Rust type and lint checks, 3-4 GiB each; their metadata writes take
      # priority over test builds.
      agent-ctl-compile = {
        IOAccounting = true;
        CPUWeight = 100;
        MemorySwapMax = "1G";
      };
      # One benchmark or measurement at a time. Its numbers are only valid on
      # a quiet host, so it runs throttled by nothing but the plane: no
      # pressure kill, ordinary weights. agentctl marks measurement units as
      # the OOM killers' last choice.
      agent-ctl-measure = {
        IOAccounting = true;
        CPUWeight = 100;
      };
      # One full workstation build (`sinnix:build_system`); evaluation runs
      # here, the derivations in the Nix daemon.
      agent-ctl-system-build = {
        IOAccounting = true;
        CPUWeight = 20;
      };
      # The switch commands place their evaluation scope here.
      nix-build = buildSlicePolicy;
    };
  };

  # An agent CLI puts its outermost process in agent-cli.slice unless it is
  # already inside a declared accounting boundary. These are those
  # boundaries: agent-cli.slice is the interactive plane, and agent-ctl.slice
  # is the whole job plane — the coordinator, every pool slice, and the
  # per-task scope that carries a lane's MemoryMax and its cancellation reap.
  # Naming the outer slice rather than each pool keeps a new pool from
  # launching an agent that escapes its own budget. An agent started from a
  # tool command (agent-tool.slice) moves to agent-cli.slice like one started
  # from a terminal.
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

  baseSurfaces = {
    sshd = {
      unit = "sshd.service";
      resourceClass = "critical";
    };
    nix-gc = {
      unit = "nix-gc.service";
      resourceClass = "background";
    };
  };

  mkInventory =
    {
      hostname ? "",
      units ? baseSurfaces,
      mounts ? [ ],
      captures ? [ ],
    }:
    {
      schema = "sinnix-runtime-inventory-v2";
      inherit hostname slices;
      units = lib.mapAttrs (_: effectiveSurface classes) units;
      inherit mounts;
      observedServices = observedServiceRows units;
      captures = captureRows units captures;
    };
}
