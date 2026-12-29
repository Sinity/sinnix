# Pytest suites that live next to a packaged script rather than inside a
# Python package, and so have no derivation checkPhase to run them. Without
# these checks they were never executed by any tier: verified by mutating
# scripts/sinnix-sqlite-backup's WAL-absent branch, which no check noticed.
#
# The suites exercise the real scripts through subprocess, so each check
# supplies the script's runtimeInputs rather than importing anything.
{ ... }:
{
  perSystem =
    { pkgs, sinnixScriptRegistry, ... }:
    let
      inherit (sinnixScriptRegistry.packageSet)
        sinnix-lib
        sinnix-rank-core
        sinnix-rank-learn
        sinnix-capture
        sinnix-rank-desktop
        ;
      # The suites resolve their subject as parents[3]/scripts/<name>, so the
      # fixture must reproduce that layout rather than pass a path.
      mkScriptSuite =
        {
          name,
          suiteDir ? ../../pkgs + "/${name}/tests",
          scripts ? [ name ],
          pythonPackages ? [ ],
          nativeBuildInputs ? [ ],
        }:
        pkgs.runCommand "sinnix-${name}-suite-check"
          {
            nativeBuildInputs = [
              (pkgs.python3.withPackages (ps: [ ps.pytest ] ++ pythonPackages))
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
            cp ${suiteDir}/*.py "$root/pkgs/${name}/tests/"
            cd "$root"
            HOME="$TMPDIR/home" python3 -m pytest -q "pkgs/${name}/tests"
            touch "$out"
          '';
    in
    {
      checks = {
        codex-worker-suite = mkScriptSuite {
          name = "codex-worker";
          suiteDir = ../../scripts/tests/codex-worker;
        };
        borg-local-dumps-suite = mkScriptSuite {
          name = "sinnix-borg-prune-dumps";
          nativeBuildInputs = [ pkgs.borgbackup ];
        };
        phone-score-suite = mkScriptSuite {
          name = "sinnix-score";
          pythonPackages = [ sinnix-lib ];
        };
        sinnix-rank-desktop-suite =
          let
            python = pkgs.python3.withPackages (ps: [
              ps.pyside6
              ps.pytest
              sinnix-rank-core
            ]);
          in
          pkgs.runCommand "sinnix-rank-desktop-suite"
            {
              nativeBuildInputs = [ python ];
              PYTHONPATH = "${sinnix-rank-desktop}/share/sinnix-rank";
              COMPARE_QML_DIR = "${sinnix-rank-desktop}/share/sinnix-rank";
              QML_IMPORT_PATH = "${sinnix-rank-desktop}/lib/qt-6/qml:${pkgs.qt6.qtdeclarative}/lib/qt-6/qml";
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
        stt-suite = mkScriptSuite {
          name = "sinnix-stt";
          pythonPackages = [ sinnix-lib ];
          nativeBuildInputs = [ pkgs.curl ];
        };
        stt-review-suite = mkScriptSuite {
          name = "sinnix-stt-review";
          pythonPackages = [
            pkgs.python3Packages.tzdata
            sinnix-lib
          ];
        };
        capture-browser-nav-suite = mkScriptSuite {
          name = "sinnix-capture-browser-nav";
          pythonPackages = [ sinnix-lib ];
          nativeBuildInputs = [
            sinnix-capture
          ];
        };
        ytdlp-suite = mkScriptSuite {
          name = "sinnix-ytdlp";
          scripts = [
            "sinnix-ytdlp"
            "ytdlp-clip-watch"
          ];
          pythonPackages = [ sinnix-lib ];
          nativeBuildInputs = [
            pkgs.bash
            pkgs.duckdb
          ];
        };
        borg-check-suite = mkScriptSuite {
          name = "sinnix-borg-check";
          nativeBuildInputs = [
            pkgs.bash
            pkgs.jq
            pkgs.util-linux
          ];
        };

        quest-player-suite = mkScriptSuite {
          name = "sinnix-quest-player";
          pythonPackages = [ sinnix-lib ];
        };
        # Provably fails when ingest re-imports a tombstoned or already-seen
        # judgment, `relocate` rebinds a file whose content differs, or the
        # learning commands stop reading the same store.
        rank-suite = mkScriptSuite {
          name = "sinnix-rank";
          pythonPackages = [
            sinnix-rank-core
            sinnix-rank-learn
            sinnix-lib
          ];
        };
      };
    };
}
