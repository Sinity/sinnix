# Claude/Codex hook parity compares the two real hook sources and accounts
# for events supplied by Claude Code alone.
# Both clients invoke the live rewrite's hook (`polylogue internal hook EVENT`,
# with `--harness codex` for Codex), which writes the hook spool of the live
# archive and brings the session-start brief.
#
# Provably fails when: a shared `polylogue internal hook <Event>` is dropped
# from one client's settings, when a writer
# bakes a sidecar path, when a hook invocation stops appending a spool line
# naming its harness, event and session, when either client loses the
# pre-compaction handoff or shared hook coverage, or when either client stops
# running the destructive-command guard on its shell tool.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      sentinelDataDir = "/tmp/sinnix-polylogue-parity-sentinel";
      repoRoot = inputs.self;
      codexHooks = import ../../modules/features/dev/agents/hooks.nix {
        inherit pkgs;
        dotsRoot = inputs.self + "/dots";
      };
      claudeHooks = ../../dots/claude/managed-settings.json;
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib)
        evalTestSpec
        hmFor
        mkServiceTest
        ;
      polylogueSpec = mkServiceTest {
        name = "polylogue-agent-hook-parity";
        service = "polylogue";
        extraModules = [
          ({ config, lib, ... }: {
            sinnix.services.polylogue.liveRoot = sentinelDataDir;
            users.users.${config.sinnix.user.name}.home = lib.mkForce "${sentinelDataDir}/home";
            home-manager.users.${config.sinnix.user.name}.home.homeDirectory =
              lib.mkForce "${sentinelDataDir}/home";
          })
        ];
        assertions = _config: [ ];
      };
      polylogueEvaluated = evalTestSpec system polylogueSpec;
      polylogueCli = polylogueEvaluated.config.system.build.polylogueCli;
      polylogueDeployment =
        (hmFor polylogueEvaluated.config).xdg.configFile."polylogue/polylogue.toml".source;
    in
    {
      checks.agent-hook-parity =
        pkgs.runCommand "agent-hook-parity-check"
          {
            inherit
              claudeHooks
              codexHooks
              polylogueCli
              polylogueDeployment
              repoRoot
              sentinelDataDir
              ;
            nativeBuildInputs = [
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.jq
              pkgs.ripgrep
              pkgs.util-linux
            ];
          }
          ''
            require_text() {
              needle="$1"
              file="$2"
              label="$3"
              if ! grep -Fq -- "$needle" "$file"; then
                echo "missing $label: $needle in $file" >&2
                exit 1
              fi
            }

            reject_text() {
              needle="$1"
              file="$2"
              label="$3"
              if grep -Fq -- "$needle" "$file"; then
                echo "forbidden $label: $needle in $file" >&2
                grep -Fn -- "$needle" "$file" >&2
                exit 1
              fi
            }

            require_row() {
              row="$1"
              file="$2"
              label="$3"
              if ! grep -Fxq -- "$row" "$file"; then
                echo "missing $label row: $row in $file" >&2
                sed -n '1,120p' "$file" >&2
                exit 1
              fi
            }

            test -x "$polylogueCli/bin/polylogue" || {
              echo "polylogue is not an executable in $polylogueCli" >&2
              exit 1
            }

            # Compare the declared commands with the parsed writer rows so
            # malformed commands cannot disappear from the coverage check.
            lanes() {
              jq -r '
                .hooks
                | to_entries
                | map(select(
                    .key as $event
                    | any(.value[]?.hooks[]?.command; startswith("polylogue internal hook " + $event))
                  ))
                | map(.key)
                | sort[]
              ' "$1"
            }
            lanes "$claudeHooks" > claude-lanes
            lanes "$codexHooks" > codex-lanes
            test -s claude-lanes || {
              echo "Claude settings declare no polylogue internal hook lane at all" >&2
              exit 1
            }
            # Every Polylogue hook declaration names its event and, for a
            # harness other than Claude Code, `--harness NAME`, and nothing
            # else: the anchored capture rejects any trailing flag.
            writer_rows() {
              jq -r '
                .hooks
                | to_entries[]
                | .key as $event
                | .value[]?.hooks[]?.command
                | select(type == "string" and startswith("polylogue internal hook "))
                | capture("^polylogue internal hook (?<event>[^ ]+)( --harness (?<harness>[^ ]+))?$")
                | select(.event == $event)
                | [$event, (.harness // "claude-code")]
                | @tsv
              ' "$1"
            }
            writer_rows "$claudeHooks" | sort > claude-writers
            writer_rows "$codexHooks" | sort > codex-writers
            test -s claude-writers || {
              echo "Claude settings declare no polylogue internal hook row" >&2
              exit 1
            }
            test -s codex-writers || {
              echo "generated Codex hooks declare no polylogue internal hook row" >&2
              exit 1
            }
            cut -f1 claude-writers > claude-writer-lanes
            cut -f1 codex-writers > codex-writer-lanes
            diff -u claude-lanes claude-writer-lanes
            diff -u codex-lanes codex-writer-lanes
            # Codex 0.172's HookEventName has no equivalents for these events.
            printf '%s\n' Elicitation Notification PermissionDenied StopFailure > claude-only
            comm -23 claude-writer-lanes codex-writer-lanes > unshared
            diff -u claude-only unshared
            comm -13 claude-writer-lanes codex-writer-lanes > codex-only
            test ! -s codex-only
            require_row $'PreToolUse\tclaude-code' claude-writers claude-pretool
            require_row $'PostToolUse\tclaude-code' claude-writers claude-posttool
            require_row $'Stop\tclaude-code' claude-writers claude-stop
            require_row $'UserPromptSubmit\tclaude-code' claude-writers claude-prompt
            require_row $'PreToolUse\tcodex' codex-writers codex-pretool
            require_row $'PostToolUse\tcodex' codex-writers codex-posttool
            require_row $'Stop\tcodex' codex-writers codex-stop
            require_row $'UserPromptSubmit\tcodex' codex-writers codex-prompt

            # The user's deployment file names the archive under liveRoot;
            # the command itself binds no directory, so the hook smoke below
            # writes where its caller's XDG_STATE_HOME points.
            require_text "archive = \"$sentinelDataDir/data/polylogue\"" "$polylogueDeployment" live-archive
            if grep -aFq -- "$sentinelDataDir" "$polylogueCli/bin/polylogue"; then
              echo 'the polylogue command binds a live directory' >&2
              exit 1
            fi

            # No repository hook command may bake a sidecar path. Keep this
            # source census scoped to the actual hook declarations so this
            # assertion cannot pass because a test copied a command literal.
            sidecar_flag="--sidecar"-dir
            if rg -n --fixed-strings -- "$sidecar_flag" \
              "$repoRoot/dots/claude/managed-settings.json" \
              "$repoRoot/modules/features/dev/agents/hooks.nix"; then
              echo 'repository hook command bakes a Polylogue sidecar path' >&2
              exit 1
            fi

            require_text 'polylogue internal hook Stop' "$claudeHooks" claude-command-name
            require_text 'polylogue internal hook Stop --harness codex' "$codexHooks" codex-command-name

            # Hook smoke: run the rewrite's hook for both harnesses with no
            # daemon. It fails open (no context) and appends one spool line
            # per event under XDG_STATE_HOME, naming the harness's origin,
            # the event and the session.
            smoke_root="$TMPDIR/polylogue-hook-smoke"
            mkdir -p "$smoke_root/home" "$smoke_root/xdg-data" "$smoke_root/xdg-state"
            # The hook reads the host identity from /etc/machine-id, which
            # the build sandbox lacks: run it in a mount namespace whose /etc
            # holds a fixture identity and nothing else.
            cat > "$smoke_root/with-machine-id" <<'WITH_MACHINE_ID'
            mount -t tmpfs none /etc
            echo 00000000000000000000000000000001 > /etc/machine-id
            exec "$@"
            WITH_MACHINE_ID
            for call in "UserPromptSubmit codex parity-codex" "Stop claude-code parity-claude"; do
              set -- $call
              printf '{"session_id":"%s","cwd":"/nonexistent","prompt":"hello"}' "$3" \
                | env HOME="$smoke_root/home" \
                  XDG_DATA_HOME="$smoke_root/xdg-data" \
                  XDG_STATE_HOME="$smoke_root/xdg-state" \
                  unshare --user --map-root-user --mount sh "$smoke_root/with-machine-id" \
                  "$polylogueCli/bin/polylogue" internal hook "$1" --harness "$2" > "$smoke_root/$1.out"
              test ! -s "$smoke_root/$1.out" || {
                echo "the $1 hook answered without a daemon" >&2
                cat "$smoke_root/$1.out" >&2
                exit 1
              }
            done
            lines="$(find "$smoke_root/xdg-state/polylogue/hooks" -type f -name '*.ndjson' 2>/dev/null)"
            require_line() {
              if [ -z "$lines" ] || ! jq -se --arg p "$1" --arg e "$2" --arg s "$3" \
                'any(.[]; .provider == $p and .event == $e and .session_id == $s)' \
                $lines >/dev/null; then
                echo "no hook spool line for $1/$2/$3" >&2
                find "$smoke_root" -type f -print -exec cat {} \; >&2
                exit 1
              fi
            }
            require_line codex UserPromptSubmit parity-codex
            require_line claude-code Stop parity-claude
            test -z "$(find "$smoke_root/home" "$smoke_root/xdg-data" -mindepth 1 -print -quit)" \
              || { echo 'the hook wrote outside its spool' >&2; exit 1; }

            # Both clients run the one destructive-command guard before every
            # shell command. Each reports its shell tool as `Bash`; the Codex
            # row names its harness, which selects the wording of a denial.
            for pair in "$claudeHooks pretooluse-bash.py" "$codexHooks pretooluse-bash.py codex"; do
              set -- $pair
              jq -e --arg suffix "/''${*:2}" '
                [.hooks.PreToolUse[]
                  | select((.matcher // "") | test("^\\^?Bash\\$?$"))
                  | .hooks[]?.command]
                | any(endswith($suffix))
              ' "$1" >/dev/null || {
                echo "PreToolUse in $1 does not run the command guard on Bash" >&2
                exit 1
              }
            done

            # The shared session-start script (which also carries Polylogue's
            # SessionStart lane) is configured independently for both
            # clients, so this verifies the intended cross-client agreement.
            # It names its harness, as a direct `polylogue internal hook` row would.
            for pair in "$claudeHooks claude-code" "$codexHooks codex"; do
              set -- $pair
              jq -e --arg harness "$2" '
                [.hooks.SessionStart[].hooks[]?.command]
                | any(endswith("/sessionstart-context.sh " + $harness))
              ' "$1" >/dev/null || {
                echo "SessionStart in $1 does not run sessionstart-context.sh $2" >&2
                exit 1
              }
            done
            touch "$out"
          '';
    };
}
