# Polylogue's start check with real disks: with one missing, the daemon must
# not run, because it would start a new, empty archive below the mount point.
_: {
  perSystem =
    { lib, pkgs, ... }:
    let
      check = import ../../modules/lib/polylogue/storage-check.nix { inherit pkgs; };
      # Like the product: whatever home it is given, it makes an archive there.
      daemon = pkgs.writeShellScript "stand-in-daemon" ''
        mkdir -p /big/home/archive /big/home/index
        touch /big/home/started
        exec sleep infinity
      '';
    in
    {
      heavyChecks.polylogue-storage = pkgs.testers.runNixOSTest {
        name = "sinnix-polylogue-storage";
        nodes.machine = {
          virtualisation.memorySize = 768;
          virtualisation.emptyDiskImages = [
            256
            256
          ];
          environment.systemPackages = [ pkgs.btrfs-progs ];
          systemd.services.stand-in = {
            unitConfig.StartLimitIntervalSec = 0;
            unitConfig.ConditionPathExists = "!/var/lib/polylogue/start-held";
            wantedBy = [ "multi-user.target" ];
            path = [ pkgs.coreutils ];
            serviceConfig = {
              ExecStartPre = "${lib.getExe check} $HOME_DIR $INDEX_DIR /fast=\${FAST} /big=\${BIG}";
              ExecStart = daemon;
              EnvironmentFile = "/etc/stand-in.env";
              ExecStopPost = "${pkgs.bash}/bin/sh -c 'echo $SERVICE_RESULT >> /run/reported'";
              Restart = "always";
              RestartSec = "200ms";
            };
          };
        };
        testScript = ''
          machine.wait_for_unit("multi-user.target")
          machine.succeed("mkfs.btrfs -q /dev/vdb && mkfs.btrfs -q /dev/vdc && mkdir -p /fast /big && mount /dev/vdb /fast && mount /dev/vdc /big")
          uuids = [machine.succeed(f"findmnt -nr -o UUID {m}").strip() for m in ["/fast", "/big"]]

          def configure(index):
              lines = ["HOME_DIR=/big/home", f"INDEX_DIR={index}", f"FAST={uuids[0]}", f"BIG={uuids[1]}"]
              machine.succeed("rm -f /etc/stand-in.env", *[f"echo {line} >> /etc/stand-in.env" for line in lines])

          def refused(reason, count=8):
              """It keeps trying past systemd's usual limit, reports, and creates nothing."""
              machine.succeed("rm -f /run/reported && journalctl --rotate --vacuum-time=1s && systemctl start --no-block stand-in")
              machine.wait_until_succeeds(f"test $(wc -l < /run/reported) -ge {count}", timeout=60)
              assert reason in machine.succeed("journalctl -u stand-in -o cat"), reason
              machine.fail("grep -v exit-code /run/reported")
              machine.fail("test -e /big/home/started")

          def runs():
              machine.wait_until_succeeds("systemctl is-active stand-in && test -e /big/home/started", timeout=60)
              machine.succeed("systemctl stop stand-in && rm /big/home/started")

          machine.succeed(
              "mkdir -p /big/home/archive /big/home/scratch /big/home/index /fast/index",
              "echo '{}' > /big/home/archive/archive.json",
          )

          with subtest("everything in place"):
              configure("-")
              machine.succeed("systemctl start stand-in")
              runs()

          with subtest("a held start survives what an activation does"):
              machine.succeed("mkdir -p /var/lib/polylogue && touch /var/lib/polylogue/start-held")
              machine.succeed("systemctl daemon-reload", "systemctl start multi-user.target", "systemctl start stand-in")
              machine.fail("systemctl is-active stand-in")
              machine.fail("test -e /big/home/started")
              machine.succeed("rm /var/lib/polylogue/start-held", "systemctl start multi-user.target")
              runs()

          with subtest("the disk is missing and appears later"):
              machine.succeed("umount /big && chmod 0777 /big")
              refused("the disk for /big is not mounted there")
              machine.succeed("test -z \"$(ls -A /big)\"", "mount /dev/vdc /big")
              runs()

          with subtest("another disk is mounted there"):
              machine.succeed("umount /big && mount /dev/vdb /big")
              refused("the disk for /big is not mounted there")
              machine.succeed("systemctl stop stand-in", "umount /big", "mount /dev/vdc /big")

          with subtest("the archive is missing"):
              machine.succeed("mv /big/home/archive/archive.json /big/kept")
              refused("/big/home/archive/archive.json is missing")
              machine.succeed("mv /big/kept /big/home/archive/archive.json")
              runs()

          with subtest("the index on the other disk"):
              configure("/fast/index")
              refused("/big/home/index is not a link to /fast/index")
              machine.succeed("rmdir /big/home/index && ln -s /fast/index /big/home/index")
              runs()
              machine.succeed("umount /fast")
              refused("the disk for /fast is not mounted there")
              machine.succeed("test -z \"$(ls -A /fast)\"", "mount /dev/vdb /fast")
              runs()
        '';
      };
    };
}
