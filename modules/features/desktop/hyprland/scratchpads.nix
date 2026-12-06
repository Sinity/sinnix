# Scratchpad Configuration
#
# Single source of truth for scratchpad definitions.
# Generates both:
#   - .conf files for toggle-scratch script
#   - Window rules for Hyprland (via rules.nix DSL)
{
  pkgs,
  lib,
  journalRoot,
}:
let
  # Hyprland sets the size of each scratchpad when it maps the window.
  kitty = [
    "${pkgs.kitty}/bin/kitty"
    "--override"
    "remember_window_size=no"
  ];

  scratchpads = {
    term = {
      class = "scratchpad-terminal";
      workspace = "scratch_term";
      size = {
        w = 0.75;
        h = 0.55;
      };
      args = [ ];
    };

    notes = {
      class = "notes-scratch";
      workspace = "scratch_notes";
      size = {
        w = 0.70;
        h = 0.50;
      };
      args = [
        "-d"
        journalRoot
        "${pkgs.neovim}/bin/nvim"
        "${journalRoot}/raw-log.md"
      ];
    };

    rawlog = {
      class = "rawlog-capture";
      workspace = "scratch_rawlog";
      size = {
        w = 0.72;
        h = 0.48;
      };
      args = [
        "--instance-group"
        "rawlog"
        "--single-instance"
        "--override"
        "font_size=22"
        "--override"
        "scrollback_lines=200"
        "--override"
        "detect_urls=no"
        "--override"
        "allow_hyperlinks=no"
        "$HOME/.local/bin/rawlog-loop"
      ];
      waitTries = 50;
    };

    weechat = {
      class = "scratchpad-weechat";
      workspace = "scratch_weechat";
      size = {
        w = 0.75;
        h = 0.75;
      };
      args = [
        "--title"
        "WeeChat"
        "$HOME/.local/bin/weechat-scratchpad"
      ];
    };

    claude = {
      class = "scratchpad-claude";
      workspace = "scratch_claude";
      size = {
        w = 0.85;
        h = 0.85;
      };
      args = [
        "--title"
        "Claude"
        "claude"
      ];
    };
  };

  # Generate .conf file content for toggle-scratch script
  mkConfContent =
    spec:
    let
      command =
        kitty
        ++ [
          "--class"
          spec.class
        ]
        ++ spec.args;
      lines = [
        "COMMAND=(${lib.concatStringsSep " " command})"
        ''CLASS="${spec.class}"''
        ''WORKSPACE="${spec.workspace}"''
      ]
      ++ lib.optional (spec ? waitTries) "WAIT_FOR_WINDOW_TRIES=${toString spec.waitTries}";
    in
    lib.concatStringsSep "\n" lines + "\n";

  # Generate home.file entries for all scratchpads
  confFiles = lib.mapAttrs' (name: spec: {
    name = ".config/scratchpads/${name}.conf";
    value = {
      text = mkConfContent spec;
    };
  }) scratchpads;

  # Export for rules.nix to generate window rules
  # Returns list of { class, workspace, size } for mkScratchpad
  ruleSpecs = lib.mapAttrsToList (name: spec: {
    inherit name;
    class = "^(${spec.class})$";
    workspace = "special:${spec.workspace}";
    inherit (spec) size;
  }) scratchpads;

in
{
  inherit confFiles ruleSpecs;
}
