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
                  meta.dotfiles.configFile.disabledFixture = "fixture";
                })
                (mkServiceModule {
                  name = "dotfile-fixture";
                  description = "Dotfile renderer fixture";
                  meta.dotfiles.configFile.fixture = {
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
                && lib.hasInfix "GITHUB_TOKEN" config.sinnix.secrets.exportScript;
              message = "an explicit declaration must preserve specialized permissions and exports";
            }
          ];
        })
        // {
          specialArgs.secretDeclarations = {
            fixture.file = syntheticCiphertext;
            github-token.file = syntheticCiphertext;
          };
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
                  meta.dotfiles.configFile.fixture = "fixture";
                })
                (mkServiceModule {
                  name = "dotfile-second";
                  description = "Second dotfile owner";
                  meta.dotfiles.homeFile.".config//./fixture" = "fixture";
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
                  meta.dotfiles.configFile.fixture = {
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
