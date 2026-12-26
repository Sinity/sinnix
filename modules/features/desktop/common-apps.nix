# Common desktop applications, and the GUI file-navigation surface.
#
# File navigation has two routes: Yazi in a terminal, and one GUI manager
# declared by `fileNavigation`. Skwir discovers external preview helpers via
# `share/thumbnailers/*.thumbnailer` entries in the desktop profile.
# `places` is the sidebar, rendered once as GTK
# bookmarks and read by every GTK file chooser as well.
#
# docs/desktop-file-navigation.md records the measurements behind the choice.
{
  mkFeatureModule,
  pkgs,
  lib,
  helpers,
  inputs,
  ...
}@args:
let
  # The full 0.9.2 package sets the worker's GStreamer search path to the
  # codec packages alone. Restore coreelements (queue, fakesink, …) in
  # that process only, without rebuilding Skwir or changing other players.
  system = pkgs.stdenv.hostPlatform.system;
  upstream = inputs.skwir.packages.${system}.full;
  gstCore = inputs.nixpkgs.legacyPackages.${system}.gst_all_1.gstreamer;
  skwir = pkgs.symlinkJoin {
    name = "skwir-${upstream.version}";
    paths = [ upstream ];
    nativeBuildInputs = [ pkgs.makeWrapper ];
    meta.mainProgram = "skwir";
    postBuild = ''
      worker=libexec/skwir/skwir-media-worker
      portal=share/dbus-1/services/org.freedesktop.impl.portal.desktop.skwir.service
      unlink "$out/$worker"
      makeWrapper "${upstream}/$worker" "$out/$worker" \
        --prefix GST_PLUGIN_PATH_1_0 : "${lib.getLib gstCore}/lib/gstreamer-1.0"
      unlink "$out/bin/skwir"
      makeWrapper ${lib.getExe upstream} "$out/bin/skwir" \
        --set SKWIR_MEDIA_WORKER "$out/$worker"
      unlink "$out/bin/skw"
      makeWrapper "$out/bin/skwir" "$out/bin/skw" --add-flags view
      unlink "$out/$portal"
      substitute "${upstream}/$portal" "$out/$portal" --replace-fail "${upstream}/bin/skwir" "$out/bin/skwir"
    '';
  };

  # Skwir gives the entire thumbnailer ten seconds. Seek near the beginning
  # even on long recordings, leaving time for a non-seeking decode of short
  # clips and streams with no usable index. Uppercase V excludes cover art.
  videoThumbnail = pkgs.writeShellApplication {
    name = "sinnix-video-thumbnail";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.ffmpeg
    ];
    text = ''
      input=$1 output=$2 size=$3
      [[ $size =~ ^[1-9][0-9]*$ ]] || exit 2
      frame() {
        timeout --foreground -k 0.3s 4s ffmpeg -nostdin -v error -y \
          -protocol_whitelist file -filter_threads 1 -threads 2 "$@" -i "$input" \
          -map 0:V:0 -frames:v 1 -vf "scale=$size:$size:force_original_aspect_ratio=decrease" \
          -threads 1 -c:v png -f image2pipe - > "$output" && [[ -s $output ]]
      }
      frame -ss 1 || frame
    '';
  };
  # Keep the upstream audio helper, executable and MIME coverage. A new
  # entry name also lets Skwir retry failures cached with the old provider.
  previewMedia = pkgs.symlinkJoin {
    name = "sinnix-media-thumbnails";
    paths = [ pkgs.ffmpegthumbnailer ];
    postBuild = ''
      cd "$out/share/thumbnailers"
      {
        echo '[Thumbnailer Entry]'
        echo 'TryExec=${lib.getExe videoThumbnail}'
        echo 'Exec=${lib.getExe videoThumbnail} %i %o %s'
        grep '^MimeType=' ffmpegthumbnailer.thumbnailer
      } > sinnix-video.thumbnailer
      unlink ffmpegthumbnailer.thumbnailer
    '';
  };
in
mkFeatureModule {
  path = [
    "desktop"
    "common-apps"
  ];
  description = "Common desktop applications and settings";
  extraOptions = {
    fileNavigation = {
      manager = lib.mkOption {
        type = lib.types.package;
        default = skwir;
        description = "GUI file manager that owns folder opening and place navigation.";
      };
      managerDesktopEntry = lib.mkOption {
        type = lib.types.str;
        default = "org.skwir.skwir.desktop";
        description = "Desktop entry shipped by `manager`, declared as the inode/directory handler.";
      };
      previewHelpers = lib.mkOption {
        type = lib.types.listOf lib.types.package;
        default = [
          previewMedia
          pkgs.evince
        ];
        description = ''
          Packages that register `share/thumbnailers` entries. Each entry must
          cover a content type the manager cannot render itself; dropping one
          removes previews for that type.
        '';
      };
      places = lib.mkOption {
        type = lib.types.listOf (
          lib.types.submodule {
            options = {
              name = lib.mkOption {
                type = lib.types.str;
                description = "Sidebar label.";
              };
              path = lib.mkOption {
                type = lib.types.str;
                description = "Absolute directory the label opens.";
              };
            };
          }
        );
        default = [ ];
        description = ''
          Frequent locations, in sidebar order. Every entry must come from a
          declared root (`sinnix.paths`, `sinnix.projects`, XDG user dirs) so
          the sidebar cannot drift from the filesystem layout.
        '';
      };
    };
  };
  dotfiles.configFile = {
    "yazi/opener.toml" = {
      source = "yazi/opener.toml";
      force = true;
    };
    "yazi/yazi.toml" = {
      source = "yazi/yazi.toml";
      force = true;
    };
    "yazi/keymap.toml" = {
      source = "yazi/keymap.toml";
      force = true;
    };
    "yazi/plugins/play-view.yazi/main.lua" = {
      source = "yazi/plugins/play-view.yazi/main.lua";
      force = true;
    };
    "yazi/plugins/compare.yazi/main.lua" = {
      source = "yazi/plugins/compare.yazi/main.lua";
      force = true;
    };
    "yazi/plugins/sinnix-video-preview.yazi/main.lua" = {
      source = "yazi/plugins/sinnix-video-preview.yazi/main.lua";
      force = true;
    };
    "audacity/audacity.cfg" = "audacity/audacity.cfg";
  };
  configFn =
    {
      config,
      helpers,
      user,
      cfg,
      lib,
      pkgs,
      ...
    }:
    let
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
      nav = cfg.fileNavigation;
      skwirMcp = pkgs.writeShellScriptBin "mcp-skwir" ''
        exec ${lib.getExe nav.manager} mcp "$@"
      '';
      paths = config.sinnix.paths;
      graphical = "graphical-session.target";
      chatgptState = "${paths.stateRoot}/chatgpt-app";
    in
    {
      sinnix.persistence.home.directories = [
        {
          directory = ".config/skwir";
          mode = "0700";
        }
        {
          directory = ".local/share/skwir";
          mode = "0700";
        }
        {
          directory = ".local/state/skwir";
          mode = "0700";
        }
        {
          directory = ".config/skwird";
          mode = "0700";
        }
        {
          directory = ".local/state/skwird";
          mode = "0700";
        }
        {
          directory = ".config/LearnHarness";
          mode = "0700";
        }
      ];

      sinnix.features.desktop.common-apps.fileNavigation.places = lib.mkDefault (
        lib.optional (paths.activeProjectRoot != config.sinnix.projects.root) {
          name = "Development projects";
          path = paths.activeProjectRoot;
        }
        ++ [
          {
            name = "Realm projects";
            path = config.sinnix.projects.root;
          }
          {
            name = "Sinnix source";
            path = paths.projectRoot;
          }
          {
            name = "Sinnix analyses";
            path = "${paths.activeProjectRoot}/sinnix/analysis";
          }
          {
            name = "File catalog";
            path = "${paths.realmRoot}/report/catalog";
          }
          {
            name = "Realm";
            path = paths.realmRoot;
          }
          {
            name = "Realm state";
            path = paths.stateRoot;
          }
          {
            name = "Library";
            path = paths.libraryRoot;
          }
          {
            name = "Downloads";
            path = config.home-manager.users.${user}.xdg.userDirs.download;
          }
          {
            name = "Torrent inbox";
            path = "${paths.torrentInbox}/torrent";
          }
        ]
      );

      home-manager.users.${user} =
        {
          pkgs,
          lib,
          config,
          ...
        }:
        {
          imports = [
            inputs.skwir.homeManagerModules.default
            inputs.skwird.homeManagerModules.default
          ];

          programs.skwir = {
            enable = true;
            package = nav.manager;
            mutableSettings = true;
            settings.plugins.control.enabled = true;
          };
          # The user-session socket starts the name index on first use.
          services.skwird.enable = true;

          # Skwir imports per-user Dolphin service menus as custom actions.
          # Keep this separate from the mutable native custom-actions list:
          # declaratively replacing that list would erase user-created actions.
          xdg.dataFile."kio/servicemenus/sinnix-decisions.desktop" = {
            executable = true;
            text = ''
              [Desktop Entry]
              Type=Service
              MimeType=all/allfiles;inode/directory;
              Actions=review;
              X-KDE-ServiceTypes=KonqPopupMenu/Plugin

              [Desktop Action review]
              Name=Review decisions
              Exec=skwir-decisions %F
              Icon=document-properties
            '';
          };

          xdg.dataFile."kio/servicemenus/sinnix-play-mpv.desktop" = {
            executable = true;
            text = ''
              [Desktop Entry]
              Type=Service
              MimeType=video/*;audio/*;image/*;
              Actions=play;
              X-KDE-ServiceTypes=KonqPopupMenu/Plugin

              [Desktop Action play]
              Name=Play selection in MPV
              Exec=mpv -- %F
              Icon=mpv
            '';
          };

          # The system portal configuration in ui.nix owns Open/Save dialogs.
          # Folder opening is owned by mime.nix. Also cover the standard
          # FileManager1 ShowItems/ShowFolders API, including when Skwir is closed.
          xdg.dataFile."dbus-1/services/org.freedesktop.FileManager1.service".text = ''
            [D-BUS Service]
            Name=org.freedesktop.FileManager1
            Exec=${lib.getExe nav.manager} --file-manager
          '';

          # obex-data-server 0.4.6 ships its session-bus activation file as
          # obex-data-server.service, but the bus looks activation files up
          # by bus name, so OBEX receive needs it as org.openobex.service.
          # recheck: when nixpkgs' obex_data_server ships the file under the
          # bus name.
          xdg.dataFile."dbus-1/services/org.openobex.service".text = ''
            [D-BUS Service]
            Name=org.openobex
            Exec=${pkgs.obex_data_server}/bin/obex-data-server --no-daemon
          '';
          # The session starts blueman-applet as its own unit (base.nix); a
          # hidden user entry of the same name keeps the XDG autostart
          # generator from starting a second one from blueman's own entry.
          xdg.configFile."autostart/blueman.desktop".text = ''
            [Desktop Entry]
            Type=Application
            Name=Blueman Applet
            Hidden=true
          '';
          # Local tasks use the same tools as the graphical user's other agents.
          systemd.user.services.app-chatgpt = {
            Unit = {
              Description = "ChatGPT desktop";
              After = [ graphical ];
              PartOf = [ graphical ];
              Requisite = [ graphical ];
              # A switch must not close the open app; a new launcher takes
              # effect at its next start.
              X-RestartIfChanged = false;
            };
            Service = {
              Type = "exec";
              ExecStart = "${lib.getExe scriptPkgs.chatgpt-app} --systemd-service";
              Environment = "CHATGPT_APP_HOME=${chatgptState}";
              Restart = "on-failure";
              RestartSec = "10s";
            };
            Install.WantedBy = [ graphical ];
          };

          home.packages = [
            nav.manager
            scriptPkgs.sinnix-ui-run
            skwirMcp
            (import ../../../pkgs/skwir-decisions { inherit pkgs; })
          ]
          ++ nav.previewHelpers
          ++ (with pkgs; [
            tremotesf
            transmission-remote-gtk
            pwvucontrol
            blueman
            weechat
            solaar
            imgur-screenshot
            aria2
            lnch
            libnotify
            scriptPkgs.chatgpt-app
            scriptPkgs.freefall
            scriptPkgs.learnharness
            scriptPkgs.sinnix-rank-desktop
            scriptPkgs.media-preview-cache
            scriptPkgs.video-projection
          ]);

          # One bookmarks file serves the manager's sidebar and every GTK file
          # chooser, including the portal's.
          gtk.gtk3.bookmarks = map (place: "file://${place.path} ${place.name}") nav.places;

          home.file = {
            ".local/bin/imgur-screenshot" = {
              text = ''
                #!/usr/bin/env bash
                set -euo pipefail

                NO_NOTIFY_DIR="$HOME/.local/lib/imgur-screenshot/no-notify"
                if [ -d "$NO_NOTIFY_DIR" ]; then
                  export PATH="$NO_NOTIFY_DIR:$PATH"
                fi

                exec "${lib.getExe pkgs.imgur-screenshot}" "$@"
              '';
              executable = true;
            };
            ".local/lib/imgur-screenshot/no-notify/notify-send" = {
              text = ''
                #!/usr/bin/env bash
                set -euo pipefail

                # Silence notifications for imgur-screenshot to avoid DBus errors.
                exit 0
              '';
              executable = true;
            };
          };

          xdg = {
            configFile = {
              "imgur-screenshot/settings.conf".text = ''
                OPEN="false"
                EDIT="false"
                CHECK_UPDATE="false"
              '';
            };
          };
        };
    };
} args
