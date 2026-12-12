# Pytest suites that live next to a packaged script rather than inside a
# Python package, and so have no derivation checkPhase to run them. Without
# these checks they were never executed by any tier: verified by mutating
# scripts/sinnix-sqlite-backup's WAL-absent branch, which no check noticed.
#
# The suites exercise the real scripts through subprocess, so each check
# supplies the script's runtimeInputs rather than importing anything.
{ inputs, ... }:
{
  perSystem =
    { system, sinnixScriptRegistry, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      sinnix-lib = pkgs.callPackage ../../pkgs/sinnix-lib/pkg.nix { };
      sinnix-rank-core = pkgs.callPackage ../../pkgs/sinnix-rank-core/pkg.nix {
        inherit sinnix-lib;
      };
      # The suites resolve their subject as parents[3]/scripts/<name>, so the
      # fixture must reproduce that layout rather than pass a path.
      mkScriptSuite =
        {
          name,
          suiteDir,
          scripts,
          # Where the suite sits in the reproduced tree. A skill's tests
          # resolve the repository root by walking up from their own file, so
          # they only find the scripts they drive under their real path.
          pythonPackages ? [ ],
          # Repository files the suite reads at a path of its own choosing --
          # a declarative source it asserts stays untouched, for instance.
          extraFiles ? [ ],
          # Python packages built in this repository rather than named in
          # nixpkgs.
          extraPythonPackages ? [ ],
          nativeBuildInputs ? [ ],
        }:
        pkgs.runCommand "sinnix-${name}-suite-check"
          {
            nativeBuildInputs = [
              (pkgs.python3.withPackages (
                ps: [ ps.pytest ] ++ map (name: ps.${name}) pythonPackages ++ extraPythonPackages
              ))
              pkgs.coreutils
            ]
            ++ nativeBuildInputs;
          }
          ''
            root="$TMPDIR/root"
            mkdir -p "$root/scripts" "$root/pkgs/${name}/tests"
            ${builtins.concatStringsSep "\n" (
              map (script: ''
                install -m 0755 ${../../scripts + "/${script}"} "$root/scripts/${script}"
                patchShebangs "$root/scripts/${script}"
              '') scripts
            )}
            ${builtins.concatStringsSep "\n" (
              map (entry: ''
                mkdir -p "$root/$(dirname ${entry.dest})"
                cp ${entry.source} "$root/${entry.dest}"
              '') extraFiles
            )}
            cp ${suiteDir}/*.py "$root/pkgs/${name}/tests/"
            cd "$root"
            HOME="$TMPDIR/home" python3 -m pytest -q "pkgs/${name}/tests"
            touch "$out"
          '';
    in
    {
      checks = {
        codex-worker-suite =
          pkgs.runCommand "sinnix-codex-worker-suite-check"
            {
              nativeBuildInputs = [ (pkgs.python3.withPackages (ps: [ ps.pytest ])) ];
              CODEX_WORKER_TEST_EXECUTABLE = "${sinnixScriptRegistry.packageSet.codex-worker}/bin/codex-worker";
            }
            ''
              cp -r ${../../scripts/tests/codex-worker} tests
              HOME="$TMPDIR/home" python3 -m pytest -q tests
              touch "$out"
            '';
        borg-local-dumps-suite = mkScriptSuite {
          name = "sinnix-borg-prune-dumps";
          suiteDir = ../../pkgs/sinnix-borg-prune-dumps/tests;
          scripts = [ "sinnix-borg-prune-dumps" ];
          nativeBuildInputs = [ pkgs.borgbackup ];
        };
        phone-score-suite = mkScriptSuite {
          name = "sinnix-score";
          suiteDir = ../../pkgs/sinnix-score/tests;
          scripts = [ "sinnix-score" ];
          extraPythonPackages = [ sinnix-lib ];
        };
        sinnix-rank-desktop-suite =
          let
            desktop = sinnixScriptRegistry.packageSet.sinnix-rank-desktop;
            python = pkgs.python3.withPackages (ps: [
              ps.pyside6
              ps.pytest
              sinnix-rank-core
            ]);
          in
          pkgs.runCommand "sinnix-rank-desktop-suite"
            {
              nativeBuildInputs = [ python ];
              PYTHONPATH = "${desktop}/share/sinnix-rank";
              COMPARE_QML_DIR = "${desktop}/share/sinnix-rank";
              QML_IMPORT_PATH = "${desktop}/lib/qt-6/qml:${pkgs.qt6.qtdeclarative}/lib/qt-6/qml";
              QT_QPA_PLATFORM = "offscreen";
              QT_QUICK_BACKEND = "software";
            }
            ''
              export HOME="$TMPDIR/home"
              mkdir -p "$HOME"
              cp -r ${../../pkgs/sinnix-rank-desktop/tests} tests
              python -m pytest -q tests
              touch "$out"
            '';
        media-preview-cache-suite = mkScriptSuite {
          name = "media-preview-cache";
          suiteDir = ../../pkgs/media-preview-cache/tests;
          scripts = [
            "media-preview-cache"
            "video-projection"
          ];
          nativeBuildInputs = [
            pkgs.bash
            pkgs.fd
            pkgs.ffmpeg
            pkgs.findutils
            pkgs.gawk
            pkgs.util-linux
          ];
        };
        device-remote-command-suite = mkScriptSuite {
          name = "sinnix-device-control";
          suiteDir = ../../pkgs/sinnix-device-control/tests;
          scripts = [
            "sinnix-phone"
            "sinnix-quest"
            "rawlog"
            "sinnix-remote-command"
          ];
          nativeBuildInputs = [
            pkgs.bash
            pkgs.dash
            pkgs.util-linux
            pkgs.findutils
            pkgs.gawk
            pkgs.ffmpeg
            pkgs.jq
          ];
        };
        audio-mic-suite = mkScriptSuite {
          name = "audio-mic";
          suiteDir = ../../scripts/tests/audio-mic;
          scripts = [ "audio" ];
          nativeBuildInputs = [ pkgs.jq ];
        };
        # Provably fails when: the drift reporter stops distinguishing the
        # booted configuration revision from the current one, or stops
        # reporting a drift class its manifest describes.
        # Provably fails when: either direction of the /realm taxonomy
        # assertion is dropped, or a retired level-1 name is readmitted to the
        # manifest. Verified by all three mutations.

        stt-suite = mkScriptSuite {
          name = "sinnix-stt";
          suiteDir = ../../pkgs/sinnix-stt/tests;
          scripts = [ "sinnix-stt" ];
          extraPythonPackages = [ sinnix-lib ];
        };
        stt-review-suite = mkScriptSuite {
          name = "sinnix-stt-review";
          suiteDir = ../../pkgs/sinnix-stt-review/tests;
          scripts = [ "sinnix-stt-review" ];
          pythonPackages = [ "tzdata" ];
          extraPythonPackages = [ sinnix-lib ];
        };
        capture-browser-nav-suite = mkScriptSuite {
          name = "sinnix-capture-browser-nav";
          suiteDir = ../../pkgs/sinnix-capture-browser-nav/tests;
          scripts = [ "sinnix-capture-browser-nav" ];
          extraPythonPackages = [ sinnix-lib ];
          nativeBuildInputs = [
            (pkgs.callPackage ../../pkgs/sinnix-capture/pkg.nix { inherit sinnix-lib; })
          ];
        };
        ytdlp-suite = mkScriptSuite {
          name = "sinnix-ytdlp";
          suiteDir = ../../pkgs/sinnix-ytdlp/tests;
          scripts = [
            "sinnix-ytdlp"
            "ytdlp-clip-watch"
          ];
          extraPythonPackages = [ sinnix-lib ];
          nativeBuildInputs = [
            pkgs.bash
            pkgs.duckdb
          ];
        };
        borg-check-suite = mkScriptSuite {
          name = "sinnix-borg-check";
          suiteDir = ../../pkgs/sinnix-borg-check/tests;
          scripts = [ "sinnix-borg-check" ];
          nativeBuildInputs = [
            pkgs.bash
            pkgs.jq
            pkgs.util-linux
          ];
        };

        quest-player-suite = mkScriptSuite {
          name = "sinnix-quest-player";
          suiteDir = ../../pkgs/sinnix-quest-player/tests;
          scripts = [ "sinnix-quest-player" ];
          extraPythonPackages = [ sinnix-lib ];
        };
        # Provably fails when ingest re-imports a tombstoned or already-seen
        # judgment, or the retained image/feedback frontends stop using the
        # canonical store, selector and engine without rewriting history.
        rank-suite = mkScriptSuite {
          name = "sinnix-rank";
          suiteDir = ../../pkgs/sinnix-rank/tests;
          scripts = [ "sinnix-rank" ];
          extraPythonPackages = [
            sinnix-rank-core
            sinnix-lib
          ];
        };
      };
    };
}
