{ inputs, ... }:
{
  perSystem =
    { pkgs, lib, ... }:
    let
      host = inputs.self.nixosConfigurations.sinnix-prime.config;
      service = host.systemd.services.realm-scratch-subvolumes;
      unit =
        pkgs.writeText "realm-scratch-subvolumes.service"
          host.systemd.units."realm-scratch-subvolumes.service".text;
      purge = builtins.head (
        lib.splitString " " host.systemd.services.sinnix-scratch-purge.serviceConfig.ExecStart
      );
      vm = pkgs.vmTools.override {
        rootModules = [
          "virtio_pci"
          "virtio_mmio"
          "virtio_blk"
          "virtio_balloon"
          "virtio_rng"
          "ext4"
          "virtiofs"
          "crc32c"
          "btrfs"
          "loop"
        ];
      };
    in
    {
      checks.realm-scratch-subvolumes =
        # Successful upstream assertions may have messages that only evaluate
        # on failure (for example, the filesystem cycle description).
        assert
          !lib.any (
            entry:
            !entry.assertion
            && entry.message == "Realm scratch subvolumes must stay within named Borg-excluded roots."
          ) host.assertions;
        assert service.unitConfig.DefaultDependencies == false;
        assert service.unitConfig.RefuseManualStart;
        assert service.restartIfChanged == false;
        assert lib.all (path: lib.any (rule: lib.hasPrefix "v ${path} " rule) host.systemd.tmpfiles.rules) [
          "/realm/tmp"
          "/mnt/nvme-1tb/development/worktree"
          "/realm/state/cache"
        ];
        assert service.wantedBy == [ "local-fs.target" ];
        assert service.requires == [ "realm.mount" ];
        # The Codex home's volume is waited for, never required.
        assert service.wants == [ "mnt-nvme\\x2d1tb.mount" ];
        assert
          service.after == [
            "realm.mount"
            "mnt-nvme\\x2d1tb.mount"
          ];
        assert lib.hasInfix "/mnt/nvme-1tb/state/codex/home/packages" service.serviceConfig.ExecStart;
        assert lib.all (name: builtins.elem name service.before) [
          "local-fs.target"
          "systemd-tmpfiles-setup.service"
          "user@1000.service"
        ];
        assert lib.hasInfix "--boot-only" service.serviceConfig.ExecStart;
        assert lib.hasInfix "/realm/library/game/steam/steamapps/common" service.serviceConfig.ExecStart;
        assert
          !lib.hasInfix "/realm/library/game/steam/steamapps/compatdata" service.serviceConfig.ExecStart;
        vm.runInLinuxVM (
          pkgs.runCommand "realm-scratch-subvolumes-check"
            {
              nativeBuildInputs = [
                pkgs.python3
                pkgs.btrfs-progs
                pkgs.coreutils
                pkgs.diffutils
                pkgs.util-linux
                pkgs.e2fsprogs
              ];
              memSize = 768;
            }
            ''
              python3 ${./scratch-subvolumes.py} ${../../modules/lib/storage/scratch-subvolumes.py}
              old=/fixture/.previous-boot
              mkdir -m 0700 "$old"
              mkdir "$old/mounted" "$old/run"
              ln -s /fixture/scratch "$old/link"
              btrfs subvolume create "$old/run/cache"
              btrfs subvolume snapshot -r /fixture/scratch "$old/run/cache/archive"
              mount --bind /fixture/scratch "$old/mounted"
              if ${purge} /fixture; then exit 1; fi
              test -d "$old/run/cache/archive"
              umount "$old/mounted"
              ${purge} /fixture
              test ! -e "$old"
              test -f /fixture/scratch/.hidden
              ln -s /fixture/scratch "$old"
              if ${purge} /fixture; then exit 1; fi
              test -L "$old"
              mkdir -p "$out"
              cp ${unit} "$out/realm-scratch-subvolumes.service"
            ''
        );
    };
}
