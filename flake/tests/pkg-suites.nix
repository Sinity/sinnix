# Full suites depend on the exact deployed runtime outputs. Test sources never
# become inputs of those runtime packages.
{ inputs, ... }:
{
  perSystem =
    {
      pkgs,
      sinnixScriptRegistry,
      ...
    }:
    let
      lib = pkgs.lib;
      pythonSuite =
        {
          name,
          package ? sinnixScriptRegistry.packageSet.${name},
          extraInputs ? [ ],
          beforeTests ? "",
          pytestArgs ? "",
          testSource ? null,
          suiteName ? "${name}-suite",
        }:
        let
          module = builtins.replaceStrings [ "-" ] [ "_" ] name;
          selectedTests =
            if testSource != null then
              testSource
            else
              lib.sources.sourceByRegex (../../pkgs + "/${name}") [
                "tests"
                "tests/.*"
                "test_.*[.]py"
                "conftest[.]py"
                "pyproject[.]toml"
                "generate_.*[.]py"
              ];
          python = pkgs.python3.withPackages (ps: [
            package
            ps.pytest
            ps.pytest-timeout
          ]);
        in
        pkgs.runCommand suiteName
          {
            nativeBuildInputs = [
              python
              package
            ]
            ++ extraInputs;
            RUNTIME_PACKAGE = package;
            RUNTIME_MODULE = module;
          }
          ''
            cp -R ${selectedTests} source
            chmod -R u+w source
            cd source
            ln -s ${package}/${pkgs.python3.sitePackages}/${module} ${module}
            python -c 'import importlib, os; from pathlib import Path; module = importlib.import_module(os.environ["RUNTIME_MODULE"]); assert Path(module.__file__).resolve().is_relative_to(Path(os.environ["RUNTIME_PACKAGE"]))'
            ${beforeTests}
            cp ${./python-runtime-imports.py} runtime_import_contract.py
            python -m pytest -q -p runtime_import_contract ${pytestArgs}
            mkdir "$out"
            cp runtime-import-before.json runtime-import-after.json "$out/"
            printf '%s\n' "$RUNTIME_PACKAGE" > "$out/runtime"
          '';
      # The iteration path for the same suites: a shell with the package's
      # dependencies and test tools, the package and its sibling Sinnix
      # packages imported from the checkout, and the suite's environment.
      # flake/tests/pkg-test.sh runs pytest there (`agentctl job start
      # sinnix test_package -- <package> [pytest args]`). The check above
      # stays the proof: it imports the built package and holds the runtime
      # import contract, which a checkout run cannot.
      localPythonPackages = lib.attrNames (
        lib.filterAttrs (
          name: kind: kind == "directory" && builtins.pathExists (../../pkgs + "/${name}/pyproject.toml")
        ) (builtins.readDir ../../pkgs)
      );
      isLocal = dep: lib.elem (dep.pname or "") localPythonPackages;
      localClosure =
        package:
        let
          direct = builtins.filter isLocal (package.dependencies or [ ]);
        in
        lib.unique (direct ++ lib.concatMap localClosure direct);
      packageTestShell =
        {
          name,
          package ? sinnixScriptRegistry.packageSet.${name},
          extraInputs ? [ ],
          testEnvironment ? "",
          beforeTests ? "",
          pytestArgs ? "",
          ...
        }:
        let
          locals = localClosure package;
          external = lib.unique (
            builtins.filter (dep: !isLocal dep) (
              lib.concatMap (p: p.dependencies or [ ]) ([ package ] ++ locals)
            )
          );
          python = pkgs.python3.withPackages (
            ps:
            [
              ps.pytest
              ps.pytest-timeout
            ]
            ++ external
          );
          checkoutPaths = map (p: "pkgs/${p.pname}") locals;
        in
        pkgs.mkShellNoCC {
          name = "${name}-tests";
          packages = [ python ] ++ extraInputs;
          SINNIX_PKG_TEST_LOCAL_PATHS = lib.concatStringsSep " " checkoutPaths;
          SINNIX_PKG_TEST_BEFORE = testEnvironment + beforeTests;
          SINNIX_PKG_TEST_DEFAULT_ARGS = pytestArgs;
        };
      gatewayInputs = [
        pkgs.fd
        pkgs.file
        pkgs.git
        pkgs.ripgrep
      ];
      gatewayEnvironment = ''
        export SINNIX_GATEWAY_TEST_EXECUTABLE="${sinnixScriptRegistry.packageSet.sinnix-agent-gateway}/bin/sinnix-agent-gateway"
      '';
      captureEnvironment = ''
        export SINNIX_CAPTURE_TEST_EXECUTABLE="${sinnixScriptRegistry.packageSet.sinnix-capture}/bin/sinnix-capture"
      '';
      polylogueEnvironment = ''
        export SINNIX_POLYLOGUE_TEST_EXECUTABLE="${
          inputs.polylogue-rewrite.packages.${pkgs.stdenv.hostPlatform.system}.polylogue
        }/bin/polylogue"
      '';

      # The checkout shell runs every file in one pytest invocation.
      suiteSpecs = {
        sinnix-agent-gateway = {
          name = "sinnix-agent-gateway";
          extraInputs = gatewayInputs ++ [
            pkgs.util-linux
            sinnixScriptRegistry.packageSet.beads
          ];
          testEnvironment = gatewayEnvironment + captureEnvironment + polylogueEnvironment;
        };
        machine-telemetry = {
          name = "machine-telemetry";
          extraInputs = [
            pkgs.coreutils
            pkgs.zstd
          ];
          pytestArgs = "tests/test_collector_process_memory.py tests/test_segments.py tests/test_capacity.py tests/test_fragmentation.py tests/test_ledger.py tests/test_resources.py tests/test_store.py";
          testEnvironment = ''
            export SINNIX_SQLITE_BACKUP="${sinnixScriptRegistry.packageSet.sinnix-sqlite-backup}/bin/sinnix-sqlite-backup"
          '';
        };
        sinnix-capture-a11y.name = "sinnix-capture-a11y";
        sinnix-chrome-control = {
          name = "sinnix-chrome-control";
          # The click fixture evaluates the real geometry expression.
          extraInputs = [ pkgs.nodejs ];
        };
        sinnix-phone-dispatcher.name = "sinnix-phone-dispatcher";
        sinnix-shell-ai = {
          name = "sinnix-shell-ai";
          package = pkgs.callPackage ../../pkgs/sinnix-shell-ai/pkg.nix { };
          extraInputs = [
            pkgs.coreutils
            pkgs.zsh
          ];
          testEnvironment = ''
            export TEST_AUTOSUGGEST=${pkgs.zsh-autosuggestions}/share/zsh-autosuggestions/zsh-autosuggestions.zsh
            export TEST_HIGHLIGHT=${pkgs.zsh-syntax-highlighting}/share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh
          '';
        };
        sinnix-media = {
          name = "sinnix-media";
          extraInputs = [
            pkgs.ffmpeg-full
            pkgs.fontconfig
          ];
          testEnvironment = ''
            export FONTCONFIG_FILE=${
              pkgs.makeFontsConf {
                fontDirectories = [
                  pkgs.inter
                  pkgs.atkinson-hyperlegible
                ];
              }
            }
          '';
        };
        sinnix-playlist = {
          name = "sinnix-playlist";
          extraInputs = [ pkgs.ffmpeg ];
        };
        sinnix-lib.name = "sinnix-lib";
        sinnix-runtime.name = "sinnix-runtime";
        sinnix-capture.name = "sinnix-capture";
        agentctl = {
          name = "agentctl";
          extraInputs =
            builtins.filter (
              p:
              lib.elem (p.pname or (lib.getName p)) [
                "git"
                "beads"
                "openssh"
                "beads-with-dolt"
                "pueue"
                "systemd"
                "tmux"
                "util-linux"
              ]
            ) sinnixScriptRegistry.packageSet.agentctl.runtimeDependencies
            # Build-output eviction and checkout cleanup retire compiler
            # targets through the selector, as the host's units do.
            ++ [ sinnixScriptRegistry.packageSet.sinnix-cargo-target ];
          # The published exchange examples, which another repository reads too.
          testEnvironment = ''
            export SINNIX_HOSTED_EXAMPLES=${../../docs/examples}
          '';
        };
      };
      suite =
        spec:
        pythonSuite (
          removeAttrs spec [ "testEnvironment" ]
          // {
            beforeTests = (spec.testEnvironment or "") + (spec.beforeTests or "");
          }
        );
      # The default and heavy checks share the same installed product and
      # Polylogue results. Keep each external executable with its callers.
      gatewayRoot = ../../pkgs/sinnix-agent-gateway;
      gatewayFiles = files: lib.fileset.unions (map (file: gatewayRoot + "/${file}") files);
      productTests = [
        "test_actions_activity.py"
        "test_actions_products.py"
        "test_actions_contexts.py"
        "test_actions_mcp_tools.py"
        "test_gateway_resilience.py"
      ];
      nativeTests = [
        "test_beads.py"
        "test_captures.py"
      ];
      polylogueTests = [ "test_polylogue_mcp.py" ];
      gatewaySuite =
        part: fileset:
        {
          extraInputs,
          testEnvironment ? "",
          pytestArgs ? "",
        }:
        pythonSuite {
          inherit extraInputs;
          name = "sinnix-agent-gateway";
          suiteName = "sinnix-agent-gateway-${part}";
          testSource = lib.fileset.toSource {
            root = gatewayRoot;
            fileset = lib.fileset.union fileset (gatewayFiles [
              "conftest.py"
              "pyproject.toml"
            ]);
          };
          # The sandbox's private tmpfs keeps disposable fixture writes off
          # disk without stubbing SQLite FULL commits or file/directory syncs.
          beforeTests = ''
            scratch=$(mktemp -d /dev/shm/gw.XXXXXX)
            trap 'rm -rf "$scratch"' EXIT
          ''
          + testEnvironment;
          pytestArgs = ''--basetemp="$scratch/t" --durations=10 ${pytestArgs}'';
        };
      gatewayTests = lib.fileset.fileFilter (
        file: file.hasExt "py" && lib.hasPrefix "test_" file.name
      ) gatewayRoot;
      coreTests = lib.fileset.difference gatewayTests (
        gatewayFiles (productTests ++ nativeTests ++ polylogueTests)
      );
      gatewayCore = gatewaySuite "core" coreTests {
        extraInputs = gatewayInputs;
        testEnvironment = gatewayEnvironment;
      };
      gatewayNative = gatewaySuite "native" (gatewayFiles nativeTests) {
        extraInputs = [
          pkgs.git
          sinnixScriptRegistry.packageSet.beads
        ];
        testEnvironment = captureEnvironment;
      };
      gatewayIntegration = {
        products =
          gatewaySuite "products"
            (gatewayFiles (
              productTests
              ++ [
                # Imported fixtures, collected by their own suites.
                "test_actions_jobs.py"
                "test_actions_machine.py"
                "test_captures.py"
                "test_contexts.py"
                "test_mcp_broker.py"
                "test_snapshot_retrieval.py"
              ]
            ))
            {
              extraInputs = [ pkgs.git ];
              pytestArgs = lib.escapeShellArgs productTests;
            };
        polylogue = gatewaySuite "polylogue" (gatewayFiles polylogueTests) {
          extraInputs = [ pkgs.util-linux ];
          testEnvironment = polylogueEnvironment;
        };
      };
      # Exercise the real registry entries and renderer without realizing
      # unrelated commands (including their unfree runtime dependencies).
      xiaomiDispatcher = import ../cli-dispatcher.nix {
        inherit pkgs;
        lib = pkgs.lib;
        registry = pkgs.lib.getAttrs [
          "sinnix-capture-xiaomi-cloud"
          "sinnix-xiaomi-cloud-login"
        ] sinnixScriptRegistry.registry;
      };
    in
    {
      checks = {
        # The direct-llm-api skill's sinnix-llm against offline provider
        # fixtures, with the capture library it writes through.
        direct-llm-api-suite =
          pkgs.runCommand "direct-llm-api-suite"
            {
              nativeBuildInputs = [ pkgs.python3 ];
              # Applications are not Python modules to makePythonPath.
              PYTHONPATH = lib.concatMapStringsSep ":" (package: "${package}/${pkgs.python3.sitePackages}") (
                with sinnixScriptRegistry.packageSet;
                [
                  sinnix-capture
                  sinnix-lib
                ]
              );
            }
            ''
              mkdir -p flake/tests dots/_ai/skills/direct-llm-api/scripts
              cp ${./direct_llm_api.py} flake/tests/direct_llm_api.py
              cp ${../../dots/_ai/skills/direct-llm-api/scripts/sinnix-llm} dots/_ai/skills/direct-llm-api/scripts/sinnix-llm
              HOME="$TMPDIR" python3 flake/tests/direct_llm_api.py
              touch "$out"
            '';

        # Provably fails when: is_near_duplicate's threshold boundary stops
        # being inclusive. Verified by flipping `<= threshold` to `< threshold`
        # in hashing.py -- caught by
        # test_is_near_duplicate_threshold_is_inclusive_boundary (1 failed,
        # 53 passed); reverted after confirming red.
        sinnix-capture-screen-suite = sinnixScriptRegistry.packageSet.sinnix-capture-screen;

        # Provably fails when: the "5m"/"2h" duration-unit table drifts from
        # real seconds. Verified by changing the minute multiplier 60.0 ->
        # 61.0 in pause.py -- caught by test_parse_duration[5m-300.0] (1
        # failed, 60 passed); reverted after confirming red.
        sinnix-audio-capture-suite = sinnixScriptRegistry.packageSet.sinnix-audio-capture;

        # Provably fails when: the debounce gate's suppress condition
        # inverts. Verified by flipping `< self._min_interval` to `>` in
        # debounce.py -- caught by three tests (two unit, one daemon
        # integration: 3 failed, 16 passed); reverted after confirming red.
        sinnix-capture-a11y-suite = suite suiteSpecs.sinnix-capture-a11y;

        # Provably fails when: a failed agent-window transaction keeps its
        # target or its compositor rules, or moves operator focus. Shown by
        # test_unverified_placement_closes_only_the_created_target and the
        # timeout/disappearance cases against a fake CDP and hyprctl.
        sinnix-chrome-control-suite = suite suiteSpecs.sinnix-chrome-control;

        # Provably fails when: send_token dedup stops recognizing a token
        # it's already seen. Verified by making seen_token() always return
        # False in execute.py -- caught by
        # test_second_execution_with_same_token_is_a_noop_duplicate (1
        # failed, 46 passed); reverted after confirming red.
        sinnix-phone-dispatcher-suite = suite suiteSpecs.sinnix-phone-dispatcher;
        sinnix-media-suite = suite suiteSpecs.sinnix-media;

        # Provably fails when: the project-path sandbox stops rejecting a
        # path that resolves outside the project root (e.g. via a symlink).
        # Verified by neutering `_safe_path`'s escape check (`root not in
        # resolved.parents` -> `False`) in projects.py -- caught by
        # test_project_tree_and_read_reject_symlink_escape ("DID NOT RAISE
        # ProjectError"; 1 failed, 23 passed); reverted after confirming red.
        sinnix-agent-gateway-suite = pkgs.linkFarm "sinnix-agent-gateway-suite" (
          gatewayIntegration
          // {
            core = gatewayCore;
            native = gatewayNative;
          }
        );
        machine-telemetry-suite = suite (
          suiteSpecs.machine-telemetry
          // {
            testSource = lib.fileset.toSource {
              root = ../../pkgs/machine-telemetry;
              fileset = lib.fileset.unions [
                ../../pkgs/machine-telemetry/tests/test_collector_process_memory.py
                ../../pkgs/machine-telemetry/tests/test_segments.py
                ../../pkgs/machine-telemetry/tests/test_capacity.py
                ../../pkgs/machine-telemetry/tests/test_fragmentation.py
                ../../pkgs/machine-telemetry/tests/test_ledger.py
                ../../pkgs/machine-telemetry/tests/test_resources.py
                ../../pkgs/machine-telemetry/tests/test_store.py
                ../../pkgs/machine-telemetry/tests/segment-v6.json
              ];
            };
          }
        );
        sqlite-backup-package = sinnixScriptRegistry.packageSet.sinnix-sqlite-backup;
        sqlite-backup-suite =
          pkgs.runCommand "sqlite-backup-suite"
            {
              nativeBuildInputs = [
                (pkgs.python3.withPackages (ps: [ ps.pytest ]))
                pkgs.zstd
              ];
              SINNIX_SQLITE_BACKUP = "${sinnixScriptRegistry.packageSet.sinnix-sqlite-backup}/bin/sinnix-sqlite-backup";
            }
            ''
              cp ${../../pkgs/machine-telemetry/tests/test_backup.py} test_backup.py
              # Inspect the exact wrapper's declared Python payload for the one
              # in-process cancellation test. All CLI tests execute the wrapper.
              export SINNIX_SQLITE_BACKUP_MODULE="$(python - <<'PY'
              import os, shlex
              from pathlib import Path
              lines = Path(os.environ['SINNIX_SQLITE_BACKUP']).read_text().splitlines()
              commands = [shlex.split(line) for line in lines if line.startswith('exec /nix/store/')]
              assert len(commands) == 1
              payload = Path(commands[0][1])
              assert payload.is_file() and payload.read_text().startswith('#!')
              print(payload)
              PY
              )"
              python -m pytest -q test_backup.py
              touch "$out"
            '';

        # Shared-library verification is explicit, independent of consumers.
        #
        # Provably fails when: sd_notify stops translating a leading "@" into
        # the abstract namespace. Verified by deleting the
        # `address.startswith("@")` branch in systemd.py -- caught by
        # test_sd_notify_reaches_an_abstract_namespace_socket ("TimeoutError:
        # timed out"; 1 failed, 30 passed); reverted after confirming red.
        # Also fails when the subprocess wrapper stops swallowing
        # TimeoutExpired: verified by dropping that except clause in
        # process.py -- caught by test_run_returns_a_result_when_the_command_hangs
        # (subprocess.TimeoutExpired; 1 failed, 30 passed); reverted after
        # confirming red.
        # Provably fails when a reorder resends a move whose reply was lost,
        # writes after a foreign change, or loses a duplicate entry.
        sinnix-playlist-suite = suite suiteSpecs.sinnix-playlist;
        sinnix-lib-suite = suite suiteSpecs.sinnix-lib;
        sinnix-runtime-suite = suite suiteSpecs.sinnix-runtime;
        # Shell AI installs its Python payload beside the wrapper in libexec.
        # Run its tests with that exact payload and the managed editor source.
        sinnix-shell-ai-suite =
          let
            spec = suiteSpecs.sinnix-shell-ai;
          in
          pkgs.runCommand "sinnix-shell-ai-suite"
            {
              inherit (packageTestShell spec) nativeBuildInputs;
              PYTHONPATH = lib.concatStringsSep ":" [
                "${spec.package}/libexec/sinnix-shell-ai"
                (lib.makeSearchPath pkgs.python3.sitePackages (localClosure spec.package))
              ];
              SINNIX_SHELL_AI_TEST_EDITOR = ../../dots/zsh/shell-ai.zsh;
            }
            ''
              ${spec.testEnvironment}
              reply=$(printf '%s\t%s\t%s\t%s\t%s\t\n' request 1:1:1 invalid - L3RtcA== |
                ${spec.package}/bin/sinnix-shell-ai)
              IFS=$'\t' read -r identity kind payload <<< "$reply"
              test "$identity" = 1:1:1
              test "$kind" = error
              printf '%s' "$payload" | base64 -d | grep -Fx 'Unknown shell action'
              python -m pytest -q -p no:cacheprovider ${../../pkgs/sinnix-shell-ai/tests}
              touch "$out"
            '';
        xiaomi-cloud-cli = sinnixScriptRegistry.packageSet.sinnix-capture-xiaomi-cloud;
        xiaomi-cloud-dispatch =
          pkgs.runCommand "xiaomi-cloud-dispatch-check"
            {
              nativeBuildInputs = [ pkgs.gnugrep ];
              SINNIX_CLI = "${xiaomiDispatcher}/bin/sinnix";
              LOGIN_APP = pkgs.lib.getExe sinnixScriptRegistry.packageSet.sinnix-xiaomi-cloud-login;
            }
            ''
                export XIAOMI_CLOUD_STATE="$TMPDIR/uncreated-state"
                export XIAOMI_CLOUD_LANE="$TMPDIR/uncreated-lane"
                for command in capture-xiaomi-cloud xiaomi-cloud-login; do
                  "$SINNIX_CLI" "$command" --help > help.txt
                  grep -q '^Usage:' help.txt
                done
                "$LOGIN_APP" --help > login-app-help.txt
              grep -q '^Usage: sinnix xiaomi-cloud-login' login-app-help.txt
              test ! -e "$XIAOMI_CLOUD_STATE"
                test ! -e "$XIAOMI_CLOUD_LANE"
                touch "$out"
            '';

        # The selection capture both Wayland lanes run. Provably fails when:
        # the MIME preference order is permuted (an adjacent swap fails
        # test_preference_order_holds_for_every_adjacent_pair), or the blob
        # shard prefix length changes (fails
        # test_binary_selection_lands_in_a_two_character_shard and the
        # store-once case). Both Wayland lanes use this exact runtime output.
        sinnix-capture-suite = suite suiteSpecs.sinnix-capture;

        # Provably fails when: the launch input stops carrying the descriptor's
        # argv, pool, label or artifact paths, or the pueue adapter misreads
        # the daemon's JSON. The suite drives a private pueued end to end.
        agentctl-suite = suite suiteSpecs.agentctl;
      };

      devShells = lib.mapAttrs' (
        name: spec: lib.nameValuePair "pkg-test-${name}" (packageTestShell spec)
      ) suiteSpecs;

      heavyChecks.polylogue-gateway = pkgs.linkFarm "polylogue-gateway" gatewayIntegration;
    };
}
