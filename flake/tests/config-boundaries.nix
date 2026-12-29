# Evaluation checks for declarations that cross module ownership boundaries.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib) evalTestSpec mkFeatureTest;
      syntheticCiphertext = builtins.toFile "sinnix-secret-fixture.age" "fixture";
      secretDeclarationLoader = import ../secret-declarations.nix;
      syntheticManifest = builtins.toFile "sinnix-secret-declarations.nix" ''
        { fixture.file = ${builtins.toJSON syntheticCiphertext}; }
      '';
      emptySecretDeclarations = secretDeclarationLoader { manifestPath = ""; };
      loadedSecretDeclarations = secretDeclarationLoader { manifestPath = syntheticManifest; };
      dotfileSpec = mkFeatureTest {
        name = "dotfile-renderer-metadata";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          (
            { mkServiceModule, ... }:
            {
              imports = [
                (mkServiceModule {
                  name = "disabled-dotfile-fixture";
                  description = "Disabled dotfile owner";
                  dotfiles.configFile.disabledFixture = "fixture";
                })
                (mkServiceModule {
                  name = "dotfile-fixture";
                  description = "Dotfile renderer fixture";
                  dotfiles.configFile.fixture = {
                    source = "fixture";
                    force = true;
                    onChange = "echo changed";
                    executable = true;
                  };
                })
              ];
              sinnix.services.dotfile-fixture.enable = true;
            }
          )
        ];
        assertions = config: [
          {
            assertion =
              !(config.home-manager.users.sinity.xdg.configFile ? disabledFixture)
              && config.home-manager.users.sinity.xdg.configFile.fixture.force
              && config.home-manager.users.sinity.xdg.configFile.fixture.onChange == "echo changed"
              && config.home-manager.users.sinity.xdg.configFile.fixture.executable;
            message = "only enabled owners should render files with their onChange, executable, and force metadata";
          }
        ];
      };
      secretSpec =
        (mkFeatureTest {
          name = "explicit-secret-declarations";
          feature = "sinnix.features.cli.polylogue.enable";
          assertions = config: [
            {
              assertion =
                config.age.secrets.fixture.file == syntheticCiphertext
                && config.age.secrets.fixture.path == "/run/agenix/fixture"
                && config.age.secrets.fixture.owner == config.sinnix.user.name
                && config.age.secrets.fixture.mode == "0400";
              message = "an explicit declaration must produce the conventional agenix path and default permissions";
            }
            {
              assertion =
                config.age.secrets.github-token.group == "nixbld"
                && config.age.secrets.github-token.mode == "0440"
                && config.sinnix.secrets.envNames.github-token == "GITHUB_TOKEN"
                && config.sinnix.secrets.envNames.anthropic-api-key == "ANTHROPIC_API_KEY_MANUAL";
              message = "an explicit declaration must preserve specialized permissions and variable names";
            }
          ];
        })
        // {
          specialArgs.secretDeclarations = {
            fixture.file = syntheticCiphertext;
            github-token.file = syntheticCiphertext;
            anthropic-api-key.file = syntheticCiphertext;
            context7-api-key.file = syntheticCiphertext;
          };
        };
      # What a host system must build before it can be activated.
      requiredBuilds =
        secretDeclarations: consumers:
        ((import ../host-modules.nix { inherit inputs; }).requireSecretDeclarations {
          inherit lib pkgs secretDeclarations;
          config = lib.recursiveUpdate {
            networking.hostName = "sinnix-prime";
            sinnix.secrets.enable = true;
            sinnix.backup.enable = false;
            users.users = { };
            systemd.services = { };
            systemd.user.services = { };
            home-manager.users = { };
            services.tailscale.enable = false;
            services.openssh.enable = false;
          } consumers;
        }).system.checks;
      failure =
        declarations: consumers:
        pkgs.testers.testBuildFailure (lib.head (requiredBuilds declarations consumers));
      withoutMap = failure { } { networking.hostName = "sinnix-ethereal"; };
      missingLogin = failure loadedSecretDeclarations {
        users.users.root.hashedPasswordFile = "/run/agenix/root-password";
      };
      sinexConsumers = {
        enable = true;
        nats.daemonPasswordFile = "/run/agenix/fixture";
        session.passwordFile = "/run/agenix/fixture";
        exclude."code.github" = null;
        sources."code.github".options.token_file = "/run/agenix/source-token";
      };
      missingService = failure loadedSecretDeclarations {
        services.sinex = sinexConsumers // {
          backup = {
            repository = "/fixture";
            passwordFile = "/run/agenix/repository-password";
          };
        };
        systemd.services.backup.serviceConfig.LoadCredential = "key:/run/agenix/archive-key";
        home-manager.users.fixture.systemd.user.services.sync.Service.LoadCredential = [
          "token:/run/agenix/sync-token"
        ];
      };
      deployStub =
        name:
        pkgs.writeShellScriptBin name ''
          test "$SINNIX_SECRET_DECLARATIONS" = "$PWD/manifest" || exit 1
          test "$SINNIX_PRIVATE_FACTS" = "$PWD/facts" || exit 1
          echo "$*"
        '';
      deployment = import ../deploy.nix {
        inputs = {
          nixos-anywhere.packages.${system}.nixos-anywhere = deployStub "nixos-anywhere";
          colmena.packages.${system}.colmena = deployStub "colmena";
          # Inspect exactly the nodes passed to Colmena on a bare apply.
          colmena.lib.makeHive = hive: builtins.attrNames (removeAttrs hive [ "meta" ]);
        };
      };
      deploy = (deployment.perSystem { inherit system pkgs; }).packages;
      # Everything a login shell or the user manager starts from: no secret
      # file may be read into it (modules/lib/secret-wrapper.nix is the route).
      loginEnvironmentSources =
        config:
        let
          etcText =
            name: entry:
            lib.optionalString (
              lib.elem name [
                "profile"
                "bashrc"
                "zshenv"
                "zprofile"
                "zshrc"
                "set-environment"
              ]
              || lib.hasPrefix "profile.d/" name
            ) (if entry.text or null == null then "" else entry.text);
          home = config.home-manager.users.${config.sinnix.user.name};
          homeText =
            name: entry:
            lib.optionalString (lib.elem name [
              ".profile"
              ".bashrc"
              ".bash_profile"
              ".zshenv"
              ".zshrc"
              ".zprofile"
            ]) (if entry.text or null == null then "" else entry.text);
          values = attrs: lib.concatStringsSep "\n" (map toString (lib.attrValues attrs));
        in
        lib.concatStringsSep "\n" (
          lib.mapAttrsToList etcText config.environment.etc
          ++ lib.mapAttrsToList homeText home.home.file
          ++ [
            config.environment.shellInit
            config.environment.loginShellInit
            config.environment.interactiveShellInit
            (values config.environment.variables)
            (values config.environment.sessionVariables)
            (values config.systemd.globalEnvironment)
            (values home.home.sessionVariables)
            (values home.systemd.user.sessionVariables)
          ]
        );
      shellEnvSpec = secretSpec // {
        name = "agent-shell-env-has-no-secret-values";
        assertions =
          config:
          let
            sources = loginEnvironmentSources config;
            secretPaths = lib.attrValues (
              lib.filterAttrs (name: _: config.age.secrets ? ${name}) config.sinnix.secrets.paths
            );
          in
          [
            {
              assertion =
                !(lib.hasInfix "/run/agenix" sources) && !(lib.any (path: lib.hasInfix path sources) secretPaths);
              message = "a login shell or the user manager reads an agenix secret into its environment";
            }
            {
              assertion = !(config.environment.etc ? "profile.d/agenix-secrets.sh");
              message = "the shell-wide secret export must stay retired";
            }
            {
              assertion = lib.elem "with-secrets" (
                map (package: package.pname or package.name or "") config.environment.systemPackages
              );
              message = "with-secrets must be installed for commands run by hand";
            }
          ];
      };
      duplicateSpec = mkFeatureTest {
        name = "duplicate-dotfile-owner";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          (
            { mkServiceModule, ... }:
            {
              imports = [
                (mkServiceModule {
                  name = "dotfile-first";
                  description = "First dotfile owner";
                  dotfiles.configFile.fixture = "fixture";
                })
                (mkServiceModule {
                  name = "dotfile-second";
                  description = "Second dotfile owner";
                  dotfiles.homeFile.".config//./fixture" = "fixture";
                })
              ];
              sinnix.services.dotfile-first.enable = true;
              sinnix.services.dotfile-second.enable = true;
            }
          )
        ];
        assertions = _: [ ];
      };
      unknownRendererSpec = mkFeatureTest {
        name = "unknown-dotfile-renderer-attribute";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          (
            { mkServiceModule, ... }:
            {
              imports = [
                (mkServiceModule {
                  name = "invalid-dotfile-renderer";
                  description = "Invalid dotfile renderer fixture";
                  dotfiles.configFile.fixture = {
                    source = "fixture";
                    unsupported = true;
                  };
                })
              ];
              sinnix.services.invalid-dotfile-renderer.enable = true;
            }
          )
        ];
        assertions = _: [ ];
      };
      factorySpec = mkFeatureTest {
        name = "capability-factory";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          (
            {
              mkFeatureModule,
              mkServiceModule,
              lib,
              ...
            }:
            {
              imports = [
                (mkFeatureModule {
                  path = [
                    "cli"
                    "factory-fixture"
                  ];
                  description = "Capability feature fixture";
                  subFeatures.nested = {
                    description = "Nested feature fixture";
                    default = true;
                  };
                  extraOptions.nested.value = lib.mkOption {
                    type = lib.types.str;
                    default = "feature-value";
                  };
                  configFn = { user, ... }: {
                    environment.variables.SINNIX_FACTORY_FEATURE_USER = user;
                  };
                })
                (mkServiceModule {
                  name = "factory-fixture";
                  description = "Capability service fixture";
                  surface = {
                    unit = "sinnix-factory-fixture.service";
                  };
                  extraOptions.nested.value = lib.mkOption {
                    type = lib.types.str;
                    default = "service-value";
                  };
                  job = {
                    execStart = "/bin/true";
                    timer.onCalendar = "hourly";
                  };
                  configFn = { user, ... }: {
                    environment.variables.SINNIX_FACTORY_SERVICE_USER = user;
                  };
                })
              ];
              sinnix.features.cli.factory-fixture.enable = true;
              sinnix.services.factory-fixture.enable = true;
            }
          )
        ];
        assertions = config: [
          {
            assertion =
              config.sinnix.features.cli.factory-fixture.nested.enable
              && config.sinnix.features.cli.factory-fixture.nested.value == "feature-value";
            message = "feature factories must merge nested generated and declared options";
          }
          {
            assertion = config.sinnix.services.factory-fixture.nested.value == "service-value";
            message = "service factories must retain nested declared options";
          }
          {
            assertion =
              config.environment.variables.SINNIX_FACTORY_FEATURE_USER == config.sinnix.user.name
              && config.environment.variables.SINNIX_FACTORY_SERVICE_USER == config.sinnix.user.name;
            message = "capability config functions must receive the configured user";
          }
          {
            assertion =
              config.systemd.services.sinnix-factory-fixture.serviceConfig.Type == "oneshot"
              && config.systemd.timers.sinnix-factory-fixture.timerConfig.OnCalendar == "hourly";
            message = "service factories must still render scheduled jobs";
          }
        ];
      };
      factoryCollisionSpec = mkFeatureTest {
        name = "capability-factory-collision";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          (
            { mkServiceModule, lib, ... }:
            {
              imports = [
                (mkServiceModule {
                  name = "factory-collision";
                  description = "Capability collision fixture";
                  extraOptions.enable = lib.mkOption {
                    type = lib.types.str;
                    default = "invalid";
                  };
                })
              ];
            }
          )
        ];
        assertions = _: [ ];
      };
      dotfiles = evalTestSpec system dotfileSpec;
      secrets = evalTestSpec system secretSpec;
      shellEnv = evalTestSpec system shellEnvSpec;
      rejected =
        spec:
        !(builtins.tryEval (builtins.deepSeq (evalTestSpec system spec).config.assertions true)).success;
      duplicateRejected = rejected duplicateSpec;
      unknownRendererRejected = rejected unknownRendererSpec;
      factory = evalTestSpec system factorySpec;
      factoryCollisionRejected = rejected factoryCollisionSpec;
      # The scheduled-job factory is a plain function of lib, so its cadence
      # rendering and refusals are exercised without a host evaluation.
      mkScheduledJob = import ../../modules/lib/scheduled-job.nix { inherit lib; };
      renderTimer =
        timer:
        (mkScheduledJob
          {
            unitName = "sinnix-cadence-fixture";
            description = "Cadence fixture";
          }
          {
            execStart = "/bin/true";
            inherit timer;
          }
        ).systemd.timers.sinnix-cadence-fixture.timerConfig;
      cadenceRefused = timer: !(builtins.tryEval (builtins.deepSeq (renderTimer timer) true)).success;
      # Every accepted cadence is wall-clock: no rendered unit is anchored on
      # its own activation, which a failed start leaves with no next elapse.
      cadenceAccepted =
        lib.all
          (
            case:
            let
              rendered = renderTimer case.timer;
            in
            rendered.OnCalendar == case.calendar && !(rendered ? OnUnitActiveSec)
          )
          [
            {
              timer.intervalSec = 30;
              calendar = "*:*:0/30";
            }
            {
              timer.intervalSec = 60;
              calendar = "*:0/1";
            }
            {
              timer.intervalSec = 300;
              calendar = "*:0/5";
            }
            {
              timer.intervalSec = 7200;
              calendar = "0/2:00:00";
            }
            {
              timer = {
                onCalendar = "hourly";
                onBootSec = "2min";
              };
              calendar = "hourly";
            }
          ];
      # Interval jobs of five minutes or more get a fixed per-unit offset
      # inside their period, so they do not all fire on the same instant;
      # shorter ones and explicit delays are left as declared.
      cadenceSpread =
        let
          spread = renderTimer { intervalSec = 1800; };
          short = renderTimer { intervalSec = 60; };
          explicit = renderTimer {
            intervalSec = 1800;
            randomizedDelaySec = "1min";
          };
        in
        spread.RandomizedDelaySec == 1350
        && spread.FixedRandomDelay
        && !(short ? RandomizedDelaySec)
        && explicit.RandomizedDelaySec == "1min"
        && !(explicit ? FixedRandomDelay);
      cadenceRefusals = map cadenceRefused [
        { onUnitActiveSec = "5min"; }
        {
          intervalSec = 300;
          onCalendar = "hourly";
        }
        # 90s, 7min and 5h do not divide their minute, hour or day.
        { intervalSec = 90; }
        { intervalSec = 420; }
        { intervalSec = 18000; }
        { intervalSec = 0; }
        { intervalSec = "300"; }
      ];
    in
    {
      # One check per boundary, each an accepted fixture beside the fixtures
      # it must refuse, so no single check holds all six evaluations.
      checks.config-boundaries-dotfiles = pkgs.runCommand "sinnix-config-boundaries-dotfiles" { } ''
        test ${if dotfiles.config ? system then "1" else "0"} = 1
        test ${if duplicateRejected then "1" else "0"} = 1
        test ${if unknownRendererRejected then "1" else "0"} = 1
        touch "$out"
      '';
      checks.config-boundaries-secrets = pkgs.runCommand "sinnix-config-boundaries-secrets" { } ''
        test ${if secrets.config ? age then "1" else "0"} = 1
        test ${if emptySecretDeclarations == { } then "1" else "0"} = 1
        test ${if loadedSecretDeclarations.fixture.file == syntheticCiphertext then "1" else "0"} = 1
        test ${
          toString (
            lib.length (
              requiredBuilds loadedSecretDeclarations {
                services.sinex = sinexConsumers // {
                  exclude."code.github".reason = "retired";
                };
                users.users.fixture.hashedPasswordFile = "/run/agenix/fixture";
                systemd.services.retired = {
                  enable = false;
                  serviceConfig.LoadCredential = "key:/run/agenix/retired";
                };
              }
            )
          )
        } = 0
        grep -q 'SINNIX_SECRET_DECLARATIONS.*apply-all.*sinnix-ethereal' ${withoutMap}/testBuildFailure.log
        grep -q 'root-password.*build-system' ${missingLogin}/testBuildFailure.log
        grep -q archive-key ${missingService}/testBuildFailure.log
        grep -q sync-token ${missingService}/testBuildFailure.log
        grep -q repository-password ${missingService}/testBuildFailure.log
        grep -q source-token ${missingService}/testBuildFailure.log
        export SINNIX_SECRET_DECLARATIONS="$PWD/manifest" SINNIX_PRIVATE_FACTS="$PWD/facts"
        deploy=${deploy.deploy-ethereal}/bin/deploy-ethereal
        apply=${deploy.apply-all}/bin/apply-all
        "$apply" && exit 1 || test "$?" = 66
        touch manifest
        "$deploy" root@fixture && exit 1 || test "$?" = 66
        touch facts
        test ${lib.escapeShellArg (builtins.toJSON deployment.flake.colmenaHive)} = '["sinnix-ethereal"]'
        test "$("$apply")" = "apply --impure"
        test "$("$apply" --on sinnix-ethereal)" = "apply --impure --on sinnix-ethereal"
        test "$("$deploy" root@fixture)" = "--option pure-eval false --option eval-cache false --flake .#sinnix-ethereal --target-host root@fixture"
        touch "$out"
      '';
      checks.agent-shell-env-has-no-secret-values =
        pkgs.runCommand "sinnix-agent-shell-env-has-no-secret-values" { }
          ''
            test ${if shellEnv.config ? age then "1" else "0"} = 1
            touch "$out"
          '';
      # The launch-time route: a wrapper and `with-secrets` read the file into
      # the tool's own variable, an explicit caller value wins, and an absent
      # file is skipped only where the caller allows it.
      checks.secret-wrapper-launch =
        let
          wrapper = import ../../modules/lib/secret-wrapper.nix {
            inherit lib pkgs;
            secrets = {
              # Relative to the check's working directory.
              paths = {
                present = "present-secret";
                absent = "absent-secret";
              };
              envNames = {
                present = "PRESENT_KEY";
                absent = "ABSENT_KEY";
              };
            };
          };
          probe = pkgs.writeShellScript "secret-probe" ''
            printf '%s|%s|%s\n' "''${PRESENT_KEY-unset}" "''${ABSENT_KEY-unset}" "$*"
          '';
          launcher = wrapper.mkSecretWrapper "fixture-launcher" {
            command = "${probe}";
            args = [ "fixed" ];
            secretNames = [
              "present"
              "absent"
            ];
          };
        in
        pkgs.runCommand "sinnix-secret-wrapper-launch" { } ''
          printf 'fixture-value' > present-secret
          test "$(${launcher}/bin/fixture-launcher extra)" = 'fixture-value|unset|fixed extra'
          test "$(PRESENT_KEY=caller ${launcher}/bin/fixture-launcher)" = 'caller|unset|fixed'
          with=${wrapper.withSecrets}/bin/with-secrets
          test "$($with present -- ${probe} a)" = 'fixture-value|unset|a'
          test "$($with present 'absent?' -- ${probe})" = 'fixture-value|unset|'
          ! $with absent -- ${probe} 2>/dev/null
          ! $with unknown -- ${probe} 2>/dev/null
          ! $with present 2>/dev/null
          touch "$out"
        '';
      checks.config-boundaries-factory = pkgs.runCommand "sinnix-config-boundaries-factory" { } ''
        test ${if factory.config ? system then "1" else "0"} = 1
        test ${if factoryCollisionRejected then "1" else "0"} = 1
        touch "$out"
      '';
      checks.config-boundaries-timer-cadence =
        pkgs.runCommand "sinnix-config-boundaries-timer-cadence" { }
          ''
            test ${if cadenceAccepted then "1" else "0"} = 1
            test ${if cadenceSpread then "1" else "0"} = 1
            test ${if lib.all (refused: refused) cadenceRefusals then "1" else "0"} = 1
            touch "$out"
          '';
    };
}
