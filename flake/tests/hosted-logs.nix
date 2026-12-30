# The logs of hosted sessions on the host (docs/hosted-work.md): AgentCTL reads
# what the module renders, no timer runs and no provider is asked until the host
# says so, and Polylogue gets the two directories that AgentCTL fills.
{ inputs, ... }:
{
  perSystem =
    { pkgs, ... }:
    let
      inherit (inputs.nixpkgs) lib;
      host = inputs.self.nixosConfigurations.sinnix-prime;
      user = host.config.sinnix.user.name;
      name = "agentctl-cloud-capture";
      everything =
        (host.extendModules {
          modules = [
            {
              sinnix.services.agentctl.cloud = {
                sessions = "/fixture/sessions";
                snapshots = "/fixture/snapshots";
                sources = {
                  submissions = "/fixture/submissions";
                  codexExports = "/fixture/exports";
                  codexManifest = "/fixture/manifest.jsonl";
                  codexTools = "/fixture/tools";
                };
                readers.codex.enable = true;
                readers.claude.enable = true;
                capture.enable = true;
              };
              sinnix.services.polylogue.cloud.enable = true;
              # The pinned Polylogue does not declare these settings yet. Its
              # module writes each setting into polylogue.toml by its own name.
              # Remove this declaration with the pin that has them.
              home-manager.users.${user} =
                { lib, ... }:
                let
                  submodule = options: lib.types.submodule { inherit options; };
                  option = type: lib.mkOption { inherit type; };
                in
                {
                  options.services.polylogue.archives = option (
                    lib.types.attrsOf (submodule {
                      settings = option (submodule {
                        cloud = option (submodule {
                          sessions = option lib.types.str;
                          snapshots = option lib.types.str;
                        });
                      });
                    })
                  );
                };
            }
          ];
        }).config;
      # The settings name the reader's program, which this check does not build.
      settings =
        config:
        pkgs.writeText "agentctl.json" (
          builtins.unsafeDiscardStringContext config.environment.etc."sinnix/agentctl.json".source.text
        );
      deployment =
        config: config.home-manager.users.${user}.xdg.configFile."polylogue/polylogue.toml".source;
      service = everything.systemd.user.services.${name};
      timer = everything.systemd.user.timers.${name};
      units = config: config.systemd.user.services // config.systemd.user.timers;
    in
    {
      checks.hosted-session-logs =
        assert !(units host.config ? ${name});
        assert lib.hasSuffix "/bin/agentctl cloud capture --if-idle" service.serviceConfig.ExecStart;
        assert service.serviceConfig.Type == "oneshot" && service.wantedBy == [ ];
        assert service.unitConfig.ConditionUser == user;
        assert service.onFailure == [ "sinnix-unit-failure-notify@%n.service" ];
        assert timer.wantedBy == [ "timers.target" ] && timer.timerConfig.OnCalendar == "*:0/30";
        # The providers' clients are found where the user has them.
        assert lib.hasInfix ":/home/${user}/.local/bin:" service.environment.PATH;
        assert lib.hasInfix ":/etc/profiles/per-user/${user}/bin:" service.environment.PATH;
        pkgs.runCommand "hosted-session-logs-check" { nativeBuildInputs = [ pkgs.python3 ]; } ''
          export PYTHONPATH=${../../pkgs/agentctl}:${../../pkgs/sinnix-lib} HOME=/home/${user}
          python - ${settings host.config} ${deployment host.config} \
            ${settings everything} ${deployment everything} <<'PY'
          import sys
          import tomllib
          from pathlib import Path

          from agentctl.config import load_config

          default, polylogue, full, reading = map(Path, sys.argv[1:])
          cloud = load_config(default).cloud
          assert (cloud.codex_history, cloud.teleport) == (None, False)
          sources = (cloud.submissions, cloud.codex_exports, cloud.codex_manifest, cloud.codex_tools)
          assert set(sources) == {None}
          state = Path.home() / ".local/state/polylogue/cloud"
          assert (cloud.sessions, cloud.snapshots) == (state / "sessions", state / "snapshots")
          assert cloud.claude_projects == Path.home() / ".config/claude/projects"
          # Clones are made in the runtime directory and in the scratch of a job.
          runtime, scratch = cloud.claude_clones
          assert runtime.parent == Path("/run/user") and scratch.name == "agentctl"
          assert "cloud" not in tomllib.loads(polylogue.read_text())

          cloud = load_config(full).cloud
          assert cloud.codex_history.name == "codex-cloud-history" and cloud.teleport is True
          assert {
              "submissions": str(cloud.submissions),
              "exports": str(cloud.codex_exports),
              "manifest.jsonl": str(cloud.codex_manifest),
              "tools": str(cloud.codex_tools),
          } == {name: f"/fixture/{name}" for name in ("submissions", "exports", "manifest.jsonl", "tools")}
          assert tomllib.loads(reading.read_text())["cloud"] == {
              "sessions": str(cloud.sessions),
              "snapshots": str(cloud.snapshots),
          } == {name: f"/fixture/{name}" for name in ("sessions", "snapshots")}
          PY
          touch "$out"
        '';
    };
}
