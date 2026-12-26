# Core networking configuration
#
# NetworkManager plus a systemd-resolved stub, DNS and NTP pointed at the
# router (sinnix-gw), hardened OpenSSH, mosh, and desktop Bluetooth.
{
  lib,
  pkgs,
  config,
  ...
}:
let
  inherit (config.sinnix.machine) isDesktop;
  desktopNetworkingPackages = [
    pkgs.networkmanagerapplet
    pkgs.bluez
    pkgs.bluez-tools
  ];
  networkingToolPackages = with pkgs; [
    iputils
    ethtool
    iftop
    iperf3
  ];

  cfg = config.sinnix.networking;
  operator = config.sinnix.user.name;
in
{
  options.sinnix.networking.enable = lib.mkOption {
    type = lib.types.bool;
    default = true;
    description = "Enable core networking configuration (NetworkManager, DNS, SSH)";
  };

  options.sinnix.networking.operatorOnlyLocalPorts = lib.mkOption {
    type = lib.types.listOf lib.types.port;
    default = [ ];
    description = ''
      TCP ports that local processes may connect to only as the operator (or
      root). Listeners such as Chrome's remote-debugging port and the hub
      authorize every caller who can reach them, so a connection from any
      other local account is refused before it reaches the socket.
    '';
  };

  config = lib.mkIf cfg.enable {
    networking.firewall = lib.mkIf (cfg.operatorOnlyLocalPorts != [ ]) {
      # Locally generated connections pass OUTPUT; the owner match sees the
      # connecting account. The chain is rebuilt on every firewall reload.
      extraCommands = ''
        ip46tables -N sinnix-operator-only 2>/dev/null || true
        ip46tables -F sinnix-operator-only
        ip46tables -C OUTPUT -j sinnix-operator-only 2>/dev/null || ip46tables -I OUTPUT -j sinnix-operator-only
        ${lib.concatMapStrings (port: ''
          ip46tables -A sinnix-operator-only -p tcp --dport ${toString port} -m owner --uid-owner ${operator} -j RETURN
          ip46tables -A sinnix-operator-only -p tcp --dport ${toString port} -m owner --uid-owner 0 -j RETURN
          ip46tables -A sinnix-operator-only -p tcp --dport ${toString port} -m owner --uid-owner 1-4294967294 -j REJECT --reject-with tcp-reset
        '') cfg.operatorOnlyLocalPorts}
      '';
      extraStopCommands = ''
        ip46tables -D OUTPUT -j sinnix-operator-only 2>/dev/null || true
        ip46tables -F sinnix-operator-only 2>/dev/null || true
        ip46tables -X sinnix-operator-only 2>/dev/null || true
      '';
    };

    networking = {
      networkmanager = {
        enable = true;
        dns = "systemd-resolved";
        # DNS authority is the router (sinnix-gw), which runs https-dns-proxy
        # → Cloudflare DoH and advertises itself over DHCP.
      };
    };

    # network-online.target must mean a working connection: Transmission and
    # the GitHub runner order on it, and with this unit disabled both started
    # before DNS answered. Upstream's `nm-online -s` waits for every
    # autoconnect profile to settle, so one slow profile failed the unit;
    # plain `nm-online` returns once any connection is up. Units that need
    # the network start from sinnix-background.target, so this wait never
    # delays the desktop.
    systemd.services.NetworkManager-wait-online.serviceConfig.ExecStart = [
      ""
      "${config.networking.networkmanager.package}/bin/nm-online -q"
    ];

    services = {
      # Local stub resolver. Primary DNS comes from the active link (sinnix-gw
      # on Ethernet); encrypted public resolvers provide failover if the router
      # DNS daemon stops answering, and stale cache keeps lookups alive across
      # brief upstream blips.
      resolved = {
        enable = true;
        settings = {
          Resolve = {
            # Avoid duplicate validation on the workstation.
            DNSSEC = false;
            # Use DoT (port 853) when talking to supporting public failover
            # servers while keeping plain UDP working to LAN router DNS.
            DNSOverTLS = "opportunistic";
            # Used when no link-scoped DNS servers are present.
            FallbackDNS = "1.1.1.1#cloudflare-dns.com 9.9.9.9#dns.quad9.net 1.0.0.1#cloudflare-dns.com 149.112.112.112#dns.quad9.net";
            # Serve cached entries during brief upstream outages instead of
            # immediately failing active agents and background queues.
            StaleRetentionSec = "1h";
            # Avahi owns local mDNS service discovery on this host.
            MulticastDNS = false;
            # LAN name-spoofing surface (listens on 0.0.0.0:5355) with no
            # legitimate use here: DNS is router-authoritative and .lan is
            # served by dnsmasq.
            LLMNR = false;
          };
        };
      };

      # The router syncs upstream via ntpd; using it keeps LAN time consistent.
      timesyncd = {
        servers = [ "192.168.1.1" ];
        settings.Time.FallbackNTP = "0.nixos.pool.ntp.org 1.nixos.pool.ntp.org";
      };

      openssh = {
        enable = true;
        settings = {
          PermitRootLogin = lib.mkDefault "no";
          PasswordAuthentication = false;
          KbdInteractiveAuthentication = false;
          LogLevel = "VERBOSE";
          # Rate-limit unauthenticated connections to slow brute-force attempts
          MaxStartups = "3:50:10";
          LoginGraceTime = 30;
        };
      };

    };

    programs.mosh.enable = true;

    # Host-level network stack hardening. Loose reverse-path filtering (2, not
    # strict 1) preserves Tailscale asymmetric policy routing while dropping
    # unroutable spoofs.
    boot.kernel.sysctl = {
      "net.ipv4.conf.all.rp_filter" = lib.mkDefault 2;
      "net.ipv4.conf.default.rp_filter" = lib.mkDefault 2;
      "net.ipv4.conf.all.accept_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.default.accept_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.all.secure_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.default.secure_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.all.send_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.default.send_redirects" = lib.mkDefault 0;
      "net.ipv4.conf.all.accept_source_route" = lib.mkDefault 0;
      "net.ipv4.conf.default.accept_source_route" = lib.mkDefault 0;
      "net.ipv6.conf.all.accept_redirects" = lib.mkDefault 0;
      "net.ipv6.conf.default.accept_redirects" = lib.mkDefault 0;
      "net.ipv6.conf.all.accept_source_route" = lib.mkDefault 0;
      "net.ipv6.conf.default.accept_source_route" = lib.mkDefault 0;
      "net.ipv4.icmp_ignore_bogus_error_responses" = lib.mkDefault 1;
      "net.ipv4.icmp_echo_ignore_broadcasts" = lib.mkDefault 1;
      "net.ipv4.tcp_syncookies" = lib.mkDefault 1;
      "net.ipv4.tcp_rfc1337" = lib.mkDefault 1;
    };

    # sshd hardening handled by nixpkgs - custom seccomp filters break it.
    # Bluetooth hardening handled by nixpkgs - it needs kernel module/tunable access
    systemd.services.bluetooth = lib.mkIf isDesktop {
      serviceConfig = lib.sinnix.systemd.mkRestartPolicy {
        strategy = "on-failure";
        delaySec = 3;
      };
    };

    hardware.bluetooth = lib.mkIf isDesktop {
      enable = lib.mkDefault true;
      powerOnBoot = lib.mkDefault true;
      package = lib.mkDefault pkgs.bluez;
      settings = {
        Policy = {
          AutoEnable = true;
          # The default (7) combined with AVDTP retries produces dozens of
          # reconnect attempts an hour to powered-off devices, flooding the
          # journal and dbus.
          ReconnectAttempts = lib.mkDefault 3;
        };
        General = {
          ControllerMode = lib.mkDefault "dual";
          DiscoverableTimeout = lib.mkDefault 0;
          # Enables bluez's experimental D-Bus interfaces, in particular
          # org.bluez.Battery1 -- without it, paired devices that report
          # battery over GATT (0x180f) or HFP AT-commands are invisible to
          # both upower and this host's own capture-peripherals bt-battery
          # lane (modules/services/capture-peripherals.nix).
          Experimental = lib.mkDefault true;
          FastConnectable = lib.mkDefault true;
          MultiProfile = lib.mkDefault "multiple";
        };
      };
    };

    environment.systemPackages = lib.mkAfter (
      networkingToolPackages ++ lib.optionals isDesktop desktopNetworkingPackages
    );
  };
}
