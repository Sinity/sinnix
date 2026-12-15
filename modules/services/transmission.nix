# Transmission BitTorrent Client
#
# Downloads to torrentInbox/torrent, uses systemd hardening, and exposes RPC
# only on localhost for remote-only desktop clients.
# RPC accessible only on localhost (no auth required).
{
  mkServiceModule,
  lib,
  pkgs,
  ...
}@args:
mkServiceModule {
  name = "transmission";
  description = "Transmission BitTorrent client";
  surface = {
    unit = "transmission.service";
    # Transmission is often intentionally stopped for disk maintenance.
    # Its mount owns boot startup; observability reflects manual stops.
    notifyOnFailure = true;
  };
  extraOptions = {
    autoStart = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Start Transmission when its storage mount becomes available.";
    };
  };
  configFn =
    {
      cfg,
      config,
      lib,
      pkgs,
      ...
    }:
    let
      inherit (config.sinnix.paths) torrentInbox neoOuterRealm realmRoot;
      username = config.sinnix.user.name;
      neoOuterRealmMount = "neo\\x2douter\\x2drealm.mount";
      transmissionConfigDir = "/var/lib/transmission/.config/transmission-daemon";
      torrentDownloadDir = "${torrentInbox}/torrent";
      torrentPartialDir = "${torrentDownloadDir}/partial";
      torrentMoveDir = "${realmRoot}/inbox";
    in
    {
      sinnix.persistence.system.directories = [
        "/var/lib/transmission" # torrent state
      ];

      services.transmission = {
        enable = true;
        # The router forwards 51413/TCP+UDP to this host, so admit the matching
        # peer traffic through the workstation firewall without a VPN tunnel.
        openPeerPorts = true;
        # Upstream refuses to evaluate without an explicit package choice.
        package = pkgs.transmission_4;
        # Upstream's own `transmission` account: the daemon faces the internet,
        # and its sandbox binds /run, which as the operator would include the
        # operator's runtime directory. Files stay in the shared `users` group
        # so the operator manages downloads.
        group = "users";
        settings = {
          # Group-writable, so the operator (group users) can move or remove
          # finished downloads.
          umask = 2;
          download-dir = torrentDownloadDir;
          incomplete-dir = torrentPartialDir;
          cache-size-mb = 128;
          preallocation = 0;
          download-queue-enabled = false;
          queue-stalled-enabled = false;
          # The gateway owns the static port forward; do not also request an
          # automatic UPnP/NAT-PMP mapping from Transmission.
          port-forwarding-enabled = false;
        };
      };

      systemd.tmpfiles.rules = lib.mkAfter [
        # The sandbox binds these before any ExecStartPre runs, so they must
        # exist before the unit starts.
        "d ${torrentInbox} 2775 ${username} users -"
        "d ${torrentDownloadDir} 2775 ${username} users -"
        "d ${torrentPartialDir} 2775 transmission users -"
        "d ${torrentMoveDir} 2775 ${username} users -"
        "f ${transmissionConfigDir}/queue.json 0644 transmission users - []"
      ];

      systemd.services.transmission = {
        # Start at boot without gating login: READY=1 waits on the payload
        # scan below, which took 70s on a cold boot and held the desktop
        # back while this sat under multi-user.target. RequiresMountsFor
        # below is the actual storage gate, while PartOf stops it on unmount.
        wantedBy = lib.mkForce (lib.optionals cfg.autoStart [ "sinnix-background.target" ]);
        unitConfig.RequiresMountsFor = lib.unique [
          torrentInbox
          torrentMoveDir
          neoOuterRealm
        ];
        unitConfig.PartOf = [ neoOuterRealmMount ];
        after = [
          "network-online.target"
          neoOuterRealmMount
        ];
        wants = [ "network-online.target" ];
        serviceConfig = lib.mkMerge [
          {
            ReadWritePaths = [
              torrentInbox
              torrentMoveDir
              torrentPartialDir
              "/var/lib/transmission"
            ];
            # The upstream RootDirectory exposes only configured download
            # paths. RPC moves into the workstation inbox need this host bind.
            BindPaths = [ torrentMoveDir ];
          }
          {
            # Transmission 4.1.1 uses RPC/session-info paths that are killed by
            # the upstream module's syscall deny-list on this host.
            SystemCallFilter = lib.mkForce [ ];
            # Cold Btrfs metadata lookups across large torrents can keep
            # Transmission busy checking payload paths before it sends READY=1.
            TimeoutStartSec = "15min";
            TimeoutStopSec = "5min";
            ExecStartPre = [
              # Transmission drops blocks it cannot write and still marks their
              # pieces complete, so payloads the operator owns must stay
              # group-writable or a recheck silently repairs nothing.
              "+${pkgs.findutils}/bin/find ${torrentDownloadDir} -xdev ( -type f -o -type d ) ! -perm -g+w -exec ${pkgs.coreutils}/bin/chmod g+w {} +"
            ];
          }
          (lib.sinnix.systemd.mkRestartPolicy {
            strategy = "on-failure";
            delaySec = 10;
          })
        ];
      };

      systemd.services.transmission-sparsify = {
        description = "Punch holes in Transmission partial downloads";
        after = [ neoOuterRealmMount ];
        unitConfig = {
          RequiresMountsFor = [ torrentInbox ];
          PartOf = [ neoOuterRealmMount ];
        };
        serviceConfig = {
          Type = "oneshot";
          RuntimeDirectory = "transmission-sparsify";
          RuntimeDirectoryMode = "0700";
          ExecStart = lib.getExe (
            pkgs.writeShellApplication {
              name = "transmission-sparsify";
              runtimeInputs = with pkgs; [
                coreutils
                findutils
                systemd
                util-linux
              ];
              text = ''
                max_gib="''${TRANSMISSION_SPARSIFY_MAX_LOGICAL_GIB:-256}"
                force="''${TRANSMISSION_SPARSIFY_FORCE:-0}"
                restore_marker="$RUNTIME_DIRECTORY/was-active"
                rm -f "$restore_marker"
                plan="$(mktemp)"
                cleanup() {
                  rm -f "$plan"
                }
                trap cleanup EXIT

                find ${lib.escapeShellArg torrentInbox} -xdev -type f -name "*.part" -print0 > "$plan"

                count=0
                bytes=0
                while IFS= read -r -d "" path; do
                  size="$(stat -c %s -- "$path")"
                  count="$((count + 1))"
                  bytes="$((bytes + size))"
                done < "$plan"

                max_bytes="$((max_gib * 1024 * 1024 * 1024))"
                echo "transmission-sparsify: found $count partial file(s), $bytes logical byte(s), budget $max_gib GiB"

                if [ "$force" != 1 ] && [ "$bytes" -gt "$max_bytes" ]; then
                  echo "transmission-sparsify: refusing scan above budget; set TRANSMISSION_SPARSIFY_FORCE=1 to override" >&2
                  exit 78
                fi

                if systemctl is-active --quiet transmission.service; then
                  touch "$restore_marker"
                fi
                systemctl stop transmission.service
                while IFS= read -r -d "" path; do
                  echo "transmission-sparsify: punching holes in $path"
                  fallocate -d -- "$path"
                done < "$plan"
              '';
            }
          );
          ExecStopPost = lib.getExe (
            pkgs.writeShellApplication {
              name = "transmission-sparsify-restore";
              runtimeInputs = [ pkgs.systemd ];
              text = ''
                if [ -f "''${RUNTIME_DIRECTORY:?}/was-active" ]; then
                  systemctl start transmission.service
                fi
              '';
            }
          );
        };
      };
    };
} args
