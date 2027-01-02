{
  mkFeatureModule,
  lib,
  pkgs,
  ...
}@args:
mkFeatureModule {
  path = [
    "desktop"
    "xr"
  ];
  description = "PC VR, spatial desktop, and Quest management";
  subFeatures = {
    alvr = {
      description = "ALVR SteamVR streaming dashboard";
      default = true;
    };
    wivrn = {
      description = "WiVRn OpenXR streaming dashboard and LAN discovery";
      default = true;
    };
    kdeconnect = {
      description = "KDE Connect LAN companion for headset file and input utilities";
      default = true;
    };
    desktop = {
      description = "WayVR spatial desktop and Sunshine/Moonlight fallback";
      default = true;
    };
  };
  configFn =
    {
      config,
      lib,
      pkgs,
      cfg,
      user,
      helpers,
      ...
    }:
    let
      # Upstream Monado here supports the original PS VR only. Keep the
      # PS VR2 fork and its runtime manifest local to the WayVR launch.
      driverKit = pkgs.monado.overrideAttrs (old: {
        pname = "psvr2-openxr";
        version = "0.7";
        src = pkgs.fetchurl {
          name = "psvr2-driverkit-source.tar.gz";
          url = "https://codeload.github.com/mkooner/PSVR2-DriverKit/tar.gz/e48cb6655f7954122987c4a31eb493ce75dcf576";
          hash = "sha256-Muu2jTd0W3KFJ1uOD8M4ycY3vL6m3oB0a8myIRsO7pU=";
        };
        sourceRoot = "PSVR2-DriverKit-e48cb6655f7954122987c4a31eb493ce75dcf576/monado";
        patches = [ ];
        # The mirror needs a graphics queue. Upstream tests only whether
        # XRT_COMPOSITOR_COMPUTE exists, so even "0" disables the window.
        postPatch = ''
          substituteInPlace src/xrt/compositor/main/comp_window_peek.c \
            --replace-fail 'const char *compute = getenv("XRT_COMPOSITOR_COMPUTE");' 'const bool compute = c->settings.use_compute;' \
            --replace-fail 'COMP_ERROR(w->c, "comp_target_acquire: %s", vk_str_result(ret));' 'COMP_ERROR(w->c, "comp_target_acquire: %s", vk_str_result(ret)); return;' \
            --replace-fail 'while (w->running) {' 'while (w->running) { SDL_Delay(5);'
        '';
        nativeBuildInputs = old.nativeBuildInputs ++ [ pkgs.ninja ];
        buildInputs = with pkgs; [
          bluez
          cjson
          dbus
          eigen
          elfutils
          libdrm
          libffi
          libxau
          libxext
          libxdmcp
          libGL
          libjpeg
          libusb1
          libuv
          libxcb
          libxrandr
          SDL2
          udev
          vulkan-headers
          vulkan-loader
          wayland
          wayland-protocols
          wayland-scanner
          zlib
          zstd
          ceres-solver
        ];
        cmakeFlags = old.cmakeFlags ++ [
          "-DXRT_FEATURE_WINDOW_PEEK=ON"
          "-DXRT_HAVE_WAYLAND_DIRECT=ON"
          "-DXRT_FEATURE_DEBUG_GUI=OFF"
          "-DXRT_BUILD_DRIVER_PSVR2=ON"
          "-DXRT_BUILD_DRIVER_PSSENSE=ON"
          "-DXRT_FEATURE_STEAMVR_PLUGIN=ON"
          "-DGIT_DESC=DriverKit-e48cb6655"
        ];
        ninjaFlags = [
          "monado-service"
          "psvr2-xr-models"
          "openxr_monado"
          "monado"
        ];
        installPhase = ''
          mkdir -p "$out/build/src/xrt/targets" "$out/build/steamvr-monado-psvr2" "$out/kit"
          (cd src/xrt/targets && cp --parents service/monado-service steamvr_hand_view/psvr2-xr-models openxr/libopenxr_monado.so libmonado/libmonado.so.*.*.* "$out/build/src/xrt/targets")
          cp -r ../src/xrt/targets/steamvr_hand_view/resources "$out/build/steamvr-monado-psvr2/"
          substitute openxr_monado-dev.json "$out/build/openxr_monado-dev.json" --replace-fail "$PWD" "$out/build"
          substitute ../../launch-openxr.sh "$out/kit/launch-openxr.sh" \
            --replace-fail 'LOGDIR="$HERE/logs"' 'LOGDIR="$XDG_RUNTIME_DIR/psvr2"'
        '';
      });
      launch =
        options:
        "${pkgs.coreutils}/bin/env MONADO_BUILD=${driverKit}/build PSVR2_RECORD_FILE=/dev/null PSVR2_CONTROLLER_MODELS=1 ${options} ${pkgs.bash}/bin/bash ${driverKit}/kit/launch-openxr.sh ${pkgs.wayvr}/bin/wayvr --openxr --show --no-audio --no-autostart";
      lanInterface = "enp4s0";
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
    in
    lib.mkMerge [
      {
        # uaccess must be assigned before systemd's seat-late rules.
        services.udev.packages = [
          (pkgs.writeTextFile {
            name = "psvr2-udev";
            destination = "/lib/udev/rules.d/70-psvr2.rules";
            text = ''
              SUBSYSTEM=="usb|hidraw", ATTRS{idVendor}=="054c", ATTRS{idProduct}=="0cde|0e45|0e46", TAG+="uaccess"
              SUBSYSTEM=="hidraw", KERNELS=="0005:054C:0E45.*|0005:054C:0E46.*", TAG+="uaccess"
            '';
          })
        ];
        home-manager.users.${user} = {
          xdg.desktopEntries.psvr2-wayvr = {
            name = "PS VR2 Desktop";
            categories = [ "Game" ];
            exec = launch "";
            actions.mirror = {
              name = "Mirror left eye on monitor";
              exec = launch "XRT_WINDOW_PEEK=left XRT_COMPOSITOR_COMPUTE=0";
            };
          };
          # Keep OpenXR runtime choice out of the ambient desktop environment:
          # WiVRn and SteamVR select it for their own launched session.
          home.packages = with pkgs; [
            monado
            opencomposite
            wayvr
            xrizer
          ];
        };
      }
      (lib.mkIf cfg.alvr.enable {
        # ALVR pins FFmpeg 6.0, whose libsvtav1 wrapper no longer builds
        # against SVT-AV1 4. ALVR encodes AV1 through VAAPI or NVENC, never
        # SVT-AV1, so its FFmpeg is built without that library.
        home-manager.users.${user}.home.packages = [
          (pkgs.alvr.override {
            ffmpeg-alvr = pkgs.alvr.ffmpeg-alvr.override {
              ffmpeg_6 = pkgs.ffmpeg_6.override { withSvtav1 = false; };
            };
          })
        ];
        # The streamer only listens while its dashboard/session is launched.
        networking.firewall.interfaces.${lanInterface} = {
          allowedTCPPorts = [
            9943
            9944
          ];
          allowedUDPPorts = [
            9943
            9944
          ];
        };
      })
      (lib.mkIf cfg.wivrn.enable {
        services.wivrn = {
          enable = true;
          steam.importOXRRuntimes = true;
        };
        services.avahi = {
          enable = true;
          nssmdns4 = true;
          openFirewall = false;
          settings.publish = {
            disable-publishing = false;
            disable-user-service-publishing = false;
            publish-addresses = true;
          };
        };
        networking.firewall.interfaces.${lanInterface} = {
          # The Quest archive, WiVRn, and MiniDLNA remain scoped to the
          # physical LAN. MiniDLNA supplies DeoVR's native folder browser.
          allowedTCPPorts = [
            9757
            9790
            8200
          ];
          allowedUDPPorts = [
            1900
            5353
            9757
          ];
        };
        systemd.user.services.sinnix-quest-media = {
          description = "Private Quest video archive HTTP server";
          serviceConfig = {
            ExecStart = "${pkgs.python3}/bin/python3 -m http.server 9790 --bind 0.0.0.0 --directory /realm/device/quest-3/history/videoshots";
            Restart = "on-failure";
            RestartSec = "5s";
          };
        };
        # Persist minidlna's /var/cache index so a root wipe does not force a full media-tree scan at boot.
        sinnix.persistence.system.directories = [
          {
            directory = "/var/cache/minidlna";
            user = "minidlna";
            group = "minidlna";
            mode = "0750";
          }
        ];
        services.minidlna = {
          enable = true;
          settings = {
            friendly_name = "Sinnix external media";
            inotify = "yes";
            media_dir = [ "V,/neo-outer-realm" ];
            root_container = ".";
          };
        };
        # On demand (`systemctl start minidlna`): every start rescans the
        # whole media tree, which is gigabytes of reads for a server used
        # only during a headset session.
        systemd.services.minidlna.wantedBy = lib.mkForce [ ];
        # It serves the outer disk to the LAN; the operator's data root does
        # not exist in its namespace.
        systemd.services.minidlna.serviceConfig.InaccessiblePaths = [ "-/realm" ];
        systemd.user.services.sinnix-quest-player = {
          description = "Authenticated native Quest video playback session";
          path = [
            scriptPkgs.sinnix-quest
            scriptPkgs.sinnix-quest-player
            pkgs.android-tools
          ];
          environment.SINNIX_QUEST_ADB_COMMAND = "sinnix-quest adb";
          serviceConfig = {
            ExecStart = "${scriptPkgs.sinnix-quest-player}/bin/sinnix-quest-player serve";
            Restart = "no";
          };
        };
        # Archives are retained until a later realm backup receipt exists;
        # the script exits successfully when the USB headset is absent, so a
        # daily timer is safe on an unattended workstation.
        sinnix.runtime.units.quest-media-prune = {
          unit = "sinnix-quest-media-prune.timer";
          manager = "user";
          notifyOnFailure = true;
        };
      })
      (lib.mkIf cfg.wivrn.enable (
        lib.sinnix.mkScheduledJob
          {
            unitName = "sinnix-quest-media-prune";
            description = "Prune Quest recordings safely archived and backed up for 30 days";
            surface = config.sinnix.runtime.units.quest-media-prune;
          }
          {
            manager = "user";
            execStart = lib.getExe (
              pkgs.writeShellApplication {
                name = "sinnix-quest-media-prune";
                runtimeInputs = [ scriptPkgs.sinnix-quest ];
                text = ''
                  if sinnix-quest doctor >/dev/null; then
                    exec sinnix-quest media prune --apply
                  fi
                '';
              }
            );
            timer = {
              onCalendar = "*-*-* 03:30:00";
              persistent = true;
              randomizedDelaySec = "20min";
              accuracySec = "5min";
              description = "Daily safe Quest recording retention pass";
            };
          }
      ))
      (lib.mkIf cfg.desktop.enable {
        # Sunshine's Run in Terminal desktop action invokes gio directly.
        environment.systemPackages = [ pkgs.glib.bin ];
        services.sunshine = {
          enable = true;
          autoStart = false;
          # wlroots exports the desktop as DMA-BUF frames.  NVENC alone is
          # insufficient for that path: Sunshine needs its CUDA importer too.
          # The cached CUDA build (flake/overlay/package/local-ai.nix).
          package = pkgs.sunshine-cuda;
          settings = {
            capture = "wlr";
            encoder = "nvenc";
            nvenc_preset = 1;
          };
          # The desktop entry is deliberately minimal. Pairing and session
          # credentials remain Sunshine-owned mutable state, not Nix text.
          applications.apps = [
            {
              name = "Sinnix desktop";
              auto-detach = "true";
            }
          ];
        };
        # Sunshine dlopens NVENC at runtime. NixOS exposes the matched driver
        # libraries here rather than in the package closure.
        systemd.user.services.sunshine.environment.LD_LIBRARY_PATH = "/run/opengl-driver/lib";
        networking.firewall.interfaces.${lanInterface} = {
          # Sunshine's default base port is 47989. Keep Moonlight traffic on
          # the physical LAN instead of opening the service globally.
          allowedTCPPorts = [
            47984
            47989
            47990
            48010
          ];
          allowedUDPPorts = [
            47998
            47999
            48000
            48002
            48010
          ];
        };
      })
      (lib.mkIf cfg.kdeconnect.enable {
        home-manager.users.${user}.home.packages = [ pkgs.kdePackages.kdeconnect-kde ];
        # KDE Connect discovers and transports only on the local physical LAN.
        networking.firewall.interfaces.${lanInterface} = {
          allowedTCPPortRanges = [
            {
              from = 1714;
              to = 1764;
            }
          ];
          allowedUDPPortRanges = [
            {
              from = 1714;
              to = 1764;
            }
          ];
        };
      })
    ];
} args
