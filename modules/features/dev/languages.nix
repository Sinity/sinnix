{
  mkFeatureModule,
  pkgs,
  lib,
  ...
}@args:
mkFeatureModule {
  path = [
    "dev"
    "languages"
  ];
  description = "Programming language toolchains";
  configFn =
    {
      config,
      pkgs,
      lib,
      user,
      helpers,
      ...
    }:
    let
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
      inherit (config.sinnix.paths) cargoCacheRoot uvCacheRoot;
      uid = toString config.users.users.${user}.uid;
      # One compiler cache for every checkout's target, beside them
      # (sinnix-cargo-target selects <root>/<uid>/<checkout>/target).
      sccacheDir = "${cargoCacheRoot}/${uid}/sccache";
      sccacheSocket = "/run/user/${uid}/sccache.sock";
      # The latest release. Sharing Rust results between Git worktrees needs 0.23;
      # nixpkgs has 0.19. Return to pkgs.sccache once it is at least 0.23.
      sccache = pkgs.stdenvNoCC.mkDerivation (finalAttrs: {
        pname = "sccache";
        version = "0.23.0";
        src = pkgs.fetchurl {
          url = "https://github.com/mozilla/sccache/releases/download/v${finalAttrs.version}/sccache-v${finalAttrs.version}-x86_64-unknown-linux-musl.tar.gz";
          hash = "sha256-FKfbvGY5A0GlEHxELQHix5s4TZcw6qXkgMf7t1Ez/ss=";
        };
        installPhase = "install -Dm755 sccache $out/bin/sccache";
        meta.mainProgram = "sccache";
      });
      sccacheClient = lib.getExe sccache;
      cargoTarget = pkgs.writeShellScriptBin "sinnix-cargo-target" ''
        export SINNIX_CARGO_CACHE_ROOT=${lib.escapeShellArg cargoCacheRoot}
        exec ${scriptPkgs.sinnix-cargo-target}/bin/sinnix-cargo-target "$@"
      '';
    in
    lib.mkMerge [
      {
        # A nested subvolume keeps compiler outputs out of the Realm snapshot.
        # Never turn an existing directory into an unbacked cache implicitly.
        systemd.services.sinnix-cargo-cache = {
          description = "Provision the regenerable Cargo cache subvolume";
          wantedBy = [ "multi-user.target" ];
          unitConfig.RequiresMountsFor = [ cargoCacheRoot ];
          after = [ "systemd-tmpfiles-setup.service" ];
          environment = {
            CARGO_CACHE_ROOT = cargoCacheRoot;
            CARGO_CACHE_USER = user;
          };
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            ExecStart = lib.getExe (
              pkgs.writeShellApplication {
                name = "sinnix-cargo-cache";
                runtimeInputs = [
                  pkgs.btrfs-progs
                  pkgs.coreutils
                ];
                text = ''
                  if [ -L "$CARGO_CACHE_ROOT" ]; then
                    echo "Cargo cache root is a symlink: $CARGO_CACHE_ROOT" >&2
                    exit 1
                  fi
                  if [ -e "$CARGO_CACHE_ROOT" ]; then
                    if ! btrfs subvolume show "$CARGO_CACHE_ROOT" >/dev/null 2>&1; then
                      echo "Cargo cache root already exists as an ordinary path; preserve it for reconciliation: $CARGO_CACHE_ROOT" >&2
                      exit 1
                    fi
                  else
                    btrfs subvolume create "$CARGO_CACHE_ROOT"
                  fi
                  chown "$CARGO_CACHE_USER:users" "$CARGO_CACHE_ROOT"
                  chmod 0700 "$CARGO_CACHE_ROOT"
                '';
              }
            );
          };
        };
        # The compiler cache server shared by every build: jobs, worktrees and
        # interactive shells. It must not live inside any of them; a server
        # started by a job's first compilation was ended with that job (and
        # its temp directory, the job's scratch, removed) while other jobs
        # still compiled through it. A project shell routes compilations
        # through it when the variables below name it and the socket exists,
        # and never starts or stops a server itself.
        environment.variables = {
          # The client must speak the protocol of the service using this socket.
          SCCACHE_CLIENT = sccacheClient;
          SCCACHE_DIR = sccacheDir;
          SCCACHE_SERVER_UDS = sccacheSocket;
        };
        systemd.user.services.sccache = {
          description = "Shared Rust compiler cache server";
          wantedBy = [ "default.target" ];
          unitConfig = {
            ConditionUser = user;
            RequiresMountsFor = [ cargoCacheRoot ];
          };
          environment = {
            SCCACHE_DIR = sccacheDir;
            SCCACHE_SERVER_UDS = sccacheSocket;
            # Run the server in the foreground, under this unit.
            SCCACHE_START_SERVER = "1";
            SCCACHE_NO_DAEMON = "1";
            # Never exit for idleness.
            SCCACHE_IDLE_TIMEOUT = "0";
            # One full test build of Polylogue stores 269 MB of entries; at
            # 4G, with about ten live checkouts and several commits a day,
            # the cache sat at its limit and evicted what the next build
            # needed. At 16G, with Sinex, Polylogue and common building in
            # many worktrees, it sat full at a 71% hit rate (2026-12-20).
            # At 64G the last 16G were entries unused for over 3.7 days, on a
            # drive that ran short of space (2026-12-27).
            SCCACHE_CACHE_SIZE = "48G";
            # Temporary files beside the cache, on the same filesystem.
            TMPDIR = "${sccacheDir}-tmp";
            # glibc keeps a heap arena per busy thread and rarely returns
            # them; the server held 1.5 GiB in swap after a day. One fresh
            # check build of polylogue-store left 153-173 MiB peak and
            # 180-220 MiB of heap with default arenas, 41-43 MiB and 25 MiB
            # with two (30 November).
            MALLOC_ARENA_MAX = "2";
          };
          serviceConfig = {
            ExecStartPre = "${pkgs.coreutils}/bin/mkdir -p ${sccacheDir} ${sccacheDir}-tmp";
            ExecStart = sccacheClient;
            # Server errors can include a compiler's complete environment.
            # Clients still receive compiler diagnostics and cache statistics.
            StandardOutput = "null";
            StandardError = "null";
            # Cache misses run rustc in the server's cgroup.
            Slice = "agent.slice";
            OOMScoreAdjust = helpers.data.runtimeDefaults.agentOomScoreAdjust.work;
            OOMPolicy = "kill";
            Restart = "on-failure";
            RestartSec = "2s";
          };
        };
        home-manager.users.${user}.home = {
          # rust-analyzer is the fallback for editors and agent language
          # servers started outside a project environment; inside one, the
          # project toolchain's own rust-analyzer comes first on PATH. The
          # compilers stay per project.
          packages = [
            cargoTarget
            pkgs.rust-analyzer
          ];
        };
      }

      # Nix tooling
      {
        # nixd (not nil): both editors' Nix LSP. Mason cannot provide a working
        # nixd on NixOS, and nixd's flake-aware option completion is the point
        # of an LSP on this machine; nil remains in the sinnix devshell only.
        home-manager.users.${user}.home.packages = with pkgs; [
          nixfmt
          nixd
          nix-diff
        ];
      }

      # The uv cache includes built wheels and their archive entries, so a fresh worktree provisions without building wheels.
      {
        environment.variables = {
          UV_CACHE_DIR = uvCacheRoot;
          UV_LINK_MODE = "clone";
        };
      }

      # uv never removes cache entries itself: every new package version and
      # every uv release (a new bucket version) leaves the old entries in
      # place, and ~/.cache/uv, where tools that do not inherit UV_CACHE_DIR
      # write, had reached 49 GiB of which 43 GiB was dangling. `uv cache
      # prune` keeps every entry an installed wheel still references, so the
      # cache stays warm; it waits for running uv processes rather than
      # pruning under them.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "sinnix-uv-cache-prune";
          description = "Prune dangling uv cache entries";
        }
        {
          manager = "user";
          # A oneshot runs each command in turn.
          execStart = map (dir: "${lib.getExe pkgs.uv} cache prune --cache-dir ${dir}") [
            uvCacheRoot
            "${config.users.users.${user}.home}/.cache/uv"
          ];
          serviceConfig = {
            IOSchedulingClass = "idle";
            TimeoutStartSec = "2h";
          };
          timer = {
            onCalendar = "weekly";
            persistent = true;
            description = "Weekly uv cache prune";
          };
        }
      )

      # Python with common packages
      {
        # The uv cache lives beside the worktrees so venvs clone
        # (reflink) from it instead of copying ~450 MB across devices per
        # worktree. The directory exists before any variable points at it;
        # it is seeded from the warm cache before uv is switched over, since
        # an empty cache source-builds wheels with no published build (the
        # free-threaded duckdb) and that build nearly took the host down.
        systemd.tmpfiles.rules = [ "d ${uvCacheRoot} 0755 ${user} users -" ];
        home-manager.users.${user}.home.packages = [
          (pkgs.python3.withPackages (
            ps: with ps; [
              pip
              ipython
              rich
              click
              questionary
              typer
              tqdm
              tabulate
              httpx
              requests
              beautifulsoup4
              fastapi
              uvicorn
              pydantic
              pydantic-settings
              python-dotenv
              pyyaml
              tiktoken
              gitpython
              black
              mypy
              pytest
              marimo
              litellm
              llm
              openai
              anthropic
              google-genai
            ]
          ))
        ];
      }

      # Node.js
      {
        home-manager.users.${user}.home.packages = with pkgs; [
          nodejs
        ];
      }

      # Database tools
      {
        home-manager.users.${user}.home.packages = with pkgs; [
          sqlite
          sqlite-vec
          turso
          pgcli
        ];
      }

      # AI coding tools
      {
        home-manager.users.${user}.home.packages = [
          pkgs.gh
          pkgs.delta
          pkgs.jetbrains-mono
        ];
      }
    ];
} args
