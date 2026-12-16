# Storage Infrastructure
#
# Filesystem tools, btrfs maintenance. Boot-only scratch migration is documented
# in docs/realm-scratch-subvolumes.md.
# Distinct from features/desktop/storage.nix (user helpers).
{
  pkgs,
  lib,
  config,
  utils,
  ...
}:
let
  username = config.sinnix.user.name;
  realmRoot = config.sinnix.paths.realmRoot;
  neo = config.sinnix.paths.neoOuterRealm;
  neoMount = "${utils.escapeSystemdPath neo}.mount";
  userCfg = lib.attrByPath [ "users" "users" username ] config { };
  primaryGroupName = userCfg.group or "users";
  trashUid = if (userCfg.uid or null) != null then toString userCfg.uid else "1000";
  userHome = userCfg.home or "/home/${username}";
  baseStoragePackages = with pkgs; [
    rclone
    fuse
    fuse3
    rsync
  ];
  storageMaintenancePackages = with pkgs; [
    btrfs-progs
    compsize
    parted
    ioping
    udisks2
    extundelete
    lvm2
    xfsprogs
    e2fsprogs
  ];
in
{
  imports = [ ./lib/storage/scratch-subvolumes.nix ];

  environment.systemPackages = lib.mkAfter (baseStoragePackages ++ storageMaintenancePackages);

  systemd.tmpfiles.rules = lib.mkAfter [
    "d ${realmRoot}/.Trash-${trashUid} 0700 ${username} ${primaryGroupName} -"
    # XDG trash needs a user-writable .Trash-<uid> at the volume top: the
    # mountpoint is root-owned, so the trasher cannot create one itself and
    # every trash attempt under /outer-realm fails without this.
    "d ${config.sinnix.paths.outerRealm}/.Trash-${trashUid} 0700 ${username} ${primaryGroupName} -"
  ];

  # Boot-time tmpfiles would wake the automounted disk. Provision its private
  # trash only after the actual filesystem mounts, never on the parent volume.
  systemd.services.neo-outer-realm-trash = lib.mkIf (builtins.hasAttr neo config.fileSystems) {
    description = "Provision the user trash on ${neo}";
    wantedBy = [ neoMount ];
    after = [ neoMount ];
    requisite = [ neoMount ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.coreutils}/bin/install -d -m 0700 -o ${username} -g ${primaryGroupName} ${neo}/.Trash-${trashUid}";
    };
  };

  system.activationScripts.fixRclonePermissions.text = ''
    if [ -f ${userHome}/.config/rclone/rclone.conf ]; then
      chown ${username}:${primaryGroupName} ${userHome}/.config/rclone ${userHome}/.config/rclone/rclone.conf 2>/dev/null || true
      chmod 600 ${userHome}/.config/rclone/rclone.conf 2>/dev/null || true
    fi
  '';
}
