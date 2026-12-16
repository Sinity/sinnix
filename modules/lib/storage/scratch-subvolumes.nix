# Boot provisioning belongs to storage infrastructure, not a scheduled job.
{
  config,
  lib,
  pkgs,
  utils,
  ...
}:
let
  realm = config.sinnix.paths.realmRoot;
  relativePaths = import ./scratch-roots.nix;
  # Downloaded Codex app-server releases: the codex-state source's Borg
  # archive excludes them, and as a nested subvolume its cuts do too.
  paths = map (path: "${realm}/${path}") relativePaths ++ [
    "${config.sinnix.paths.codexStateRoot}/home/packages"
  ];
  mountUnit = path: "${utils.escapeSystemdPath path}.mount";
  # The declared mount holding each target, deepest first. Realm is required;
  # another volume is only waited for, so its absence leaves Realm's
  # migration running and its own targets are skipped as absent.
  btrfsMounts = lib.filter (fs: fs.fsType == "btrfs") (builtins.attrValues config.fileSystems);
  owningMount =
    path:
    let
      holders = lib.filter (
        fs: fs.mountPoint == path || lib.hasPrefix "${lib.removeSuffix "/" fs.mountPoint}/" path
      ) btrfsMounts;
    in
    lib.foldl' (
      best: fs:
      if best == null || lib.stringLength fs.mountPoint > lib.stringLength best then
        fs.mountPoint
      else
        best
    ) null holders;
  otherVolumes = lib.subtractLists [ realm ] (
    lib.unique (lib.filter (mount: mount != null) (map owningMount paths))
  );
  # Both mounts below the targets and binds sourced from them must wait.
  consumerMounts = lib.filter (
    fs:
    lib.any (
      path:
      fs.mountPoint == path
      || lib.hasPrefix "${path}/" fs.mountPoint
      || fs.device == path
      || lib.hasPrefix "${path}/" fs.device
    ) paths
  ) (builtins.attrValues config.fileSystems);
  migration = pkgs.writeShellApplication {
    name = "realm-scratch-subvolumes";
    runtimeInputs = [
      pkgs.btrfs-progs
      pkgs.coreutils
      pkgs.python3
      pkgs.systemd
    ];
    text = ''
      exec python3 ${./scratch-subvolumes.py} "$@"
    '';
  };
in
{
  systemd.services.realm-scratch-subvolumes =
    lib.mkIf ((config.fileSystems.${realm}.fsType or null) == "btrfs")
      {
        description = "Move regenerable scratch into snapshot-excluded subvolumes";
        wantedBy = [ "local-fs.target" ];
        requires = [ (mountUnit realm) ];
        wants = map mountUnit otherVolumes;
        after = [ (mountUnit realm) ] ++ map mountUnit otherVolumes;
        before = [
          "local-fs.target"
          "systemd-tmpfiles-setup.service"
          "user@${toString config.users.users.${config.sinnix.user.name}.uid}.service"
        ]
        ++ map (fs: mountUnit fs.mountPoint) consumerMounts;
        # Activation must not migrate live worktrees. Boot dependency starts are
        # permitted; manual starts and switch restarts are forbidden.
        restartIfChanged = false;
        unitConfig = {
          DefaultDependencies = false;
          RefuseManualStart = true;
        };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${migration}/bin/realm-scratch-subvolumes --boot-only ${lib.escapeShellArgs paths}";
          # Failure is journal-visible but never blocks boot or login.
          TimeoutStartSec = "infinity";
        };
      };
}
