# Hyprland window and layer rules for the Lua configuration provider.
#
# Each entry is a semantic table consumed by hl.window_rule / hl.layer_rule;
# The module emits tables only; the old string renderer is gone.
{
  lib,
  scratchpadSpecs ? [ ],
}:
let
  rulesDsl = import ../../../lib/hyprland-rules.nix { inherit lib; };
  inherit (rulesDsl)
    mkRule
    mkLayerRule
    mkScratchpad
    mkDialog
    mkIdleInhibit
    ;

  idleRules = [
    {
      mode = "focus";
      title = ".*[Yy]ou[Tt]ube.*";
    }
    {
      mode = "focus";
      title = ".*- YouTube$";
    }
    {
      mode = "focus";
      title = ".*YouTube.*";
    }
  ];
  idle = lib.imap0 mkIdleInhibit idleRules;
  dialogs = [
    (mkDialog "open-file" { title = "^(Open File)$"; })
    (mkDialog "save-as" { title = "^(Save As)$"; })
    (mkDialog "nm-connection-editor" { class = "^(nm-connection-editor)$"; })
  ];
  pip = mkRule "picture-in-picture" {
    title = "^(Picture-in-Picture)$";
    float = true;
    pin = true;
    size = {
      w = 480;
      h = 270;
    };
    move = {
      x = "(monitor_w-500)";
      y = "50";
    };
  };
  scratchpads = map (
    spec:
    mkScratchpad spec.name {
      inherit (spec) class workspace size;
    }
  ) scratchpadSpecs;
  applications = [
    (mkRule "kitty-focus-opacity" {
      class = "^(kitty)$";
      noBlur = true;
      opacity = {
        active = 1.0;
        inactive = 0.70;
      };
    })
    # Agent-opened OS windows use a distinct class so spawning them does not
    # activate an existing Kitty window. They map straight onto the hidden
    # agent workspace the agent browser windows share (F7 shows it), never
    # onto the workspace the operator is using. Focus restore in
    # kitty-remote-control still runs; this rule keeps the new window itself
    # from taking focus.
    (mkRule "agent-terminal-no-focus" {
      class = "^(sinnix-agent-terminal)$";
      workspace = "name:agentbrowser silent";
      tile = true;
      noInitialFocus = true;
      focusOnActivate = false;
      suppressEvent = "activate activatefocus";
    })
    (mkRule "chrome-focus-opacity" {
      class = "^(google-chrome|google-chrome-unstable|chromium-browser|Chromium)$";
      opacity = {
        active = 1.0;
        inactive = 0.82;
      };
    })
    (mkRule "steam-games" {
      class = "^(steam_app_.*)$";
      workspace = "5";
      fullscreen = true;
      immediate = true;
      idleInhibit = "always";
    })
    (mkRule "gamescope" {
      class = "^(gamescope)$";
      workspace = "5";
      fullscreen = true;
      immediate = true;
      idleInhibit = "always";
    })
    (mkRule "xdg-portal" {
      class = "^(xdg-desktop-portal-gtk)$";
      float = true;
      center = true;
      size = {
        w = 1200;
        h = 800;
      };
    })
    (mkRule "mpv-monitor-hdr" {
      class = "^(mpv)$";
      idleInhibit = "focus";
      # Keep the output in its configured HDR mode when fullscreen mpv
      # presents an SDR surface. Changing the signal blanks the OLED.
      noAutoHdr = true;
    })
    (mkRule "skwir-monitor-hdr" {
      class = "^org[.]skwir[.]skwir$";
      # Same SDR fullscreen transition as mpv: preserve the OLED signal.
      noAutoHdr = true;
    })
    (mkRule "imv-floating" {
      class = "^(imv)$";
      float = true;
      center = true;
    })
    (mkRule "sinnix-text-preview" {
      class = "^(sinnix-preview)$";
      float = true;
      center = true;
      size = {
        w = 0.6;
        h = 0.7;
      };
    })
  ];
in
{
  windowRules = dialogs ++ [ pip ] ++ scratchpads ++ applications ++ idle;
  # Noctalia animates its own shell surfaces, so Hyprland skips layer
  # animations for them. No blur request: blur is off globally (default.nix).
  layerRules = [
    (mkLayerRule "noctalia" {
      namespace = "^noctalia-(bar-.+|notification|dock|panel|attached-panel|osd|window-switcher)$";
      noAnim = true;
    })
  ];
}
