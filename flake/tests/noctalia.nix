# Noctalia v5 plugin lint and bounded bridge contract.
{ inputs, ... }:
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      eglPlatform = import ../../modules/lib/noctalia-egl-platform.nix { inherit pkgs; };
      noctalia = pkgs.callPackage "${inputs.noctalia}/nix/package.nix" { };
      noctaliaThemeDefaultsMigration = noctalia.overrideAttrs (old: {
        # Match the deployed source, but opt into Meson's test targets only for
        # this check. The production package deliberately keeps tests disabled.
        patches = (old.patches or [ ]) ++ [
          ../../modules/features/desktop/noctalia-notification-prewarm.patch
          ../../modules/features/desktop/noctalia-automation-ipc.patch
        ];
        postPatch = (old.postPatch or "") + ''
          patch -p1 < ${../../modules/features/desktop/noctalia-pipewire-reconnect.patch}
        '';
        mesonFlags = builtins.filter (flag: flag != "-Dtests=disabled") (old.mesonFlags or [ ]) ++ [
          "-Dtests=enabled"
        ];
        # Do not compile Noctalia's complete upstream suite: this target pulls
        # in the core library plus the one migration executable under test.
        buildPhase = ''
          runHook preBuild
              meson compile theme_defaults_migration_test
          runHook postBuild
        '';
        doCheck = true;
        checkPhase = ''
          runHook preCheck
              meson test --no-rebuild --print-errorlogs theme_defaults_migration
          runHook postCheck
        '';
        installPhase = ''
          mkdir -p "$out"
          touch "$out/passed"
        '';
        postFixup = "";
      });
    in
    {
      # A third noctalia build with Meson's test targets: heavy, and the build
      # that ran the host out of memory on 30 November.
      heavyChecks.noctalia-theme-defaults-migration = noctaliaThemeDefaultsMigration;
      checks = {
        noctalia-egl-wayland2 = eglPlatform.package;
        noctalia-egl-queues =
          pkgs.runCommand "noctalia-egl-queues-check"
            {
              nativeBuildInputs = [
                pkgs.stdenv.cc
                pkgs.pkg-config
                pkgs.binutils
                pkgs.python3
                pkgs.patch
              ];
              buildInputs = [ pkgs.wayland ];
              BASELINE_EGL = pkgs.egl-wayland2;
              PATCHED_EGL = eglPlatform.package;
              EGL_PLATFORM_FILES = builtins.toJSON eglPlatform.files;
            }
            ''
              ulimit -c 0
              cp ${pkgs.egl-wayland2.src}/src/wayland/wayland-swapchain.c patched.c
              mkdir -p source/src/wayland
              mv patched.c source/src/wayland/wayland-swapchain.c
              patch -d source -p1 < ${../../modules/features/desktop/noctalia-egl-wayland2-release-events.patch}
              python3 ${./noctalia-egl-wayland2.py} \
                ${pkgs.egl-wayland2.src}/src/wayland/wayland-swapchain.c \
                source/src/wayland/wayland-swapchain.c \
                ${./noctalia-egl-queues.c} ${./noctalia-wayland-release.c} "$out"
            '';
        noctalia-egl-options =
          let
            host = inputs.self.nixosConfigurations.sinnix-prime;
            config = host.config;
            other =
              (host.extendModules {
                modules = [
                  ({ lib, ... }: { services.xserver.videoDrivers = lib.mkForce [ "modesetting" ]; })
                ];
              }).config;
            service =
              config: config.home-manager.users.${config.sinnix.user.name}.systemd.user.services.noctalia.Service;
          in
          assert builtins.elem eglPlatform.environment (service config).Environment;
          assert
            !(builtins.any (pkgs.lib.hasPrefix "__EGL_EXTERNAL_PLATFORM_CONFIG_FILENAMES=") (service other)
            .Environment);
          pkgs.runCommand "noctalia-egl-options-check" { } "touch $out";
        noctalia-hub-bridge =
          pkgs.runCommand "noctalia-hub-bridge-check"
            {
              nativeBuildInputs = [
                noctalia
                pkgs.bash
                pkgs.coreutils
                pkgs.gnugrep
                pkgs.gnused
                pkgs.luau
                pkgs.python3
              ];
            }
            ''
              NOCTALIA_HUB_PLUGIN=${../../dots/noctalia/plugins/sinnix-hub} \
              NOCTALIA_HUB_SERVER=${../../pkgs/sinnix-hub-server} \
              NOCTALIA_RUNTIME=${../../pkgs/sinnix-runtime} \
              NOCTALIA_HUB_CONTRACT=${../../flake/tests/noctalia-state-contract.py} \
              NOCTALIA_HUB_ORDERING=${./noctalia-hub-ordering.py} \
                ${pkgs.bash}/bin/bash ${../../flake/tests/noctalia-hub-bridge.sh}
              touch "$out"
            '';
        noctalia-bar-lint =
          pkgs.runCommand "noctalia-bar-lint-check"
            {
              nativeBuildInputs = [
                noctalia
                pkgs.bash
                pkgs.coreutils
                pkgs.luau
              ];
            }
            ''
              # Manifest/settings cross-check, then a real parse of every entry:
              # `noctalia plugins lint` does not compile Luau, so a syntax error
              # would otherwise surface only at live shell load.
              noctalia plugins lint ${../../dots/noctalia/plugins/sinnix-bar}
              for entry in ${../../dots/noctalia/plugins/sinnix-bar}/*.luau; do
                luau-compile --binary "$entry" > /dev/null
              done
              touch "$out"
            '';
        noctalia-config-validate =
          pkgs.runCommand "noctalia-config-validate-check"
            {
              nativeBuildInputs = [
                noctalia
                pkgs.bash
                pkgs.coreutils
              ];
            }
            ''
              ${pkgs.bash}/bin/bash ${../../flake/tests/noctalia-config.sh} ${../../dots/noctalia}
              touch "$out"
            '';
        noctalia-patches-apply =
          pkgs.runCommand "noctalia-patches-apply-check"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.coreutils
                pkgs.git
                pkgs.patch
                pkgs.ripgrep
              ];
            }
            ''
              ${pkgs.bash}/bin/bash ${../../flake/tests/noctalia-patches.sh} \
                ${inputs.noctalia.outPath} \
                ${../../modules/features/desktop/noctalia-automation-ipc.patch} \
                ${../../modules/features/desktop/noctalia-pipewire-reconnect.patch} \
                ${../../scripts/sinnix-wallpaper} \
                ${../../scripts/sinnix-wallpaper-timeofday} \
                ${../../flake/tests/noctalia-wallpaper-timeofday.sh}
              touch "$out"
            '';
      };
    };
}
