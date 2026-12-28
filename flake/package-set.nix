# Native package construction. Executable discovery supplies only the score
# command needed by the phone dispatcher; package existence is independent of
# registry membership. Keep that dependency lazy to avoid forcing the registry.
{
  inputs,
  pkgs,
  scorePackage,
  rankDesktopTools,
  backupScriptPackages,
}:
let
  inherit (pkgs) lib;

  sinnixCaptureLib = pkgs.callPackage ../pkgs/sinnix-capture/pkg.nix {
    sinnix-lib = externalPackages.sinnix-lib;
  };
  phoneAppPackage = pkgs.callPackage (inputs.phone-app + "/pkg.nix") { };
  agentctlPackage = pkgs.callPackage ../pkgs/agentctl/pkg.nix {
    inherit (pkgs) pueue;
    sinnix-lib = externalPackages.sinnix-lib;
    sinnix-phone-dispatcher = externalPackages.sinnix-phone-dispatcher;
    beads = externalPackages.beads;
  };
  agentGatewayPackage = pkgs.callPackage ../pkgs/sinnix-agent-gateway/pkg.nix {
    sinnix-lib = externalPackages.sinnix-lib;
    sinnix-runtime = externalPackages.sinnix-runtime;
    agentctl = agentctlPackage;
  };
  mkSanitizedPythonWrapper =
    {
      name,
      target,
    }:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      unset PYTHONPATH PYTHONHOME PYTHONBREAKPOINT PYTHONUSERBASE VIRTUAL_ENV
      unset _PYTHON_SYSCONFIGDATA_NAME _PYTHON_HOST_PLATFORM
      exec ${target} "$@"
    '';

  mkSanitizedPythonWrappers =
    {
      name,
      commands,
    }:
    pkgs.symlinkJoin {
      inherit name;
      paths = lib.mapAttrsToList (
        commandName: target:
        mkSanitizedPythonWrapper {
          name = commandName;
          inherit target;
        }
      ) commands;
    };

  mkNodeCliPackage =
    {
      pname,
      version,
      src,
      packagePath,
      entrypoint,
      npmDepsHash,
    }:
    pkgs.buildNpmPackage {
      inherit
        pname
        version
        src
        npmDepsHash
        ;
      dontNpmBuild = true;
      dontNpmPrune = true;

      installPhase = ''
        runHook preInstall

        libexec="$out/libexec/${pname}"
        mkdir -p "$libexec" "$out/bin"
        cp -r node_modules package.json package-lock.json "$libexec/"
        makeWrapper ${pkgs.nodejs}/bin/node "$out/bin/${pname}" \
          --add-flags "$libexec/node_modules/${packagePath}/${entrypoint}"

        runHook postInstall
      '';

      meta = {
        description = "${pname} packaged for sinnix MCP usage";
        mainProgram = pname;
      };
    };

  externalPackages = rec {
    rea =
      (mkNodeCliPackage {
        pname = "rea";
        version = "6.2.0";
        src = ./npm/rea;
        packagePath = "rea-agents";
        entrypoint = "scripts/rea.mjs";
        npmDepsHash = "sha256-kfA9cOa54MH9CbLYJITTbs+ajjusCYPEs9yT6F9U38k=";
      }).overrideAttrs
        (old: {
          nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ pkgs.autoPatchelfHook ];
          buildInputs = (old.buildInputs or [ ]) ++ [ (lib.getLib pkgs.stdenv.cc.cc) ];
          postFixup = ''
            wrapProgram "$out/bin/rea" \
              --set GHIDRA_INSTALL_DIR ${pkgs.ghidra}/lib/ghidra \
              --set JAVA_HOME ${pkgs.openjdk21} \
              --set REA_BINWALK_COMMAND ${pkgs.binwalk}/bin/binwalk \
              --set REA_UNBLOB_COMMAND ${pkgs.unblob}/bin/unblob \
              --set REA_FIRMWARE_PRLIMIT_COMMAND ${pkgs.util-linux}/bin/prlimit \
              --prefix PATH : ${
                lib.makeBinPath [
                  pkgs.python3
                  pkgs.openjdk21
                  pkgs.util-linux
                ]
              }
          '';
        });

    # bd needs the dolt binary on PATH for sql-server mode (one server per
    # store: the gateway's stores run theirs as a user service on a pinned
    # port, modules/services/agent-gateway.nix; others are auto-started). Embedded mode serializes every invocation on a
    # process-exclusive lock — under multi-agent fanouts that convoys for
    # minutes, and it pays ~2.3s engine startup per call vs ~65ms as a server
    # client. Keep the wrapper's PATH injection so every bd consumer (hooks,
    # devshells, agent launcher profiles) gets server capability unconditionally, while
    # exposing the exact same Dolt package through passthru for the user PATH.
    beads =
      let
        doltPackage = pkgs.dolt;
        # Stock bd from nixpkgs, as the public cache builds it. Upstream's
        # HTTP API (`bd serve`) carries the gateway's guarded writes, so no
        # local patch is applied.
        beadsBase = pkgs.beads;
        # bd's upstream --directory flag chooses the requested checkout only
        # while finding its configuration, then a redirect can send the
        # command back to the caller's cwd authority.  Normalize the flag at
        # the outer boundary instead: change cwd once and leave upstream no
        # ambiguous routing instruction.  This applies equally to -C.
        cwdWrapper = pkgs.writeShellScript "bd-cwd-wrapper" ''
          set -euo pipefail
          directory=""
          actor_named=0
          args=()
          parse_options=1
          while (( $# )); do
            if (( parse_options )) && [[ "$1" == "--" ]]; then
              args+=("$1")
              parse_options=0
              shift
              continue
            fi
            if (( parse_options )) && [[ "$1" == "--directory" || "$1" == "-C" ]]; then
              if (( $# < 2 )); then
                exec "$BD_UPSTREAM" "''${args[@]}" "$@"
              fi
              directory="$2"
              shift 2
              continue
            fi
            if (( parse_options )) && [[ "$1" == --directory=* ]]; then
              directory="''${1#--directory=}"
              shift
              continue
            fi
            if (( parse_options )) && [[ "$1" == -C?* ]]; then
              directory="''${1#-C}"
              shift
              continue
            fi
            if (( parse_options )) && [[ "$1" == "--actor" || "$1" == --actor=* ]]; then
              actor_named=1
            fi
            args+=("$1")
            shift
          done
          # Without an actor bd records the store checkout's Git user, which
          # is the operator (or a test fixture), not the agent writing. An
          # agent process is identified by the job or session its harness
          # started; an explicit --actor or BEADS_ACTOR still wins.
          if (( ! actor_named )) && [[ -z "''${BEADS_ACTOR:-}" ]]; then
            if [[ -n "''${AGENTCTL_JOB_ID:-}" ]]; then
              export BEADS_ACTOR="agentctl:$AGENTCTL_JOB_ID"
            elif [[ -n "''${CLAUDE_CODE_SESSION_ID:-}" ]]; then
              export BEADS_ACTOR="claude:$CLAUDE_CODE_SESSION_ID"
            elif [[ -n "''${CODEX_THREAD_ID:-}" ]]; then
              export BEADS_ACTOR="codex:$CODEX_THREAD_ID"
            fi
          fi
          if [[ -n "$directory" ]]; then
            cd -- "$directory"
          fi
          exec "$BD_UPSTREAM" "''${args[@]}"
        '';
      in
      pkgs.symlinkJoin {
        name = "beads-with-dolt";
        paths = [ beadsBase ];
        # Consumers that need the standalone Dolt CLI should use this exact
        # package, so its version cannot drift from the one wrapped into bd.
        passthru.dolt = doltPackage;
        # The argument and identity normalizer alone, for its check.
        passthru.cwdWrapper = cwdWrapper;
        nativeBuildInputs = [ pkgs.makeWrapper ];
        postBuild = ''
          mv "$out/bin/bd" "$out/bin/.bd-upstream"
          makeWrapper ${cwdWrapper} "$out/bin/bd" \
            --set BD_UPSTREAM "$out/bin/.bd-upstream" \
            --prefix PATH : ${pkgs.lib.makeBinPath [ doltPackage ]}
        '';
      };

    lynchpin-python = mkSanitizedPythonWrapper {
      name = "lynchpin-python";
      target = "${inputs.lynchpin.packages.${pkgs.stdenv.hostPlatform.system}.api-python}/bin/python";
    };

    lynchpin-cli = mkSanitizedPythonWrappers {
      name = "lynchpin-cli";
      commands = {
        lynchpin-mcp = "${
          inputs.lynchpin.packages.${pkgs.stdenv.hostPlatform.system}.default
        }/bin/lynchpin-mcp";
      };
    };

    mcp-firecrawl = mkNodeCliPackage {
      pname = "mcp-firecrawl";
      version = "3.10.3";
      src = ./npm/firecrawl-mcp;
      packagePath = "firecrawl-mcp";
      entrypoint = "dist/index.js";
      npmDepsHash = "sha256-bz3EVlVQNOeS5g9qvO1+5OIcMNxVQ+oLrwA9j9ZmqEY=";
    };

    ccusage = mkNodeCliPackage {
      pname = "ccusage";
      version = "18.0.10";
      src = ./npm/ccusage;
      packagePath = "ccusage";
      entrypoint = "dist/index.js";
      npmDepsHash = "sha256-/duhx34Iiq+7ZOaRTTAWChbGjJhxiVvWOoaLJsH2USc=";
    };

    agentctl = agentctlPackage;
    sinnix-agent-gateway = agentGatewayPackage;
    tunnel-client = pkgs.callPackage ../pkgs/tunnel-client { };

    chatgpt-app = pkgs.callPackage ../pkgs/chatgpt-app { };
    codex-cloud-history = pkgs.callPackage ../pkgs/codex-cloud-history { };
    freefall = pkgs.callPackage ../pkgs/freefall { };
    learnharness = pkgs.callPackage ../pkgs/learnharness { };
    pi-packages = pkgs.callPackage ../pkgs/pi-packages { };

    machine-telemetry = pkgs.callPackage ../pkgs/machine-telemetry/pkg.nix {
      inherit sinnix-lib;
    };

    # Shared Python library (importable, not a CLI): atomic state, ledgers,
    # locks, notify, systemd probes. Python packages here depend on
    # it instead of carrying private copies of these helpers.
    sinnix-lib = pkgs.callPackage ../pkgs/sinnix-lib/pkg.nix { };
    sinnix-fs = pkgs.callPackage ../pkgs/sinnix-fs/pkg.nix { inherit sinnix-lib machine-telemetry; };
    sinnix-media = pkgs.callPackage ../pkgs/sinnix-media/pkg.nix { };
    sinnix-backup = pkgs.callPackage ../pkgs/sinnix-backup/pkg.nix backupScriptPackages;
    sinnix-runtime = pkgs.callPackage ../pkgs/sinnix-runtime/pkg.nix { inherit sinnix-lib; };

    # Shared pairwise/choice-set preference ranking engine (importable, not
    # a CLI): Plackett-Luce fit, stopping statistic, selection, draw
    # policies. scripts/sinnix-rank is its text frontend.
    sinnix-rank-core = pkgs.callPackage ../pkgs/sinnix-rank-core/pkg.nix { inherit sinnix-lib; };

    # What recorded choices say about a person: prediction, explanation,
    # recommendation and the local page. Needs numpy, unlike the engine.
    sinnix-rank-learn = pkgs.callPackage ../pkgs/sinnix-rank-learn/pkg.nix {
      inherit sinnix-lib sinnix-rank-core;
    };

    # A YouTube playlist as a ranking domain, and its careful rearrangement.
    # scripts/sinnix-playlist is the command.
    sinnix-playlist = pkgs.callPackage ../pkgs/sinnix-playlist/pkg.nix {
      inherit sinnix-lib sinnix-rank-core sinnix-rank-learn;
    };

    sinnix-ui-run = import ../pkgs/ui-lab {
      pkgs = inputs.nixpkgs.legacyPackages.${pkgs.stdenv.hostPlatform.system};
      skwir = inputs.skwir.packages.${pkgs.stdenv.hostPlatform.system}.full;
    };

    sinnix-rank-desktop = pkgs.callPackage ../pkgs/sinnix-rank-desktop/pkg.nix {
      inherit sinnix-rank-core rankDesktopTools;
    };

    # The shared Chrome's CDP client and agent-window placement; the
    # desktop-control skill, the gateway's browser routes and F7 call it.
    sinnix-chrome-control = pkgs.callPackage ../pkgs/sinnix-chrome-control/pkg.nix { };

    sinnix-capture = sinnixCaptureLib;

    sinnix-capture-a11y = pkgs.callPackage ../pkgs/sinnix-capture-a11y/pkg.nix {
      sinnix-capture-lib = sinnix-capture;
    };

    sinnix-audio-capture = pkgs.callPackage ../pkgs/sinnix-audio-capture/pkg.nix {
      sinnix-capture-lib = sinnix-capture;
      inherit sinnix-lib;
    };

    # The phone dispatcher uses sinnix-capture; pkg.nix puts sinnix-score on
    # its PATH because buildPythonApplication supplies no wrapper.
    sinnix-phone-dispatcher = pkgs.callPackage ../pkgs/sinnix-phone-dispatcher/pkg.nix {
      sinnix-capture-lib = sinnix-capture;
      inherit sinnix-lib;
      inherit scorePackage;
    };

    sinnix-capture-screen = pkgs.callPackage ../pkgs/sinnix-capture-screen/pkg.nix {
      inherit sinnix-lib;
    };

    # Xiaomi cloud health witness: pinned GPL-3 upstream client + our
    # orchestration entry, run under Bun (pkgs/sinnix-capture-xiaomi-cloud).
    sinnix-capture-xiaomi-cloud = pkgs.callPackage ../pkgs/sinnix-capture-xiaomi-cloud/pkg.nix { };

    # The Android capture app. `sinnix-phone-app` is the unsigned APK;
    # `sinnix-phone-app-install` signs it with the host-local keystore and
    # sideloads it over adb.
    sinnix-phone-keyguard = pkgs.callPackage ../pkgs/sinnix-phone-keyguard/pkg.nix {
      inherit (phoneAppPackage) jdk buildTools;
    };
    sinnix-phone-app = phoneAppPackage;
    sinnix-phone-app-install = phoneAppPackage.install;

    sinnix-agent-cli-locks = pkgs.writeShellApplication {
      name = "sinnix-agent-cli-locks";
      runtimeInputs = [
        pkgs.nodejs_22
        pkgs.python3
      ];
      text = ''
        exec python3 ${../pkgs/agent-cli-sources/update-locks.py} "$@"
      '';
      meta.description = "Render the npm locks for pinned agent CLI recovery tarballs";
    };
  };

in
externalPackages
