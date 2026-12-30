# Compare both installed settings with the product fragments, including
# version-gated events, and exercise each harness's recording path.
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
            sinnix.features.dev.agentTools.enable = true;
            sinnix.features.dev.mcp-servers.enable = true;
            sinnix.services.polylogue.dataHome = "${sentinelDataDir}/data";
            users.users.${config.sinnix.user.name}.home = lib.mkForce "${sentinelDataDir}/home";
            home-manager.users.${config.sinnix.user.name}.home.homeDirectory =
              lib.mkForce "${sentinelDataDir}/home";
          })
        ];
        assertions = _config: [ ];
      };
      polylogueEvaluated = evalTestSpec system polylogueSpec;
      polylogueCli = polylogueEvaluated.config.system.build.polylogueCli;
      inherit (polylogueEvaluated.config.environment) etc;
      home = hmFor polylogueEvaluated.config;
      polylogueDeployment = home.xdg.configFile."polylogue/polylogue.toml".source;
    in
    {
      checks.agent-hook-parity =
        pkgs.runCommand "agent-hook-parity-check"
          {
            inherit polylogueCli polylogueDeployment sentinelDataDir;
            claudeHooks = etc."claude-code/managed-settings.json".source;
            codexHooks = etc."codex/hooks.json".source;
            claudeFragment = home.services.polylogue.harnessFragments.claude-code;
            codexFragment = home.services.polylogue.harnessFragments.codex;
            nativeBuildInputs = [
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.jq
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

            test -x "$polylogueCli/bin/polylogue" || {
              echo "polylogue is not an executable in $polylogueCli" >&2
              exit 1
            }

            # Compare entire entries so a changed matcher, extra writer,
            # missing timeout or altered invocation also fails. SessionStart
            # invokes the recorder inside the shared context script below.
            check_hooks() {
              jq -e --slurpfile fragment "$2" --arg harness "$3" --arg gated "$4" '
                ($fragment[0][] | select(.role == "hooks") | .content | fromjson | .hooks) as $expected
                | (.hooks | map_values(map(select(any(.hooks[]?;
                      (.command // "") | startswith("polylogue internal hook "))))
                    | select(length > 0))) as $recorders
                | ($recorders == ($expected | del(.SessionStart)))
                  and ($recorders | has($gated))
                  and all($recorders | to_entries[];
                    (.value | length) == 1 and
                    ([.value[].hooks[].command] == ["polylogue internal hook " + .key +
                      (if $harness == "codex" then " --harness codex" else "" end)]))
                  and ([.hooks.SessionStart[].hooks[].command
                        | select(endswith("/sessionstart-context.sh " + $harness))] | length) == 1
              ' "$1" >/dev/null
            }
            check_hooks "$claudeHooks" "$claudeFragment" claude-code ElicitationResult
            check_hooks "$codexHooks" "$codexFragment" codex Interrupt

            # The user's deployment file names the live archive;
            # the command itself binds no directory, so the hook smoke below
            # writes where its caller's XDG_STATE_HOME points.
            require_text "archive = \"$sentinelDataDir/data/polylogue\"" "$polylogueDeployment" live-archive
            if grep -aFq -- "$sentinelDataDir" "$polylogueCli/bin/polylogue"; then
              echo 'the polylogue command binds a live directory' >&2
              exit 1
            fi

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
                .hooks.PreToolUse[0]
                | ((.matcher // "") | test("^\\^?Bash\\$?$"))
                  and any(.hooks[]?.command; endswith($suffix))
              ' "$1" >/dev/null || {
                echo "PreToolUse in $1 does not run the command guard on Bash" >&2
                exit 1
              }
            done

            touch "$out"
          '';
    };
}
