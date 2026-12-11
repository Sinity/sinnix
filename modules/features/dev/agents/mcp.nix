# Model Context Protocol (MCP) servers and AI-integrated tool settings: server
# wrappers and default Claude/Codex integration.
#
# Domain pieces live in sibling plain-nix helpers, imported below:
# mcp-tools.nix (generic MCP wrappers), client-profiles.nix
# (registry-driven Codex config), hooks.nix.
{
  mkFeatureModule,
  lib,
  pkgs,
  ...
}@args:
mkFeatureModule {
  path = [
    "dev"
    "mcp-servers"
  ];
  description = "MCP servers and AI tool integration";
  extraOptions = {
    # Internal: exposes the generated Codex config derivation for test assertions
    # so tests can read its content without re-instantiating nixpkgs.
    codexConfigSource = lib.mkOption {
      type = lib.types.path;
      internal = true;
      description = "Path to the generated Codex config derivation (for tests)";
    };
    codexHooksSource = lib.mkOption {
      type = lib.types.path;
      internal = true;
      description = "Path to the generated Codex hooks derivation (for tests)";
    };
  };
  meta.dotfiles = {
    configFile = {
      "ripgrep-all/config.jsonc" = "ripgrep-all/config.jsonc";
      "marimo/marimo.toml" = "marimo/marimo.toml";
    };
  };
  configFn =
    {
      config,
      cfg,
      lib,
      pkgs,
      inputs,
      helpers,
      user,
      ...
    }:
    let
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
      tomlFormat = pkgs.formats.toml { };
      # The Home Manager user function below also calls its argument `config`.
      # Keep the NixOS-level live dots root in this lexical binding so nested
      # activation text cannot accidentally resolve the Home Manager config.
      dotsRoot = config.sinnix.paths.dotsRoot;
      # Recognize the exact links the generator owned before the live checkout
      # moved out of Realm, even after their targets have been retired.
      oldCodexSkillsRoot = "${config.sinnix.paths.realmRoot}/project/sinnix/repo/dots/_ai/skills";
      llmCaptureDir = "${config.sinnix.paths.activityRoot}/shared/direct-llm-api";
      mcpRegistry = helpers.data.mcpRegistry.forDesktop config.sinnix.features.desktop.common-apps.enable;
      # Codex agent roles: one file per role under dots/codex/agents, named by
      # an [agents.<role>] table in dots/codex/config.toml. Each is linked
      # live beside the system config, which resolves `config_file` relative
      # to itself, and into the Codex home.
      codexAgentRoles = [
        "explorer"
        "implementer"
        "review"
      ];
      codexAgentRoleFile = role: "codex/agents/${role}.toml";
      # Browser control goes through sinnix-chrome-control, which attaches
      # to the operator's running Chrome and opens its own agent window.
      # Live dots path, not `inputs.self + ...`: a store copy would mean a
      # rebuild before any edit to these control scripts could be exercised.
      # Consumers reference it via mkOutOfStoreSymlink rather than string
      # interpolation, or Nix copies the directory into the store.
      desktopControlScripts = dotsRoot + "/_ai/skills/desktop-control/scripts";
      # Claudia publishes the skill, references and runnable kit in one zip.
      # Review the downloaded tree and update the hash together on upgrade.
      claudiaSkillZip = pkgs.fetchurl {
        url = "https://claudia.gallery/skill/claudia-skill.zip";
        hash = "sha256-YltMZj3xwm+9M64z6/SMEah6SDI4ZTVW/RNPKYiBwos=";
      };
      claudiaSkill = pkgs.runCommand "claudia-skill" { nativeBuildInputs = [ pkgs.unzip ]; } ''
        unzip -q ${claudiaSkillZip}
        test -f claudia/SKILL.md
        test -f claudia/kit/claudia_kit/__main__.py
        mv claudia "$out"
      '';
      mcpTools = import ./mcp-tools.nix {
        inherit
          lib
          pkgs
          scriptPkgs
          config
          inputs
          ;
      };
      clientProfiles = import ./client-profiles.nix {
        paths = config.sinnix.paths;
        projects = config.sinnix.projects.entries;
        inherit
          lib
          inputs
          mcpRegistry
          tomlFormat
          ;
      };
      codexHooksFile = import ./hooks.nix {
        inherit pkgs;
        inherit dotsRoot;
      };
      inherit (mcpTools)
        mcpFirecrawlBin
        mcpLynchpinText
        mcpPolylogueText
        mcpSinexText
        ;
      inherit (clientProfiles) codexSystemConfigFile;
    in
    lib.mkMerge [
      {
        # Codex reads this live system layer before its private overlay.
        environment.etc = {
          "sinnix/skills/claudia".source = claudiaSkill;
          "codex/config.toml".source = codexSystemConfigFile;
          # Hooks sit beside the system config, not in the Codex home: Codex
          # runs a system layer's hooks as managed policy, while a hook in
          # ~/.codex/hooks.json is skipped until the operator trusts its
          # exact definition in `/hooks`, again after every change.
          "codex/hooks.json".source = codexHooksFile;
        }
        // lib.genAttrs (map codexAgentRoleFile codexAgentRoles) (file: {
          source = "${dotsRoot}/${file}";
        });
        sinnix.features.dev.mcp-servers.codexConfigSource = codexSystemConfigFile;
        sinnix.features.dev.mcp-servers.codexHooksSource = codexHooksFile;

        home-manager.users.${user} =
          {
            pkgs,
            lib,
            config,
            secretPaths,
            mkDotsFileFor,
            ...
          }:
          let
            mkDotsFile = mkDotsFileFor config;
          in
          {
            # htoprc lives in dots/htop/htoprc (out-of-store symlink) instead of
            # `programs.htop.settings`, so edits take effect without a rebuild.
            # Safe only while no other module contributes to that option.
            programs.htop.enable = true;
            xdg.configFile."htop/htoprc".source = mkDotsFile "/htop/htoprc";

            home = {
              # sinnix-llm writes its capture here and Polylogue's daemon reads
              # it from the same variable, so both need it in their environment.
              sessionVariables.SINNIX_LLM_CAPTURE_DIR = llmCaptureDir;
              activation = {
                restoreConfigstore = lib.mkIf (secretPaths ? "configstore-update-notifier") (
                  lib.hm.dag.entryAfter [ "writeBoundary" ] ''
                    if [ -f ${secretPaths."configstore-update-notifier"} ]; then
                      mkdir -p "$HOME/.config/configstore"
                      rm -rf "$HOME/.config/configstore/update-notifier-@google"
                      if ! ${pkgs.gzip}/bin/gzip -dc ${
                        secretPaths."configstore-update-notifier"
                      } | ${pkgs.gnutar}/bin/tar -xC "$HOME/.config/configstore"; then
                        echo "warning: unable to restore configstore notifier archive" >&2
                      fi
                    fi
                  ''
                );
                # Codex's private config wins over the generated one, and
                # programs other than Sinnix write tool servers into it. A
                # private table that gives a registry server another command
                # is removed; the script's header has the rule.
                codexPrivateServers = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
                  run ${pkgs.python3}/bin/python3 ${./codex-private-servers.py} \
                    "$HOME/.codex/config.toml" ${codexSystemConfigFile}
                '';
                # ~/.codex/skills also holds app-installed skills and Codex's
                # .system directory, so each declared skill gets its own link.
                # A ~/.codex/skills that is itself a symlink is private state
                # and is left untouched.
                codexSkills = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
                  codex_skills="$HOME/.codex/skills"
                  declared_skills="${dotsRoot}/_ai/skills"
                  previous_skills="${oldCodexSkillsRoot}"

                  managed_codex_skill_link() {
                    local destination="$1" name="$2" target
                    [ -L "$destination" ] || return 1
                    target="$(readlink -m "$destination")" || return 1
                    [ "$target" = "$(readlink -m "$declared_skills/$name")" ] ||
                      [ "$target" = "$(readlink -m "$previous_skills/$name")" ]
                  }

                  if [ -L "$codex_skills" ]; then
                    echo "codex: preserving an unrecognised ~/.codex/skills link" >&2
                  else
                    run mkdir -p "$codex_skills"
                    for codex_entry in "$codex_skills"/* "$codex_skills"/.[!.]*; do
                      [ -L "$codex_entry" ] || continue
                      codex_name="$(basename "$codex_entry")"
                      # A declared entry without SKILL.md (a retired skill, the
                      # harness-owned synced/ and .trash/ trees) is not a skill.
                      if managed_codex_skill_link "$codex_entry" "$codex_name" && [ ! -e "$declared_skills/$codex_name/SKILL.md" ]; then
                        run rm "$codex_entry"
                      fi
                    done
                    for codex_source in "$declared_skills"/*; do
                      [ -e "$codex_source/SKILL.md" ] || continue
                      codex_name="$(basename "$codex_source")"
                      codex_destination="$codex_skills/$codex_name"
                      if [ -e "$codex_destination" ] || [ -L "$codex_destination" ]; then
                        if ! managed_codex_skill_link "$codex_destination" "$codex_name"; then
                          echo "codex: preserving existing skill $codex_name" >&2
                          continue
                        fi
                        [ "$(readlink "$codex_destination")" != "$codex_source" ] || continue
                        run rm "$codex_destination"
                      fi
                      run ln -s "$codex_source" "$codex_destination"
                    done
                  fi
                '';
                directMutableAgentLinks = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
                  direct_link() {
                    target="$1"
                    source="$2"
                    if [ -e "$target" ] || [ -L "$target" ]; then
                      current="$(readlink -f "$target" 2>/dev/null || true)"
                      expected="$(readlink -f "$source")"
                      if [ "$current" != "$expected" ]; then
                        echo "sinnix: preserving unrecognised mutable agent file $target" >&2
                        return
                      fi
                      run rm "$target"
                    fi
                    run mkdir -p "$(dirname "$target")"
                    run ln -s "$source" "$target"
                  }
                  direct_link "$HOME/.config/claude/CLAUDE.md" "${dotsRoot}/_ai/AGENTS.md"
                  direct_link "$HOME/.config/claude/agents" "${dotsRoot}/claude/agents"
                  direct_link "$HOME/.config/claude/skills" "${dotsRoot}/_ai/skills"
                  direct_link "$HOME/.agents/skills" "${dotsRoot}/_ai/skills"
                  direct_link "$HOME/.local/bin/sinnix-llm" "${dotsRoot}/_ai/skills/direct-llm-api/scripts/sinnix-llm"
                  ${lib.concatMapStringsSep "\n" (
                    role: ''direct_link "$HOME/.${codexAgentRoleFile role}" "${dotsRoot}/${codexAgentRoleFile role}"''
                  ) codexAgentRoles}
                '';
              };
            };

            home.file =
              lib.genAttrs (map (role: ".${codexAgentRoleFile role}") codexAgentRoles) (file: {
                source = mkDotsFile "/${lib.removePrefix "." file}";
                force = true;
              })
              // {
                ".config/claude/agents" = {
                  source = mkDotsFile "/claude/agents";
                  force = true;
                };
                ".agents/skills" = {
                  source = mkDotsFile "/_ai/skills";
                  force = true;
                };
                ".local/bin/mcp-firecrawl" = {
                  source = "${mcpFirecrawlBin}/bin/mcp-firecrawl";
                  force = true;
                };
                ".local/bin/sinnix-chrome-control" = {
                  source = config.lib.file.mkOutOfStoreSymlink "${desktopControlScripts}/chrome-control.sh";
                  force = true;
                };
                ".local/bin/sinnix-hypr-control" = {
                  source = config.lib.file.mkOutOfStoreSymlink "${desktopControlScripts}/hypr-control.sh";
                  force = true;
                };
                ".local/bin/sinnix-keyboard-control" = {
                  source = config.lib.file.mkOutOfStoreSymlink "${desktopControlScripts}/keyboard-control.sh";
                  force = true;
                };
                ".local/bin/sinnix-kitty-control" = {
                  source = config.lib.file.mkOutOfStoreSymlink "${desktopControlScripts}/kitty-remote-control.sh";
                  force = true;
                };
                ".local/bin/sinnix-screenshot-control" = {
                  source = config.lib.file.mkOutOfStoreSymlink "${desktopControlScripts}/screenshot-color-lab.sh";
                  force = true;
                };
                ".local/bin/mcp-lynchpin" = {
                  executable = true;
                  force = true;
                  text = mcpLynchpinText;
                };
                ".local/bin/mcp-polylogue" = {
                  executable = true;
                  force = true;
                  text = mcpPolylogueText;
                };
                ".local/bin/mcp-sinex" = {
                  executable = true;
                  text = mcpSinexText;
                  force = true;
                };
              };
          };
      }
    ];
} args
