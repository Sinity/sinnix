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
    lib.mkIf config.sinnix.services.phone-logcat.enable [ 5353 ];

  # These services still wait for the network. Start them from the background
  # target so network readiness does not hold back graphical.target.
  systemd.services.caddy.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.proton-openai-proxy.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.proton-openai-wg.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.tailscaled.wantedBy = lib.mkForce [ "sinnix-background.target" ];
  systemd.services.tailscaled-autoconnect.wantedBy = lib.mkForce [ "sinnix-background.target" ];

  # SSH and Mosh retain their emergency access grant without publishing the
  # authorized client identity in the system configuration.
  services.openssh.authorizedKeysFiles = lib.mkAfter [ "/run/sinnix/authorized_keys/%u" ];

  # ── GPU mode ── single toggle, flip and rebuild ──────────────────────────────
  # "nvidia"      = proprietary driver
  # "nvidia-open" = open NVIDIA kernel module
  # "igpu"        = Intel UHD 770, discrete GPU physically absent
  sinnix.gpu.mode = "nvidia";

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
      tunnelId = "tunnel_6a2eb972c3bc8191be437670f455ebd9";
    };
    # US-only OpenAI egress lane: ChatGPT desktop, default Codex and
    # OpenAI/ChatGPT browser origins only. Other traffic remains direct.
    proton-openai.enable = true;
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
    transmission = {
      enable = true;
      autoStart = true;
    };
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
    capture-netflow.enable = true;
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
      # The deployment before the rewrite, kept whole under a dated name:
      # its PostgreSQL cluster (postgresql/18, cleanly shut down), its content
      # store and its runtime state (spools, event engine state). Nothing
      # writes it, so the sinex-blobs Borg job archives the whole directory
      # by plain file copy; the cluster has no other copy.
      retainedStores = [ "/var/lib/sinex/old-2026-10-26" ];
    };
    polylogue = {
      enable = true;
      retainedArchives = [
        "/realm/state/polylogue-live/data-v24-2dcd9780/polylogue"
        "/realm/state/polylogue-live/data-20261111/polylogue"
        "/realm/state/polylogue-live/data-20261123/polylogue"
        "/realm/state/polylogue-live/data-20261124/polylogue"
        "/realm/state/polylogue-live/data-20261127-format10/polylogue"
      ];
      # The Python archive lives on the realm NVMe volume, not in the
      # impermanent home-directory default.
      dataDir = "/realm/state/polylogue";
    };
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

  # The sources Sinex reads on this host. Sinnix capture keeps writing its
  # lanes; Sinex reads them beside its own live capture, so the overlap is
  # intended. Historical exports enter through Sinex's staging operations,
  # explicitly, never as activation work.
  services.sinex =
    let
      realm = config.sinnix.paths.realmRoot;
      # Clipboard capture includes both clipboard and primary selections.
      sessionSources = [
        "desktop.hyprland"
        "machine.file-watch"
        "desktop.clipboard"
        "desktop.notifications"
        "media.mpris"
      ];
      sourceCatalog = lib.listToAttrs (
        map (source: {
          name = source.name;
          value = source;
        }) (lib.importJSON "${inputs.sinex}/nix/catalog.json").sources
      );
      sessionDeclarations = map (name: sourceCatalog.${name}) sessionSources;
    in
    {
      # The running Sinex and its producers publish under this root. Streams
      # under earlier roots (sinex-v3 and before) are left as they were;
      # changing the value moves every producer to new, empty streams.
      nats.subjectRoot = "sinex-v4";
      # Downloaded Ollama blobs retain file facts and locations; authored
      # control vectors and other library files retain their complete bytes.
      sources."library.scan".options.ollama_blobs_metadata = [ "model/ollama/blobs" ];
      sources."library.scan".options.metadata_only_roots = [
        "game/steam/steamapps/common"
        "model/gguf"
      ];
      exclude."library.scan".reason =
        "Paused while Realm is near full: downloaded models and installed game files need a location-only policy before scanning resumes.";
      # Reading of terminal recordings is paused: the parser keeps inline-image
      # data in its stored text and the text is indexed for search. The
      # recordings stay on disk, and reading resumes from its saved positions
      # when this line goes.
      exclude."terminal.asciinema".reason =
        "Paused until the recording parser stops storing image data and its raw output leaves the text index; recordings remain under /realm/activity/terminal/asciinema";
      nats.producers.${config.services.sinex.session.producer} = {
        writeFamily = "sinex";
        attestedHost = config.services.sinex.host;
        writeSourcePrefixes = sessionSources;
        writeKindPrefixes = lib.unique (lib.concatMap (source: source.eventTypes) sessionDeclarations);
        writeClasses = lib.unique (map (source: source.class) sessionDeclarations);
      };
      exclude = {
        "session.integrations".reason =
          "External integration capture is outside the selected session sources.";
        "session.media".reason = "Screen and microphone capture are outside the selected session sources.";
      };
      # The two retained benchmark directories produce repeated changes to
      # generated replay and index files. File watching skips these directories
      # as a whole, including notes kept beside the benchmark results.
      # An explicit list replaces the file-watcher defaults, so keep them here.
      sources."machine.file-watch".options.skip = [
        ".git"
        "target"
        "node_modules"
        ".direnv"
        "__pycache__"
        "convergence-20261204"
        "performance-campaign-20261204"
      ];
      session = {
        watch = [
          "${realm}/personal"
          "${realm}/project"
        ];
      };
      discovery = {
        layoutFile = ../../pkgs/sinnix-lib/sinnix_lib/filesystem-layout.json;
        inputRoots = {
          realm = [ realm ];
          projects = [ "${realm}/project" ];
          notes = [ "${realm}/personal" ];
          raw-log = [ "${realm}/personal/journal/raw-log.md" ];
          steering = [ "${realm}/project/steering/repo/steering.sqlite" ];
          library = [ "${realm}/library" ];
          documents = [ "${realm}/document" ];
          # The download folder is not read: Sinex stored whole copies of its
          # videos, and those copies are being released. It returns, as
          # "${realm}/inbox/download", once Sinex records video and audio
          # there by location and hash instead of copying the bytes.
          downloads = [ ];
        };
        inputs.journal-json = [
          "${realm}/device/sinnix-prime/maintenance/sinex-deploy-20261111/journal-json"
        ];
        environment.ZSH_HISTFILE = "${realm}/activity/terminal/shell/zsh/history";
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

  # Long-term journal on the /realm NVMe rather than the wear-limited MX500
  # root, so retention can be generous (100G size cap, 365-day time cap). The
  # source is provisioned before the bind mount by ensure-journal-source.
  # New sources are nested subvolumes, excluding their churn from /realm
  # snapshots. Existing ordinary directories are preserved until explicitly
  # migrated. Sinex's syslog capture is the durable archive; this is the
  # queryable window.
  fileSystems."/var/log/journal" = {
    device = "/realm/state/journal";
    fsType = "none";
    options = [
      "bind"
      "nofail"
    ];
    depends = [ "/realm" ];
  };
  # The persistent journal supplies the out-of-memory kill-event capture.
  # Retention: keep everything. No deletion by age (MaxRetentionSec=0), a
  # count that never binds, and a size cap far above the expected volume:
  # ~165 MB a day once the noisy units are quieted (log-hygiene.nix), about
  # 60 GB a year, so the 1T cap is ~16 years away; journald then removes the
  # oldest archived files, never new entries. SystemKeepFree only acts when
  # /realm is within 1 GiB of full, where the whole host is failing anyway;
  # a value of 0 would make journald drop new entries on a full disk instead.
  # Every key is forced so no imported module's default can lower it (Sinex's
  # SystemMaxFiles = 10 once did); flake/tests/host-config.nix checks the
  # rendered journald.conf.
  services.journald.settings.Journal = {
    Storage = lib.mkForce "persistent";
    RateLimitIntervalSec = lib.mkForce "30s";
    RateLimitBurst = lib.mkForce 500;
    Compress = lib.mkForce true;
    SyncIntervalSec = lib.mkForce "2min";
    MaxRetentionSec = lib.mkForce 0;
    SystemMaxUse = lib.mkForce "1T";
    SystemKeepFree = lib.mkForce "1G";
    SystemMaxFiles = lib.mkForce 100000;
    SystemMaxFileSize = lib.mkForce "128M";
    MaxFileSec = lib.mkForce "1week";
    ForwardToSyslog = lib.mkForce false;
  };

  # /tmp is plain root-backed btrfs on the MX500 (wear-limited). Bounded
  # tmpfs moves routine /tmp churn (build scratch, compile-server sockets,
  # short-lived app temp files) into RAM for the common case at zero disk
  # writes; any evicted pages land on the NVMe swap tier, not the worn root
  # SSD. Heavy/large scratch belongs on /realm/tmp per policy, not here —
  # this tmpfs is sized for routine small-file churn, not build output.
  boot.tmp.useTmpfs = true;
  boot.tmp.tmpfsSize = "6G";
}
