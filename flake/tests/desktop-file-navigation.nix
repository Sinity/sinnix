# Contract for the GUI file-navigation route: manager, preview helpers,
# declarative places, portal file selection, and MIME ownership.
# Decisions and measurements: docs/desktop-file-navigation.md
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
      inherit (testLib)
        baseTestConfig
        evalTestSpec
        hmFor
        mkHmRuntimeCheck
        mkRuntimeCheck
        mountTmpfsRoots
        ;

      fixtures = ../tests/fixtures/desktop-file-navigation;

      # Content types the manager cannot render itself: each one must be
      # claimed by a declared preview helper.
      previewCases = [
        {
          mime = "video/mp4";
          fixture = "sample.mp4";
        }
        {
          mime = "application/pdf";
          fixture = "sample.pdf";
        }
      ];

      # Desktop entries that would otherwise win the types mime.nix declares:
      # kitty claims inode/directory, and the PDF preview helper claims
      # application/pdf.
      competingHandlers = [
        pkgs.kitty
        pkgs.qutebrowser
      ];

      # One type per family mime.nix owns; each must stay explicitly declared
      # rather than resolving through installed desktop entries.
      representativeHandlers = [
        {
          mime = "text/plain";
          handler = "sinnix-text-preview.desktop";
        }
        {
          mime = "text/html";
          handler = "google-chrome.desktop";
        }
        {
          mime = "application/pdf";
          handler = "org.qutebrowser.qutebrowser.desktop";
        }
        {
          mime = "image/png";
          handler = "imv.desktop";
        }
        {
          mime = "video/mp4";
          handler = "mpv.desktop";
        }
      ];

      navOf = config: config.sinnix.features.desktop.common-apps.fileNavigation;

      spec = {
        name = "desktop-file-navigation";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          (_: {
            networking.hostName = "desktop-file-navigation";
            sinnix.machine.isDesktop = true;
          })
        ];
        assertions =
          config:
          let
            hm = hmFor config;
            nav = navOf config;
            # By name: derivation equality compares output paths, which would
            # instantiate every package in the profile.
            installed =
              package: builtins.any (candidate: candidate.name or null == package.name) hm.home.packages;
            portalDirUnits = lib.filterAttrs (
              _: unit: (unit.environment or { }) ? XDG_DESKTOP_PORTAL_DIR
            ) config.systemd.user.services;
            expectedBookmarks = map (place: "file://${place.path} ${place.name}") nav.places;
            expectedCorpusEntrances = {
              Documents = "${config.sinnix.paths.realmRoot}/document";
              Pictures = config.sinnix.paths.photosRoot;
              Projects = config.sinnix.projects.root;
              Videos = "${config.sinnix.paths.realmRoot}/library/video";
            };
            livePathVariables = {
              XDG_DOCUMENTS_DIR = hm.xdg.userDirs.documents;
              XDG_PICTURES_DIR = hm.xdg.userDirs.pictures;
              XDG_PROJECTS_DIR = hm.xdg.userDirs.projects;
              XDG_VIDEOS_DIR = hm.xdg.userDirs.videos;
            }
            // lib.filterAttrs (
              name: _:
              builtins.elem name [
                "MPV_SCREENSHOT_DIR"
                "SINNIX_WALLPAPER_CORPUS"
              ]
            ) hm.home.sessionVariables;
            declaredRoots = [
              config.sinnix.paths.realmRoot
              config.sinnix.paths.activeProjectRoot
              config.sinnix.paths.neoOuterRealm
              config.sinnix.paths.outerRealm
            ];
            fromDeclaredRoot =
              path: builtins.any (root: path == root || lib.hasPrefix "${root}/" path) declaredRoots;
            hyprlandPortalConf = config.environment.etc."xdg/xdg-desktop-portal/hyprland-portals.conf".text;
          in
          [
            {
              assertion =
                hm.xdg.userDirs.documents == expectedCorpusEntrances.Documents
                && hm.xdg.userDirs.pictures == expectedCorpusEntrances.Pictures
                && hm.xdg.userDirs.projects == expectedCorpusEntrances.Projects
                && hm.xdg.userDirs.videos == expectedCorpusEntrances.Videos;
              message = "XDG corpus entrances diverge from the canonical subject collections.";
            }
            {
              assertion = builtins.all (
                name:
                toString hm.home.file.${name}.source
                == toString (hm.lib.file.mkOutOfStoreSymlink expectedCorpusEntrances.${name})
                && !(hm.home.file.${name}.force or false)
              ) (builtins.attrNames expectedCorpusEntrances);
              message = "Home aliases must share XDG's declared targets without overwriting populated paths.";
            }
            {
              assertion = lib.all (
                assignment:
                lib.hasInfix (lib.escapeShellArg assignment) hm.home.activation.sinnix-path-environment.data
              ) (lib.mapAttrsToList (name: value: "${name}=${toString value}") livePathVariables);
              message = "Activation must refresh each managed path from its effective owner.";
            }
            {
              assertion =
                hm.xdg.userDirs.publicShare == "${hm.home.homeDirectory}/Public"
                && hm.xdg.userDirs.desktop == "${hm.home.homeDirectory}/Desktop";
              message = "Private corpus consolidation must not repurpose Public or Desktop.";
            }
            {
              assertion =
                hm.programs.skwir.enable
                && hm.programs.skwir.settings.plugins.control.enabled
                && hm.programs.skwir.mutableSettings
                && !hm.programs.skwir.defaultFileManager
                && !hm.programs.skwir.fileChooser.enable
                && hm.services.skwird.enable
                && installed hm.programs.skwir.package
                && installed hm.services.skwird.package
                && nav.managerDesktopEntry == "org.skwir.skwir.desktop"
                && hm.xdg.dataFile ? "dbus-1/services/org.freedesktop.FileManager1.service"
                && hm.xdg.configFile ? "yazi/plugins/play-view.yazi/main.lua";
              message = "Skwir must own desktop folder navigation, indexing and Show in Folder, with Yazi's ordered media playlist action.";
            }
            {
              assertion = installed nav.manager;
              message = "The declared file manager is not installed in the Home Manager profile.";
            }
            {
              assertion = builtins.all installed nav.previewHelpers;
              message = "A declared preview helper is missing from the Home Manager profile; its content type would lose previews.";
            }
            {
              assertion =
                let
                  paths = map (place: place.path) nav.places;
                in
                lib.allUnique paths
                && builtins.all (p: builtins.elem p paths) [
                  config.sinnix.projects.root
                  config.sinnix.paths.activeProjectRoot
                  "${config.sinnix.paths.activeProjectRoot}/sinnix/analysis"
                  "${config.sinnix.paths.realmRoot}/report/catalog"
                  "${config.sinnix.paths.torrentInbox}/torrent"
                ];
              message = "The sidebar must distinguish project roots, analyses, catalog and torrent downloads without duplicate paths.";
            }
            {
              assertion = builtins.all (place: fromDeclaredRoot place.path) nav.places;
              message = "A frequent location is not under a declared sinnix root, so the sidebar can drift from the filesystem layout.";
            }
            {
              assertion = hm.gtk.gtk3.bookmarks == expectedBookmarks;
              message = "GTK bookmarks do not render the declared places one-to-one.";
            }
            {
              assertion =
                hm.xdg.mimeApps.defaultApplications."inode/directory" or [ ] == [ nav.managerDesktopEntry ];
              message = "inode/directory is not declared, so folder opening falls to whichever installed desktop entry sorts first.";
            }
            {
              assertion = builtins.all (
                type: hm.xdg.mimeApps.defaultApplications.${type.mime} or [ ] == [ type.handler ]
              ) representativeHandlers;
              message = "A representative content type lost its declared handler.";
            }
            {
              assertion =
                config.xdg.portal.config.hyprland."org.freedesktop.impl.portal.FileChooser" or null == "skwir;gtk";
              message = "The Hyprland portal configuration does not name a FileChooser backend.";
            }
            {
              assertion = lib.hasInfix "org.freedesktop.impl.portal.FileChooser=skwir;gtk" hyprlandPortalConf;
              message = "The rendered hyprland-portals.conf does not prefer the Skwir FileChooser backend with GTK fallback.";
            }
            {
              assertion = portalDirUnits == { };
              message = "A user unit sets XDG_DESKTOP_PORTAL_DIR, which replaces the portal's entire configuration and backend search with one directory and silently reverts every interface to the built-in fallbacks.";
            }
            {
              assertion =
                !(config.environment.sessionVariables ? XDG_DESKTOP_PORTAL_DIR)
                && !(config.environment.variables ? XDG_DESKTOP_PORTAL_DIR)
                && !(hm.home.sessionVariables ? XDG_DESKTOP_PORTAL_DIR);
              message = "A session variable sets XDG_DESKTOP_PORTAL_DIR, which makes xdg.portal.config inert.";
            }
          ];
      };

      evaluated = evalTestSpec system spec;
      inherit (evaluated) config;
      hm = hmFor config;
      nav = navOf config;

      helperEnv = pkgs.buildEnv {
        name = "sinnix-file-preview-helpers";
        paths = nav.previewHelpers;
      };

      # GIO only accepts a desktop entry as the default handler when its Exec
      # binary resolves, so the handlers' bin directories belong in the env.
      handlerEnv = pkgs.buildEnv {
        name = "sinnix-file-handler-entries";
        paths = [ nav.manager ] ++ nav.previewHelpers ++ competingHandlers;
        pathsToLink = [
          "/bin"
          "/share/applications"
          "/share/mime"
        ];
        ignoreCollisions = true;
      };
    in
    {
      checks.desktop-file-navigation = pkgs.runCommand "sinnix-desktop-file-navigation" { } ''
        cat > "$out" <<'EOF_CONTRACT'
        ${builtins.toJSON {
          manager = nav.manager.name;
          managerDesktopEntry = nav.managerDesktopEntry;
          previewHelpers = map (helper: helper.name) nav.previewHelpers;
          places = nav.places;
          bookmarks = hm.gtk.gtk3.bookmarks;
          fileChooser = config.xdg.portal.config.hyprland."org.freedesktop.impl.portal.FileChooser";
        }}
        EOF_CONTRACT
      '';

      checks.desktop-path-environment-overrides =
        let
          overrideConfig = evalTestSpec system {
            name = "desktop-path-environment-overrides";
            modules = spec.modules ++ [
              ({ config, ... }: {
                home-manager.users.${config.sinnix.user.name} = {
                  xdg.userDirs.documents = lib.mkForce "/realm/custom documents";
                  home.sessionVariables = {
                    MPV_SCREENSHOT_DIR = lib.mkForce "/realm/custom screenshots";
                    SINNIX_WALLPAPER_CORPUS = lib.mkForce "/realm/custom wallpaper";
                    UNRELATED_TEST_VARIABLE = "neutral-not-exported";
                  };
                };
              })
            ];
            assertions =
              config:
              let
                activation = (hmFor config).home.activation.sinnix-path-environment.data;
              in
              [
                {
                  assertion = lib.all (assignment: lib.hasInfix (lib.escapeShellArg assignment) activation) [
                    "XDG_DOCUMENTS_DIR=/realm/custom documents"
                    "MPV_SCREENSHOT_DIR=/realm/custom screenshots"
                    "SINNIX_WALLPAPER_CORPUS=/realm/custom wallpaper"
                  ];
                  message = "Path activation must honor effective overrides with shell quoting.";
                }
                {
                  assertion =
                    !(lib.hasInfix "UNRELATED_TEST_VARIABLE" activation)
                    && !(lib.hasInfix "neutral-not-exported" activation);
                  message = "Path activation must not serialize unrelated session variables.";
                }
              ];
          };
        in
        pkgs.runCommand "desktop-path-environment-overrides" { nativeBuildInputs = [ pkgs.bash ]; } ''
          cat > activation-fragment <<'EOF_ACTIVATION'
          ${(hmFor overrideConfig.config).home.activation.sinnix-path-environment.data}
          EOF_ACTIVATION
          bash -n activation-fragment
          touch "$out"
        '';

      # Every content type the manager cannot decode itself must be claimed by
      # a declared helper, and that helper's registered command must actually
      # produce a thumbnail for a real file of that type.
      checks.desktop-file-navigation-previews = mkRuntimeCheck system {
        name = "desktop-file-navigation-previews";
        nativeBuildInputs = [
          pkgs.python3
          pkgs.file
          pkgs.ffmpeg
        ];
        script = ''
          python3 ${./desktop-file-navigation-previews.py} \
            ${helperEnv}/share/thumbnailers \
            ${fixtures} \
            ${lib.escapeShellArg (builtins.toJSON previewCases)}

          # A successful --probe doesn't imply a working GStreamer pipeline.
          # Use Skwir's own synthetic movie and worker protocol, without audio.
          python3 - <<'PY'
          import runpy
          from pathlib import Path

          media = runpy.run_path("${inputs.skwir}/tools/media/check.py")
          clip = media["generate"](Path("clips").resolve(), "480x270")
          worker = media["Worker"]("${nav.manager}/libexec/skwir/skwir-media-worker", clip)
          try:
              worker.until(lambda: worker.frames and worker.state.get("duration"))
          finally:
              worker.close()
          PY
        '';
      };

      # Desktop playback must finish a playlist even when inspection is slow.
      checks.mpv-playback = mkHmRuntimeCheck system {
        name = "mpv-playback";
        inherit evaluated;
        nativeBuildInputs = [ hm.programs.mpv.finalPackage ];
        xdgConfigFiles = [
          "mpv/mpv.conf"
          "mpv/input.conf"
        ];
        script = ''
          mkdir -p "$XDG_CONFIG_HOME/mpv/scripts" bin
          ln -s ${../../dots/mpv/scripts/video-projection} "$XDG_CONFIG_HOME/mpv/scripts/video-projection"
          cat > bin/video-projection <<'EOF'
          #!${pkgs.runtimeShell}
          touch "$TMPDIR/inspected"
          exec sleep 60
          EOF
          chmod +x bin/video-projection
          export PATH="$PWD/bin:$PATH"
          timeout 10 mpv --player-operation-mode=pseudo-gui --terminal=yes \
            --input-ipc-server= --vo=null --force-window=no --no-audio --hwdec=no \
            --term-playing-msg=playing-fixture -- \
            ${fixtures}/sample.mp4 ${fixtures}/sample.mp4 > playback.log
          test -f "$TMPDIR/inspected"
          test "$(grep -c playing-fixture playback.log)" -eq 2
        '';
      };

      # A clean profile: $HOME starts empty, the only bookmarks file is the
      # one Home Manager renders, and every entry resolves through GIO.
      checks.desktop-file-navigation-places = mkHmRuntimeCheck system {
        name = "desktop-file-navigation-places";
        inherit evaluated;
        nativeBuildInputs = [
          pkgs.python3
          pkgs.glib.bin
        ];
        xdgConfigFiles = [ "gtk-3.0/bookmarks" ];
        script = ''
          export GIO_USE_VFS=local
          python3 ${./desktop-file-navigation-places.py} \
            "$XDG_CONFIG_HOME/gtk-3.0/bookmarks" \
            "$TMPDIR/roots" \
            ${lib.escapeShellArg (builtins.toJSON (map (place: place.path) nav.places))}
        '';
      };

      # The declared handlers must win over the desktop entries of packages
      # that claim the same types.
      checks.desktop-file-navigation-mime = mkHmRuntimeCheck system {
        name = "desktop-file-navigation-mime";
        inherit evaluated;
        nativeBuildInputs = [
          pkgs.glib.bin
          pkgs.shared-mime-info
          pkgs.desktop-file-utils
        ];
        xdgConfigFiles = [ "mimeapps.list" ];
        script = ''
          export PATH="${handlerEnv}/bin:$PATH"
          export XDG_DATA_DIRS="${handlerEnv}/share:${pkgs.shared-mime-info}/share"
          export GIO_USE_VFS=local

          # Build the type -> application index the competing entries rely on,
          # so an undeclared type resolves the way it does on a live session.
          mkdir -p "$XDG_DATA_HOME/applications"
          cp ${handlerEnv}/share/applications/*.desktop "$XDG_DATA_HOME/applications/"
          update-desktop-database "$XDG_DATA_HOME/applications"

          assert_default() {
            local mime="$1" expected="$2" actual
            actual=$(gio mime "$mime" | sed -n '1s/.*: //p')
            if [ "$actual" != "$expected" ]; then
              echo "default handler for $mime is '$actual', expected '$expected'" >&2
              gio mime "$mime" >&2
              exit 1
            fi
            echo "ok $mime -> $actual"
          }

          assert_default inode/directory ${nav.managerDesktopEntry}
          assert_default application/pdf org.qutebrowser.qutebrowser.desktop
        '';
      };
    };
}
