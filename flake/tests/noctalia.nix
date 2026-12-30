# Noctalia v5 plugin lint, configuration and EGL checks.
{ inputs, ... }:
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      eglPlatform = import ../../modules/lib/noctalia-egl-platform.nix { inherit pkgs; };
      # The deployed package: nixpkgs' cached, unpatched build.
      inherit (pkgs) noctalia;
    in
    {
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
        noctalia-bar-lint =
          pkgs.runCommand "noctalia-bar-lint-check"
            {
              nativeBuildInputs = [
                noctalia
                pkgs.bash
                pkgs.coreutils
                pkgs.luau
                pkgs.sqlite
              ];
            }
            ''
              # Manifest/settings cross-check, then a real parse of every entry:
              # `noctalia plugins lint` does not compile Luau, so a syntax error
              # would otherwise surface only at live shell load.
              for plugin in ${../../dots/noctalia/plugins/sinnix-bar} ${../../dots/noctalia/plugins/sinnix-launcher}; do
                noctalia plugins lint "$plugin"
                for entry in "$plugin"/*.luau; do
                  luau-compile --binary "$entry" > /dev/null
                done
              done
              # Open the hosted page of the bar's panel on made-up snapshots.
              cat ${./noctalia-bar-stubs.luau} \
                ${../../dots/noctalia/plugins/sinnix-bar}/overview.luau \
                ${./noctalia-bar-cases.luau} > overview-case.luau
              luau overview-case.luau
              # Run each launcher provider against host stubs; the browser
              # provider's SQL runs on a fixture History database.
              for provider in browser projects actions work keys; do
                { cat ${./noctalia-launcher-stubs.luau}
                  printf 'PROVIDER = "%s"\n' "$provider"
                  cat ${../../dots/noctalia/plugins/sinnix-launcher}/$provider.luau ${./noctalia-launcher-cases.luau}
                } > "$provider-case.luau"
                luau "$provider-case.luau" > "$provider.out"
              done
              head -n 1 browser.out > history.sql
              sqlite3 history.db < ${./noctalia-launcher-history.sql}
              sqlite3 history.db < history.sql > history.rows
              cmp ${./noctalia-launcher-history.expected} history.rows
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
        noctalia-wallpaper-scripts =
          pkgs.runCommand "noctalia-wallpaper-scripts-check"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.coreutils
                pkgs.ripgrep
              ];
            }
            ''
              ${pkgs.bash}/bin/bash ${../../flake/tests/noctalia-wallpaper-scripts.sh} \
                ${../../scripts/sinnix-wallpaper} \
                ${../../scripts/sinnix-wallpaper-timeofday} \
                ${../../flake/tests/noctalia-wallpaper-timeofday.sh}
              touch "$out"
            '';
      };
    };
}
