{
  lib,
  config,
  pkgs,
  helpers,
  ...
}:
let
  cfg = config.sinnix.features.desktop.hyprland;
  user = config.sinnix.user.name;
  hyprlandPkg = config.programs.hyprland.package or pkgs.hyprland;
  consoleLogin = !config.services.greetd.enable;
  # Agent/devshell library overrides can outlive a host upgrade. The native
  # control client must use its packaged C++ ABI, without changing the
  # compositor's or applications' library environment.
  hyprlandWithNativeCli = lib.makeOverridable (lib.setFunctionArgs (
    args:
    let
      unwrapped = pkgs.hyprland.override args;
    in
    pkgs.symlinkJoin {
      name = "${unwrapped.name}-native-cli";
      paths = map (output: unwrapped.${output}) (unwrapped.meta.outputsToInstall or [ "out" ]);
      nativeBuildInputs = [ pkgs.makeWrapper ];
      inherit (unwrapped) version;
      meta = unwrapped.meta // {
        outputsToInstall = [ "out" ];
      };
      passthru = unwrapped.passthru or { };
      postBuild = ''
        unlink "$out/bin/hyprctl"
        makeWrapper ${unwrapped}/bin/hyprctl "$out/bin/hyprctl" \
          --unset LD_LIBRARY_PATH
      '';
    }
  ) (lib.functionArgs pkgs.hyprland.override)) { };
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;

  # Helpers for home-manager config
  repoRoot = config.sinnix.paths.projectRoot;
  journalRoot = config.sinnix.paths.journalRoot;
  ircRoot = config.sinnix.paths.capturePaths.irc;

  # Scratchpad configuration (single source of truth)
  scratchpadData = import ./scratchpads.nix {
    inherit
      pkgs
      lib
      journalRoot
      ;
  };

  # Helper to import sub-modules which might need args
  bindings = import ./bindings.nix {
    inherit lib pkgs scriptPkgs;
    inherit (config) sinnix;
  };
  currentBindings = bindings.bindd ++ bindings.binddl ++ bindings.binddm;
  renderBinding = binding: ''
    hl.bind(${lib.concatMapStringsSep ", " (lib.generators.toLua { }) binding._args})
  '';
  rules = import ./rules.nix {
    inherit lib;
    scratchpadSpecs = scratchpadData.ruleSpecs;
  };

  protectedUWSMUnits = [
    "wayland-session-bindpid@.service"
    "wayland-wm@.service"
    "wayland-wm-env@.service"
    "wayland-session@.target"
    "wayland-session-envelope@.target"
    "xdg-desktop-portal-hyprland.service"
  ];

  # Repo scripts symlinked into ~/.local/bin under their own names.
  scriptLinks = [
    "audio"
    "rawlog"
    "toggle-scratch"
    "rawlog-capture"
    "rawlog-loop"
    "weechat-scratchpad"
    "kitty-scrollback-capture"
    "kitty-scrollback-view"
    "hyprland-ocr"
  ];
in
{
  options.sinnix.features.desktop.hyprland = {
    enable = (lib.mkEnableOption "Hyprland Window Manager (Atomic Module)") // {
      default = config.sinnix.machine.isDesktop;
    };
  };

  config = lib.mkMerge [
    # Prevent nixos-rebuild switch from tearing down the running graphical
    # session. UWSM units are tightly bound together; restarting the compositor,
    # envelope, or bindpid units propagates into wayland-session-shutdown.target
    # and kills the active desktop. New unit definitions take effect on next
    # login, while the current session stays intact across rebuilds. Keep this
    # outside cfg.enable so a bad repair generation cannot omit the protection
    # while Hyprland is active.
    {
      systemd.user.units = lib.genAttrs protectedUWSMUnits (name: {
        overrideStrategy = lib.mkForce "asDropin";
        text = lib.mkForce (
          ''
            [Unit]
            X-OnlyManualStart=true
            X-RestartIfChanged=false
            X-ReloadIfChanged=false
          ''
          # wayland-wm@ is Type=notify, so systemd's MemoryPressureWatch=auto
          # default exports MEMORY_PRESSURE_WATCH/MEMORY_PRESSURE_WRITE into
          # the compositor's environment. Hyprland is the parent of every
          # process the user then starts from the session, so those variables
          # are inherited by terminals, agents, and anything they spawn --
          # processes that live in agent.slice and have no
          # relationship to the compositor's cgroup. A child that honours the
          # protocol would watch a cgroup it is not a member of, on a "some
          # 200000 2000000" threshold that ordinary page-cache reclaim meets.
          # The protocol is per-service by design and Hyprland does not
          # implement it, so turning the export off here loses nothing and
          # stops the leak at its only source.
          # MemoryMin claims the compositor's share of session.slice's hard guarantee so frames do not wait on swap-in.
          + lib.optionalString (name == "wayland-wm@.service") ''

            [Service]
            MemoryPressureWatch=off
            MemoryMin=${toString helpers.data.runtimeDefaults.desktopMemory.compositorMin}M
          ''
        );
      });
    }

    (lib.mkIf cfg.enable {
      # -------------------------------------------------------------------------
      # System Level Configuration
      # -------------------------------------------------------------------------
      programs.hyprland = {
        enable = lib.mkDefault true;
        # why mkForce: nixos-hyprland defaults withUWSM=false; UWSM is
        # required for proper systemd-managed session (XDG portal reliability).
        withUWSM = lib.mkForce true;
        package = lib.mkDefault hyprlandWithNativeCli;
        portalPackage = lib.mkDefault pkgs.xdg-desktop-portal-hyprland;
      };

      # Expose wayland-sessions directory for UWSM to discover desktop files
      environment.pathsToLink = [ "/share/wayland-sessions" ];

      environment.systemPackages = [
        pkgs.uwsm
      ];

      security.sudo.extraRules = [
        {
          users = [ user ];
          commands = [
            {
              command = "${scriptPkgs.nuke-builds}/bin/nuke-builds";
              options = [ "NOPASSWD" ];
            }
          ];
        }
      ];

      # -------------------------------------------------------------------------
      # User Level Configuration (Home Manager)
      # -------------------------------------------------------------------------
      home-manager.users.${user} =
        {
          pkgs,
          lib,
          config,
          ...
        }:
        {
          imports = [ ./idle.nix ];

          programs.zsh.loginExtra = lib.mkIf consoleLogin (
            lib.mkBefore ''
              if [ "$(id -un)" = "${user}" ] && [ -z "$DISPLAY" ]; then
                current_tty=$(tty 2>/dev/null || true)
                if [ "$current_tty" = "/dev/tty1" ] && command -v uwsm >/dev/null 2>&1; then
                  # UWSM's packaged desktop entry launches Hyprland without a
                  # config argument. Select Lua through the environment: --config
                  # canonicalizes Home Manager's symlink to an immutable store
                  # file, leaving subsequent reloads stuck on that generation.
                  # HYPRLAND_CONFIG retains the path through symlink replacements.
                  # Hyprland 0.56+ expects its start-hyprland watchdog (it
                  # warns otherwise); uwsm's hyprland plugin recognises that
                  # launcher, and the earlyoom avoid pattern protects it.
                  export HYPRLAND_CONFIG="$HOME/.config/hypr/hyprland.lua"
                  exec uwsm start -e -D Hyprland -- ${hyprlandPkg}/bin/start-hyprland
                fi
              fi
            ''
          );

          wayland.windowManager.hyprland = {
            enable = true;
            configType = "lua";
            package = hyprlandPkg;
            xwayland.enable = true;
            systemd.enable = false;

            # The Lua provider renders each setting as a semantic hl.* call.
            # Keep one `hl.config` table for compositor options and use the
            # dedicated bind/rule calls for values that are not config keys.
            settings = {
              config = {
                env = [ ];
                xwayland = {
                  force_zero_scaling = true;
                };
                cursor = {
                  no_warps = true;
                };
                input = {
                  kb_layout = "pl";
                  repeat_rate = 40;
                  repeat_delay = 400;
                  mouse_refocus = true;
                  sensitivity = 0;
                  accel_profile = "flat";
                  force_no_accel = 0;
                  scroll_factor = 1;
                  follow_mouse = 1;
                };
                general = {
                  border_size = 3;
                  gaps_in = 10;
                  gaps_out = 20;
                  layout = "dwindle";
                  resize_on_border = true;
                  col = {
                    active_border = {
                      colors = [
                        "rgba(d0bcffee)"
                        "rgba(a8c7faee)"
                        "rgba(8fd8d2ee)"
                      ];
                      angle = 45;
                    };
                    inactive_border = "rgba(49454faa)";
                  };
                };
                dwindle = {
                  force_split = 0;
                  special_scale_factor = 1.0;
                  split_width_multiplier = 1.0;
                  use_active_for_splits = true;
                  preserve_split = true;
                };
                misc = {
                  enable_anr_dialog = false;
                  disable_hyprland_logo = lib.mkForce false;
                  vrr = 0;
                  mouse_move_enables_dpms = true;
                  key_press_enables_dpms = true;
                  always_follow_on_dnd = true;
                  focus_on_activate = true;
                  middle_click_paste = true;
                  enable_swallow = false;
                };
                debug = {
                  disable_logs = true;
                  disable_time = true;
                  enable_stdout_logs = false;
                };
                render = {
                  use_fp16 = false;
                  keep_unmodified_copy = 1;
                  use_shader_blur_blend = true;
                };
                decoration = {
                  rounding = 10;
                  active_opacity = 1.0;
                  inactive_opacity = 1.0;
                  dim_inactive = false;
                  dim_strength = 0.0;
                  blur = {
                    # Off since 23 August, against the dark column Noctalia's
                    # full-height notification surface drew by requesting blur
                    # for its whole rectangle (layer-rule blur=false and
                    # ignore_alpha did not override that request). Two days
                    # later noctalia-notification-prewarm.patch fixed the same
                    # symptom in Noctalia itself, and with that patch and blur
                    # switched on at runtime a toast shows no column (tested
                    # 30 November). So this setting and the patch are now
                    # redundant with each other, and while blur is off the
                    # layer rules asking for blur on Noctalia's surfaces do
                    # nothing. Which one stays is the operator's choice: blur
                    # on for the bar and panels with the patch kept, or no
                    # blur and the patch dropped.
                    enabled = false;
                  };
                  shadow = {
                    enabled = true;
                    range = 20;
                    render_power = 3;
                    offset = "0 8";
                  };
                };
              };

              env = [
                {
                  _args = [
                    "XDG_CURRENT_DESKTOP"
                    "Hyprland"
                  ];
                }
              ];
              window_rule = rules.windowRules;
              layer_rule = rules.layerRules;
            };

            submaps = bindings.submaps;
            # Noctalia's hyprland template renders the wallpaper palette to
            # ~/.config/hypr/noctalia.lua and, absent this exact require in
            # hyprland.lua, tries to append it to the read-only store symlink.
            # pcall keeps a fresh home (no palette rendered yet) bootable.
            extraConfig = ''
              pcall(function()
                require("noctalia").apply_theme()
              end)
            '';
            extraLuaFiles."sinnix-startup.lua" = {
              autoLoad = true;
              content = ''
                -- A desktop started with --config can remain pinned to an old
                -- store file. Its require() still loads this current module;
                -- replace callbacks after that file finishes loading.
                hl.on("config.reloaded", function()
                  hl.unbind("all")
                  ${lib.concatMapStrings renderBinding currentBindings}
                end)
                hl.on("hyprland.start", function()
                  hl.exec_cmd("uwsm finalize")
                  -- Initial HDR modesets can leave Aquamarine waiting on a
                  -- page flip. Rebuild after modesetting has settled.
                  hl.timer(function()
                    hl.dispatch(hl.dsp.force_renderer_reload())
                  end, { timeout = 2000, type = "oneshot" })
                  hl.exec_cmd("uwsm app -- ${pkgs.kitty}/bin/kitty --class scratchpad-weechat --title WeeChat $HOME/.local/bin/weechat-scratchpad")
                end)
              '';
            };
          };

          services.hyprpaper.enable = lib.mkForce false;

          xdg.configFile."hypr/shaders" = {
            source = config.lib.file.mkOutOfStoreSymlink "${repoRoot}/dots/hypr/shaders";
            force = true;
          };

          xdg.configFile."hypr/hyprland.lua" = {
            force = true;
            # Keep Home Manager's config-only reload so changed bindings and
            # script paths reach the running session after activation.
          };

          # Scratchpad config files + script links
          home.file =
            scratchpadData.confFiles
            // lib.listToAttrs (
              map (script: {
                name = ".local/bin/${script}";
                value = {
                  source = config.lib.file.mkOutOfStoreSymlink "${repoRoot}/scripts/${script}";
                  force = true;
                };
              }) scriptLinks
            );

          # WeeChat must run from login and stay up independent of the F6
          # scratchpad so IRC logs are captured continuously. The old
          # Type=oneshot unit fired once and then stopped tracking the tmux
          # server (Tasks:0); when that server later died (crash/earlyoom)
          # nothing restarted it, so weechat only reappeared when the
          # scratchpad was opened — silently dropping every log line in
          # between. Supervise the tmux server as the unit's main process and
          # restart it if it dies. ExecStartPre clears any session created by
          # the scratchpad attach fallback so the forked server is always the
          # tracked PID. The scratchpad/F6 path now only attaches.
          systemd.user.services.weechat-scratchpad = {
            Unit = {
              Description = "Persistent WeeChat tmux session (attachable via F6 scratchpad)";
              After = [ "default.target" ];
            };
            Service = {
              Type = "forking";
              ExecStartPre = "-${pkgs.tmux}/bin/tmux -S /tmp/tmux-weechat-%U kill-server";
              ExecStart = "${pkgs.tmux}/bin/tmux -S /tmp/tmux-weechat-%U new-session -d -s weechat-persistent ${pkgs.weechat}/bin/weechat --run-command '/set logger.file.path ${ircRoot};/save logger'";
              ExecStartPost = "${pkgs.tmux}/bin/tmux -S /tmp/tmux-weechat-%U set-option -t weechat-persistent destroy-unattached off";
              ExecStop = "${pkgs.tmux}/bin/tmux -S /tmp/tmux-weechat-%U kill-server";
              Restart = "always";
              RestartSec = 5;
            };
            Install.WantedBy = [ "default.target" ];
          };

          home.packages = with pkgs; [
            brightnessctl
            grim
            slurp
            grimblast
            imagemagick
            jq
            libnotify
            tesseract
            wl-clipboard
            wl-screenrec
          ];
        };
    })
  ];
}
