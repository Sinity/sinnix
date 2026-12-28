# Persistence Mechanism — BTRFS Rollback Impermanence
#
# Root subvolume @ is deleted and recreated each boot (initrd in hosts/*/storage.nix).
# The initrd keeps the last three pre-wipe roots as a safety net.
#
# Modules declare their persistence needs colocated with their configuration;
# declarations are collected and wired into impermanence automatically.
#
# To declare persistence from any module:
#   sinnix.persistence.system.directories = [ "/var/lib/myservice" ];
#   sinnix.persistence.home.directories = [ ".config/myapp" ];
#
# "Unclaimed" entries (no owning module yet) are declared below as defaults.
{ lib, config, ... }:
let
  username = config.sinnix.user.name;
  cfg = config.sinnix.persistence;
  dirType = with lib.types; listOf (either str attrs);
in
{
  options.sinnix.persistence = {
    enable = lib.mkEnableOption "BTRFS rollback impermanence — bind-mounts from /persist into ephemeral @";

    system = {
      directories = lib.mkOption {
        type = dirType;
        default = [ ];
        description = "System directories to persist via bind mount.";
      };
      files = lib.mkOption {
        type = with lib.types; listOf str;
        default = [ ];
        description = "System files to persist via bind mount.";
      };
    };

    home = {
      directories = lib.mkOption {
        type = dirType;
        default = [ ];
        description = "Home directories to persist via bind mount.";
      };
      files = lib.mkOption {
        type = with lib.types; listOf str;
        default = [ ];
        description = "Home files to persist via bind mount.";
      };
    };

    # Early-boot placeholders for files that must exist before impermanence activates.
    # Defaults to persisted system files (machine-id, adjtime need to exist for systemd).
    initrdScaffold = {
      files = lib.mkOption {
        type = with lib.types; listOf str;
        default = [ ];
        description = "Files to touch in initrd before systemd starts.";
      };
      directories = lib.mkOption {
        type = with lib.types; listOf str;
        default = [ ];
        description = "Directories to mkdir in initrd before systemd starts.";
      };
    };
  };

  config = lib.mkIf cfg.enable {

    # ── Collector: wire all declarations into impermanence ───────────────
    environment.persistence."/persist" = {
      hideMounts = true;
      directories = cfg.system.directories;
      files = cfg.system.files;
    };
    environment.persistence."/persist".users.${username} = {
      directories = cfg.home.directories;
      files = cfg.home.files;
    };

    # Scaffold defaults: persisted system files + /var/log (for journal mount)
    sinnix.persistence.initrdScaffold = {
      files = lib.mkDefault cfg.system.files;
      directories = lib.mkDefault [ "/var/log" ];
    };

    # ── Core system state (no owning module) ────────────────────────────
    # Entries here must have no module that owns them; anything with an owning
    # module declares its own persistence there.
    sinnix.persistence.system = {
      directories = [
        "/etc/ssh" # SSH host keys — agenix root of trust
        "/var/lib/bluetooth" # paired device keys
        "/var/lib/NetworkManager" # wired profiles, DHCP leases
        "/var/lib/nixos" # NixOS activation state
        "/var/lib/systemd" # timers, random-seed, rfkill, linger, timesync
        "/root/.config/borg" # Borg repository trust and rollback baselines (root jobs)
        "/root/.debug" # perf build-ID cache for root profiling
      ];
      files = [
        "/etc/machine-id" # dbus + journal continuity
        "/etc/adjtime" # hardware clock drift calibration
      ];
    };

    # ── Core home state (no owning module) ──────────────────────────────
    # AI tools and dev caches are colocated in features/dev/shell.nix.
    sinnix.persistence.home.directories = [
      # Secrets and credentials
      {
        directory = ".gnupg";
        mode = "0700";
      } # GPG keyring + git signing key
      ".ssh" # SSH identity keys
      {
        directory = ".local/share/pki";
        mode = "0700";
      } # Current NSS certificate and key databases
      {
        directory = ".config/systemd/user";
        mode = "0700";
      } # Locally installed units, drop-ins and enablement links
      {
        directory = ".config/gh";
        mode = "0700";
      } # GitHub CLI OAuth tokens
      {
        directory = ".config/rclone";
        mode = "0700";
      } # rclone remote credentials
      {
        directory = ".config/gcloud";
        mode = "0700";
      } # GCloud auth + credentials
      ".config/cachix" # cachix auth token
      {
        directory = ".config/bd";
        mode = "0700";
      } # Beads user settings; without them every store's server recreates the file at once at boot
      {
        directory = ".config/kdeconnect";
        mode = "0700";
      } # KDE Connect device identity (private key, certificate)
      {
        directory = ".config/borg";
        mode = "0700";
      } # Borg repository trust baselines (user repos)
      {
        directory = ".android";
        mode = "0700";
      } # adb keys — losing them deauthorizes paired devices
      ".pkuseg" # pkuseg NLP model data (downloaded, slow to refetch)
      ".debug" # perf build-ID cache for user profiling
      ".dolt" # dolt global config/identity
      ".beads" # beads global state
      {
        directory = ".config/io.datasette.llm";
        mode = "0700";
      } # LLM CLI keys + logs

      # Browsers
      {
        directory = ".config/chrome-ws";
        mode = "0700";
      } # Chrome profile, non-default path so --remote-debugging-port works (Chrome 136+ hardening)
      {
        directory = ".config/spotify";
        mode = "0700";
      }
      {
        directory = ".config/ncspot";
        mode = "0700";
      }
      ".config/imgur-screenshot"
      {
        directory = ".config/qutebrowser";
        mode = "0700";
      }
      {
        directory = ".local/share/qutebrowser";
        mode = "0700";
      }

      # Telemetry (irreplaceable)
      ".local/share/atuin" # shell history DB
      ".local/share/activitywatch" # AW SQLite DB
      ".local/state/devkit" # history.db and its SQLite WAL/SHM companions
      # Keep the earlier session producer's positions and spool files until Sinex confirms it holds those frames.
      ".local/state/sinex-session"
      ".local/state/claude-quota" # timestamped usage samples
      ".config/activitywatch" # AW watcher configs (runtime-written)
      ".config/awatcher" # awatcher config.toml

      # Data left by the removed Taskwarrior and Timewarrior
      ".task"
      ".local/share/timewarrior"

      # Per-device audio state: volumes, default sink/source routing, stream
      # properties — otherwise reset to defaults on every boot.
      ".local/state/wireplumber"

      # Large installs
      ".local/share/nvim" # Mason LSPs + treesitter
      ".local/state/nvim" # shada: recent files, marks, registers, search/cmd history, undo
      # Nix user state
      ".local/share/nix" # trusted-settings.json (cachix substituters)

      # UX state
      ".config/dconf" # runtime-written desktop settings database
      ".config/yazi" # file manager config (not HM managed)
      ".local/share/zoxide" # jump database
      ".local/share/direnv" # allowlist + env cache
      "wallpaper"

      # IRC
      ".config/weechat"
      ".local/state/weechat"
      ".local/share/weechat" # logs

      # Peripherals
      ".config/solaar" # Logitech device config

      # Torrent
      {
        directory = ".config/transmission";
        mode = "0700";
      }
      {
        directory = ".config/transmission-remote-gtk";
        mode = "0700";
      }

      # Polylogue
      {
        directory = ".config/polylogue";
        mode = "0700";
      } # OAuth credentials
      {
        directory = ".local/state/polylogue";
        mode = "0700";
      } # index, tokens, state

      # Sinex runtime
      ".local/share/sinex" # content-store and runtime state

      # Polylogue's XDG data home: the unpacked extension and inbox; the
      # archive itself is on the Kingston.
      ".local/share/polylogue"

      # Large data
      ".local/share/uv" # uv-managed Python installs
      ".insightface" # InsightFace face-recognition models
      ".duckdb" # DuckDB extensions cache
      ".local/share/hyprland" # Hyprland logs + state
      ".local/share/gh" # GitHub CLI extensions

      # Runtime state
      ".local/share/nats" # NATS CLI contexts and plugins
      ".local/state/mpv" # mpv watch-later progress
    ];
  };
}
