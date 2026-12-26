# OpenWrt router configuration builder
#
# Produces:
#   packages.x86_64-linux.router-config  — derivation with configure.sh + install-packages.sh + health-check.sh
#   apps.x86_64-linux.router-deploy      — `nix run .#router-deploy` to push & apply
#   apps.x86_64-linux.router-shell       — `nix run .#router-shell` to open an SSH shell
#   apps.x86_64-linux.router-health      — `nix run .#router-health` to run health checks
#
# Usage:
#   nix run .#router-deploy               # full deployment (backup + packages + config + health check)
#   nix run .#router-deploy -- --dry-run   # preview undecrypted scripts without applying
#   nix run .#router-shell                 # SSH shell into the router
#   nix run .#router-health                # verify router health post-deploy

_: {
  perSystem =
    { pkgs, lib, ... }:
    let
      openwrtLib = import ../modules/lib/openwrt.nix { inherit lib; };

      routerCfg = import ../hosts/sinnix-gw/default.nix { inherit lib; };

      # UCI apply script: a fragment — no shebang, no `set`.
      uciScript = openwrtLib.mkUciScript routerCfg.uci;

      # opkg install script: standalone — has shebang + set -eu.
      pkgScript = openwrtLib.mkOpkgScript routerCfg.packages;

      # ─────────────────────────────────────────────────────────────
      # configure.sh — runs ON the router (ash, no pipefail)
      # ─────────────────────────────────────────────────────────────
      configureScript = ''
        #!/bin/sh
        # sinnix-gw full configuration script
        # Auto-generated — do not edit manually. Edit hosts/sinnix-gw/default.nix instead.
        set -eu

        echo "=== sinnix-gw router configuration ==="
        echo ""

        # ── Clean up OpenWrt default anonymous sections ──
        # OpenWrt ships anonymous firewall zones/rules that conflict with our named ones.
        # Delete all anonymous sections first so our named config is authoritative.
        echo "Cleaning up anonymous firewall sections..."
        while uci -q get firewall.@zone[-1] >/dev/null 2>&1; do
          uci -q delete firewall.@zone[-1]
        done
        while uci -q get firewall.@defaults[-1] >/dev/null 2>&1; do
          uci -q delete firewall.@defaults[-1]
        done
        while uci -q get firewall.@forwarding[-1] >/dev/null 2>&1; do
          uci -q delete firewall.@forwarding[-1]
        done
        while uci -q get firewall.@rule[-1] >/dev/null 2>&1; do
          uci -q delete firewall.@rule[-1]
        done
        while uci -q get firewall.@redirect[-1] >/dev/null 2>&1; do
          uci -q delete firewall.@redirect[-1]
        done
        uci commit firewall
        echo "✓ Anonymous firewall sections cleared."

        # The stock anonymous dnsmasq competes with dhcp.dnsmasq for port 53.
        # Remove anonymous instances in reverse index order, keeping named ones.
        uci show dhcp | sed -n 's/^dhcp\.@dnsmasq\[\([0-9]*\)\]=dnsmasq$/\1/p' |
          sort -rn | while read -r index; do
            uci delete "dhcp.@dnsmasq[$index]"
          done

        # ── UCI configuration ──
        echo "[ 1/2 ] Applying UCI configuration..."
        ${uciScript}

        # ── Post-UCI setup ──
        echo "[ 2/2 ] Running post-configuration steps..."
        ${routerCfg.postCommands}

        echo ""
        echo "=== sinnix-gw configuration applied ==="
      '';

      # ─────────────────────────────────────────────────────────────
      # health-check.sh — runs ON the router (ash, no pipefail)
      # ─────────────────────────────────────────────────────────────
      healthCheckScript = ''
        #!/bin/sh
        # sinnix-gw health check — verifies router is correctly configured
        set -eu

        PASS=0; FAIL=0; WARN=0

        check_pass() { echo "  ✓ PASS  $1"; PASS=$((PASS + 1)); }
        check_fail() { echo "  ✗ FAIL  $1"; FAIL=$((FAIL + 1)); }
        check_warn() { echo "  ⚠ WARN  $1"; WARN=$((WARN + 1)); }

        echo "=== sinnix-gw health check ==="
        echo ""

        # ── Hostname ──
        HOSTNAME=$(uci -q get system.system.hostname 2>/dev/null || echo "")
        if [ "$HOSTNAME" = "sinnix-gw" ]; then
          check_pass "Hostname: sinnix-gw"
        else
          check_fail "Hostname: expected sinnix-gw, got '$HOSTNAME'"
        fi

        # ── Network interfaces ──
        echo ""
        echo "Network:"
        if ip link show br-lan >/dev/null 2>&1; then
          check_pass "br-lan interface exists"
        else
          check_fail "br-lan interface missing"
        fi

        if ip link show wan >/dev/null 2>&1; then
          check_pass "wan interface exists"
        else
          check_fail "wan interface missing"
        fi

        UPLINK=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1; i<NF; i++) if ($i=="dev") print $(i+1)}')
        if [ "$UPLINK" = wan ]; then
          check_pass "Using wired WAN"
        elif [ -n "$UPLINK" ] && [ "$UPLINK" = "$(ifstatus wwan 2>/dev/null | jsonfilter -e '@.l3_device')" ]; then
          check_warn "Using Wi-Fi backup instead of wired WAN"
        else
          check_fail "No IPv4 route through wired WAN or Wi-Fi backup"
        fi

        # ── WAN connectivity ──
        echo ""
        echo "Connectivity:"
        if ping -c 1 -W 3 1.1.1.1 >/dev/null 2>&1; then
          check_pass "WAN connectivity (ping 1.1.1.1)"
        else
          check_fail "WAN connectivity (ping 1.1.1.1 failed)"
        fi

        # ── DNS resolution ──
        echo ""
        echo "DNS:"
        if [ "$(uci show dhcp | grep '=dnsmasq$')" = "dhcp.dnsmasq=dnsmasq" ]; then
          check_pass "Single managed dnsmasq instance"
        else
          check_fail "Expected only dhcp.dnsmasq to provide DNS and DHCP"
        fi

        if nslookup example.com 127.0.0.1 >/dev/null 2>&1; then
          check_pass "DNS resolution via dnsmasq"
        else
          check_fail "DNS resolution via dnsmasq"
        fi

        if nslookup sinnix-prime.lan 127.0.0.1 2>/dev/null | grep -q '192\.168\.1\.10'; then
          check_pass "Local .lan resolution (sinnix-prime.lan)"
        else
          check_fail "Local .lan resolution (sinnix-prime.lan)"
        fi

        if [ -f /etc/init.d/https-dns-proxy ]; then
          if awk 'NR>1 && $2 == "0100007F:13BD" { found=1 } END { exit found ? 0 : 1 }' /proc/net/udp 2>/dev/null; then
            check_pass "https-dns-proxy Cloudflare (127.0.0.1:5053) listening"
          else
            check_fail "https-dns-proxy Cloudflare (127.0.0.1:5053) not listening"
          fi
          if awk 'NR>1 && $2 == "0100007F:13BE" { found=1 } END { exit found ? 0 : 1 }' /proc/net/udp 2>/dev/null; then
            check_pass "https-dns-proxy Quad9 (127.0.0.1:5054) listening"
          else
            check_fail "https-dns-proxy Quad9 (127.0.0.1:5054) not listening"
          fi
          if [ "$(uci -q get https-dns-proxy.config.force_dns)" = "0" ]; then
            check_pass "https-dns-proxy force_dns disabled (workstation fallback allowed)"
          else
            check_fail "https-dns-proxy force_dns still enabled"
          fi
        else
          check_warn "https-dns-proxy not installed"
        fi

        # ── WiFi ──
        echo ""
        echo "WiFi:"
        RADIO0_DISABLED=$(uci -q get wireless.radio0.disabled 2>/dev/null || echo "1")
        if [ "$RADIO0_DISABLED" = "0" ]; then
          SSID0=$(uci -q get wireless.default_radio0.ssid 2>/dev/null || echo "?")
          check_pass "radio0 (2.4GHz) enabled — SSID: $SSID0"
        else
          check_fail "radio0 (2.4GHz) disabled"
        fi

        RADIO1_DISABLED=$(uci -q get wireless.radio1.disabled 2>/dev/null || echo "1")
        if [ "$RADIO1_DISABLED" = "0" ]; then
          SSID1=$(uci -q get wireless.default_radio1.ssid 2>/dev/null || echo "?")
          check_pass "radio1 (5GHz) enabled — SSID: $SSID1"
        else
          check_fail "radio1 (5GHz) disabled"
        fi

        # ── Services ──
        echo ""
        echo "Services:"

        if nft list flowtable inet fw4 ft >/dev/null 2>&1 &&
           [ "$(uci -q get firewall.defaults.flow_offloading_hw)" = "0" ]; then
          check_pass "Software flow offloading"
        else
          check_fail "Software flow offloading is not active"
        fi
        if tc qdisc show dev wan 2>/dev/null | grep -q '^qdisc ingress '; then
          check_fail "SQM ingress shaping still active on wan"
        fi

        # Daemon services
        for svc in miniupnpd nlbwmon irqbalance; do
          if [ -f "/etc/init.d/$svc" ]; then
            if pidof "$svc" >/dev/null 2>&1; then
              check_pass "$svc running"
            else
              check_warn "$svc installed but not running"
            fi
          else
            check_warn "$svc not installed"
          fi
        done

        # adblock-fast: DNS-level ad blocking
        if [ -x /etc/init.d/adblock-fast ]; then
          if /etc/init.d/adblock-fast enabled 2>/dev/null; then
            check_pass "adblock-fast enabled"
          else
            check_warn "adblock-fast installed but not enabled"
          fi
        else
          check_warn "adblock-fast not installed"
        fi

        # ── SSH key ──
        echo ""
        echo "Security:"
        AUTHKEYS="/etc/dropbear/authorized_keys"
        if [ -f "$AUTHKEYS" ] && grep -qF "sinity@sinnix-prime" "$AUTHKEYS" 2>/dev/null; then
          check_pass "SSH authorized key deployed"
        else
          check_fail "SSH authorized key missing"
        fi

        # ── Sysctl tuning ──
        echo ""
        echo "Kernel tuning:"
        CONNTRACK=$(cat /proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null || echo "0")
        if [ "$CONNTRACK" -ge 32768 ] 2>/dev/null; then
          check_pass "nf_conntrack_max = $CONNTRACK"
        else
          check_warn "nf_conntrack_max = $CONNTRACK (expected >= 32768)"
        fi

        TCP_FO=$(cat /proc/sys/net/ipv4/tcp_fastopen 2>/dev/null || echo "0")
        if [ "$TCP_FO" = "3" ]; then
          check_pass "tcp_fastopen = 3"
        else
          check_warn "tcp_fastopen = $TCP_FO (expected 3)"
        fi

        # ── Summary ──
        echo ""
        echo "════════════════════════════════════════"
        echo "  Results: $PASS passed, $FAIL failed, $WARN warnings"
        echo "════════════════════════════════════════"

        if [ "$FAIL" -gt 0 ]; then
          echo ""
          echo "Some checks failed. Review output above."
          exit 1
        fi
      '';

      # ─────────────────────────────────────────────────────────────
      # router-config package: derivation containing all deploy scripts
      # ─────────────────────────────────────────────────────────────
      routerConfigDrv = pkgs.runCommand "sinnix-gw-config" { } ''
        mkdir -p $out
        cat > $out/configure.sh << 'CONFIGURE_EOF'
        ${configureScript}
        CONFIGURE_EOF
        chmod +x $out/configure.sh

        cat > $out/install-packages.sh << 'PKG_EOF'
        ${pkgScript}
        PKG_EOF
        chmod +x $out/install-packages.sh

        cat > $out/health-check.sh << 'HEALTH_EOF'
        ${healthCheckScript}
        HEALTH_EOF
        chmod +x $out/health-check.sh

        # Human-readable diff-friendly UCI dump for review
        cat > $out/uci-commands.txt << 'UCI_EOF'
        # UCI commands that will be applied by configure.sh
        ${uciScript}
        UCI_EOF
      '';

      # ─────────────────────────────────────────────────────────────
      # Shared SSH/SCP connection setup (reused by deploy + health)
      # Sets SSH_CMD, SCP_CMD, ROUTER_ADDR, ROUTER_USER
      # ─────────────────────────────────────────────────────────────
      sshSetupFragment = ''
        ROUTER_ADDR="${routerCfg.address}"
        ROUTER_USER="${routerCfg.sshUser}"

        SSH_KEY="$HOME/.ssh/id_ed25519"
        SSH_OPTS="-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -i $SSH_KEY"
        SSH_CMD="${pkgs.openssh}/bin/ssh $SSH_OPTS"
        # -O: legacy SCP/rcp protocol — Dropbear on OpenWrt has no sftp-server
        SCP_CMD="${pkgs.openssh}/bin/scp -O $SSH_OPTS"

        if ! $SSH_CMD ''${ROUTER_USER}@''${ROUTER_ADDR} 'echo ok' >/dev/null 2>&1; then
          echo "✗ Key-based SSH auth failed for ''${ROUTER_USER}@''${ROUTER_ADDR}"
          echo "  Bootstrap: ssh-copy-id root@''${ROUTER_ADDR}"
          exit 1
        fi
        echo "✓ Connecting with key-based auth..."
      '';

      remoteStageFragment = ''
        # Only paths returned by this exact private-directory allocation may
        # reach remote shell interpolation or cleanup.
        remote_candidate=$($SSH_CMD "$REMOTE" 'umask 077; mktemp -d /tmp/sinnix-gw.XXXXXX')
        if [[ ! "$remote_candidate" =~ ^/tmp/sinnix-gw\.[A-Za-z0-9]{6}$ ]]; then
          echo "Router returned an invalid staging path; refusing deployment" >&2
          exit 1
        fi
        REMOTE_STAGE="$remote_candidate"
      '';

      # ─────────────────────────────────────────────────────────────
      # deploy script: orchestrates the full SSH push
      # ─────────────────────────────────────────────────────────────
      deployScript = pkgs.writeShellScriptBin "router-deploy" ''
        set -euo pipefail
        umask 077

        ORIG_CONFIG_DIR="${routerConfigDrv}"
        DRY_RUN=0
        WIFI_PSK_FILE="/run/agenix/wifi-psk"
        SINNIX_PRIME_MAC_FILE="/run/agenix/router-sinnix-prime-mac"
        ROUTER_AUTHORIZED_KEY_FILE="/run/agenix/router-authorized-key"

        # Parse args
        for arg in "$@"; do
          case "$arg" in
            --dry-run|-n)
              DRY_RUN=1
              ;;
            --help|-h)
              echo "Usage: nix run .#router-deploy [--dry-run]"
              echo ""
              echo "Deploys sinnix-gw router configuration via SSH."
              echo "Router: ${routerCfg.sshUser}@${routerCfg.address}"
              echo ""
              echo "Options:"
              echo "  --dry-run   Preview undecrypted scripts without contacting router"
              exit 0
              ;;
            *)
              echo "Unknown option: $arg" >&2
              exit 64
              ;;
          esac
        done

        # Preview the undecrypted source without reading secrets or staging it.
        if [ "$DRY_RUN" -eq 1 ]; then
          echo "=== DRY RUN: undecrypted scripts; secret markers are retained ==="
          for script in install-packages.sh configure.sh health-check.sh; do
            echo "--- $script ---"
            cat "$ORIG_CONFIG_DIR/$script"
          done
          exit 0
        fi

        # ── Inject WiFi PSK from agenix secret ──
        CONFIG_DIR=$(mktemp -d)
        REMOTE_STAGE=""
        cleanup_deploy() {
          deploy_status=$?
          trap - EXIT
          if [ -n "$REMOTE_STAGE" ]; then
            if ! $SSH_CMD "$REMOTE" "rm -rf '$REMOTE_STAGE'"; then
              echo "Router staging cleanup failed: $REMOTE_STAGE" >&2
              [ "$deploy_status" -ne 0 ] || deploy_status=1
            fi
          fi
          if [ -n "$CONFIG_DIR" ] && ! rm -rf "$CONFIG_DIR"; then
            [ "$deploy_status" -ne 0 ] || deploy_status=1
          fi
          exit "$deploy_status"
        }
        trap cleanup_deploy EXIT
        cp "$ORIG_CONFIG_DIR"/* "$CONFIG_DIR/"
        chmod u+w "$CONFIG_DIR"/*

        ${pkgs.python3}/bin/python ${./router-secrets.py} \
          "$CONFIG_DIR/configure.sh" "$WIFI_PSK_FILE" \
          "$SINNIX_PRIME_MAC_FILE" "$ROUTER_AUTHORIZED_KEY_FILE"

        ${sshSetupFragment}

        REMOTE="''${ROUTER_USER}@''${ROUTER_ADDR}"

        ${remoteStageFragment}

        # ── Step 0: Backup existing config ──
        echo ""
        echo "[ 0/4 ] Backing up router config..."
        BACKUP_DIR="$HOME/.cache/sinnix-gw-backups"
        mkdir -p "$BACKUP_DIR"
        chmod 0700 "$BACKUP_DIR"
        BACKUP_NAME="$(date +%Y%m%d-%H%M%S).tar.gz"
        $SSH_CMD "$REMOTE" "umask 077; tar czf '$REMOTE_STAGE/backup.tar.gz' -C / etc/config"
        if $SCP_CMD "$REMOTE:$REMOTE_STAGE/backup.tar.gz" "$BACKUP_DIR/$BACKUP_NAME" 2>/dev/null; then
          chmod 0600 "$BACKUP_DIR/$BACKUP_NAME"
          ${pkgs.gnutar}/bin/tar -tzf "$BACKUP_DIR/$BACKUP_NAME" >/dev/null
          echo "✓ Config backed up to $BACKUP_DIR/$BACKUP_NAME"
        else
          echo "Router backup transfer failed; configuration was not applied" >&2
          exit 1
        fi

        # ── Step 1: Upload scripts to router via SCP ──
        echo ""
        echo "[ 1/4 ] Uploading scripts to ''${ROUTER_ADDR}..."
        $SCP_CMD "$CONFIG_DIR/install-packages.sh" "$CONFIG_DIR/configure.sh" "$CONFIG_DIR/health-check.sh" "$REMOTE:$REMOTE_STAGE/"

        # ── Step 2: Install packages ──
        echo ""
        echo "[ 2/4 ] Installing opkg packages..."
        $SSH_CMD "$REMOTE" "sh '$REMOTE_STAGE/install-packages.sh'"

        # ── Step 3: Apply UCI + post-setup ──
        echo ""
        echo "[ 3/4 ] Applying router configuration..."
        $SSH_CMD "$REMOTE" "sh '$REMOTE_STAGE/configure.sh'"

        # Give services a moment to settle after network reload
        echo ""
        echo "Waiting for services to settle..."
        sleep 5

        # ── Step 4: Health check ──
        echo ""
        echo "[ 4/4 ] Running health check..."
        # Reconnect fresh — network config may have changed during step 3
        health_status=0
        if ${pkgs.openssh}/bin/ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o BatchMode=yes \
            ''${ROUTER_USER}@''${ROUTER_ADDR} "sh '$REMOTE_STAGE/health-check.sh'"; then
          echo ""
          echo "✓ Health check passed."
        else
          health_status=$?
          echo "⚠  Health check failed or could not reconnect." >&2
          echo "   Retry with: nix run .#router-health" >&2
        fi

        if [ "$health_status" -ne 0 ]; then
          exit "$health_status"
        fi
        $SSH_CMD "$REMOTE" "rm -rf '$REMOTE_STAGE'"
        REMOTE_STAGE=""
        rm -rf "$CONFIG_DIR"
        CONFIG_DIR=""

        echo ""
        echo "╔══════════════════════════════════════════════════════╗"
        echo "║  sinnix-gw deployment complete!                      ║"
        echo "║  Router: ''${ROUTER_ADDR}  (sinnix-gw.lan)            ║"
        echo "║  SSH:    ssh root@sinnix-gw.lan                      ║"
        echo "║  Admin:  http://''${ROUTER_ADDR} (LuCI)               ║"
        echo "╚══════════════════════════════════════════════════════╝"
      '';

      # ─────────────────────────────────────────────────────────────
      # health check script: run health checks independently
      # ─────────────────────────────────────────────────────────────
      routerHealth = pkgs.writeShellScriptBin "router-health" ''
        set -euo pipefail

        CONFIG_DIR="${routerConfigDrv}"

        ${sshSetupFragment}

        REMOTE="''${ROUTER_USER}@''${ROUTER_ADDR}"

        REMOTE_STAGE=""
        cleanup_health() {
          health_status=$?
          trap - EXIT
          if [ -n "$REMOTE_STAGE" ]; then
            if ! $SSH_CMD "$REMOTE" "rm -rf '$REMOTE_STAGE'"; then
              echo "Router staging cleanup failed: $REMOTE_STAGE" >&2
              [ "$health_status" -ne 0 ] || health_status=1
            fi
          fi
          exit "$health_status"
        }
        trap cleanup_health EXIT
        ${remoteStageFragment}
        echo "Uploading health check to ''${ROUTER_ADDR}..."
        $SCP_CMD "$CONFIG_DIR/health-check.sh" "$REMOTE:$REMOTE_STAGE/"
        $SSH_CMD "$REMOTE" "sh '$REMOTE_STAGE/health-check.sh'"
      '';

      # ─────────────────────────────────────────────────────────────
      # shell script: quick SSH access to router
      # ─────────────────────────────────────────────────────────────
      routerShell = pkgs.writeShellScriptBin "router-shell" ''
        set -euo pipefail
        ROUTER_ADDR="${routerCfg.address}"
        ROUTER_USER="${routerCfg.sshUser}"
        SSH_KEY="$HOME/.ssh/id_ed25519"
        SSH_OPTS="-o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes -o IdentityAgent=none -i $SSH_KEY"

        if ! ${pkgs.openssh}/bin/ssh $SSH_OPTS -o BatchMode=yes -o ConnectTimeout=5 \
            ''${ROUTER_USER}@''${ROUTER_ADDR} 'echo ok' >/dev/null 2>&1; then
          echo "✗ Key auth failed for ''${ROUTER_USER}@''${ROUTER_ADDR}"
          echo "  Bootstrap: ssh-copy-id root@''${ROUTER_ADDR}"
          exit 1
        fi
        exec ${pkgs.openssh}/bin/ssh $SSH_OPTS ''${ROUTER_USER}@''${ROUTER_ADDR}
      '';

    in
    {
      packages = {
        router-config = routerConfigDrv;
      };

      checks.router-deploy-runtime =
        pkgs.runCommand "router-deploy-runtime"
          {
            nativeBuildInputs = [ pkgs.python3 ];
          }
          ''
            python ${./tests/router_deploy.py} ${deployScript}/bin/router-deploy ${routerConfigDrv} ${./router-secrets.py} ${routerHealth}/bin/router-health
            touch "$out"
          '';

      apps = {
        router-deploy = {
          type = "app";
          program = "${deployScript}/bin/router-deploy";
          meta.description = "Deploy sinnix-gw OpenWrt configuration via SSH";
        };

        router-shell = {
          type = "app";
          program = "${routerShell}/bin/router-shell";
          meta.description = "Open SSH shell on sinnix-gw router";
        };

        router-health = {
          type = "app";
          program = "${routerHealth}/bin/router-health";
          meta.description = "Run health checks on sinnix-gw router";
        };
      };
    };
}
