{
  inputs,
  config,
  lib,
  pkgs,
  ...
}:
{
  imports = [
    ./boot.nix
    ./input.nix
    ./storage.nix
    ./display.nix
    inputs.sinex.nixosModules.default
    ../../modules/services/sinex/bridge.nix
  ];

  networking.hostName = "sinnix-prime";

  # Discover the phone's authenticated Wireless debugging port on the LAN.
  networking.firewall.interfaces.enp6s0.allowedUDPPorts =
    lib.mkIf config.sinnix.services.phone-logcat.enable
      [ 5353 ];
  networking.firewall.interfaces.enp6s0.allowedTCPPorts =
    lib.mkIf config.sinnix.services.phone-compare.enable
      [ 8644 ];

  # These services still wait for the network. Start them from the background
  # target so network readiness does not hold back graphical.target.
  systemd.services.caddy.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.tailscaled.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.tailscaled-autoconnect.wantedBy = lib.mkForce [ "sinnix-background.target" ];

  # Declarative wired Ethernet profile for enp6s0: highest autoconnect priority
  # over Wi-Fi, router DNS first for .lan/cache/DoH, and public resolvers in the
  # link list so systemd-resolved fails over automatically (via opportunistic
  # DoT) if 192.168.1.1 stops answering.
  networking.networkmanager.ensureProfiles.profiles.ethernet-lan = {
    connection = {
      id = "Wired LAN (enp6s0)";
      type = "ethernet";
      interface-name = "enp6s0";
      autoconnect = true;
      autoconnect-priority = 100;
      # Keep LAN DNS on plain UDP so systemd-resolved stays on 192.168.1.1
      # (which already forwards upstream over DoH and serves .lan) instead of
      # jumping to 1.1.1.1:853 when opportunistic DoT probes 192.168.1.1:853.
      dns-over-tls = 0;
    };
    ipv4 = {
      method = "auto";
      route-metric = 100;
      dns = "192.168.1.1;1.1.1.1;9.9.9.9;";
      dns-search = "lan;";
      dns-priority = 50;
      ignore-auto-dns = false;
    };
    ipv6 = {
      method = "auto";
      # Avoid duplicating the router's single dnsmasq on ULA IPv6 alongside
      # 192.168.1.1, which doubles failover timeouts when the router stalls.
      ignore-auto-dns = true;
    };
  };

  # SSH and Mosh retain their emergency access grant without publishing the
  # authorized client identity in the system configuration.
  services.openssh.authorizedKeysFiles = lib.mkAfter [ "/run/sinnix/authorized_keys/%u" ];

  # Desktop features and workstation resource policy follow the default
  # isDesktop=true machine role. Keep only host-specific choices here.
  sinnix.features.dev.editors.vscode.enable = true;
  sinnix.features.dev.editors.antigravity.enable = true;
  # Off while nixpkgs cannot build docling-parse 7.28.0 (sinnix-bciyh):
  # third-party code is not compiled here.
  sinnix.features.cli.docling.enable = false;
  sinnix.persistence.enable = true;
  sinnix.services = {
    agent-gateway = {
      enable = true;
      claude.enable = true;
    };
    # Band data from Xiaomi's cloud, beside the phone's Health Connect lane.
    # A capture lane, so it is on and stays on (the login token lives in
    # /realm/state/xiaomi-witness; re-login is agent-drivable through the
    # operator's browser session).
    capture-xiaomi-cloud.enable = true;
    # Receive phone photos and videos directly into the personal lake over
    # tailscale0. Peer/folder identities are promoted to declarative config
    # after the Android client generates its fresh device ID.
    syncthing-media.enable = true;
    phone-inbox.enable = true;
    phone-compare.enable = true;
    transmission.enable = true;
    # Remote access over the tailnet. tag:workstation must be authorized in the
    # tailnet ACL tagOwners; the auth key lives in agenix (tailscale-authkey).
    # Plain node: no exit-node or subnet-router role.
    tailscale = {
      enable = true;
      tags = [ "tag:workstation" ];
      # Zero-blast-radius setup: never touch DNS -- the router stays DNS
      # authority -- and accept/advertise no routes, so the join adds only the
      # tailscale0 interface + 100.64/10 peer routes.
      enableMagicDNS = false;
      useRoutingFeatures = "none";
    };
  };

  # Mosh server, tailscale0-scoped only, for phone-as-client sessions into this
  # always-on desktop. Server side only: no mosh on the phone, because
  # scripts/sinnix-phone drives the desktop->phone direction and Mosh does not
  # help it (rsync still needs SSH transport, Mosh has no scripted/batch mode,
  # and a sleeping phone-as-server breaks SSH and Mosh equally).
  environment.systemPackages = [ pkgs.mosh ];
  networking.firewall.interfaces.tailscale0.allowedUDPPortRanges = [
    {
      from = 60000;
      to = 61000;
    }
  ];

  sinnix.services = {
    # Tailnet web entry point: the phone's live plane, reports and the AI
    # frontends. Binds loopback plus the tailscale0
    # address only, and its ports are opened on tailscale0 alone -- the LAN
    # never sees it. Depends on tailscale above (asserted in the module).
    hub.enable = true;
    # ── Capture machinery ───────────────────────────────────────────────────
    # Room air quality from the Awair Element's local API.
    capture-awair.enable = true;
    # Logitech battery/DPI + BT audio (AVRCP volume/codec) + BT battery
    # (GATT 0x180f / bluez Battery1, requires the Experimental interface
    # flip in networking.nix). bt-battery only ever populates when the
    # Buds2Pro are actually connected -- the other paired devices are
    # classic-BT-only for GATT purposes.
    capture-peripherals.enable = true;
    # AORUS FO48U DDC/CI sensor poll: power state, brightness/contrast drift,
    # input source.
    capture-monitor.enable = true;
    # L0 network flow metadata via kernel conntrack events: 5-tuple +
    # byte/packet counters, no packet capture, no TLS interception.
    # The phone's system log, pulled over adb because READ_LOGS is not a
    # permission a sideloaded app can hold. Everything else the phone produces
    # it pushes itself -- see docs/phone.md.
    phone-logcat.enable = true;
    # The dispatcher scores phone data and pushes telemetry when the hub is
    # enabled; router telemetry is pulled on a timer.
    capture-router.enable = true;
    below = {
      # Keep telemetry on /realm so the root filesystem stays slim. Same
      # subtree as machine-telemetry and activitywatch captures.
      storeDir = "/realm/state/below";
    };
    sinex = {
      enable = true;
      executionCapture = true;
    };
    shell-ai.enable = true;
    polylogue.enable = true;
    # Disposable PostgreSQL for Polylogue and Sinex development (devkit).
    devkit-pg.enable = true;
    lynchpin = {
      enable = true;
      materializationTimer.enable = true;
    };

    # ── Local AI platform ───────────────────────────────────────────────────
    # Weights/state live on durable /realm; everything binds 127.0.0.1 (reach
    # over Tailscale later). CUDA via per-package overrides — see
    # flake/overlay/package/local-ai.nix and the cuda-maintainers cache below.
    ollama.enable = true; # local LLM/VLM hub
    litellm.enable = true; # Anthropic/OpenAI gateway
    open-webui.enable = true; # chat/RAG/voice frontend
    # llama-server :8081 serving the local reranker (/v1/rerank — an API ollama
    # does not provide). 0.6b Q8, bounded ctx-size (see
    # modules/services/llama-cpp.nix); the 4B Q4 GGUF sits on disk as the
    # quality-tier swap. gpuLayers = 0 is not zero VRAM: the CUDA-linked binary
    # still holds a few hundred MiB of context/compute-buffer even with
    # --n-gpu-layers 0, released on exit. Socket-activated on demand but
    # deliberately outside the gpu-inference admission mesh
    # (modules/services/ai-control.nix), so it coexists with a resident
    # resident GPU inference session instead of making every retrieval turn
    # pay a GPU reload.
    llama-cpp.enable = true;
    kokoro.enable = true; # Kokoro-82M TTS :8880 (CPU, on-demand) — replaces edge-tts
    stt.enable = true; # speech-to-text :8090 — Parakeet TDT, CPU-only, on-demand
  };

  # The protection keeps the Polylogue daemon's working set (about 4 GiB of
  # heap and 2 GiB of hot file cache) resident while agent work presses on
  # memory; it is a claim on app.slice's protection
  # (flake/data/runtime-defaults.nix). Keep-old means a switch installs this
  # without a restart, and the reload applies it to the running daemon.
  home-manager.users.${config.sinnix.user.name}.systemd.user.services.polylogue-live.Service = {
    # A host saturated by builds can delay the daemon's heartbeat past 30 s;
    # a watchdog restart then forces a costly catch-up. Allow two minutes.
    WatchdogSec = lib.mkForce 120;
    MemoryLow = "6G";
  };

  # Live sources on this host. Historical exports enter through staging.
  services.sinex =
    let
      realm = config.sinnix.paths.realmRoot;
      sessionSources = [
        "desktop.clipboard"
        "desktop.hyprland"
        "desktop.notifications"
        "machine.file-watch"
        "media.mpris"
      ]
      ++ lib.optional config.sinnix.services.sinex.executionCapture "session.integrations";
      selected = sessionSources ++ [
        "analysis.request"
        "browser.chromium-history-api"
        "browser.chromium-visits"
        "browser.navigation"
        "code.git"
        "code.github"
        "desktop.input-log"
        "duplicate.request"
        "forecast.request"
        "knowledge.documents"
        "knowledge.notes-vault"
        "machine.journald"
        "operator.raw-log"
        "operator.steering"
        "query.request"
        "sinex.telemetry" # Consumer positions used by status.
        "source.observation"
        "terminal.asciinema"
        "terminal.atuin-history"
      ];
      derivations = [
        "activity.days"
        "activity.projects"
        "activity.sessions"
        "activity.spans"
        "activity.windows"
        "calendar.instances"
        "command.fusion"
        "conversation.days"
        "document.text"
        "mail.fusion"
        "presence.intervals"
        "reference.marks"
        "shell.sessions"
        "state.intervals"
      ];
      catalog = lib.importJSON "${inputs.sinex}/nix/catalog.json";
      sessionDeclarations = builtins.filter (
        source: builtins.elem source.name sessionSources
      ) catalog.sources;
    in
    {
      nats.subjectRoot = "sinex-fresh";
      nats.producers.${config.services.sinex.session.producer} = {
        writeFamily = "sinex";
        attestedHost = config.services.sinex.host;
        writeSourcePrefixes = sessionSources;
        writeKindPrefixes = lib.unique (
          lib.concatMap (
            source:
            if source.name == "session.integrations" then
              [
                "command.reported"
                "terminal.reported"
                "capture.gap"
              ]
            else
              source.eventTypes
          ) sessionDeclarations
        );
        writeClasses = lib.unique (map (source: source.class) sessionDeclarations);
      };
      exclude = lib.listToAttrs (
        map (source: {
          name = source.name;
          value = {
            reason = "Outside this host's continuous acquisition.";
          };
        }) (builtins.filter (source: !(builtins.elem source.name selected)) catalog.sources)
      );
      derivations = lib.listToAttrs (
        map (derivation: {
          name = derivation.name;
          value.enable = builtins.elem derivation.name derivations;
        }) catalog.derivations
      );
      # Re-enabled 2026-12-15 by the operator, guarded rather than their declared class.
      sources."browser.chromium-visits".class = "guarded";
      sources."browser.navigation".class = "guarded";
      sources."code.github".class = "guarded";
      sources."desktop.input-log".class = "guarded";
      sources."terminal.asciinema".class = "guarded";
      # sinexd reads any file (readAnyFile), so the agenix token as installed.
      sources."code.github".options.token_file = config.sinnix.secrets.paths.github-token;
      # Include the handoff window on the new journal spool. Subsequent starts
      # resume from its cursor. Historical windows are staged separately.
      sources."machine.journald".options.since = "-10m";
      sources."knowledge.documents".options.excluded_roots = [ "${realm}/document/career/education" ];
      sources."machine.file-watch".options = {
        excluded_roots = [
          "${realm}/personal/history"
          "${realm}/personal/photo"
          # Benchmark replays and generated indexes, not authored work.
          "${config.sinnix.paths.activeProjectRoot}/polylogue/analysis/convergence-20261204"
          "${config.sinnix.paths.activeProjectRoot}/polylogue/analysis/performance-campaign-20261204"
          "${realm}/project/yt-polisher/result"
        ];
        skip = [
          ".cache"
          ".direnv"
          ".git"
          ".gradle"
          ".mypy_cache"
          ".next"
          ".pytest_cache"
          ".ruff_cache"
          ".venv"
          "__pycache__"
          "node_modules"
          "target"
        ];
      };
      session.watch = [
        "${realm}/document"
        "${realm}/inbox/pile"
        "${realm}/personal"
        "${realm}/project"
        config.sinnix.paths.worktreeRoot
        config.sinnix.paths.activeProjectRoot
      ];
      discovery = {
        # The operator's Chrome profile, outside Chromium's default locations.
        inputs.chromium = [ "${config.users.users.${config.sinnix.user.name}.home}/.config/chrome-ws" ];
        # The keyboard logger writes its day files under logs/, below the
        # keylog lane Sinex finds through the layout file.
        inputs.keylog = [ "${realm}/activity/desktop/keyboard/logs" ];
        layoutFile = ../../pkgs/sinnix-lib/sinnix_lib/filesystem-layout.json;
        inputRoots = {
          realm = [ realm ];
          projects = [
            "${realm}/project"
            config.sinnix.paths.activeProjectRoot
          ];
          notes = map (name: "${realm}/personal/${name}") [
            "creative"
            "goal"
            "idea"
            "preference"
            "self-model"
          ];
          raw-log = [ "${realm}/personal/journal/raw-log.md" ];
          steering = [ "${realm}/project/steering/repo/steering.sqlite" ];
          documents = [
            "${realm}/document/career"
            "${realm}/document/finance"
            "${realm}/document/insurance"
          ];
        };
      };
    };

  # CUDA builds (ollama-cuda and llama-cpp-cuda) are served
  # by this cache; without it they compile locally. Trusted at switch time.
  nix.settings.substituters = [ "https://cache.nixos-cuda.org" ];
  nix.settings.trusted-public-keys = [
    "cache.nixos-cuda.org:74DUi4Ye579gUqzH4ziL9IyiJBlDpMRn9MBN8oNan9M="
  ];
  # This board's fTPM blocks system activation in systemd-tpm2-setup. Keep
  # TPM2 setup masked on sinnix-prime; Secure Boot key material is file-backed.
  systemd.services.systemd-tpm2-setup.enable = lib.mkForce false;
  systemd.services.systemd-tpm2-setup-early.enable = lib.mkForce false;

  # The local journal is a queryable window. Sinex captures syslog separately.
  services.journald.settings.Journal = {
    Storage = lib.mkForce "persistent";
    Compress = lib.mkForce true;
    SyncIntervalSec = lib.mkForce "2min";
    MaxRetentionSec = lib.mkForce 0;
    SystemMaxUse = lib.mkForce "24G";
    SystemKeepFree = lib.mkForce "64G";
    SystemMaxFiles = lib.mkForce 100000;
    SystemMaxFileSize = lib.mkForce "128M";
    MaxFileSec = lib.mkForce "1week";
    ForwardToSyslog = lib.mkForce false;
  };

  # Routine temporary files use RAM-backed scratch (half of RAM, the
  # module's default). Larger build trees and persistent build outputs use
  # the development SSD.
  boot.tmp.useTmpfs = true;
}
