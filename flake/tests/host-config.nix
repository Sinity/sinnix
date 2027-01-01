# Contracts over the machine's own configuration. Checks that inspect
# sinnix-prime read `inputs.self.nixosConfigurations.sinnix-prime`, so the
# tier evaluates the real configuration once rather than rebuilding it.
#
# Test fixtures force module assertions on synthetic configurations; this
# check forces every one on the configuration that is actually deployed,
# which otherwise first meets them in the heavy host build or at switch.
{ inputs, ... }:
{
  perSystem =
    { pkgs, ... }:
    let
      host = inputs.self.nixosConfigurations.sinnix-prime.config;
      failures = builtins.filter (entry: !entry.assertion) host.assertions;
    in
    {
      checks.nix-generation-policy =
        assert host.nix.gc.options == "";
        assert !host.nix.settings.keep-outputs && host.nix.settings.keep-derivations;
        pkgs.runCommand "nix-generation-policy-check" { } ''
          ${pkgs.python3}/bin/python3 ${./nix-generations.py} ${../../modules/lib/nix-generations.py}
          touch "$out"
        '';

      # The shared compiler cache server runs as the host's user unit, and a
      # client given only what the host exports reaches it: the unit's own
      # command and environment, with its paths moved into the build
      # directory, serve Cargo-style Rust requests with artifact notifications.
      checks.compiler-cache-server =
        let
          inherit (inputs.nixpkgs) lib;
          unit = host.systemd.user.services.sccache;
          exported = host.environment.variables;
          # The server's own settings; its paths are moved below.
          environment = lib.filterAttrs (
            name: _: lib.hasPrefix "SCCACHE_" name && name != "SCCACHE_DIR" && name != "SCCACHE_SERVER_UDS"
          ) unit.environment;
        in
        assert exported.SCCACHE_CLIENT == unit.serviceConfig.ExecStart;
        assert exported.SCCACHE_SERVER_UDS == unit.environment.SCCACHE_SERVER_UDS;
        assert exported.SCCACHE_DIR == unit.environment.SCCACHE_DIR;
        assert unit.environment.SCCACHE_IDLE_TIMEOUT == "0";
        assert unit.serviceConfig.StandardOutput == "null" && unit.serviceConfig.StandardError == "null";
        assert lib.elem "default.target" unit.wantedBy;
        pkgs.runCommandCC "compiler-cache-server-check"
          {
            nativeBuildInputs = [ pkgs.rustc ];
          }
          ''
            export HOME="$PWD/home"
            mkdir -p "$HOME" cache tmp
            ${lib.concatStringsSep "\n" (
              lib.mapAttrsToList (name: value: "export ${name}=${lib.escapeShellArg value}") environment
            )}
            export SCCACHE_DIR="$PWD/cache" TMPDIR="$PWD/tmp" SCCACHE_SERVER_UDS=./sccache.sock
            ${unit.serviceConfig.ExecStart} >/dev/null 2>&1 &
            server=$!
            trap 'kill "$server" 2>/dev/null || true; wait "$server" || true' EXIT
            for _ in $(seq 100); do test -S "$SCCACHE_SERVER_UDS" && break; sleep 0.1; done
            test -S "$SCCACHE_SERVER_UDS"
            # The client must not start a server of its own.
            unset SCCACHE_START_SERVER SCCACHE_NO_DAEMON
            echo "pub fn answer() -> u32 { 42 }" > main.rs
            for round in 1 2; do
              mkdir -p "out$round"
              ${exported.SCCACHE_CLIENT} rustc --crate-name main --crate-type lib \
                --error-format=json --json=artifacts --emit=dep-info,metadata,link \
                -C opt-level=0 main.rs --out-dir "out$round" 2>"artifacts$round.json"
              ${pkgs.jq}/bin/jq -se 'any(.[]; .emit == "metadata")' "artifacts$round.json"
              test -s "out$round/libmain.rlib"
            done
            ${exported.SCCACHE_CLIENT} --show-stats --stats-format json > stats.json
            ${pkgs.jq}/bin/jq -e '.stats | .cache_hits.counts.Rust == 1 and .cache_misses.counts.Rust == 1' stats.json
            echo 'compile_error!("diagnostic reached client");' > broken.rs
            if ${exported.SCCACHE_CLIENT} rustc --crate-type lib broken.rs 2>compiler.err; then
              exit 1
            fi
            grep -Fq 'diagnostic reached client' compiler.err
            kill -0 "$server"
            touch "$out"
          '';

      checks.cargo-cache =
        let
          unit = host.systemd.services.sinnix-cargo-cache;
          alternate =
            (inputs.self.nixosConfigurations.sinnix-prime.extendModules {
              modules = [ ({ lib, ... }: { sinnix.paths.developmentVolume = lib.mkForce "/fixture-volume"; }) ];
            }).config;
          selectorFor =
            config:
            builtins.head (
              builtins.filter (
                package: package.name == "sinnix-cargo-target"
              ) config.home-manager.users.${config.sinnix.user.name}.home.packages
            );
        in
        assert unit.environment.CARGO_CACHE_ROOT == "/mnt/nvme-1tb/development/cargo";
        assert
          alternate.systemd.services.sinnix-cargo-cache.environment.CARGO_CACHE_ROOT
          == "/fixture-volume/development/cargo";
        assert unit.serviceConfig.Type == "oneshot";
        assert builtins.elem unit.environment.CARGO_CACHE_ROOT unit.unitConfig.RequiresMountsFor;
        pkgs.runCommand "cargo-cache-check"
          {
            nativeBuildInputs = [
              pkgs.cargo
              pkgs.rustc
              pkgs.python3
              pkgs.bash
              pkgs.coreutils
              pkgs.git
              pkgs.util-linux
              (selectorFor host)
            ];
            provision = unit.serviceConfig.ExecStart;
          }
          ''
            # The fixture substitutes btrfs and chown on PATH, so run the
            # unit's body without its runtimeInputs prefix.
            sed '/^export PATH=/d' "$provision" > provision.sh
            provision="$PWD/provision.sh"
            PYTHONPATH=${../../pkgs/agentctl}:${../../pkgs/sinnix-lib} \
              python ${./cargo_cache.py} "$provision" ${../../scripts/sinnix-cargo-target} ${../../scripts/sinnix-direnvrc}
            explicit="$TMPDIR/explicit-target"
            test "$(CARGO_TARGET_DIR="$explicit" sinnix-cargo-target)" = "$explicit"
            test ! -e "$explicit"
            if env -u CARGO_TARGET_DIR ${selectorFor alternate}/bin/sinnix-cargo-target >target.out 2>target.err; then
              echo "unprovisioned alternate root was accepted" >&2
              exit 1
            fi
            test "$(cat target.err)" = "Cargo cache subvolume is not provisioned: /fixture-volume/development/cargo"
            touch "$out"
          '';

      checks.transmission-sparsify =
        let
          unit = host.systemd.services.transmission-sparsify;
        in
        assert unit.serviceConfig.RuntimeDirectory == "transmission-sparsify";
        assert unit.serviceConfig.RuntimeDirectoryMode == "0700";
        pkgs.runCommand "transmission-sparsify-state-check"
          {
            nativeBuildInputs = [
              pkgs.python3
              pkgs.bash
              pkgs.coreutils
            ];
            startScript = unit.serviceConfig.ExecStart;
            stopScript = unit.serviceConfig.ExecStopPost;
          }
          ''
            # The fixture substitutes systemctl and fallocate on PATH, so run
            # the unit's bodies without their runtimeInputs prefix.
            sed '/^export PATH=/d' "$startScript" > start.sh
            sed '/^export PATH=/d' "$stopScript" > stop.sh
            startScript="$PWD/start.sh"
            stopScript="$PWD/stop.sh"
            python ${./transmission_sparsify.py} "$startScript" "$stopScript"
            touch "$out"
          '';

      checks.journal-source =
        assert host.fileSystems."/var/log/journal".device == "/mnt/nvme-1tb/state/journal";
        assert builtins.elem "/mnt/nvme-1tb" host.fileSystems."/var/log/journal".depends;
        assert builtins.elem "bind" host.fileSystems."/var/log/journal".options;
        # The rendered file is what journald reads: check the retention keys
        # there, and that no module adds a journald.conf.d drop-in that could
        # override them.
        assert
          let
            inherit (inputs.nixpkgs) lib;
            lines = lib.splitString "\n" host.environment.etc."systemd/journald.conf".text;
            has = line: builtins.elem line lines;
          in
          has "MaxRetentionSec=0"
          && has "SystemMaxUse=24G"
          && has "SystemKeepFree=64G"
          && has "SystemMaxFiles=100000"
          && has "SystemMaxFileSize=128M";
        assert
          builtins.filter (name: inputs.nixpkgs.lib.hasPrefix "systemd/journald.conf.d/" name) (
            builtins.attrNames host.environment.etc
          ) == [ ];
        pkgs.runCommand "journal-source-check" { } "touch $out";

      checks.ai-control-cli =
        pkgs.runCommand "ai-control-cli"
          {
            nativeBuildInputs = [
              pkgs.python3
              pkgs.bash
              pkgs.jq
              pkgs.gnugrep
              pkgs.gawk
              pkgs.gnused
              pkgs.coreutils
            ];
          }
          ''
            python ${./ai_control_cli.py} ${../../scripts/sinnix-ai}
            touch "$out"
          '';

      checks.ai-models-cli = pkgs.runCommand "ai-models-cli" { nativeBuildInputs = [ pkgs.python3 ]; } ''
        python ${./ai_models_cli.py} ${../../scripts/sinnix-ai-models}
        touch "$out"
      '';

      checks.agentctl-boot-operation =
        let
          descriptor = builtins.fromTOML (builtins.readFile ../../.agentctl/project.toml);
          boot = descriptor.operations.boot;
          policy =
            operation:
            builtins.removeAttrs operation [
              "description"
              "exec"
            ];
        in
        assert descriptor.environment.kind == "nix-develop";
        assert boot.exec == [ "boot" ];
        assert policy boot == policy descriptor.operations.switch;
        pkgs.runCommand "agentctl-boot-operation" { } "touch $out";

      checks.xiaomi-cloud-owner-lock =
        let
          unit = host.systemd.user.services.sinnix-capture-xiaomi-cloud;
          recovery =
            (builtins.fromTOML (builtins.readFile ../../.agentctl/project.toml))
            .operations.xiaomi_cloud_backfill;
          inherit (inputs.nixpkgs) lib;
        in
        # The package's executable takes the state's sync lock itself
        # (pkgs/sinnix-capture-xiaomi-cloud/pkg.nix), so the timer and the
        # backfill operation both run it unwrapped and serialize on it.
        assert lib.hasSuffix "/bin/sinnix-capture-xiaomi-cloud" unit.serviceConfig.ExecStart;
        assert
          lib.take 2 (lib.reverseList recovery.exec) == [
            "capture-xiaomi-cloud"
            "sinnix"
          ];
        assert builtins.elem "XIAOMI_CLOUD_WINDOW_DAYS=35" recovery.exec;
        pkgs.runCommand "xiaomi-cloud-owner-lock" { } "touch $out";

      checks.hub-http-boundary =
        let
          service = host.home-manager.users.${host.sinnix.user.name}.systemd.user.services.sinnix-hub;
          command = builtins.head service.Service.ExecStart;
          resolverCommand = service.Service.ExecStartPre;
          resolver = builtins.appendContext (builtins.head (inputs.nixpkgs.lib.splitString " " resolverCommand)) (
            builtins.getContext resolverCommand
          );
          caddyfile = builtins.appendContext (builtins.elemAt (builtins.match ".*--config ([^ ]+) .*" command) 0) (
            builtins.getContext command
          );
        in
        pkgs.runCommand "hub-http-boundary"
          {
            nativeBuildInputs = [
              pkgs.python3
              pkgs.caddy
            ];
            inherit caddyfile resolver;
          }
          ''
            python ${./hub_http_boundary.py} "$caddyfile" "$resolver"
            touch "$out"
          '';

      # Each task store's Dolt owner names its port wherever bd looks first:
      # the start step sets `listener.port` in the data directory's server
      # config when that file exists (keeping the rest) and creates none,
      # and it names the same directory and port as the unit's environment.
      checks.beads-dolt-listener-port =
        let
          inherit (inputs.nixpkgs) lib;
          services = host.home-manager.users.${host.sinnix.user.name}.systemd.user.services;
          stores = lib.filterAttrs (
            _: entry: entry.taskAuthority != null && entry.taskAuthority.servePort != null
          ) host.sinnix.projects.entries;
          step =
            project: entry:
            let
              service = services."beads-dolt-${project}".Service;
              command = builtins.elemAt service.ExecStartPre 1;
              words = lib.splitString " " command;
              port = lib.removePrefix "BEADS_DOLT_SERVER_PORT=" (
                lib.findFirst (lib.hasPrefix "BEADS_DOLT_SERVER_PORT=") "" service.Environment
              );
            in
            assert builtins.length words == 3;
            assert builtins.elemAt words 1 == entry.taskAuthority.database;
            assert port != "" && builtins.elemAt words 2 == port;
            {
              script = builtins.appendContext (builtins.head words) (builtins.getContext command);
              inherit port;
            };
          steps = lib.mapAttrsToList step stores;
        in
        assert builtins.length steps == 4;
        pkgs.runCommand "beads-dolt-listener-port"
          {
            nativeBuildInputs = [ pkgs.yq-go ];
          }
          (
            lib.concatMapStrings (s: ''
              dir="$(mktemp -d)"
              ${s.script} "$dir/absent" ${s.port}
              test ! -e "$dir/absent/config.yaml"
              mkdir "$dir/stale" "$dir/bare"
              printf '%s\n' '# written by an earlier server' 'log_level: warning' \
                'listener:' '  host: 127.0.0.1' '  port: 33473' >"$dir/stale/config.yaml"
              printf 'log_level: warning\n' >"$dir/bare/config.yaml"
              ${s.script} "$dir/stale" ${s.port}
              ${s.script} "$dir/bare" ${s.port}
              test "$(yq '.listener.port' "$dir/stale/config.yaml")" = ${s.port}
              test "$(yq '.listener.host' "$dir/stale/config.yaml")" = 127.0.0.1
              test "$(yq '.log_level' "$dir/stale/config.yaml")" = warning
              grep -q '^# written by an earlier server' "$dir/stale/config.yaml"
              test "$(yq '.listener.port' "$dir/bare/config.yaml")" = ${s.port}
            '') steps
            + ''
              touch "$out"
            ''
          );

      checks.sinex-maintenance-hold =
        let
          inherit (inputs.nixpkgs) lib;
          scheduled = [
            "sinex-backup"
            "sinex-backup-restore-check"
            "btrbk-development"
          ];
          services = scheduled ++ [
            "postgresql"
            "postgresql-setup"
            "sinex-db-setup"
            "sinex-schema-upgrade"
            "sinex-nats"
            "sinexd"
            "sinex-backup-init"
          ];
          condition = lib.hasInfix "ConditionPathExists=!/var/lib/sinex-current/maintenance-hold";
          held =
            name:
            let
              text = host.systemd.units.${name}.text;
            in
            condition text && lib.hasInfix "RequiresMountsFor=/var/lib/sinex-current" text;
          # The nightly run backs up other drives as well.
          nightly =
            unit:
            let
              text = host.systemd.units."borgbackup-drain-coordinator.${unit}".text;
            in
            condition text
            && lib.hasInfix "WantsMountsFor=/var/lib/sinex-current" text
            && !lib.hasInfix "RequiresMountsFor=/var/lib/sinex-current" text;
        in
        assert nightly "service" && nightly "timer";
        assert lib.all (name: held "${name}.service") services;
        assert lib.all (name: held "${name}.timer") scheduled;
        assert lib.all (unit: lib.hasInfix "X-StopIfChanged=false" unit.text) [
          host.systemd.units."sinex-db-setup.service"
          host.systemd.units."sinex-nats.service"
          host.systemd.units."sinexd.service"
          host.systemd.units."sinex-capture-journald.service"
          host.systemd.user.units."sinex-session.service"
        ];
        assert !condition host.systemd.units."sinex-capture-journald.service".text;
        assert !condition host.systemd.user.units."sinex-session.service".text;
        pkgs.runCommand "sinex-maintenance-hold" { } "touch $out";

      checks.sinnix-prime-assertions =
        if failures == [ ] then
          pkgs.runCommand "sinnix-prime-assertions" { } ''
            touch "$out"
          ''
        else
          throw "sinnix-prime fails ${toString (builtins.length failures)} assertion(s):\n${
            inputs.nixpkgs.lib.concatMapStringsSep "\n" (entry: "  - ${entry.message}") failures
          }";

      # Workstation networking resilience and hardening: direct OpenAI egress
      # (no loopback proxy tunnel), router-primary DNS with DoT-capable public
      # failover, stale cache retention, declarative wired priority, and host
      # network stack hardening sysctls.
      checks.networking-hardening =
        let
          resolve = host.services.resolved.settings.Resolve;
          eth = host.networking.networkmanager.ensureProfiles.profiles.ethernet-lan;
          sysctl = host.boot.kernel.sysctl;
          codexWrapper = host.home-manager.users.${host.sinnix.user.name}.home.file.".local/bin/codex".text;
        in
        assert resolve.DNSOverTLS == "opportunistic";
        assert resolve.StaleRetentionSec == "1h";
        assert resolve.FallbackDNS != "";
        assert resolve.LLMNR == false && resolve.MulticastDNS == false;
        assert eth.connection.interface-name == "enp6s0";
        assert eth.connection.autoconnect == true;
        assert eth.connection.autoconnect-priority == 100;
        assert eth.connection.dns-over-tls == 0;
        assert eth.ipv4.dns == "192.168.1.1;1.1.1.1;9.9.9.9;";
        assert eth.ipv4.route-metric == 100;
        assert eth.ipv6.ignore-auto-dns == true;
        assert sysctl."net.ipv4.conf.all.rp_filter" == 2;
        assert sysctl."net.ipv4.conf.all.accept_redirects" == 0;
        assert sysctl."net.ipv6.conf.all.accept_redirects" == 0;
        assert sysctl."net.ipv4.tcp_syncookies" == 1;
        assert !(host.systemd.services ? proton-openai-wg);
        assert !(host.systemd.services ? proton-openai-proxy);
        assert !(host.environment.etc ? "sinnix/openai-proxy-url");
        assert !(host.environment.etc ? "sinnix/openai-proxy.pac");
        assert !(inputs.nixpkgs.lib.hasInfix "openai-proxy-url" codexWrapper);
        pkgs.runCommand "networking-hardening-check" { } ''
          touch "$out"
        '';
    };
}
