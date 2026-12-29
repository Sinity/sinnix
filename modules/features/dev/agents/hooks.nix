# Polylogue declares each harness's recording hooks. Sinnix supplies the
# shell guard, context and notifications. SessionStart already invokes the
# recorder in sessionstart-context.sh, and the guard goes before PreToolUse.
{
  pkgs,
  dotsRoot,
  harnessFragments,
}:
let
  # Claude watches the parent of the resolved settings file. A dedicated
  # directory avoids a rescan every time an unrelated store path appears.
  managed =
    harness: name: settings:
    let
      directory = pkgs.runCommand "managed-${harness}" { nativeBuildInputs = [ pkgs.jq ]; } ''
        mkdir -p "$out"
        jq -e --slurpfile fragment ${harnessFragments.${harness}} '
          ($fragment[0] | map(select(.role == "hooks"))
            | if length == 1 then .[0].content | fromjson | .hooks
              else error("expected one hook file") end) as $hooks
          | if ($hooks.SessionStart | length) != 1 then error("expected one SessionStart hook") else . end
          | reduce ($hooks | del(.SessionStart) | to_entries[]) as $event (.;
              .hooks[$event.key] |=
                if $event.key == "PreToolUse" then . + $event.value else $event.value + . end)
        ' ${settings} > "$out/${name}"
      '';
    in
    "${directory}/${name}";
  codexHook = script: {
    hooks = [
      {
        type = "command";
        command = "${dotsRoot}/claude/hooks/${script} codex";
        timeout = 3;
      }
    ];
  };
  attention = codexHook "attention-notify.py";
in
{
  claude-code = managed "claude-code" "managed-settings.json" (
    pkgs.writeText "claude-settings.json" (
      builtins.replaceStrings [ "@dotsRoot@" ] [ dotsRoot ] (
        builtins.readFile ../../../../dots/claude/managed-settings.json
      )
    )
  );
  codex = managed "codex" "hooks.json" (
    (pkgs.formats.json { }).generate "codex-settings.json" {
      hooks = {
        SessionStart = [
          {
            matcher = "startup|resume";
            hooks = [
              {
                type = "command";
                command = "${dotsRoot}/claude/hooks/sessionstart-context.sh codex";
              }
            ];
          }
        ];
        UserPromptSubmit = [ attention ];
        PermissionRequest = [ attention ];
        Stop = [ attention ];
        PreToolUse = [ ((codexHook "pretooluse-bash.py") // { matcher = "^Bash$"; }) ];
        PostToolUse = [ (codexHook "project-context.py") ];
      };
    }
  );
}
