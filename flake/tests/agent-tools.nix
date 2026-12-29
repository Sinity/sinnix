# Agent CLI wrapper / MCP profile runtime checks (Claude, Codex, Pi, Hermes).
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    {
      system,
      # The packaged binary, not a copy of the source with a hand-patched
      # shebang: the wrapper and the withPackages interpreter that discovery
      # builds are part of what these fixtures are testing, and a fixture that
      # rebuilds them itself passes while the real command is broken.
      sinnixScriptRegistry,
      ...
    }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      sinexProbe = pkgs.writeShellScriptBin "sinexctl" ''
        printf '%s\n' "''${SINEX_TOKEN_FILE:-native-client-default}" "$SINEX_ENDPOINT" "$@"
      '';
      sinexLauncher =
        pkgs.writeScript "mcp-sinex-fixture"
          (import ../../modules/features/dev/agents/mcp-tools.nix {
            inherit lib pkgs inputs;
            scriptPkgs = { };
            config.services.sinex = {
              package = sinexProbe;
              stateDir = "/var/lib/fixture/current-generation";
            };
          }).mcpSinexText;
      headlessSinexLauncher =
        pkgs.writeScript "mcp-sinex-headless-fixture"
          (import ../../modules/features/dev/agents/mcp-tools.nix {
            inherit lib pkgs;
            inputs.sinex.packages.${system}.sinexctl = sinexProbe;
            scriptPkgs = { };
            config = { };
          }).mcpSinexText;
      sinexMcpBinding = pkgs.runCommand "sinex-mcp-binding" { } ''
        env -u SINEX_TOKEN_FILE -u SINEX_ENDPOINT ${sinexLauncher} fixture-argument > actual
        printf '%s\n' /var/lib/fixture/current-generation/tokens/agent.token \
          http://127.0.0.1:7171 mcp fixture-argument > expected
        cmp expected actual
        SINEX_TOKEN_FILE=/fixture/explicit.token SINEX_ENDPOINT=unix:/fixture/explicit.sock \
          ${sinexLauncher} explicit-argument > actual
        printf '%s\n' /fixture/explicit.token unix:/fixture/explicit.sock \
          mcp explicit-argument > expected
        cmp expected actual
        env -u SINEX_TOKEN_FILE -u SINEX_ENDPOINT ${headlessSinexLauncher} --help > actual
        printf '%s\n' native-client-default http://127.0.0.1:7171 mcp --help > expected
        cmp expected actual
        touch "$out"
      '';
      polylogueSentinelDataDir = "/tmp/sinnix-polylogue-agent-tools-sentinel";
      runtimeDefaults = import ../data/runtime-defaults.nix { inherit lib; };
      mcpRegistry = import ../data/mcp-registry.nix { inherit lib; };
      inherit (testLib.sharedSpecialArgs.helpers.data) agentProfiles ports;
      # Every registry profile and Pi preset must produce an installed wrapper.
      piPresetNames = map (name: lib.removeSuffix ".json" name) (
        lib.filter (name: lib.hasSuffix ".json" name) (
          lib.attrNames (builtins.readDir ../../dots/pi/presets)
        )
      );
      laneWrapperFiles = map (binName: ".local/bin/${binName}") (
        (map (profile: profile.binName) (lib.attrValues agentProfiles.claudeProfiles))
        ++ (map (name: "hermes-${name}") (lib.attrNames agentProfiles.hermesProfiles))
        ++ [
          "codex"
          "pi"
          "hermes"
        ]
        ++ (map (name: "pi-${name}") piPresetNames)
      );
      # Each profile's wrapper must honour the registry entry it was rendered
      # from: the MCP config file its profile selects and the profile marker
      # the hooks branch on.
      claudeLaneWrapperChecks = lib.concatStringsSep "\n" (
        lib.mapAttrsToList (
          name: profile:
          let
            wrapper = ''"$HOME/.local/bin/${profile.binName}"'';
          in
          ''
            grep -Fq 'MCP_CONFIG="$HOME/.config/claude/${profile.mcpConfigName}.json"' ${wrapper}
            grep -Fq 'export SINNIX_CLAUDE_PROFILE=${name}' ${wrapper}
            grep -Fq 'export CLAUDE_CONFIG_DIR="''${CLAUDE_CONFIG_DIR:-$HOME/.config/claude}"' ${wrapper}
          ''
        ) agentProfiles.claudeProfiles
      );
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib)
        evalTestSpec
        mkFeatureTest
        mkHmRuntimeCheck
        ;

      devAgentToolsRuntimeSpec = mkFeatureTest {
        name = "dev-agent-tools-runtime";
        feature = "sinnix.features.dev.agentTools.enable";
        extraModules = [
          (_: {
            sinnix.features.dev.shell.enable = true;
            sinnix.features.dev.mcp-servers.enable = true;
            sinnix.services.polylogue.dataHome = "${polylogueSentinelDataDir}/data";
          })
        ];
        assertions =
          config:
          let
            hm = config.home-manager.users.${config.sinnix.user.name};
            inherit (config.environment) etc;
            codexWrapperText = hm.home.file.".local/bin/codex".text or "";
          in
          [
            {
              assertion = !(builtins.elem ".claude.json" config.sinnix.persistence.home.files);
              message = "Claude's atomically replaced global JSON must not be a single-file bind mount.";
            }
            {
              assertion =
                (hm.home.sessionVariables.CLAUDE_CONFIG_DIR or null) == "${hm.home.homeDirectory}/.config/claude";
              message = "Claude global config must live inside its persisted directory.";
            }
            {
              assertion = !(hm.xdg.configFile ? "claude/settings.json");
              message = "Claude settings.json must not be managed through Home Manager xdg.configFile.";
            }
            {
              assertion = lib.hasInfix "export PATH=\"$HOME/.local/bin:" codexWrapperText;
              message = "the Codex wrapper must resolve nested codex calls through ~/.local/bin before its private npm prefix";
            }
            {
              assertion = builtins.hasAttr ".config/claude/agents" hm.home.file;
              message = "Claude agent definitions must be linked as one directory from the shared dots tree.";
            }
            {
              assertion = etc."codex/config.toml".enable && etc."codex/config.toml".target == "codex/config.toml";
              message = "Codex defaults and MCP servers must be installed as /etc/codex/config.toml.";
            }
            {
              assertion = lib.all (rule: builtins.elem rule config.systemd.tmpfiles.rules) [
                "d ${config.sinnix.paths.codexStateRoot} 0700 ${config.sinnix.user.name} users -"
                "d ${config.sinnix.paths.codexStateRoot}/logs 0700 ${config.sinnix.user.name} users -"
                "d ${config.sinnix.paths.codexStateRoot}/home 0700 ${config.sinnix.user.name} users -"
                "d ${config.sinnix.paths.codexStateRoot}/sqlite 0700 ${config.sinnix.user.name} users -"
                "h ${config.sinnix.paths.codexStateRoot}/sqlite - - - - +C"
              ];
              message = "Codex home, SQLite state and logs must have private, user-owned state directories.";
            }
            {
              assertion =
                (config.fileSystems."/home/${config.sinnix.user.name}/.codex".device or null)
                == "${config.sinnix.paths.codexStateRoot}/home";
              message = "Codex home must be bound from its declared storage volume.";
            }
            {
              assertion =
                let
                  # Every role the Codex config names, read from the config
                  # itself rather than restated here.
                  roleFiles = lib.mapAttrsToList (_: role: role.config_file) (
                    lib.filterAttrs (_: role: builtins.isAttrs role && role ? config_file)
                      (builtins.fromTOML (builtins.readFile ../../dots/codex/config.toml)).agents
                  );
                in
                roleFiles != [ ]
                && builtins.all (
                  file:
                  (config.environment.etc."codex/${file}".source or null)
                  == "${config.sinnix.paths.dotsRoot}/codex/${file}"
                  && builtins.pathExists (../../dots/codex + "/${file}")
                  && builtins.hasAttr ".codex/${file}" hm.home.file
                ) roleFiles;
              message = "Every agent role in dots/codex/config.toml must exist and resolve beside the system Codex config and in the Codex home through a live dots link.";
            }
            {
              assertion =
                etc."codex/hooks.json".enable
                && etc."codex/hooks.json".target == "codex/hooks.json"
                && !(hm.home.file ? ".codex/hooks.json");
              message = "Codex hooks must load from the system layer alone: there they are managed policy, and a second copy in the Codex home would run every hook twice once trusted.";
            }
            {
              assertion = builtins.hasAttr ".agents/skills" hm.home.file;
              message = "Native Codex skill discovery must link ~/.agents/skills to the live shared root.";
            }
            {
              assertion =
                let
                  skillsActivation = hm.home.activation.codexSkills.data or "";
                in
                lib.hasInfix "run rm" skillsActivation
                && lib.hasInfix "run mkdir" skillsActivation
                && lib.hasInfix "run ln" skillsActivation
                && !(lib.hasInfix "\n                      rm " skillsActivation);
              message = "Codex skill linking must route every mutation through Home Manager's dry-run-aware run helper.";
            }
            {
              assertion = builtins.all (path: builtins.hasAttr path hm.home.file) [
                ".local/bin/sinnix-chrome-control"
                ".local/bin/sinnix-hypr-control"
                ".local/bin/sinnix-keyboard-control"
                ".local/bin/sinnix-kitty-control"
                ".local/bin/sinnix-screenshot-control"
              ];
              message = "Agent control helpers must be installed through Home Manager.";
            }
          ];
      };
      agentToolsFixture = {
        evaluated = agentToolsRuntimeEvaluated;
        nativeBuildInputs = [
          pkgs.coreutils
          pkgs.findutils
          pkgs.gnugrep
          pkgs.jq
          pkgs.python3
          pkgs.zsh
        ];
        homeFiles = laneWrapperFiles ++ [
          ".local/bin/mcp-firecrawl"
          ".local/bin/sinnix-chrome-control"
          ".local/bin/mcp-polylogue"
          ".local/bin/mcp-sinex"
          ".config/hermes/skills"
          ".config/claude/agents"
          ".agents/skills"
          ".codex/agents/explorer.toml"
          ".codex/agents/implementer.toml"
          ".codex/agents/review.toml"
          ".codex/worker.config.toml"
        ];
        fixtureAssets = [
          {
            target = ".local/bin/sinnix-hypr-control";
            source = ../../dots/_ai/skills/desktop-control/scripts/hypr-control.sh;
            executable = true;
          }
          {
            target = ".local/bin/sinnix-keyboard-control";
            source = ../../dots/_ai/skills/desktop-control/scripts/keyboard-control.sh;
            executable = true;
          }
          {
            target = ".local/bin/sinnix-kitty-control";
            source = ../../dots/_ai/skills/desktop-control/scripts/kitty-remote-control.sh;
            executable = true;
          }
          {
            target = ".local/bin/sinnix-screenshot-control";
            source = ../../dots/_ai/skills/desktop-control/scripts/screenshot-color-lab.sh;
            executable = true;
          }

        ];
        xdgConfigFiles = [
          "claude/skills"
        ]
        ++ map (profile: "claude/${profile.mcpConfigName}.json") (
          lib.attrValues agentProfiles.claudeProfiles
        );
        useHmZshrc = true;
        zshrcPreamble = ''
          autoload -Uz compinit
          compinit
        '';
        setup = ''
          export PATH="$HOME/.local/bin:${
            lib.makeBinPath [
              pkgs.coreutils
              pkgs.findutils
              pkgs.gnugrep
              pkgs.jq
              pkgs.zsh
            ]
          }:$PATH"
          export SHELL="${pkgs.zsh}/bin/zsh"
          export TERM="xterm-kitty"
          export TERM_PROGRAM="kitty"
          export TERM_PROGRAM_VERSION="test"
          export ZDOTDIR="$HOME"
        '';
      };
      agentToolsRuntimeEvaluated = evalTestSpec system devAgentToolsRuntimeSpec;
      agentToolsRuntimeConfig = agentToolsRuntimeEvaluated.config;
      inherit (agentToolsRuntimeConfig.environment) etc;
      hm = agentToolsRuntimeConfig.home-manager.users.${agentToolsRuntimeConfig.sinnix.user.name};
      activationScript = name: pkgs.writeText "${name}-activation.sh" hm.home.activation.${name}.data;
      codexSkillFixture = pkgs.writeTextDir "_ai/skills/orchestrate/SKILL.md" "# Fixture skill";
      agentToolsCodexSkillsActivation = pkgs.writeText "codex-skills-activation.sh" (
        builtins.replaceStrings
          [ ''declared_skills="${agentToolsRuntimeConfig.sinnix.paths.dotsRoot}/_ai/skills"'' ]
          [ ''declared_skills="${codexSkillFixture}/_ai/skills"'' ]
          hm.home.activation.codexSkills.data
      );
      piPackage = inputs.pi.packages.${system}.pi;

      # Note: this is an eval-time assert, so it takes down the whole checks
      # attribute rather than one derivation.
      agentResourcePolicy =
        let
          declaredPools = agentToolsRuntimeConfig.sinnix.services.agentctl.pools;
          declaredOperations = agentToolsRuntimeConfig.sinnix.services.agentctl.operations;
          host = inputs.self.nixosConfigurations.sinnix-prime.config;
          configFile = host.environment.etc."sinnix/agentctl.json".source;
          queueDaemon = hm.systemd.user.services.pueued;
          userSlices = agentToolsRuntimeConfig.sinnix.runtime.inventory.slices.user;
        in
        # Agent work can yield to the compositor under memory pressure.
        assert lib.assertMsg (lib.all (name: !(userSlices.${name} ? MemoryLow)) (
          lib.filter (lib.hasPrefix "agent") (lib.attrNames userSlices)
        )) "agent slices must carry no memory protection";
        # The queue daemon's unit, which also holds every job's wrapper, is
        # outside agent work: an out-of-memory kill there leaves the
        # processes that record a job's outcome.
        assert lib.assertMsg (
          !lib.hasPrefix "agent" (queueDaemon.Service.Slice or "app.slice")
        ) "pueued.service must run outside agent.slice";
        # The gateway's shell.run pools (sinnix_agent_gateway/shell_pools.py)
        # are declared pools.
        assert lib.assertMsg (
          declaredPools.disposable.disposable && !declaredPools.codex.disposable
        ) "the gateway shell.run groups must be declared agentctl pools";
        # The compile turn serializes them. The pool has no width, because a
        # job that waits for the turn keeps its slot.
        assert lib.assertMsg (
          lib.all (project: declaredOperations.${project}.gate_check.turn != null) [
            "polylogue"
            "sinex"
            "polylogue_sinex_common"
          ]
          && declaredOperations.sinnix.build_system.turn != null
        ) "merge checks and system builds take the compile turn";
        assert lib.assertMsg (
          !declaredPools.gate.disposable
          && declaredPools.gate.measurement == "yields"
          && declaredPools.codex.measurement == "independent"
          && declaredPools.measurement.measurement == "exclusive"
        ) "keep merge checks from pressure relief and controllers responsive during timing runs";
        assert lib.assertMsg (
          declaredPools.measurement.parallel == 1 && declaredPools.activation.parallel == 1
        ) "measurements and activations each run one at a time";
        pkgs.runCommand "sinnix-agent-resource-policy-check" { } ''
          # Resolve defaults through the same code as job start and project get.
          export AGENTCTL_CONFIG=${configFile}
          export PYTHONPATH=${../../pkgs/agentctl}:${../../pkgs/sinnix-lib}
          ${pkgs.python3}/bin/python - <<'PY'
          from agentctl.config import load_config, operation_pool

          config = load_config()
          assert operation_pool(config, "sinnix", "cloud") == "codex"
          assert ("sinnix", "cloud") not in config.turns
          for project in ("polylogue", "sinex", "polylogue_sinex_common"):
              landing = operation_pool(config, project, "land_queue")
              assert landing == "service" and config.pool_measurement[landing] == "independent", project
              for name in ("lab", "measure", "measure_run", "bench"):
                  pool = operation_pool(config, project, name)
                  assert pool == "disposable" and config.pool_measurement[pool] == "yields", (project, name, pool)
          PY
          touch "$out"
        '';

      agentNpmBootstrapRecovery =
        pkgs.runCommand "sinnix-agent-npm-bootstrap-recovery-check"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.util-linux
              pkgs.nodejs_22
              pkgs.gnutar
              pkgs.gzip
            ];
          }
          ''
            export HOME="$TMPDIR/home"
            state="$HOME/.local/state/fake-agent/npm"
            package_parent="$state/lib/node_modules/@example"
            mkdir -p \
              "$package_parent/.fake-cli-AbCd1234" \
              "$package_parent/..fake-cli-ZyXw9876" \
              "$state/bin" \
              "$TMPDIR/bin"
            ln -s /missing "$state/bin/.fakeagent-Qwer1234"

            cat > "$TMPDIR/bin/npm" <<'EOF'
            #!${pkgs.bash}/bin/bash
            set -euo pipefail
            test "$#" = 5
            test "$1" = ci
            test "$2" = --prefix
            test "$4" = --global=false
            test "$5" = --omit=dev
            test -f "$3/npm-shrinkwrap.json"
            package_parent="$npm_config_prefix/lib/node_modules/@example"
            test ! -e "$package_parent/.fake-cli-AbCd1234"
            test ! -e "$package_parent/..fake-cli-ZyXw9876"
            test ! -L "$npm_config_prefix/bin/.fakeagent-Qwer1234"

            exec 8>>"$HOME/npm-invocations.lock"
            flock 8
            count=0
            if [ -f "$HOME/npm-invocations" ]; then
              count=$(cat "$HOME/npm-invocations")
            fi
            printf '%s\n' "$((count + 1))" > "$HOME/npm-invocations"
            sleep 0.2

            mkdir -p "$3/bin"
            cat > "$3/bin/fakeagent" <<'AGENT'
            #!${pkgs.bash}/bin/bash
            printf 'fakeagent 1.0\n'
            AGENT
            chmod +x "$3/bin/fakeagent"
            EOF
            chmod +x "$TMPDIR/bin/npm"

            runtime_path="$TMPDIR/bin:${
              lib.makeBinPath [
                pkgs.bash
                pkgs.coreutils
                pkgs.util-linux
                pkgs.nodejs_22
                pkgs.gnutar
                pkgs.gzip
              ]
            }"
            mkdir "$TMPDIR/package"
            cat > "$TMPDIR/package/package.json" <<'JSON'
            {"name":"@example/fake-cli","version":"1.0.0","bin":{"fakeagent":"bin/fakeagent"}}
            JSON
            cat > "$TMPDIR/package/npm-shrinkwrap.json" <<'JSON'
            {"name":"@example/fake-cli","version":"1.0.0","lockfileVersion":3,"packages":{"":{"name":"@example/fake-cli","version":"1.0.0"}}}
            JSON
            tar -czf "$TMPDIR/locked-package.tgz" -C "$TMPDIR" package
            bootstrap=${../../scripts/sinnix-agent-npm-bootstrap}
            ${pkgs.bash}/bin/bash "$bootstrap" fake-agent @example/fake-cli fakeagent "$runtime_path" "$TMPDIR/locked-package.tgz" &
            first=$!
            ${pkgs.bash}/bin/bash "$bootstrap" fake-agent @example/fake-cli fakeagent "$runtime_path" "$TMPDIR/locked-package.tgz" &
            second=$!
            wait "$first"
            wait "$second"

            test "$(cat "$HOME/npm-invocations")" = 1
            test ! -e "$package_parent/.fake-cli-AbCd1234"
            test ! -e "$package_parent/..fake-cli-ZyXw9876"
            test ! -L "$state/bin/.fakeagent-Qwer1234"
            test -x "$state/bin/fakeagent"

            # A healthy canonical binary must bypass cleanup and npm entirely.
            mkdir "$package_parent/.fake-cli-Keep1234"
            ${pkgs.bash}/bin/bash "$bootstrap" fake-agent @example/fake-cli fakeagent "$runtime_path" "$TMPDIR/absent-package.tgz"
            test "$(cat "$HOME/npm-invocations")" = 1
            test -d "$package_parent/.fake-cli-Keep1234"
            test ! -e "$HOME/.local/state/fake-agent/launch.sh"
            test "$("$state/bin/fakeagent" --version)" = "fakeagent 1.0"
            touch "$out"
          '';

      devAgentToolsRuntime = mkHmRuntimeCheck system (
        agentToolsFixture
        // {
          name = "dev-agent-tools-runtime-check";
          script = ''
            trap 'echo "dev-agent-tools-runtime failed at line $LINENO" >&2' ERR
            # mkHmRuntimeCheck renders declared files but deliberately does
            # not execute Home Manager activation. Exercise the Claude state
            # step here with the same `run` contract used by activation:
            # settings.json is seeded once as a private file and ~/.claude
            # points at the config directory.
            claude_home="$TMPDIR/claude-state"
            mkdir -p "$claude_home"
            (
              export HOME="$claude_home"
              run() { "$@"; }
              source ${activationScript "claudeSymlink"}
            )
            cmp "$claude_home/.config/claude/settings.json" ${../../dots/claude/settings-seed.json}
            test "$(stat -c '%a' "$claude_home/.config/claude/settings.json")" = 600
            test "$(readlink "$claude_home/.claude")" = .config/claude
            printf '{"model": "kept"}\n' > "$claude_home/.config/claude/settings.json"
            (
              export HOME="$claude_home"
              run() { "$@"; }
              source ${activationScript "claudeSymlink"}
            )
            grep -Fq '"kept"' "$claude_home/.config/claude/settings.json"

            test -L "$HOME/.agents/skills"
            # The live checkout is intentionally absent from the Nix sandbox;
            # resolve the declared link without requiring its target to exist.
            test "$(readlink -m "$HOME/.agents/skills")" = ${agentToolsRuntimeConfig.sinnix.paths.dotsRoot}/_ai/skills
            test -L "$HOME/.config/claude/skills"
            test "$(readlink -m "$HOME/.config/claude/skills")" = ${agentToolsRuntimeConfig.sinnix.paths.dotsRoot}/_ai/skills
            # Home Manager's dry-run helper must be the sole mutation path for
            # the skill links. It must neither replace existing app state nor
            # create its declared links in a synthetic home.
            dry_home="$TMPDIR/codex-skills-dry-run"
            mkdir -p "$dry_home/.codex/skills"
            touch "$dry_home/.codex/skills/app-installed-skill"
            # A link to a declared skill that no longer exists.
            ln -s ${codexSkillFixture}/_ai/skills/retired-skill "$dry_home/.codex/skills/retired-skill"
            previous_skill=${agentToolsRuntimeConfig.sinnix.paths.realmRoot}/project/sinnix/repo/dots/_ai/skills/orchestrate
            ln -s "$previous_skill" "$dry_home/.codex/skills/orchestrate"
            ln -s /private/owner/skill "$dry_home/.codex/skills/private-skill"
            (
              export HOME="$dry_home"
              run() { :; }
              source ${agentToolsCodexSkillsActivation}
            )
            test -f "$dry_home/.codex/skills/app-installed-skill"
            test -L "$dry_home/.codex/skills/retired-skill"
            test "$(readlink "$dry_home/.codex/skills/orchestrate")" = "$previous_skill"
            (
              export HOME="$dry_home"
              run() { "$@"; }
              source ${agentToolsCodexSkillsActivation}
            )
            test ! -L "$dry_home/.codex/skills/retired-skill"
            test -L "$dry_home/.codex/skills/private-skill"
            test -f "$dry_home/.codex/skills/app-installed-skill"
            test "$(readlink "$dry_home/.codex/skills/orchestrate")" = ${codexSkillFixture}/_ai/skills/orchestrate
            cmp "$dry_home/.codex/skills/orchestrate/SKILL.md" ${codexSkillFixture}/_ai/skills/orchestrate/SKILL.md
            # A table in Codex's private config that gives a registry server
            # another command is removed, with its subtables. Tables that
            # agree with the generated config, servers the registry does not
            # have, and the rest of the file keep their bytes.
            grep -Fq '"$HOME/.codex/config.toml" ${etc."codex/config.toml".source}' ${activationScript "codexPrivateServers"}
            codex_home="$TMPDIR/codex-private-servers"
            mkdir -p "$codex_home/.codex"
            {
              printf '%s\n' 'model = "kept"' "" \
                '[mcp_servers.node_repl]' 'command = "node"' "" \
                '[mcp_servers.private_fixture]' 'command = "private-fixture"' "" \
                '[mcp_servers.private_fixture.env]' 'TOKEN = "kept"' ""
              cat <<'TOML'
            [mcp_servers.sinex]
            command = "/opt/elsewhere/libexec/mcp-sinex"
            args = ["serve"]

            [mcp_servers.sinex.env]
            STRAY = "1"

            TOML
              printf '%s\n' '[projects."/fixture/project"]' 'trust_level = "trusted"'
            } > "$codex_home/.codex/config.toml"
            chmod 600 "$codex_home/.codex/config.toml"
            printf '%s\n' 'model = "kept"' "" \
              '[mcp_servers.node_repl]' 'command = "node"' "" \
              '[mcp_servers.private_fixture]' 'command = "private-fixture"' "" \
              '[mcp_servers.private_fixture.env]' 'TOKEN = "kept"' "" \
              '[projects."/fixture/project"]' 'trust_level = "trusted"' \
              > "$TMPDIR/codex-private-expected.toml"
            (
              export HOME="$codex_home"
              run() { :; }
              source ${activationScript "codexPrivateServers"}
            )
            grep -Fq '/opt/elsewhere/libexec/mcp-sinex' "$codex_home/.codex/config.toml"
            (
              export HOME="$codex_home"
              run() { "$@"; }
              source ${activationScript "codexPrivateServers"}
            )
            cmp "$codex_home/.codex/config.toml" "$TMPDIR/codex-private-expected.toml"
            test "$(stat -c '%a' "$codex_home/.codex/config.toml")" = 600
            # A file that is not TOML, and a home without the file, stay as
            # they are.
            printf '%s\n' '[mcp_servers.sinex' 'command = "x"' \
              > "$codex_home/.codex/config.toml"
            cp "$codex_home/.codex/config.toml" "$TMPDIR/codex-private-broken.toml"
            (
              export HOME="$codex_home"
              run() { "$@"; }
              source ${activationScript "codexPrivateServers"}
              cmp "$HOME/.codex/config.toml" "$TMPDIR/codex-private-broken.toml"
              rm "$HOME/.codex/config.toml"
              source ${activationScript "codexPrivateServers"}
              test ! -e "$HOME/.codex/config.toml"
            )

            test -L "$HOME/.config/hermes/skills"
            source ${activationScript "hermesConfig"}
            test "$(stat -c '%a' "$HOME/.hermes/config.yaml")" = 600
            for name in ${lib.escapeShellArgs (lib.attrNames agentProfiles.hermesProfiles)}; do
              profile="$HOME/.hermes/profiles/$name"
              test "$(stat -c '%a' "$profile/config.yaml")" = 600
              for file in auth.json .env SOUL.md; do
                test "$(readlink "$profile/$file")" = "../../$file"
              done
            done
            cmp "$HOME/.hermes/profiles/research/config.yaml" "$HOME/.hermes/profiles/oracle/config.yaml"
            python3 - "$HOME/.hermes/config.yaml" <<'PYCODE'
            import pathlib, re, sys
            config = pathlib.Path(sys.argv[1]).read_text()
            assert 'provider: openai-codex' in config
            assert 'provider: gemini' in config
            assert 'mcp_servers:' in config
            for name in ('context7', 'polylogue', 'lynchpin', 'sinex'):
                assert f'{name}:' in config, name
            assert 'external_dirs:' in config
            assert 'observability/nemo_relay' in config
            assert 'approvals:' in config
            assert re.search(r"mode: ['\"]off['\"]", config)
            local_profile = (pathlib.Path.home() / '.hermes/profiles/local/config.yaml').read_text()
            assert 'provider: custom' in local_profile
            assert 'base_url: http://127.0.0.1:${toString ports.litellm.public}/v1' in local_profile
            for port in (${toString ports.stt.public}, ${toString ports.kokoro.public}):
                assert f'base_url: http://127.0.0.1:{port}/v1' in config
            for profile, required, forbidden in (
                ('research', ('web', 'browser', 'delegation'), ('terminal',)),
                ('mirror', ('memory', 'session_search', 'tts'), ('terminal', 'web', 'browser', 'delegation')),
            ):
                path = pathlib.Path.home() / '.hermes' / 'profiles' / profile / 'config.yaml'
                assert path.is_file(), path
                profile_config = path.read_text()
                for toolset in required:
                    assert f'- {toolset}' in profile_config, (profile, toolset)
                for toolset in forbidden:
                    assert f'- {toolset}' not in profile_config, (profile, toolset)
            research = (pathlib.Path.home() / '.hermes/profiles/research/config.yaml').read_text()
            assert 'firecrawl:' in research
            PYCODE

            for wrapper in ${lib.concatMapStringsSep " " (f: ''"$HOME/${f}"'') laneWrapperFiles}; do
              test -x "$wrapper"
              bash -n "$wrapper"
            done

            # LiteLLM rejects any other token.
            grep -Fq 'export OPENAI_API_KEY="$(</run/agenix/litellm-master-key)"' "$HOME/.local/bin/hermes-local"

            jq -e '
              (has("mcpServers") | not) and
              .crossSessionInbound == "accept" and
              ([.hooks.SessionStart[].hooks[].command]
                | any(contains("sessionstart-context.sh"))) and
              ([.hooks.Stop[].hooks[].command]
                | any(. == "polylogue internal hook Stop"))
            ' ${etc."claude-code/managed-settings.json".source} >/dev/null
            sed 's|@dotsRoot@|${agentToolsRuntimeConfig.sinnix.paths.dotsRoot}|g' \
              ${inputs.self}/dots/claude/managed-settings.json > expected-claude-managed-settings.json
            managed_settings=$(realpath ${etc."claude-code/managed-settings.json".source})
            test "$(dirname "$managed_settings")" != "${builtins.storeDir}"
            cmp "$managed_settings" expected-claude-managed-settings.json

            ${lib.concatStringsSep "\n" (
              lib.mapAttrsToList (name: profile: ''
                file="$HOME/.config/claude/${profile.mcpConfigName}.json"
                test -L "$file"
                jq -e --argjson expected '${
                  builtins.toJSON (
                    lib.attrNames (mcpRegistry.selectClientServersForProfile (profile.mcpProfile or name) "claude")
                  )
                }' '(.mcpServers | keys) == $expected' "$file" >/dev/null
              '') agentProfiles.claudeProfiles
            )}

            python3 - <<'PYCODE'
            import json, pathlib, tomllib

            system_config = tomllib.loads(pathlib.Path('${etc."codex/config.toml".source}').read_text())
            assert 'model_catalog_json' not in system_config
            waits = system_config['features']['multi_agent_v2']
            assert waits['enabled'] is True
            assert waits['min_wait_timeout_ms'] >= 300000
            assert system_config['features']['goals'] is False
            assert system_config['features']['omit_skill_descriptions'] is False
            assert system_config['features']['hooks'] is True
            assert system_config['log_dir'] == '${agentToolsRuntimeConfig.sinnix.paths.codexStateRoot}/logs'
            assert system_config['sqlite_home'] == '${agentToolsRuntimeConfig.sinnix.paths.codexStateRoot}/sqlite'
            assert system_config['projects']['${agentToolsRuntimeConfig.sinnix.projects.entries.polylogue.path}']['trust_level'] == 'trusted'

            default = set(system_config['mcp_servers'])
            expected = json.loads('${builtins.toJSON (lib.attrNames (mcpRegistry.selectClientServersForProfile "default" "codex"))}')
            assert default == set(expected) == {'context7', 'polylogue', 'sinex'}
            PYCODE

            jq -e '
              [.hooks.Stop[].hooks[].command]
              | any(. == "polylogue internal hook Stop --harness codex")
            ' ${etc."codex/hooks.json".source} >/dev/null
            jq -e '
              [.hooks.SessionStart[].hooks[].command] | any(contains("sessionstart-context.sh"))
            ' ${etc."codex/hooks.json".source} >/dev/null
            ${claudeLaneWrapperChecks}
            # Run the argument selection from the generated wrapper. Stand in
            # for the private CLI without starting a session or running npm.
            (
              sed -n '/^export SINNIX_CLAUDE_PROFILE=/,$p' "$HOME/.local/bin/claude" > claude-launch
              export STATE="$TMPDIR/state" CLAUDE_CODE_TMPDIR="$TMPDIR"
              exec() { printf '%s\n' "$@"; exit 0; }
              export -f exec
              for command in remote-control --cloud; do
                bash ./claude-launch "$command" "two words" > args
                printf '%s\n' "$STATE/npm/bin/claude" "$command" "two words" > expected
                cmp expected args
              done
              bash ./claude-launch --remote-control "two words" > args
              grep -Fxq -- --strict-mcp-config args
              grep -Fxq -- --remote-control args
            )
            grep -Fq 'claude_args+=(--add-dir=' "$HOME/.local/bin/claude"
            grep -Fq '"$STATE/npm/bin/codex" "$@"' "$HOME/.local/bin/codex"

            # Every outer agent wrapper must enter agent-cli.slice before its
            # bootstrap runs. A missing scope launch leaves npm/bootstrap work
            # in the terminal session. Check the shipped wrapper and the
            # agent-scope-guard fixture use the same containment pattern.
            for wrapper in \
              "$HOME/.local/bin/claude" \
              "$HOME/.local/bin/codex"; do
              grep -Fq 'npm/bin/' "$wrapper"
              grep -Eq '^exec (.* )?"\$STATE/npm/bin/' "$wrapper"
            done
            for wrapper in \
              "$HOME/.local/bin/claude" \
              "$HOME/.local/bin/codex" \
              "$HOME/.local/bin/pi"; do
              grep -Fq '/proc/self/cgroup' "$wrapper"
              grep -Fq -- '--slice=agent-cli.slice' "$wrapper"
              grep -Fq -- '${runtimeDefaults.agentContainedCasePattern}' "$wrapper"
            done
            if grep -R 'MemoryHigh\|MemoryMax\|MemorySwapMax' "$HOME/.local/bin/claude" "$HOME/.local/bin/codex" "$HOME/.local/bin/pi"; then
              echo "agent wrappers must not hardcode resource limits" >&2
              exit 1
            fi
            for wrapper in "$HOME/.local/bin/claude" "$HOME/.local/bin/codex"; do
              grep -Fq 'sinnix-agent-npm-bootstrap' "$wrapper"
              grep -Fq 'export npm_config_prefix="$STATE/npm"' "$wrapper"
              grep -Fq 'export NPM_CONFIG_PREFIX="$STATE/npm"' "$wrapper"
              grep -Fq 'export PATH=' "$wrapper"
            done
            grep -Fq '@anthropic-ai/claude-code' "$HOME/.local/bin/claude"
            grep -Fq '@openai/codex' "$HOME/.local/bin/codex"

            grep -Fq 'export TMPDIR=' "$HOME/.local/bin/pi"
            grep -Fq 'PI_CLAUDE_CODE_COMMAND="$HOME/.local/state/claude-code/npm/bin/claude"' "$HOME/.local/bin/pi"

            # Intercept only the launcher's final exec to check its arguments
            # and the environment Pi would inherit, without starting Pi.
            pi_key_names="$(grep -oE '"[A-Z][A-Z0-9_]*(API_KEY|TOKEN)[A-Z0-9_]*"' \
              ${inputs.pi}/packages/ai/src/env-api-keys.ts | tr -d '"' | sort -u)"
            test "$(wc -l <<<"$pi_key_names")" -ge 40
            (
              export scrubbed_names="$pi_key_names AWS_PROFILE AWS_ACCESS_KEY_ID EXA_API_KEY"
              for name in $scrubbed_names; do
                export "$name=stray"
              done
              export CONTEXT7_API_KEY=kept GITHUB_TOKEN=kept
              exec() {
                test "$#" = 2 && test "$1" = ${piPackage}/bin/pi && test "$2" = --help || return 1
                for name in $scrubbed_names; do
                  if [[ -v "$name" ]]; then
                    echo "pi launcher leaves $name in the environment" >&2
                    return 1
                  fi
                done
                test "$CONTEXT7_API_KEY" = kept && test "$GITHUB_TOKEN" = kept || return 1
                printf '%s\n' checked
              }
              export -f exec
              test "$(bash "$HOME/.local/bin/pi" --help)" = checked
            )

            activate_pi() (
              export HOME="$1"
              run() { "$@"; }
              source ${activationScript "piConfig"}
            )
            activate_pi "$HOME"
            pi_mcp="$HOME/.pi/agent/mcp.json"
            pi_settings="$HOME/.pi/agent/settings.json"

            # The tool-server file lists exactly the registry's servers for
            # pi, each found by search instead of declared up front.
            test -L "$pi_mcp"
            rendered="$(jq -r '.mcpServers | keys | join(",")' "$pi_mcp")"
            test "$rendered" = '${lib.concatStringsSep "," (lib.attrNames (mcpRegistry.selectClientServersForProfile "default" "pi"))}'
            jq -e '
              (.mcpServers | keys) == ["context7", "polylogue", "sinex"] and
              ([.mcpServers[] | .exposure] | all(. == "deferred")) and
              ([.mcpServers[] | .description | length > 0] | all) and
              (.mcpServers.context7.url | startswith("https://"))
            ' "$pi_mcp" >/dev/null

            # Declared settings: the ChatGPT sign-in as default, Sinnix's own
            # package first and read from the checkout, its presets last, the rest
            # store paths.
            jq -e --arg own ${agentToolsRuntimeConfig.sinnix.paths.dotsRoot}/pi '
              .defaultProvider == "openai" and
              (.defaultModel | length > 0) and
              .enableInstallTelemetry == false and
              .packages[0] == $own and
              .packages[-1] == ($own + "/extensions/presets.ts") and
              (.packages[1:-1] | length) == 4 and
              ([.packages[1:-1][] | startswith("/nix/store/")] | all)
            ' "$pi_settings" >/dev/null
            for package in $(jq -r '.packages[1:-1][]' "$pi_settings"); do
              test -e "$package"
            done

            # Activation links the instructions and tool servers and merges
            # the declared settings over pi's own keys without losing them.
            pi_home="$TMPDIR/pi-state"
            mkdir -p "$pi_home/.pi/agent"
            printf '{"deviceId": "kept", "defaultProvider": "deepseek", "packages": ["npm:stale"]}\n' \
              > "$pi_home/.pi/agent/settings.json"
            activate_pi "$pi_home"
            jq -e --slurpfile declared "$pi_settings" '
              .deviceId == "kept" and
              .defaultProvider == "openai" and
              .packages == $declared[0].packages
            ' "$pi_home/.pi/agent/settings.json" >/dev/null
            test "$(stat -c '%a' "$pi_home/.pi/agent/settings.json")" = 600
            test "$(readlink "$pi_home/.pi/agent/AGENTS.md")" = "$pi_home/.config/claude/CLAUDE.md"
            test "$(readlink "$pi_home/.pi/agent/mcp.json")" = "$(readlink "$pi_mcp")"
            rm "$pi_home/.pi/agent/settings.json"
            activate_pi "$pi_home"
            cmp "$pi_home/.pi/agent/settings.json" "$pi_settings"
            test "$(stat -c '%a' "$pi_home/.pi/agent/settings.json")" = 600
            grep -Fq 'npm ci --prefix "$staged" --global=false --omit=dev' '${../../scripts/sinnix-agent-npm-bootstrap}'
            grep -Fq 'export npm_config_prefix="$STATE/npm"' '${../../scripts/sinnix-agent-npm-bootstrap}'

            "$HOME/.local/bin/mcp-polylogue" --help > mcp-polylogue-help
            grep -q 'MCP' mcp-polylogue-help
            SINEX_TOKEN_FILE="$HOME/synthetic-agent.token" \
              "$HOME/.local/bin/mcp-sinex" --help > mcp-sinex-help
            grep -q 'mcp' mcp-sinex-help
            "$HOME/.local/bin/sinnix-chrome-control" --help > chrome-control-help
            grep -q 'agent-window' chrome-control-help
            for helper in \
              "$HOME/.local/bin/sinnix-hypr-control" \
              "$HOME/.local/bin/sinnix-keyboard-control" \
              "$HOME/.local/bin/sinnix-kitty-control" \
              "$HOME/.local/bin/sinnix-screenshot-control"; do
              if ! test -x "$helper"; then
                echo "expected executable helper is missing: $helper" >&2
                exit 1
              fi
              bash -n "$helper"
            done
          '';
        }
      );
      direnvDirectCommandsFixture =
        pkgs.runCommand "direnv-direct-commands-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
            ];
          }
          ''
            fixture_bin="$TMPDIR/bin"
            mkdir -p "$fixture_bin"
            printf '#!${pkgs.bash}/bin/bash\nprintf "%s\\n" direct\n' direct > "$fixture_bin/direct-command"
            chmod +x "$fixture_bin/direct-command"
            export PATH="$fixture_bin:$PATH"
            before_path="$PATH"
            use_flake() { return 0; }
            source ${../../scripts/sinnix-direnvrc}
            use_flake
            test "$PATH" = "$before_path"
            test "$(command -v direct-command)" = "$fixture_bin/direct-command"
            test "$(direct-command)" = direct
            touch "$out"
          '';
      # The agent wrappers' scope decision, exercised against cgroup paths
      # taken from this host rather than re-asserted as wrapper text. A queued
      # task's scope is the boundary that carries the lane's accounting and the
      # cancellation reap, so an agent started inside one must stay in it,
      # while an agent started from a terminal must still be moved.
      agentScopeGuardFixture =
        pkgs.runCommand "agent-scope-guard-fixture"
          {
            nativeBuildInputs = [ pkgs.bash ];
          }
          ''
            cat > guard.sh <<'GUARD'
            case "$1" in
              ${runtimeDefaults.agentContainedCasePattern}) echo contained ;;
              *) echo reexec ;;
            esac
            GUARD

            expect() {
              actual="$(${pkgs.bash}/bin/bash guard.sh "$2")"
              if [ "$actual" != "$1" ]; then
                echo "agent scope guard: expected $1 for $2, got $actual" >&2
                exit 1
              fi
            }

            user=/user.slice/user-1000.slice/user@1000.service

            # A lane's queued task: the service that owns its accounting.
            ctl=$user/agent.slice/agent-ctl.slice
            expect contained "0::$ctl/agent-ctl-codex.slice/agentctl-codex-sinnix-codex-5ntw-9b15d371.service"
            # A pool scope systemd named, rather than one named for a launch input.
            expect contained "0::$ctl/agent-ctl-codex.slice/run-p988139-i193814380.scope"
            # A build pool still bounds what it launches.
            expect contained "0::$ctl/agent-ctl-disposable.slice/run-p491309-i193318106.scope"
            # The queue daemon's unit is outside agent.slice: an agent queued
            # with a bare `pueue add` moves into agent work.
            expect reexec "0::$user/app.slice/pueued.service"
            expect contained "0::$user/agent.slice/agent-cli.slice/run-p1088598-i193914838.scope"
            # An agent started by a tool command joins the CLI slice.
            expect reexec "0::$user/agent.slice/agent-tool.slice/agent-tool-1449245.scope"

            # An interactive launch from a terminal has no boundary yet.
            expect reexec "0::$user/session.slice/kitty-52885-22.scope"
            expect reexec "0::$user/app.slice/app-chromium.scope"
            expect reexec "0::/system.slice/system-critical.slice/sshd.service"
            # Separator discipline: a slice merely ending in a contained name
            # is a different slice with a different budget.
            expect reexec "0::$user/app.slice/app-agent.slice/app-agent-stub.scope"
            expect reexec "0::$user/app.slice/app-agentctl.slice/app-agentctl-stub.scope"
            expect reexec "0::$user/app.slice/app-agent-cli.slice/app-agent-cli-stub.scope"

            # Which invocations are agent sessions, from the rendered
            # preludes. This build's own cgroup is outside every contained
            # slice, so a session reaches the stand-in systemd-run and a
            # helper reaches the line after the prelude.
            printf '%s\n' 'set -euo pipefail' > codex.sh
            cat >> codex.sh <<'PRELUDE'
            ${scopePreludes.codex}
            PRELUDE
            echo 'echo in-place' >> codex.sh
            printf '%s\n' 'set -euo pipefail' > other.sh
            cat >> other.sh <<'PRELUDE'
            ${scopePreludes.other}
            PRELUDE
            echo 'echo in-place' >> other.sh

            launch() {
              wrapper="$1"
              want="$2"
              shift 2
              actual="$(${pkgs.bash}/bin/bash "$wrapper" "$@")"
              if [ "$actual" != "$want" ]; then
                echo "agent scope prelude: expected $want for $wrapper $*, got $actual" >&2
                exit 1
              fi
            }
            export XDG_RUNTIME_DIR="$TMPDIR"
            lock="$XDG_RUNTIME_DIR/sinnix-agent-writers.lock"
            if ${pkgs.util-linux}/bin/flock -x "$lock" ${scopePreludes.writer} true; then
              echo "Manual resume bypassed migration" >&2
              exit 1
            else
              test "$?" = 75
            fi
            # A surviving child must not keep the migration out.
            ${scopePreludes.writer} ${pkgs.bash}/bin/bash -c 'sleep 60 & echo $! > child.pid'
            kill -0 "$(cat child.pid)"
            ${pkgs.util-linux}/bin/flock -xn "$lock" true
            kill "$(cat child.pid)"
            launch codex.sh scoped
            launch codex.sh scoped exec "fix the build"
            launch codex.sh scoped app-server
            launch codex.sh scoped app-server --listen stdio://
            launch codex.sh scoped proxy app-server
            launch codex.sh in-place app-server proxy --sock /run/fixture.sock
            launch codex.sh in-place app-server proxy
            launch codex.sh in-place --version
            launch codex.sh in-place --help
            # Another backend's wrapper has no such helper.
            launch other.sh scoped app-server proxy
            launch other.sh in-place --version

            touch "$out"
          '';
      scopePreludes =
        let
          backends = import ../../modules/features/dev/agents/backends.nix {
            inherit lib runtimeDefaults;
            pkgs = pkgs // {
              systemd = pkgs.writeShellScriptBin "systemd-run" ''
                echo scoped
              '';
            };
            scriptPkgs = { };
            agentRuntimePath = "";
            hermesRuntimePath = "";
            sinnixCfg = { };
            user = "fixture";
            secretExports = _: "";
          };
        in
        {
          codex = backends.mkAgentScopePrelude { helperInvocations = backends.codexHelperInvocations; };
          other = backends.agentScopePrelude;
          writer = backends.agentWriter;
        };
      # The launch route on this repository's own descriptor: the queued
      # command is the descriptor's exec inside its environment, in its pool,
      # under its label, with its timeout.
      fixturePython = pkgs.python3;
      agentctlOperationLaunchFixture =
        pkgs.runCommand "agentctl-operation-launch-fixture"
          {
            nativeBuildInputs = [ fixturePython ];
          }
          ''
            # agentctl imports sinnix_lib for its atomic publication helpers,
            # so a hand-built path needs both packages, not just agentctl.
            export PYTHONPATH="${sinnixScriptRegistry.packageSet.agentctl}/${pkgs.python3.sitePackages}:${sinnixScriptRegistry.packageSet.sinnix-lib}/${pkgs.python3.sitePackages}"
            ${fixturePython}/bin/python - <<'PY'
            import json
            from pathlib import Path
            from tempfile import TemporaryDirectory

            from agentctl import launch, pueue
            from agentctl.config import Config
            from agentctl.projects import ProjectCatalog

            root = Path("${inputs.self}")
            project = ProjectCatalog([root]).get("sinnix")
            operation = project.operation("backup_snapshot")

            added = []

            def add(*, group, label, command, working_directory, after=(), stashed=False, priority=0, path=None):
                added.append({"group": group, "label": label, "command": command, "priority": priority})
                return 7

            pueue.add = add
            pueue.task = lambda task_id: None
            with TemporaryDirectory() as state:
                config = Config(
                    project_roots=(root,),
                    event_spool=Path(state) / "events.jsonl",
                    state_dir=Path(state),
                    agentctl_executable="agentctl",
                )
                started = launch.start_operation(config, project, operation)
                written = json.loads(Path(added[0]["command"][1]).read_text())
            assert started["task_id"] == 7
            assert added[0]["group"] == "disposable"
            assert added[0]["label"] == "sinnix:backup_snapshot"
            assert added[0]["priority"] == 0
            assert added[0]["command"][0] == "agentctl-run"
            assert tuple(written["argv"]) == project.environment.command_for(operation.command)
            assert written["timeout_seconds"] == 0
            assert written["result_kind"] == "exit"
            PY
            touch "$out"
          '';
      agentctlRuntimeFixture = pkgs.runCommand "agentctl-runtime-tools-fixture" { } ''
        ${pkgs.python3}/bin/python - <<'PY'
        import json
        import os
        import subprocess
        import time
        from pathlib import Path

        root = Path(os.environ["TMPDIR"])
        home = root / "home"
        home.mkdir()
        config = root / "agentctl.json"
        config.write_text(json.dumps({"state_dir": str(root / "agentctl")}))
        environment = {
            "HOME": str(home),
            "PATH": "",
            "AGENTCTL_CONFIG": str(config),
        }
        with (root / "pueued.log").open("w+") as log:
            daemon = subprocess.Popen(
                ["${pkgs.pueue}/bin/pueued"],
                env=environment, stdout=log, stderr=log,
            )
            try:
                deadline = time.monotonic() + 10
                while True:
                    result = subprocess.run(
                        ["${sinnixScriptRegistry.packageSet.agentctl}/bin/agentctl", "job", "list", "--json"],
                        env=environment, capture_output=True, text=True, timeout=5,
                    )
                    if result.returncode == 0:
                        assert json.loads(result.stdout) == []
                        break
                    assert "not installed" not in result.stderr, result.stderr
                    if daemon.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        raise AssertionError(result.stderr + log.read())
                    time.sleep(0.05)
            finally:
                daemon.terminate()
                try:
                    daemon.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait()
        PY
        touch "$out"
      '';
      preflightFixture =
        pkgs.runCommand "preflight-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.findutils
              pkgs.gawk
              pkgs.gnugrep
              pkgs.jq
              pkgs.procps
              pkgs.systemd
              pkgs.util-linux
            ];
          }
          ''
            preflight="$TMPDIR/sinnix-preflight"
            cp ${../../scripts/sinnix-preflight} "$preflight"
            chmod +x "$preflight"
            sed -i '1c#!${pkgs.bashInteractive}/bin/bash' "$preflight"
            ${pkgs.bash}/bin/bash ${../../flake/tests/preflight.sh} "$preflight"
            touch "$out"
          '';
      kittyAgentHereFixture =
        pkgs.runCommand "kitty-agent-here-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.gawk
              pkgs.gnugrep
              pkgs.gnused
              pkgs.jq
              pkgs.python3
            ];
          }
          ''
            helper="$TMPDIR/kitty-remote-control.sh"
            cp ${../../dots/_ai/skills/desktop-control/scripts/kitty-remote-control.sh} "$helper"
            chmod +x "$helper"
            patchShebangs "$helper"
            export NO_LIVE_DESKTOP=${../../flake/tests/no-live-desktop.sh}
            ${pkgs.bash}/bin/bash ${../../flake/tests/kitty-agent-here.sh} "$helper"
            touch "$out"
          '';
      kittyLaunchKeepFocusFixture =
        pkgs.runCommand "kitty-launch-keep-focus-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.gnused
              pkgs.jq
            ];
          }
          ''
            helper="$TMPDIR/kitty-remote-control.sh"
            cp ${../../dots/_ai/skills/desktop-control/scripts/kitty-remote-control.sh} "$helper"
            chmod +x "$helper"
            patchShebangs "$helper"
            export NO_LIVE_DESKTOP=${../../flake/tests/no-live-desktop.sh}
            ${pkgs.bash}/bin/bash ${../../flake/tests/kitty-launch-keep-focus.sh} "$helper"
            touch "$out"
          '';
      bdSafetyHookFixture =
        pkgs.runCommand "bd-safety-hook-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.jq
              pkgs.python3
            ];
          }
          ''
            hook="$TMPDIR/pretooluse-bash.py"
            cp ${../../dots/claude/hooks/pretooluse-bash.py} "$hook"
            chmod +x "$hook"
            patchShebangs "$hook"
            ${pkgs.bash}/bin/bash ${../../flake/tests/bd-safety.sh} "$hook"
            touch "$out"
          '';
      ensureHermesFixture =
        pkgs.runCommand "ensure-hermes-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
            ];
          }
          ''
            ${pkgs.bash}/bin/bash ${../../flake/tests/ensure-hermes.sh} \
              ${sinnixScriptRegistry.packageSet.sinnix-ensure-hermes}/bin/sinnix-ensure-hermes
            touch "$out"
          '';
      bdDoltAuthorityFixture =
        pkgs.runCommand "bd-dolt-authority-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
              pkgs.jq
              sinnixScriptRegistry.packageSet.beads
            ];
          }
          ''
            ${pkgs.bash}/bin/bash ${../../flake/tests/bd-dolt-authority.sh} ${sinnixScriptRegistry.packageSet.beads}/bin/bd
            touch "$out"
          '';
      bdActorFixture =
        pkgs.runCommand "bd-actor-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
              pkgs.python3
            ];
          }
          ''
            ${pkgs.bash}/bin/bash ${../../flake/tests/bd-actor.sh} ${sinnixScriptRegistry.packageSet.beads.cwdWrapper}
            touch "$out"
          '';
      chatgptConversationsFixture =
        pkgs.runCommand "chatgpt-conversations-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.curl
              pkgs.findutils
              pkgs.fd
              pkgs.gnugrep
              pkgs.gnused
              pkgs.jq
              pkgs.nodejs
            ];
          }
          ''
            skill="$TMPDIR/chatgpt-conversations"
            mkdir -p "$skill/scripts"
            cp ${../../dots/_ai/skills/chatgpt-conversations/scripts/sinnix-chatgpt-conversations} "$skill/scripts/sinnix-chatgpt-conversations"
            cp ${../../dots/_ai/skills/chatgpt-conversations/scripts/download-native.mjs} "$skill/scripts/download-native.mjs"
            cp ${../../dots/_ai/skills/chatgpt-conversations/tests.sh} "$skill/tests.sh"
            chmod -R u+w "$skill"
            ${pkgs.bash}/bin/bash "$skill/tests.sh"
            touch "$out"
          '';
      desktopCaptureFixture =
        pkgs.runCommand "desktop-capture-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.jq
            ];
          }
          ''
            ocr="$TMPDIR/hyprland-ocr"
            toggle="$TMPDIR/toggle-scratch"
            cp ${../../scripts/hyprland-ocr} "$ocr"
            cp ${../../scripts/toggle-scratch} "$toggle"
            chmod +x "$ocr" "$toggle"
            patchShebangs "$ocr" "$toggle"
            export NO_LIVE_DESKTOP=${../../flake/tests/no-live-desktop.sh}
            ${pkgs.bash}/bin/bash ${../../flake/tests/desktop-capture.sh} "$ocr" "$toggle"
            touch "$out"
          '';
      recoverySkillsFixture =
        pkgs.runCommand "recovery-skills-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
              pkgs.jq
            ];
          }
          ''
            freeze="$TMPDIR/freeze.sh"
            recover="$TMPDIR/recover-probe.sh"
            cp ${../../dots/_ai/skills/investigate/scripts/freeze.sh} "$freeze"
            cp ${../../dots/_ai/skills/investigate/scripts/recover-probe.sh} "$recover"
            chmod +x "$freeze" "$recover"
            patchShebangs "$freeze" "$recover"
            ${pkgs.bash}/bin/bash ${../../flake/tests/recovery-skills.sh} "$freeze" "$recover"
            touch "$out"
          '';
      # The rank-options skill is instructions over scripts/sinnix-rank, so its
      # suite drives the real CLI in a repository-shaped fixture root. Native
      # clients discover every SKILL.md beneath the live root, so the fixture
      # checks that source directly rather than a generated farm.
      #
      # Provably fails when: `record` stores the loser, `settled` stops
      # following the stopping threshold in either direction, a re-`add`
      # re-appends registered items, `add` stops refusing a duplicate label or
      # a changed option under a live id, the evidence block stops reporting
      # disconnected components, private option text reaches the working tree
      # or the diff, or root discovery stops finding the skill. Each verified
      # by mutation.
      rankOptionsSkillFixture =
        pkgs.runCommand "rank-options-skill-fixture"
          {
            nativeBuildInputs = [
              (pkgs.python3.withPackages (ps: [
                ps.numpy
                ps.pillow
                ps.pytest
                sinnixScriptRegistry.packageSet.sinnix-lib
              ]))
              pkgs.coreutils
            ];
          }
          ''
            test -e ${../../dots/_ai/skills/rank-options/SKILL.md}

            root="$TMPDIR/repo"
            mkdir -p "$root/scripts" "$root/pkgs" "$root/flake/data" "$root/dots/_ai/skills"
            install -m 0755 ${../../scripts/sinnix-rank} "$root/scripts/sinnix-rank"
            patchShebangs "$root/scripts/sinnix-rank"
            cp -r ${../../pkgs/sinnix-rank-core} "$root/pkgs/sinnix-rank-core"
            cp -r ${../../pkgs/sinnix-rank-learn} "$root/pkgs/sinnix-rank-learn"
            cp -r ${../../dots/_ai/skills/rank-options} "$root/dots/_ai/skills/rank-options"
            chmod -R u+w "$root"
            cd "$root"
            HOME="$TMPDIR/home" SINNIX_REPO_ROOT="$root" \
              python3 -m pytest -q dots/_ai/skills/rank-options/tests
            touch "$out"
          '';
      hooksHarnessFixture =
        pkgs.runCommand "hooks-harness-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.git
              pkgs.gnused
              pkgs.jq
              # The explicit-model policy hook parses its structured payload
              # with python3.
              pkgs.python3
              pkgs.shellcheck
              # The attention hook is exercised under a pseudo-terminal.
              pkgs.util-linux
            ];
          }
          ''
            hooks="$TMPDIR/hooks"
            settings="$TMPDIR/settings.json"
            mkdir -p "$hooks"
            cp ${../../dots/claude/hooks}/*.sh ${../../dots/claude/hooks}/*.py "$hooks/"
            cp ${../../dots/claude/managed-settings.json} "$settings"
            chmod +x "$hooks"/*.sh "$hooks"/*.py
            patchShebangs "$hooks"
            ${pkgs.bash}/bin/bash ${../../flake/tests/hooks-harness.sh} "$hooks" "$settings" \
              ${etc."codex/hooks.json".source}
            touch "$out"
          '';
      agentDefinitionsFixture =
        pkgs.runCommand "agent-definitions-fixture"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.gawk
              pkgs.gnugrep
              pkgs.tmux
              pkgs.jq
            ];
          }
          ''
            ${pkgs.bash}/bin/bash ${../../flake/tests/agent-definitions.sh} ${../../dots/claude/agents}
            export PYTHONPATH="${sinnixScriptRegistry.packageSet.agentctl}/${pkgs.python3.sitePackages}:${sinnixScriptRegistry.packageSet.sinnix-lib}/${pkgs.python3.sitePackages}"
            export TERMINFO_DIRS="${pkgs.kitty.terminfo}/share/terminfo:"
            ${pkgs.python3}/bin/python ${./engineering-owners.py}
            touch "$out"
          '';
    in
    {
      checks = {
        sinex-mcp-binding = sinexMcpBinding;
        agent-resource-policy = agentResourcePolicy;
        agent-npm-bootstrap-recovery = agentNpmBootstrapRecovery;
        agent-scope-guard = agentScopeGuardFixture;
        direnv-direct-commands = direnvDirectCommandsFixture;
        agentctl-operation-launch = agentctlOperationLaunchFixture;
        agentctl-runtime-tools = agentctlRuntimeFixture;
        preflight = preflightFixture;
        kitty-agent-here = kittyAgentHereFixture;
        kitty-launch-keep-focus = kittyLaunchKeepFocusFixture;
        bd-safety-hook = bdSafetyHookFixture;
        bd-dolt-authority = bdDoltAuthorityFixture;
        bd-actor = bdActorFixture;
        ensure-hermes = ensureHermesFixture;
        chatgpt-conversations = chatgptConversationsFixture;
        desktop-capture = desktopCaptureFixture;
        recovery-skills = recoverySkillsFixture;
        rank-options-skill = rankOptionsSkillFixture;
        hooks-harness = hooksHarnessFixture;
        agent-definitions = agentDefinitionsFixture;
      };

      checks = {
        dev-agent-tools-runtime = devAgentToolsRuntime;
      };
    };
}
