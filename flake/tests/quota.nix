# Subscription windows from native statusline and session readings.
_: {
  perSystem =
    { pkgs, ... }:
    {
      checks = {
        claude-quota =
          pkgs.runCommand "claude-quota-check"
            {
              nativeBuildInputs = [
                pkgs.python3
                pkgs.jq
              ];
            }
            ''
              mkdir -p scripts
              cp ${../../scripts/claude-quota} scripts/claude-quota
              cp ${../../scripts/sinnix-allowance} scripts/sinnix-allowance
              python3 ${./test_claude_quota.py}

              export XDG_STATE_HOME="$TMPDIR/state"
              echo '{"rate_limits":{"seven_day":{"used_percentage":12,"resets_at":1800000000}}}' |
                bash ${../../dots/claude/statusline-command.sh} | grep -F '7d:12%'
              jq -e '.five_hour == null and .seven_day == 12 and .seven_day_resets_at == 1800000000' \
                "$XDG_STATE_HOME/claude-quota/samples.jsonl"
              touch "$out"
            '';
      };
    };
}
