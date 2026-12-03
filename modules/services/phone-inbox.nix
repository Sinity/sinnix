{ mkServiceModule, pkgs, ... }@args:
mkServiceModule {
  name = "phone-inbox";
  description = "Read-only inbox share for the enrolled phone";
  configFn =
    {
      config,
      lib,
      ...
    }:
    let
      interface = config.sinnix.services.tailscale.interfaceName;
      enrollment = "/var/lib/samba/private/inbox-phone.conf";
      samba = config.services.samba.package;
      startSamba = pkgs.writeShellScript "start-phone-inbox" ''
        set -eu
        while :; do
          address="$(
            ${pkgs.iproute2}/bin/ip -4 -o addr show dev ${interface} scope global 2>/dev/null |
              ${pkgs.gawk}/bin/awk '$4 ~ /^100\./ { split($4, parts, "/"); print parts[1]; exit }'
          )"
          [ -z "$address" ] || break
          ${pkgs.coreutils}/bin/sleep 1
        done
        # Samba ignores TUN interfaces by name. An address inside a subnet
        # makes Samba bind that exact address without probing for broadcast.
        bind="--option=interfaces=$address/10"
        ${samba}/bin/testparm -s "$bind" /etc/samba/smb.conf >/dev/null
        exec ${samba}/sbin/smbd --foreground --no-process-group "$bind"
      '';
    in
    {
      assertions = [
        {
          assertion = config.sinnix.services.tailscale.enable;
          message = "The phone inbox share requires Tailscale.";
        }
      ];

      users.users.inbox-phone = {
        isSystemUser = true;
        group = "inbox-phone";
      };
      users.groups.inbox-phone = { };

      sinnix.persistence.system.directories = [ "/var/lib/samba" ];
      networking.firewall.interfaces.${interface}.allowedTCPPorts = [ 445 ];
      services.samba = {
        enable = true;
        openFirewall = false;
        nmbd.enable = false;
        winbindd.enable = false;
        settings = {
          global = {
            "server role" = "standalone server";
            "server min protocol" = "SMB2_02";
            "server smb transports" = "tcp";
            interfaces = interface;
            "bind interfaces only" = true;
            "disable netbios" = true;
            "map to guest" = "Never";
            "load printers" = false;
            "disable spoolss" = true;
            "hosts deny" = "ALL";
            include = enrollment;
          };
          Inbox = {
            path = config.sinnix.paths.torrentInbox;
            "read only" = true;
            "guest ok" = false;
            "valid users" = "inbox-phone";
            # The inbox contains files with mode 0600. Keep their mode and owner.
            "force user" = config.sinnix.user.name;
            "follow symlinks" = false;
            "wide links" = false;
          };
        };
      };

      systemd.targets.samba.wantedBy = lib.mkForce [ "sinnix-background.target" ];
      systemd.services.samba-smbd = {
        after = [ "tailscaled.service" ];
        wants = [ "tailscaled.service" ];
        unitConfig.ConditionPathExists = enrollment;
        serviceConfig = {
          ExecStart = lib.mkForce "${startSamba}";
          TimeoutStartSec = 45;
          Restart = "on-failure";
          RestartSec = 5;
        };
      };
    };
} args
