# Backups: btrbk snapshots /realm and /persist, the initrd keeps the ephemeral
# root's states, and Borg archives them to /outer-realm. Nix declares policy,
# units and timers; `sinnix-backup` (pkgs/sinnix-backup) does the work.
{
  pkgs,
  lib,
  config,
  options,
  helpers,
  ...
}:
let
  inherit (config.sinnix.paths)
    realmRoot
    neoOuterRealm
    developmentVolume
    activeProjectRoot
    codexStateRoot
    taskStateRoot
    scratchRoot
    ;
  sinexEnabled = options.services ? sinex && config.services.sinex.enable;
  # Stopped Sinex deployments; the running one has its own restic backup
  # (modules/backup-restic.nix).
  sinexStorePaths = lib.optionals sinexEnabled config.sinnix.services.sinex.retainedStores;
  borgRepoRoot = "${config.sinnix.paths.outerRealm}/backup";
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  username = config.sinnix.user.name;
  backupCfg = config.sinnix.backup;
  # Without archive backups the Borg units stay defined for manual starts.
  # Repository upkeep lanes (integrity, maintenance, capacity) go with the
  # schedule; the copy and restore-check lanes stay, because a paused series
  # leaves its datasets without a current second copy.
  archiveCaptures = captures: lib.optionals backupCfg.archive.enable captures;
  genomeSnapshots = "${neoOuterRealm}/.btrfs/genome-snapshots";

  # A nested subvolume outside the /realm snapshots, dumped and archived directly.
  inherit (backupCfg) polylogueStateRoot;
  polylogueDbNames = [
    "source.db"
    "embeddings.db"
    "ops.db"
    "audit.db"
    "user.db"
  ];
  # The direct archive never reads the dumped databases or their WAL/SHM files.
  polylogueDbExcludes = lib.concatMap (name: [
    name
    "${name}-wal"
    "${name}-shm"
  ]) polylogueDbNames;
  polylogueArchiveRoot = config.sinnix.runtime.inventory.polylogue.archiveRoot;
  inherit (backupCfg) polylogueArchive;
  polylogueArchiveSnapshots =
    if polylogueArchive == null then null else "${polylogueArchive.volume}/.btrfs/polylogue-archive";
  inherit (backupCfg) sinexState;
  sinexStateSnapshots = if sinexState == null then null else "${sinexState.volume}/.btrfs/sinex";
  polylogueHourlyDatabases = [
    "inputs"
    "authored"
    "queries"
  ];

  borgSnapshotBindRoot = "/run/borgbackup-snapshot-inputs";
  # Local /realm and /persist snapshots kept by count: two days at four cuts a
  # day. The count holds whether or not Borg has archived them, so a paused
  # backup cannot pin deleted data; the drain archives the newest it finds.
  localSnapshots = 8;
  borgDrainStateRoot = "/persist/root/.cache/borg-drain";
  repositoryUrls = lib.mapAttrs (_: directory: "file://${borgRepoRoot}/${directory}") {
    persist = "borg-persist-v1";
    realm = "borg-realm-v2";
    sinex-blobs = "borg-sinex-blobs-v1";
    polylogue-state = "borg-polylogue-state-v1";
    live-small = "borg-live-small-v1";
    # A finished series: nothing writes or prunes it, only the weekly check reads it.
    root-snapshots = "borg-root-snapshots-v1";
  };
  # Snapshot acquisition, one btrbk unit per backing filesystem, so an absent
  # or failing disk (the genome HDD is optional at boot) stops only its own
  # group's snapshots and retention. Each name is also the btrbk group its
  # subvolume sections carry; `development` holds every Kingston source.
  developmentGroupSources =
    lib.optional (polylogueArchive != null) "polylogue-archive"
    ++ lib.optional (sinexState != null) "sinex"
    ++ developmentLabels;
  # The names are fixed so the module's shape does not depend on config; a
  # group with no sources defines no unit.
  allAcquisitionGroups = {
    realm = {
      sources = [ "realm" ] ++ recoveryLabels;
      volumes = [ realmRoot ];
    };
    persist = {
      sources = [ "persist" ];
      volumes = [ "/persist" ];
    };
    development = {
      sources = developmentGroupSources;
      volumes = lib.unique (
        lib.optional (polylogueArchive != null) polylogueArchive.volume
        ++ lib.optional (sinexState != null) sinexState.volume
        ++ lib.optional (developmentLabels != [ ]) developmentVolume
      );
    };
    genome = {
      sources = lib.optional (backupCfg.genomeRoot != null) "genome";
      volumes = lib.optional (backupCfg.genomeRoot != null) (toString backupCfg.genomeRoot);
    };
  };
  acquisitionGroups = lib.filterAttrs (_: group: group.sources != [ ]) allAcquisitionGroups;
  snapshotUnits = map (group: "btrbk-${group}") (lib.attrNames acquisitionGroups);
  # Borg caches are regenerable and kept off the worn root SSD.
  borgCacheDir = "${realmRoot}/state/cache/borg";
  # These roots are subvolumes on the development drive. The Realm root cut
  # already covers the corresponding data on hosts that keep it there.
  developmentSources = lib.filterAttrs (_: path: !lib.hasPrefix "${realmRoot}/" path) {
    development-projects = activeProjectRoot;
    codex-state = codexStateRoot;
    beads-state = taskStateRoot;
  };
  developmentLabels = lib.attrNames developmentSources;
  inherit (backupCfg) recovery;
  recoveryLabels = lib.optional (recovery != null) "recovery";
  # Each of these nested cuts has a separate Borg series in the Realm
  # repository. Acquisition stays with the filesystem that owns the source.
  extraSources =
    developmentSources
    // lib.optionalAttrs (recovery != null) {
      recovery = "${realmRoot}/${recovery.subvolume}";
    };
  extraLabels = lib.attrNames extraSources;
  sourceVolume = label: if label == "recovery" then realmRoot else developmentVolume;
  beadsSource = if developmentSources ? beads-state then "beads-state" else "realm";
  beadsRoot = developmentSources.beads-state or realmRoot;
  # The restore check verifies declared stores and discovers the other stores
  # beside them in the same archive.
  taskAuthorities = lib.filter (authority: authority != null) (
    map (project: project.taskAuthority or null) (lib.attrValues config.sinnix.projects.entries)
  );
  beadsArchivePaths = map (
    authority:
    assert lib.assertMsg
      (
        lib.hasPrefix "${beadsRoot}/" authority.workspace
        && lib.hasPrefix "${authority.workspace}/" authority.database
      )
      "Beads workspaces must be inside the selected snapshot source, with databases inside their workspaces";
    {
      path = lib.removePrefix "${beadsRoot}/" authority.workspace;
      database = lib.removePrefix "${authority.workspace}/" authority.database;
      projectUuid = authority.projectUuid or null;
    }
  ) taskAuthorities;
  # Lynchpin reads this file by path.
  beadsCheckLog = "${config.sinnix.paths.machineRoot}/borg_beads_drill.jsonl";
  # Paths under /realm no exclude pattern may cover, ancestors included.
  protectedRealmArchivePaths =
    lib.optionals (beadsSource == "realm") (
      lib.concatMap (store: [
        store.path
        "${store.path}/metadata.json"
        "${store.path}/config.yaml"
        "${store.path}/${store.database}"
      ]) beadsArchivePaths
    )
    ++ [
      # Ranking domains: operator judgments nothing can recompute.
      "activity/shared/ranking"
      "library/model/control-vector"
    ];
  # A day between accepted cuts plus six hours of grace.
  borgDailyMaxAgeSec = 30 * 60 * 60;
  # Hourly jobs skip while the nightly run holds the lock.
  borgHourlyMaxAgeSec = 6 * 60 * 60;
  borgAcquisitionObservationMaxAgeSec = 3 * 6 * 60 * 60;
  genomeAcquisitionInventory = "${borgDrainStateRoot}/genome.acquisition-inventory.json";
  # A daily marker counts only while its policy hash matches these inputs.
  coordinatorPolicies = {
    polylogue = builtins.hashString "sha256" (
      builtins.toJSON {
        root = polylogueStateRoot;
        excludes = polylogueDbExcludes;
        hooks = builtins.readFile ../pkgs/sinnix-backup/sinnix_backup/hook_cut.py;
      }
    );
    sinex = builtins.hashString "sha256" (builtins.toJSON sinexStorePaths);
    localDumps = builtins.hashString "sha256" (
      builtins.toJSON {
        root = "${realmRoot}/state/db-dumps";
        policy = realmCoverage;
      }
    );
  };

  # Borg matches excludes against the full path it walks, which starts with
  # the bind mount: qualify plain paths with it, keep fnmatch style (`pp:`
  # cannot glob), and pass `**` patterns through.
  borgExcludePatterns =
    root: exclude:
    let
      rootRelative = lib.removePrefix "/" root;
      qualify = pattern: if lib.hasPrefix "**" pattern then pattern else "${rootRelative}/${pattern}";
    in
    map qualify exclude;

  # One source's coverage policy; its JSON is hashed into every archive record.
  mkCoverage =
    label: exclusions:
    {
      noncanonical = map (e: e.path) (lib.filter (e: e.mayBeMissing) exclusions);
      chrome_extension_caches = label == "persist";
      borg_excludes = borgExcludePatterns "${borgSnapshotBindRoot}/${label}" (map (e: e.path) exclusions);
    }
    // lib.optionalAttrs (label != "persist") { producer_contract = "realm-borg-create-v2"; };

  # Exclusions, relative to the snapshot root. `mayBeMissing`: the coverage
  # check accepts the path's absence from an archive. docs/backups.md
  # ("Exclusions and why") gives the reason for each class.
  allowMissing = map (path: {
    inherit path;
    mayBeMissing = true;
  });
  refuseMissing = map (path: {
    inherit path;
    mayBeMissing = false;
  });
  chromeCacheRoot = "home/sinity/.config/chrome-ws";
  persistExclusions =
    refuseMissing [ "home/sinity/.local/share/Steam" ]
    # User and Borg caches.
    ++ allowMissing [
      "home/sinity/.cache/huggingface"
      "home/sinity/.cache/spotify"
      "root/.cache/borg"
      "home/sinity/.cache"
      # Package registries and virtualenvs, fetched again on demand.
      "home/sinity/.cargo/registry"
      "home/sinity/.cargo/git"
      "home/sinity/.npm/_cacache"
      "home/sinity/.hermes/hermes-agent/venv"
      "home/sinity/.hermes/hermes-agent/.venv"
      "home/sinity/.local/share/uv"
      # Agent CLI installs, reinstalled by the bootstrap.
      "home/sinity/.local/state/claude-code/npm"
      "home/sinity/.local/state/claude-code/npm-recovery"
      "home/sinity/.npm/_npx"
      "home/sinity/.local/share/nvim/mason"
      "home/sinity/.local/share/hyprland/logs"
      "var/lib/systemd/coredump"
    ]
    # Backed up by Sinex's own service tooling.
    ++ refuseMissing [ "var/lib/sinex" ]
    # Launch documents of queued jobs; results and logs stay covered.
    ++ allowMissing [ "home/sinity/.local/state/agentctl/inputs" ]
    # Chrome's regenerable caches.
    ++ allowMissing (
      map (path: "${chromeCacheRoot}/${path}") [
        "Default/Shared Dictionary/cache"
        "System Profile/Shared Dictionary/cache"
        "Default/AutofillAiModelCache"
        "Default/DawnGraphiteCache"
        "Default/DawnWebGPUCache"
        "Default/GPUCache"
        "Default/optimization_guide_hint_cache_store"
        "GPUPersistentCache"
        "GrShaderCache"
        "GraphiteDawnCache"
        "ShaderCache"
        "component_crx_cache"
        "extensions_crx_cache"
      ]
    )
    # Excused by `chrome_extension_caches` only under a Chrome extension ID.
    ++ refuseMissing (
      map (path: "${chromeCacheRoot}/Default/Storage/ext/*/def/${path}") [
        "DawnGraphiteCache"
        "DawnWebGPUCache"
        "GPUCache"
        "Shared Dictionary/cache"
      ]
    );

  realmExclusions = allowMissing (
    [
      # Steam's games, not its userdata beside them.
      "library/game/steam/steamapps"
      # Downloaded model weights; authored control vectors stay covered.
      "library/model/ollama"
      "library/model/gguf"
      "library/model/sherpa"
      "library/model/photoprism"
      "library/model/sd-checkpoints"
      "library/model/tts"
      # Earlier locations older snapshots hold, and the regenerable cache root.
      "library/games/steam/steamapps"
      "library/models"
      "state/cache"
      # Container image layers, fetched again on demand. Codex releases live
      # on the development volume; codex-state's coverage excludes them.
      "state/containers"
      # The filesystem index can be rebuilt. Its authored inputs stay covered.
      "state/fs-index/generations"
      # Scratch, agent checkouts, pytest caches and trash; inbox/ stays covered.
      "tmp"
      "worktrees"
      ".pytest_cache"
      "project/.pytest_cache"
      ".Trash-1000"
      # Build and environment trees that hold only rebuildable content.
      "project/polylogue/repo/target"
      "project/polylogue-sinex-common/repo/target"
      "project/sinex/repo/target"
      "project/sinnix/repo/.venv"
      "project/sinity-lynchpin/repo/.venv"
      "project/yt-polisher/repo/.venv"
    ]
    # Polylogue rebuilds these index files from the stored archive and segments.
    ++ lib.optionals (lib.hasPrefix "${realmRoot}/" polylogueArchiveRoot) (
      map (name: lib.removePrefix "${realmRoot}/" "${polylogueArchiveRoot}/${name}") [
        "index"
        "scratch"
        "index.db"
        "index.db-wal"
        "index.db-shm"
        "index-rebuild"
      ]
    )
    # Stash's caches and media, the ComfyUI venv and downloaded embedding weights.
    ++ [
      "state/stashbox/analysis-cache"
      "state/stashbox/generated"
      "state/stashbox/gpu-venv"
      "state/comfyui/venv"
      "library/model/embedding"
      # Steam's runtimes and client package, downloaded again by the client.
      "library/game/steam/ubuntu12_32"
      "library/game/steam/ubuntu12_64"
      "library/game/steam/steamrt32"
      "library/game/steam/steamrt64"
      "library/game/steam/package"
    ]
    ++ map (path: "health/genome/${path}") genomeExclusionPaths
  );

  # Public reference data, downloaded tools and dependency environments. The
  # rest of the genome's cache/ was computed from the own reads and is covered.
  genomeExclusionPaths = [
    "cache/reference"
    "cache/pgs_catalog"
    "cache/tools"
    "cache/pylibs"
    "cache/snpeff"
    "cache/gwas_sumstats"
    "polygenic_risk_scores/catalogs/pgs_catalog"
    ".direnv"
  ];
  genomeExclusions = allowMissing genomeExclusionPaths;

  codexStateExclusions = allowMissing [
    "home/packages"
    "home/tmp"
    "home/ipc"
  ];
  developmentProjectExclusions = allowMissing (
    lib.concatMap
      (
        project:
        map (name: "${project}/repo/${name}") [
          "target"
          ".venv"
          ".direnv"
        ]
      )
      [
        "polylogue"
        "polylogue-sinex-common"
        "sinex"
        "sinnix"
      ]
  );

  # The custody inventory: each dataset that holds bytes nothing else can
  # recreate, the copies of it kept off its own subvolume, and the checks
  # that restored from those copies. `sinnix-backup custody` reports from
  # it, the health sweep watches every copy and check it names, and the
  # snapshot sources' Borg exclusions come from its `exclusions`. A copy
  # counts while its receipt is younger than its budget, a check while its
  # record says that a restore succeeded within it; `record` names how that
  # check says so (custody.py).
  # docs/backups.md ("Custody") explains the verdicts.
  receipt = name: path: maxAgeSeconds: {
    inherit name path;
    max_age_seconds = maxAgeSeconds;
  };
  restoreCheck =
    record: name: path: maxAgeSeconds:
    receipt name path maxAgeSeconds // { inherit record; };
  weekly = 8 * 86400;
  monthly = 35 * 86400;
  # `memberRoot`: the directory the archive's member paths are relative to,
  # the snapshot root for a drained source and / for a direct archive.
  borgCopy =
    label: kind: maxAgeSeconds: memberRoot:
    receipt "borg ${label}" "${borgDrainStateRoot}/${label}.${kind}" maxAgeSeconds
    // {
      repository = repositoryOf.${label};
      member_root = memberRoot;
    };
  repositoryOf = {
    persist-hourly = "persist";
    live-small = "live-small";
    sinex-blobs = "sinex-blobs";
    polylogue-state = "polylogue-state";
  }
  // lib.genAttrs (
    [
      "realm"
      "persist"
      "polylogue-archive"
      "genome"
    ]
    ++ extraLabels
  ) (label: if label == "persist" then "persist" else "realm");
  custodyDirectory = "${borgDrainStateRoot}/custody";
  sampleCheck =
    name:
    restoreCheck "sample" "sampled file restore" "${custodyDirectory}/${name}.sample-restore.json"
      weekly;
  mkDataset =
    {
      root,
      copies,
      checks ? [ ],
      exclusions ? [ ],
    }:
    name: {
      inherit root copies exclusions;
      restore_checks = checks ++ lib.optional (lib.any (c: c ? repository) copies) (sampleCheck name);
    };
  custodyDatasets = {
    realm = {
      root = realmRoot;
      copies = [ (borgCopy "realm" "latest-archived" borgDailyMaxAgeSec realmRoot) ];
      checks = [
        (restoreCheck "audit" "independent coverage audit" backupConfig.jobs.audit.record weekly)
      ];
      exclusions = realmExclusions;
    };
    persist = {
      root = "/persist";
      copies = [
        (borgCopy "persist" "latest-archived" borgDailyMaxAgeSec "/persist")
        (borgCopy "persist-hourly" "last-success" borgHourlyMaxAgeSec "/persist")
      ];
      exclusions = persistExclusions;
    };
    polylogue-state = {
      root = polylogueStateRoot;
      copies = [ (borgCopy "polylogue-state" "last-success" borgDailyMaxAgeSec "/") ];
    };
  }
  // lib.optionalAttrs (polylogueArchive != null) {
    polylogue-archive = {
      root = "${polylogueArchive.volume}/${polylogueArchive.subvolume}";
      copies =
        lib.optional config.sinnix.backup.restic.enable (
          receipt "restic polylogue" "${config.sinnix.backup.restic.root}/polylogue-backup.json"
            borgDailyMaxAgeSec
        )
        ++ [
          (borgCopy "polylogue-archive" "latest-archived" borgDailyMaxAgeSec
            "${polylogueArchive.volume}/${polylogueArchive.subvolume}"
          )
        ];
      checks = lib.optional config.sinnix.backup.restic.enable (
        restoreCheck "restic" "restic polylogue restore check"
          "${config.sinnix.backup.restic.root}/polylogue-restore-check.json"
          monthly
      );
    };
  }
  // lib.optionalAttrs (sinexEnabled && config.sinnix.backup.restic.enable && sinexState != null) {
    sinex = {
      root = "${sinexState.volume}/${sinexState.subvolume}";
      copies = [
        (receipt "restic sinex" "${config.services.sinex.backup.artifactDir}/latest-complete.json"
          borgDailyMaxAgeSec
        )
      ];
      checks = [
        (restoreCheck "restic" "restic sinex restore check"
          "${config.services.sinex.backup.artifactDir}/latest-restore-check.json"
          monthly
        )
      ];
    };
  }
  // lib.optionalAttrs (sinexStorePaths != [ ]) {
    sinex-retained = {
      root = "/";
      copies = [ (borgCopy "sinex-blobs" "last-success" borgDailyMaxAgeSec "/") ];
    };
  }
  // lib.optionalAttrs (backupCfg.genomeRoot != null) {
    genome = {
      root = toString backupCfg.genomeRoot;
      copies = [
        (borgCopy "genome" "latest-archived" borgDailyMaxAgeSec (toString backupCfg.genomeRoot))
      ];
      exclusions = genomeExclusions;
    };
  }
  // lib.mapAttrs (label: path: {
    root = path;
    copies = [
      (borgCopy label "latest-archived" borgDailyMaxAgeSec path)
    ]
    # The hourly live-small series reads the task stores in place.
    ++ lib.optional (label == "beads-state") (
      borgCopy "live-small" "last-success" borgHourlyMaxAgeSec "/"
    );
    checks = lib.optional (label == beadsSource) (
      restoreCheck "beads" "Beads restore check" beadsCheckLog 1814400
    );
    exclusions =
      if label == "recovery" then
        allowMissing recovery.localOnly
      else if label == "codex-state" then
        codexStateExclusions
      else if label == "development-projects" then
        developmentProjectExclusions
      else
        [ ];
  }) extraSources;
  custody = lib.mapAttrs (name: dataset: mkDataset dataset name) custodyDatasets;
  # What backup.json carries: exclusions are already in each source's coverage.
  custodyConfig = lib.mapAttrs (_: dataset: removeAttrs dataset [ "exclusions" ]) custody;
  # The sampled-restore receipts; every other copy and check receipt the
  # inventory names already has its own lane (sinnix.runtime.units below,
  # backup-restic.nix, Sinex's bridge).
  custodyCaptures = lib.concatLists (
    lib.mapAttrsToList (
      name: dataset:
      map (check: {
        name = "custody-${name}-sampled-restore";
        inherit (check) path;
        eventDriven = true;
        staleAfterSeconds = check.max_age_seconds;
      }) (lib.filter (check: check.name == "sampled file restore") dataset.restore_checks)
    ) custody
  );

  realmExcludes = map (e: e.path) realmExclusions;
  persistCoverage = mkCoverage "persist" custody.persist.exclusions;
  realmCoverage =
    mkCoverage "realm" custody.realm.exclusions
    //
      lib.optionalAttrs
        (
          sinexEnabled
          && config.sinnix.backup.restic.enable
          && sinexState != null
          && lib.hasPrefix "${realmRoot}/" config.sinnix.paths.activityRoot
        )
        {
          sinex_custody = {
            directory = config.services.sinex.backup.artifactDir;
            roots = [ (lib.removePrefix "${realmRoot}/" config.sinnix.paths.activityRoot) ];
            max_age_seconds = weekly;
          };
        };
  genomeCoverage = mkCoverage "genome" genomeExclusions;
  realmExcludeMatchesProtectedPath = import ./lib/backup/protected-paths.nix {
    inherit lib;
    paths = protectedRealmArchivePaths;
  };

  # A disabled producer module contributes no unit to the nightly sequence.
  configuredUnits = lib.filter (
    name: builtins.hasAttr name config.systemd.services && config.systemd.services.${name}.enable
  );
  dumpUnits = configuredUnits (
    lib.optional config.sinnix.services.machine-telemetry.enable "machine-telemetry-sqlite-backup"
    ++ lib.optional config.sinnix.services.polylogue.enable "polylogue-sqlite-backup"
  );
  # Direct-path archives run before the drains, so a backlog cannot delay them.
  archiveUnits = configuredUnits (
    lib.optional config.sinnix.services.polylogue.enable "borgbackup-job-polylogue-state"
    ++ [
      "borgbackup-job-sinex-blobs"
      "borgbackup-job-realm"
      "borgbackup-job-polylogue-archive"
      "borgbackup-job-genome"
      "borgbackup-job-persist"
    ]
  );
  finalUnits = configuredUnits [
    "borgbackup-maintenance"
    "borgbackup-coverage-audit-realm"
    "borgbackup-local-dumps"
  ];
  acquisitionPolicy = builtins.hashString "sha256" (
    builtins.toJSON {
      dumps = map (
        name:
        let
          service = config.systemd.services.${name};
        in
        if service.script != "" then service.script else service.serviceConfig.ExecStart
      ) dumpUnits;
      snapshots = config.environment.etc."btrbk/btrbk.conf".text;
    }
  );

  # Archive name patterns (space-separated) of one repository's series.
  keep = repository: active: retired: {
    inherit repository;
    active = lib.splitString " " active;
    retired = if retired == "" then [ ] else lib.splitString " " retired;
  };
  checkFor = repository: seconds: { inherit repository seconds; };
  # A unit's daily marker and the policy hash that keeps it fresh.
  dailyMarker = name: policy: [
    "${borgDrainStateRoot}/${name}.last-success"
    coordinatorPolicies.${policy}
  ];
  repository = _: url: {
    inherit url;
    path = lib.removePrefix "file://" url;
  };

  # The policy every `sinnix-backup` command reads from /etc/sinnix/backup.json.
  backupConfig = {
    state_directory = borgDrainStateRoot;
    # Archives, checks and manual Borg commands share this lock.
    lock_path = "/run/lock/sinnix-borg.lock";
    cache_directory = borgCacheDir;
    # The hourly jobs' cache is on the repository disk, idle between runs.
    hourly_cache_directory = "${borgRepoRoot}/borg-hourly-cache";
    passphrase_path = config.sinnix.secrets.paths."borg-passphrase";
    scratch_directory = scratchRoot;
    lock_wait_seconds = 60;
    repositories = lib.mapAttrs repository repositoryUrls;
    acquisitions = lib.mapAttrs (_: group: group.sources) acquisitionGroups;
    sources = {
      persist = {
        repository = "persist";
        snapshot_directory = "/persist/.btrfs/snapshot";
        name_glob = "persist.*";
        bind_path = "${borgSnapshotBindRoot}/persist";
        archive_prefix = "persist";
        replacement_suffix = "-coverage-v2";
        coverage = persistCoverage;
        create_check = false;
        files_cache_suffix = null;
        local_snapshots = localSnapshots;
      };
      realm = {
        repository = "realm";
        snapshot_directory = "${realmRoot}/.btrfs/snapshot";
        name_glob = "realm.*";
        bind_path = "${borgSnapshotBindRoot}/realm";
        archive_prefix = "realm";
        replacement_suffix = "-coverage-v3";
        coverage = realmCoverage;
        create_check = true;
        files_cache_suffix = null;
        local_snapshots = localSnapshots;
      };
    }
    // lib.optionalAttrs (polylogueArchive != null) {
      polylogue-archive = {
        repository = "realm";
        snapshot_directory = polylogueArchiveSnapshots;
        name_glob = "polylogue-archive.*";
        bind_path = "${borgSnapshotBindRoot}/polylogue-archive";
        archive_prefix = "polylogue-archive";
        replacement_suffix = "";
        coverage = mkCoverage "polylogue-archive" [ ];
        create_check = true;
        files_cache_suffix = "polylogue-archive";
        local_snapshots = localSnapshots;
      };
    }
    # Local recovery points only: no Borg series reads them. PostgreSQL
    # rewrites many pages, so each cut pins gigabytes; the restic pair is the
    # backup, and two cuts are enough to step back from a recent mistake.
    // lib.optionalAttrs (sinexState != null) {
      sinex = {
        repository = null;
        snapshot_directory = sinexStateSnapshots;
        name_glob = "sinex.*";
        bind_path = null;
        archive_prefix = "sinex";
        replacement_suffix = "";
        coverage = null;
        create_check = false;
        files_cache_suffix = null;
        local_snapshots = 2;
      };
    }
    // lib.mapAttrs (label: _path: {
      repository = "realm";
      snapshot_directory = "${sourceVolume label}/.btrfs/${label}";
      name_glob = "${label}.*";
      bind_path = "${borgSnapshotBindRoot}/${label}";
      archive_prefix = label;
      replacement_suffix = "";
      coverage = mkCoverage label custody.${label}.exclusions;
      create_check = true;
      files_cache_suffix = label;
      local_snapshots = localSnapshots;
    }) extraSources
    // lib.optionalAttrs (backupCfg.genomeRoot != null) {
      genome = {
        repository = "realm";
        snapshot_directory = genomeSnapshots;
        name_glob = "genome.*";
        bind_path = "${borgSnapshotBindRoot}/genome";
        archive_prefix = "genome";
        replacement_suffix = "";
        coverage = genomeCoverage;
        create_check = true;
        # A separate files cache, so realm backlogs cannot age genome entries out.
        files_cache_suffix = "genome";
        local_snapshots = null;
      };
    };
    nightly = {
      dump_units = map (name: "${name}.service") dumpUnits;
      archive_units = map (name: "${name}.service") archiveUnits;
      final_units = map (name: "${name}.service") finalUnits;
      snapshot_units = map (name: "${name}.service") snapshotUnits;
      drain_sources = [
        "realm"
        "persist"
      ]
      ++ extraLabels
      ++ lib.optional (polylogueArchive != null) "polylogue-archive"
      ++ lib.optional (backupCfg.genomeRoot != null) "genome";
      verify_unit = "borgbackup-verify.service";
      acquisition_policy = acquisitionPolicy;
      daily_markers = {
        "borgbackup-job-polylogue-state.service" = dailyMarker "polylogue-state" "polylogue";
        "borgbackup-job-sinex-blobs.service" = dailyMarker "sinex-blobs" "sinex";
        "borgbackup-local-dumps.service" = dailyMarker "local-dumps" "localDumps";
      };
    };
    custody = {
      directory = custodyDirectory;
      datasets = custodyConfig;
    };
    jobs = {
      freshness_seconds = borgDailyMaxAgeSec;
      sinex_store_paths = sinexStorePaths;
      polylogue = {
        user = username;
        state_root = polylogueStateRoot;
        dump_root = "${realmRoot}/state/db-dumps/polylogue";
        database_names = polylogueDbNames;
        state_excludes = polylogueDbExcludes ++ [ ".salvage-internals-20261008" ];
        hook_cut_directory = "${realmRoot}/state/cache/polylogue-backup-hooks";
      };
      hourly = {
        user = username;
        persist_source = "/persist";
        persist_cut = "/persist/.btrfs/borg-hourly-cut";
        polylogue_databases = lib.genAttrs polylogueHourlyDatabases (
          name: "${polylogueArchiveRoot}/archive/${name}.db"
        );
        tasks_root = taskStateRoot;
        tasks_excludes = [ "**/dolt-server.log" ];
        # Producer spools: frames sinexd has not yet acknowledged.
        sinex_spools = lib.optionals sinexEnabled [
          "${config.services.sinex.stateDir}/spool"
          "${config.services.sinex.session.stateDir}/spool"
        ];
      };
      local_dumps_root = "${realmRoot}/state/db-dumps";
      # A nested subvolume is an empty stub in its parent's snapshot, so the
      # Realm cut and its archive silently omit it. After each cut the realm
      # group lists the live nested subvolumes and fails on any that is
      # neither regenerable (the coverage's noncanonical roots) nor declared
      # here with the native source that covers it.
      nested_boundaries.realm = {
        root = realmRoot;
        regenerable = realmCoverage.noncanonical;
        covered = {
          ".btrfs" = "the Realm root's own snapshots";
          "backup/restic" = "restic repositories: a backup destination, not a source";
          "state/machine-telemetry" =
            "the telemetry daily dump and weekly seal (modules/services/machine-telemetry.nix)";
          "state/machine-telemetry-backup-snapshots" = "transient cuts the telemetry dump deletes";
          # Listed whatever the archive's home is: the subvolume outlives a move
          # to another volume until the old home is deleted.
          "state/polylogue" = "Polylogue's archive has its own cuts and restic repositories";
          "state/.labd" = "labd's cuts for the way back, replaced at every switch";
        }
        // lib.optionalAttrs (recovery != null) {
          ${recovery.subvolume} =
            "dedicated recovery snapshots and Borg series, except the declared local-only paths";
        }
        // lib.optionalAttrs (lib.hasPrefix "${realmRoot}/" polylogueStateRoot) {
          ${lib.removePrefix "${realmRoot}/" polylogueStateRoot} =
            "retained Polylogue predecessor state: polylogue-sqlite-backup dumps and borgbackup-job-polylogue-state";
        };
      };
      genome = lib.optionalAttrs (backupCfg.genomeRoot != null) {
        source = toString backupCfg.genomeRoot;
        acquisition_inventory = genomeAcquisitionInventory;
        max_observation_age_seconds = borgAcquisitionObservationMaxAgeSec;
        producer_unit = "btrbk-genome.service";
      };
      audit = {
        record = "${borgDrainStateRoot}/realm.independent-coverage-audit.json";
        attempt = "${borgDrainStateRoot}/realm.independent-coverage-audit-attempt.json";
        max_age_seconds = 604800;
        status_max_age_seconds = 691200;
        sample_bytes = 1073741824;
        sample_files = 128;
        scratch_directory = "${borgCacheDir}/coverage-scratch";
      };
      beads = {
        source = beadsSource;
        discover_root = if beadsSource == "realm" then "state/tasks" else "";
        stores = map (store: {
          inherit (store) path database;
          project_uuid = store.projectUuid;
        }) beadsArchivePaths;
        log = beadsCheckLog;
        # Unit ordering cannot serialize manual Borg commands, so the check waits.
        lock_wait_seconds = 3 * 60 * 60;
        restore_parent = "${realmRoot}/tmp";
      };
      maintenance = {
        marker = "${borgDrainStateRoot}/maintenance.last-success";
        compact_marker = "${borgDrainStateRoot}/compact.last-success";
        retention_directory = "${borgDrainStateRoot}/retention";
        # Active series keep recent, daily, weekly and monthly points; retired ones expire.
        repositories = [
          (keep "persist" "persist-* hourly-persist-*" "sinnix-prime-persist-*")
          (keep "realm"
            (
              "realm-* polylogue-archive-*"
              + lib.optionalString (backupCfg.genomeRoot != null) " genome-genome.*"
              + lib.concatMapStrings (label: " ${label}-*") extraLabels
            )
            (
              "sinnix-prime-realm-* machine-telemetry-dumps-*"
              # Without a separate genome volume the Realm series holds the genome.
              + lib.optionalString (backupCfg.genomeRoot == null) " genome-genome.*"
            )
          )
          (keep "sinex-blobs" "sinex-blobs-*" "")
          (keep "polylogue-state" "polylogue-state-*" "")
          (keep "live-small" (
            "live-small-* polylogue-archive-* "
            + lib.concatMapStringsSep " " (name: "polylogue-${name}-*") polylogueHourlyDatabases
          ) "")
        ];
      };
      integrity = {
        record = "${borgDrainStateRoot}/integrity-check.json";
        # Lynchpin reads this file by path; sinnix-borg-check appends to it too.
        log = "${config.sinnix.paths.machineRoot}/borg_drill.jsonl";
        # Three times the weekly cadence, so one late run is not stale.
        status_max_age_seconds = 1814400;
        # --max-duration makes each weekly pass resume where the last stopped.
        # Every declared repository is checked; one without a budget here
        # fails evaluation rather than silently leaving the weekly pass.
        repositories =
          let
            budgets = {
              # One hour total. Each repository resumes from its own cursor.
              persist = 600;
              realm = 1800;
              sinex-blobs = 600;
              polylogue-state = 240;
              live-small = 240;
              root-snapshots = 120;
            };
            first = [
              "persist"
              "realm"
              "sinex-blobs"
            ];
          in
          map (name: checkFor name budgets.${name}) (
            first ++ lib.subtractLists first (lib.attrNames repositoryUrls)
          );
        expected_jobs = [
          "persist"
          "realm"
          "sinex-blobs"
        ]
        ++ extraLabels
        ++ lib.optional (polylogueArchive != null) "polylogue-archive";
      };
    };
  };

  btrbkConfig = ''
    # === Global settings ===
    timestamp_format        long-iso
    snapshot_create          onchange
    incremental             yes
    preserve_day_of_week    monday
    snapshot_preserve_min   latest
    ssh_identity            /etc/ssh/ssh_host_ed25519_key
    transaction_log         /var/log/btrbk.log
    # Each group's unit passes its own --lockfile, so groups run independently.
    # A bare "realm" would also match every section on the volume /realm.

    # btrbk never deletes: `sinnix-backup take-snapshots` keeps the newest
    # local /realm and /persist snapshots by count, and the drains release
    # archived ones sooner; genome cuts go only after their checked archive.

    volume ${realmRoot}
      snapshot_dir   .btrfs/snapshot
      subvolume .
        group snapshots-realm
        snapshot_preserve_min   all

    volume /persist
      snapshot_dir   .btrfs/snapshot
      subvolume .
        group snapshots-persist
        snapshot_preserve_min   all


  ''
  + lib.optionalString (polylogueArchive != null) ''
    volume ${polylogueArchive.volume}
      snapshot_dir .btrfs/polylogue-archive
      subvolume ${polylogueArchive.subvolume}
        snapshot_name polylogue-archive
        group polylogue-archive snapshots-development
        snapshot_preserve_min all
  ''
  + lib.optionalString (sinexState != null) ''
    volume ${sinexState.volume}
      snapshot_dir .btrfs/sinex
      subvolume ${sinexState.subvolume}
        snapshot_name sinex
        group sinex snapshots-development
        snapshot_preserve_min all
  ''
  + lib.concatStrings (
    lib.mapAttrsToList (label: path: ''
      volume ${sourceVolume label}
        snapshot_dir .btrfs/${label}
        subvolume ${lib.removePrefix "${sourceVolume label}/" path}
          snapshot_name ${label}
          ${lib.optionalString (label == "recovery") "snapshot_create always"}
          group ${label} ${if label == "recovery" then "snapshots-realm" else "snapshots-development"}
          snapshot_preserve_min all
    '') extraSources
  )
  + lib.optionalString (backupCfg.genomeRoot != null) ''
    volume ${neoOuterRealm}
      snapshot_dir .btrfs/genome-snapshots
      subvolume ${lib.removePrefix "${neoOuterRealm}/" (toString backupCfg.genomeRoot)}
          snapshot_name genome
        group genome
        snapshot_preserve_min all
  '';

  backupUnit =
    name: surface:
    {
      unit = "${name}.service";
    }
    // surface;
  # A backup unit whose failure notifies and which the hub never restarts.
  watchedUnit = name: surface: backupUnit name ({ notifyOnFailure = true; } // surface);
  capture = name: path: staleAfterSeconds: {
    inherit name path staleAfterSeconds;
    eventDriven = true;
  };
  probe = command: timeoutSeconds: {
    livenessProbe = {
      command = "${scriptPkgs.sinnix-backup}/bin/sinnix-backup ${command}";
      inherit timeoutSeconds;
    };
  };
  markerCapture =
    label: capture "borg-${label}-archive" "${borgDrainStateRoot}/${label}.last-success";
  drainCapture =
    label: command:
    capture "borg-${label}-archive" "${borgDrainStateRoot}/${label}.latest-archived" null
    // probe command 15;
in
{
  options.sinnix.backup = {
    enable = (lib.mkEnableOption "workstation snapshot and archive backups") // {
      default = config.sinnix.machine.isDesktop;
    };
    archive.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Schedule the Borg archive units: the nightly drain coordinator (which
        starts the dumps and drains), the hourly jobs,
        capacity, verification and the Beads restore check. When false every
        unit stays defined and starts by hand, nothing starts Borg on its own,
        and archive freshness and destination capacity alerts are paused. btrbk snapshots and their
        deletion by count stay scheduled either way.
      '';
    };
    recovery = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.submodule {
          options = {
            subvolume = lib.mkOption { type = lib.types.str; };
            localOnly = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
            };
          };
        }
      );
      default = null;
      description = "A recovery subvolume relative to Realm, with paths relative to its root to retain only on local snapshots.";
    };
    polylogueStateRoot = lib.mkOption {
      type = lib.types.str;
      default = "${config.users.users.${username}.home}/.local/share/polylogue";
      description = "Retained Polylogue databases and inbox covered by the polylogue-state backup.";
    };
    polylogueArchive = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.submodule {
          options = {
            volume = lib.mkOption { type = lib.types.path; };
            subvolume = lib.mkOption { type = lib.types.str; };
          };
        }
      );
      default = null;
      description = "Btrfs volume and relative subvolume when the live Polylogue archive is outside the Realm snapshot.";
    };
    sinexState = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.submodule {
          options = {
            volume = lib.mkOption { type = lib.types.path; };
            subvolume = lib.mkOption { type = lib.types.str; };
          };
        }
      );
      default = null;
      description = ''
        Btrfs volume and relative subvolume of Sinex's current state (database
        cluster, daemon state and store), cut with the other btrbk sources as
        local, crash-consistent recovery points. Sinex's own restic backup is
        its archive.
      '';
    };
    genomeRoot = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional HDD-backed genome subvolume with its own snapshot and Borg coverage.";
    };
  };

  config = lib.mkIf backupCfg.enable (
    lib.mkMerge (
      [
        {
          sinnix.runtime.monitoredMounts = lib.optionals backupCfg.archive.enable [
            { path = config.sinnix.paths.outerRealm; }
          ];

          assertions = [
            {
              assertion = lib.all (
                path:
                lib.any (excluded: path == excluded || lib.hasPrefix "${excluded}/" path) realmCoverage.noncanonical
              ) (import ./lib/storage/scratch-roots.nix);
              message = "Realm scratch subvolumes must stay within named Borg-excluded roots.";
            }
            {
              assertion = lib.all (exclude: !realmExcludeMatchesProtectedPath exclude) realmExcludes;
              message = "The /realm Borg backup must not exclude a protected path: ${lib.concatStringsSep ", " protectedRealmArchivePaths}";
            }
            {
              assertion =
                backupCfg.genomeRoot == null || lib.hasPrefix "${neoOuterRealm}/" (toString backupCfg.genomeRoot);
              message = "The genome backup source must be a subvolume on neo-outer-realm.";
            }
            {
              assertion = lib.all (lib.hasPrefix "${developmentVolume}/") (lib.attrValues developmentSources);
              message = "Development backup sources must be subvolumes on the declared development volume.";
            }
          ];

          sinnix.runtime.units = {
            borgbackup-drain-coordinator = watchedUnit "borgbackup-drain-coordinator" { };
          }
          // lib.listToAttrs (
            lib.concatMap (
              group:
              let
                name = "btrbk-${group}";
                enabled = acquisitionGroups ? ${group};
              in
              [
                (lib.nameValuePair name (
                  lib.mkIf enabled (
                    watchedUnit name {
                      captures = lib.optional (name == "btrbk-genome") (
                        capture "genome-acquisition-inventory" genomeAcquisitionInventory
                          borgAcquisitionObservationMaxAgeSec
                      );
                    }
                  )
                ))
                (lib.nameValuePair "${name}-timer" (
                  lib.mkIf enabled {
                    unit = "${name}.timer";
                    notifyOnFailure = true;
                  }
                ))
              ]
            ) (lib.attrNames allAcquisitionGroups)
          )
          // {
            borgbackup-job-persist = watchedUnit "borgbackup-job-persist" {
              captures = [ (drainCapture "persist" "freshness persist") ];
            };
            borgbackup-job-persist-hourly = watchedUnit "borgbackup-job-persist-hourly" {
              captures = [ (markerCapture "persist-hourly" borgHourlyMaxAgeSec) ];
            };
            borgbackup-job-live-small = watchedUnit "borgbackup-job-live-small" {
              captures = [ (markerCapture "live-small" borgHourlyMaxAgeSec) ];
            };
            borgbackup-job-realm = watchedUnit "borgbackup-job-realm" {
              captures = map (label: drainCapture label "freshness ${label}") ([ "realm" ] ++ extraLabels);
            };
            borgbackup-job-polylogue-archive = lib.mkIf (polylogueArchive != null) (
              watchedUnit "borgbackup-job-polylogue-archive" {
                captures = [ (drainCapture "polylogue-archive" "freshness polylogue-archive") ];
              }
            );
            borgbackup-job-genome = lib.mkIf (backupCfg.genomeRoot != null) (
              watchedUnit "borgbackup-job-genome" {
                captures = [ (drainCapture "genome" "acquisition-freshness") ];
              }
            );
            # Declared only when units.nix builds the job.
            borgbackup-job-sinex-blobs = lib.mkIf (sinexStorePaths != [ ]) (
              watchedUnit "borgbackup-job-sinex-blobs" {
                captures = [ (markerCapture "sinex-blobs" borgDailyMaxAgeSec) ];
              }
            );
            polylogue-sqlite-backup = watchedUnit "polylogue-sqlite-backup" { };
            borgbackup-job-polylogue-state = watchedUnit "borgbackup-job-polylogue-state" {
              captures = [ (markerCapture "polylogue-state" borgDailyMaxAgeSec) ];
            };
            borgbackup-coverage-audit-realm = watchedUnit "borgbackup-coverage-audit-realm" {
              captures = [
                (
                  capture "borg-realm-independent-coverage-audit" backupConfig.jobs.audit.record 691200
                  // probe "audit-status" 10
                )
              ];
            };
            # The probe reads each repository's last successful check. The file's
            # own age says nothing: failed and skipped runs write to it as well.
            borgbackup-verify = watchedUnit "borgbackup-verify" {
              captures = archiveCaptures [
                (capture "borg-check" backupConfig.jobs.integrity.log null // probe "integrity-status" 10)
              ];
            };
            borgbackup-maintenance = watchedUnit "borgbackup-maintenance" {
              captures = archiveCaptures [
                (capture "backup-maintenance" backupConfig.jobs.maintenance.marker 172800)
              ];
            };
            borgbackup-local-dumps = watchedUnit "borgbackup-local-dumps" { };
            borgbackup-retention-plan = backupUnit "borgbackup-retention-plan" { };
            borgbackup-capacity = watchedUnit "borgbackup-capacity" {
              captures = archiveCaptures [
                (capture "backup-capacity" "${borgDrainStateRoot}/capacity.json" 86400)
              ];
            };
            sinnix-backup-custody-sample = watchedUnit "sinnix-backup-custody-sample" {
              captures = custodyCaptures;
            };
            sinnix-borg-beads-check = backupUnit "sinnix-borg-beads-check" {
              captures = [ (capture "borg-beads-check" beadsCheckLog 1814400) ];
            };
          };

          environment.systemPackages = [
            pkgs.btrbk
            pkgs.borgbackup
          ];

          environment.etc."btrbk/btrbk.conf".text = btrbkConfig;
          environment.etc."sinnix/backup.json".text = builtins.toJSON backupConfig;
        }
      ]
      ++ import ./lib/backup/units.nix {
        inherit
          lib
          pkgs
          config
          scriptPkgs
          backupConfig
          borgRepoRoot
          genomeSnapshots
          polylogueArchive
          polylogueArchiveSnapshots
          sinexStateSnapshots
          dumpUnits
          archiveUnits
          finalUnits
          allAcquisitionGroups
          ;
        inherit (backupCfg) genomeRoot;
        inherit extraLabels developmentLabels developmentVolume;
        archiveEnable = backupCfg.archive.enable;
      }
    )
  );
}
