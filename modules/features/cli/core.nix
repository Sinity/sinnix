{ pkgs, mkFeatureModule, ... }@args:
mkFeatureModule {
  path = [
    "cli"
    "core"
  ];
  description = "Core CLI environment";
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
      userRuntimeDirectory = "/run/user/${toString config.users.users.${user}.uid}";
      inherit (config.sinnix.paths) worktreeRoot;
    in
    lib.mkMerge [
      {
        environment.systemPackages =
          (with pkgs; [
            git
            repomix
            difftastic
            bubblewrap
            unzip
            wget
            # age: same crypto as agenix. Kept system-wide so the master-key
            # escrow blob (knowledgebase docs/sinnix-key-recovery.md) can be
            # decrypted during disaster recovery without fetching tools.
            age
            eza
            bat
            fd
            lnav
            dua
            bandwhich
            micro
            bottom
            gping
            doggo
            dust
            arp-scan
            nmap
          ])
          # `sinnix` -- discoverable entry point over the whole packaged script
          # registry (`sinnix help`, `sinnix <name> [args...]`).
          ++ [ scriptPkgs.sinnix ];

        programs = {
          zsh.enable = true;

          gnupg.agent = {
            enable = true;
            enableSSHSupport = true;
            # Effectively-infinite SSH cache TTLs. gpg-agent re-prompts through
            # pinentry once its cache expires (upstream: 30 minutes soft, 2 hours
            # hard), which interrupts unattended work and protects nothing here:
            # local agents already have sudo NOPASSWD and nix trusted-users, and
            # ~/.ssh/id_ed25519 is unencrypted on disk. The agent itself must
            # stay — it holds the nixos-anywhere deploy keys, which have no file
            # backing under ~/.ssh and would be destroyed by clearing it.
            settings = {
              default-cache-ttl-ssh = 34560000;
              max-cache-ttl-ssh = 34560000;
            };
          };
        };

        systemd.coredump = {
          settings.Coredump = {
            Storage = "none";
            ProcessSizeMax = "128M";
            ExternalSizeMax = "0";
            JournalSizeMax = "8M";
          };
        };
        services.atd.enable = true;

        sinnix.persistence.home.directories = [ ".local/share/pueue" ]; # queue state and logs

        # Disable GNOME keyring - using GPG agent for SSH key management instead
        services.gnome.gnome-keyring.enable = lib.mkForce false;

        # Prevent PAM from starting keyring on login (conflicts with gpg-agent SSH)
        security.pam.services.login.enableGnomeKeyring = lib.mkForce false;

        # Drop pam_lastlog2 from the login stack: it issues a root-SSD SQLite
        # write on every session open, and its SQLite access has no busy
        # timeout, so concurrent agent session storms fail PAM session setup
        # outright. (mkForce: upstream pam.nix asserts enable = true.)
        security.pam.services.login.rules.session.lastlog.enable = lib.mkForce false;

        home-manager.users.${user} =
          {
            lib,
            pkgs,
            config,
            ...
          }:
          {
            # Lifecycle events come from `agentctl-run` alone (started and
            # finished `queue-task` records in the shared spool); pueue runs
            # no completion callback.
            services.pueue = {
              enable = true;
              # System services running as this user do not inherit XDG_RUNTIME_DIR.
              settings.shared.runtime_directory = userRuntimeDirectory;
            };
            # Worktrees for every repo land under the declared worktree root as
            # <repo>-<branch>; project hooks live in each repo's .config/wt.toml.
            # A removed worktree takes its compiler target with it: the target
            # lives in the Cargo cache subvolume, keyed by the checkout path.
            xdg.configFile."worktrunk/config.toml".text = ''
              worktree-path = "${worktreeRoot}/{{ repo }}-{{ branch | sanitize }}"

              [list]
              json-schema = 2

              [remove]
              delete-branch = true

              [post-remove]
              build-output = "if command -v sinnix-cargo-target >/dev/null; then sinnix-cargo-target --release {{ worktree_path }}; fi"
            '';
            systemd.user.services.pueued = {
              # No Slice=: the unit stays in app.slice like any user service,
              # outside agent.slice. The daemon and each task's `agentctl-run`
              # wrapper, its child in this unit, record what a job did; the
              # job's command runs in a unit of its own in the pool's slice,
              # which the out-of-memory killer picks first (OOMScoreAdjust=800),
              # never the daemon, whose death would mark every running task
              # Killed with its outcome unrecorded. The wrapper holds no job
              # output (docs/agentctl.md).
              # state.json carries every task's full client environment; an
              # interactive `pueue add` writes the shell's API keys into it.
              Service.UMask = "0077";
              # A selected verify with eight xdist workers plus testmon fingerprinting
              # exhausted 65,536 descriptors; tasks inherit this limit.
              Service.LimitNOFILE = 524288;
              # A daemon restart marks every running task Killed and pauses
              # groups with queued tasks; a switch must not do that.
              Unit.X-RestartIfChanged = false;
              Unit.X-StopIfChanged = false;
              # Groups live in daemon state, not in the config file:
              # agentctl-pools.service applies the declared parallelism to this
              # daemon whenever it starts and whenever the declaration changes.
            };
            home.packages = lib.mkAfter (
              with pkgs;
              [
                # Agent tools for worktree lifecycle and the bounded job queue.
                worktrunk
                pueue
                nix-output-monitor
                nvd
                cachix
                nix-direnv
                killall
                procps
                procs
                psmisc
                iotop
                entr
                file
                tldr
                xdg-utils
                xxd
                jq
                fzf
                bc
                at
                speedtest-cli
                stress-ng
                glances
                fio
              ]
            );

            programs.direnv = {
              enable = true;
              silent = true;
              config.global = {
                warn_timeout = "30s";
              };
              config.whitelist.prefix = [ "/" ];
            };

            xdg.configFile."direnv/direnvrc".text = builtins.readFile ../../../scripts/sinnix-direnvrc;

            programs.ssh = {
              enable = true;
              enableDefaultConfig = false;
              settings = {
                # "yes" would import every key ssh touches into gpg-agent's
                # keystore, and gpg-agent will not accept a key without imposing
                # a passphrase on it — one pinentry dialog per new host. ssh
                # reads the unencrypted IdentityFile directly instead; the agent
                # keeps serving the keys already in it.
                "*".AddKeysToAgent = "no";
                # GitHub automation must never depend on gpg-agent cache state or
                # pinentry. The dedicated transport key is unencrypted and
                # intentionally available to unattended local agents.
                "github.com" = {
                  HostName = "github.com";
                  User = "git";
                  IdentityFile = "/home/sinity/.ssh/id_ed25519";
                  IdentitiesOnly = true;
                  IdentityAgent = "none";
                  BatchMode = true;
                  AddKeysToAgent = "no";
                };
                "sinnix-gw" = {
                  HostName = "192.168.1.1";
                  User = "root";
                };
                "sinnix-gw.lan" = {
                  HostName = "192.168.1.1";
                  User = "root";
                };
                # Phone (Redmi Note 11) over the tailnet, Termux sshd. The user
                # is Termux's per-install Android UID, not a stable name.
                # Its address comes from tailscaled's peer table, not this
                # public repository; MagicDNS is off on this host.
                "phone" = {
                  HostName = "redmi-note-11-1";
                  ProxyCommand = "${pkgs.bash}/bin/bash -c 'exec ${pkgs.netcat-openbsd}/bin/nc \"$(${pkgs.tailscale}/bin/tailscale ip -4 %h)\" %p'";
                  User = "u0_a460";
                  Port = 8022;
                  ServerAliveInterval = 30;
                };
              };
            };

            # Desktop -> phone clipboard push. One-way only: Android blocks
            # clipboard READS from a backgrounded app (see the header comment in
            # scripts/sinnix-phone). wl-paste --watch blocks on clipboard change,
            # so this is push-triggered, not a poll loop.
            systemd.user.services.sinnix-phone-clip-watch = {
              Unit = {
                Description = "Push desktop clipboard changes to the phone over the tailnet";
                After = [ "graphical-session.target" ];
                PartOf = [ "graphical-session.target" ];
              };
              Service = {
                Type = "simple";
                ExecStart = "${scriptPkgs.sinnix-phone}/bin/sinnix-phone clip-watch";
                Restart = "on-failure";
                RestartSec = "10s";
              };
              Install.WantedBy = [ "graphical-session.target" ];
            };

            programs.bat = {
              enable = true;
              config.pager = "less -FR";
              # theme: set by stylix (stylix.targets.bat)
            };

            programs.broot = {
              enable = true;
              # Home Manager owns ~/.config/broot; the custom skin, modal mode,
              # special paths, and verbs stay in the dots JSON source.
              settings = builtins.fromJSON (builtins.readFile ../../../dots/broot/conf.hjson);
            };

            programs.btop = {
              enable = true;
              settings = {
                vim_keys = true;
                update_ms = 2000;
                show_cpu_freq = true;
                show_gpu = true;
                mem_graphs = true;
                proc_sorting = "cpu descending";
                proc_filter = true;
                tree_view = true;
                proc_gradient = true;
                proc_per_core = true;
                proc_mem_bytes = true;
                proc_left = true;
                proc_aggregate = true;
                cpu_graph_upper = "total";
                cpu_graph_lower = "user";
                cpu_invert_lower = true;
                show_uptime = true;
                check_temp = true;
              };
            };
          };
      }
    ];
} args
