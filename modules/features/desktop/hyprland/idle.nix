# Hyprland idle / DPMS management.
#
# The lock screen UI is provided by Noctalia (see noctalia.nix).
# Hypridle owns the ordered OLED power and lock stages. Media and game
# inhibitors remain in the Hyprland rules module.
#
_: {
  services.hypridle = {
    enable = true;
    settings = {
      general = {
        after_sleep_cmd = "hyprctl eval 'hl.dispatch(hl.dsp.dpms(\"on\"))'";
        ignore_dbus_inhibit = false;
        # Machine-job idle inhibitors must not imply operator presence for
        # display power or locking. Logind still owns sleep
        # inhibition; retain media's D-Bus and Wayland display inhibitors.
        ignore_systemd_inhibit = true;
        ignore_wayland_inhibit = false;
        lock_cmd = "noctalia msg session lock";
      };

      listener = [
        {
          timeout = 420;
          on-timeout = "hyprctl eval 'hl.dispatch(hl.dsp.dpms(\"off\"))'";
          on-resume = "hyprctl eval 'hl.dispatch(hl.dsp.dpms(\"on\"))'";
        }
        {
          timeout = 1500;
          on-timeout = "noctalia msg session lock";
          on-resume = "hyprctl eval 'hl.dispatch(hl.dsp.dpms(\"on\"))'";
        }
      ];
    };
  };
}
