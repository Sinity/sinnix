# Build and Nix daemon policy
#
# Bounds local builds, keeps cache restores parallel, and puts write-heavy
# build scratch under /var/cache, with the device selected by the host.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  username = config.sinnix.user.name;
  retainGenerations = pkgs.writeScript "retain-system-generations" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ./lib/nix-generations.py}
  '';
in
{
  config = {
    nix = {
      settings = {
        auto-optimise-store = true;
        experimental-features = [
          "nix-command"
          "flakes"
          "fetch-tree"
          "cgroups"
        ];
        # Each build runs in its own cgroup (nix-daemon.service/
        # nix-build-uid-<uid>) and the daemon in nix-daemon.service/nix-daemon,
        # so memory-stall-killer and the slice's MemoryMax end one build, not
        # the daemon with every build at once.
        use-cgroups = true;
        accept-flake-config = true;
        trusted-users = [
          username
          "root"
          "@wheel"
        ];
        substituters = [
          "https://sinity.cachix.org"
          "https://nix-community.cachix.org"
          "https://nix-gaming.cachix.org"
          "https://nixpkgs-wayland.cachix.org"
          "https://chaotic-nyx.cachix.org"
          "https://numtide.cachix.org"
          "https://nixpkgs-unfree.cachix.org"
        ];
        trusted-public-keys = [
          "sinity.cachix.org-1:i5YsUuuRv9r790gdwwE+FiJiUcWULV1lEOmKE50Y+TI="
          "nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs="
          "nix-gaming.cachix.org-1:nbjlureqMbRAxR1gJ/f3hxemL9svXaZF/Ees8vCUUs4="
          "nixpkgs-wayland.cachix.org-1:3lwxaILxMRkVhehr5StQprHdEo4IrE8sRho9R9HOLYA="
          "chaotic-nyx.cachix.org-1:HfnXSw4pj95iI/n17rIDy40agHj12WfF+Gqk6SonIT8="
          "numtide.cachix.org-1:2ps1kLBUWjxIneOy1Ik6cQjb41X0iXVXeHigGmycPPE="
          "nixpkgs-unfree.cachix.org-1:hqvoInulhbV4nJ9yJOEr+4wxhDV4xq2d1DK7S6Nj6rs="
        ];
        netrc-file = "/etc/nix/netrc";

        # The overcommit guard is nix-build.slice's memory ceiling (the daemon
        # and every build it spawns run inside it — see Slice= below), not
        # these numbers.
        max-jobs = 2;
        cores = 4;
        builders-use-substitutes = true;
        # Explicit shell and package roots keep their runtime closure.
        keep-outputs = false;
        keep-derivations = true;
        keep-going = false;
        warn-dirty = false;

        http-connections = 16;
        max-substitution-jobs = 8;
        connect-timeout = 5;
        download-attempts = 3;
        narinfo-cache-positive-ttl = 86400;
        narinfo-cache-negative-ttl = 60;

        min-free = 5368709120;
        max-free = 53687091200;
      };

      # Neither idle class: the daemon also serves store queries, devshells
      # and switches, and idle scheduling starved those behind any steady
      # load (multi-minute `nix develop`, store queries over two minutes).
      # Batch CPU keeps it behind interactive work; the build slice supplies
      # CPU weight and memory ceilings.
      daemonCPUSchedPolicy = "batch";

      extraOptions = ''
        build-dir = /var/cache/nix-build
      '';

      gc = {
        automatic = true;
        # Away from midnight, when the realm backup, filesystem index and store walk run.
        dates = "Mon 04:30";
        randomizedDelaySec = "30min";
        options = "";
      };

      # auto-optimise-store hardlinks each path as it is added; a daily full-store pass would contend with GC for I/O.
      optimise.automatic = false;
    };

    # nixpkgs owns the nix-gc unit, so the background class registered for it
    # is applied here. No bandwidth caps: store deletion is btrfs metadata
    # churn written back by the filesystem's own threads, and a capped
    # deleter only stretched a weekly run past four hours.
    systemd.services.nix-gc = {
      preStart = "${retainGenerations} --nix-env ${config.nix.package}/bin/nix-env --apply";
      serviceConfig = lib.sinnix.mkRuntimeServiceConfig {
        runtimeInventory = config.sinnix.runtime.inventory;
        unit = "nix-gc.service";
      };
    };

    # RUSTC_WRAPPER stays unset here: a project shell sets it to use the
    # shared compiler cache server (features/dev/languages.nix).

    systemd.tmpfiles.rules = lib.mkAfter [
      "d /var/cache/nix-build 0755 root root -"
      "d /var/cache/sinex 0775 ${username} users -"
    ];

    systemd.services = {
      sinnix-root-cache-attrs = {
        description = "Prepare root cache directories for write-heavy scratch";
        unitConfig.WantsMountsFor = [ "/var/cache/nix-build" ];
        before = [ "nix-daemon.service" ];
        wantedBy = [ "multi-user.target" ];
        path = [
          pkgs.coreutils
          pkgs.e2fsprogs
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          install -d -m 0755 -o root -g root /var/cache/nix-build
          install -d -m 0775 -o ${username} -g users /var/cache/sinex

          chattr +C /var/cache/nix-build /var/cache/sinex || true
        '';
      };

      nix-daemon = {
        requires = [ "sinnix-root-cache-attrs.service" ];
        after = [ "sinnix-root-cache-attrs.service" ];
        # The host mounts build scratch here independently of the Nix store.
        # The daemon can still answer store requests if the scratch drive fails.
        unitConfig.WantsMountsFor = [ "/var/cache/nix-build" ];
        serviceConfig = {
          # Places the daemon — and every build process it spawns — under the
          # slice's resource policy. flake/data/runtime-defaults.nix is the
          # single source of its CPU weight and memory ceilings; do not
          # duplicate caps here.
          Slice = "nix-build.slice";
          # Builders inherit this: when the kernel's own killer acts, a
          # builder goes before the desktop and services, but after agentctl
          # jobs, ranked with rebuilds (docs/resource-control.md, What is
          # killed).
          OOMScoreAdjust = 850;
        };
      };
    };
  };
}
