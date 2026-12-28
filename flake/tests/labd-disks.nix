# labd on two filesystems: a snapshot cannot leave the filesystem of its
# source, so each part of a cut has to lie beside what it was taken from.
_: {
  perSystem =
    { pkgs, ... }:
    let
      declaration = pkgs.writeText "labd.json" (
        builtins.toJSON {
          user = "fixture";
          perf = toString pkgs.coreutils;
          nats = toString pkgs.coreutils;
          postgres = toString pkgs.coreutils;
          root = "/fast/state/.labd";
          roots = {
            "/fast" = "/fast/state/.labd";
            "/big" = "/big/state/.labd";
          };
          development = "/fast/development";
          polylogue = "/run/fixture-home";
          sinex = "/fast/state/sinex";
        }
      );
      script = ../../modules/lib/labd/labd.py;
      # The place of the live home differs between the cases.
      labd = pkgs.writeShellScriptBin "labd" ''
        ${pkgs.jq}/bin/jq --arg home "$(cat /etc/fixture-home)" '.polylogue = $home' ${declaration} > /run/labd.json
        exec ${pkgs.python3}/bin/python3 -I ${script} /run/labd.json "$@"
      '';
      # What rehearse-store starts, without needing two product packages.
      beside = pkgs.writeText "beside.py" ''
        import os, runpy, subprocess, sys
        source, *command = sys.argv[1:]
        sys.argv = ["${script}", "/run/labd.json"]
        lab = runpy.run_path("${script}")
        sys.exit(subprocess.call(lab["launch"](str(os.getpid()), "polylogue", os.getcwd(), command, source)))
      '';
    in
    {
      heavyChecks.labd-two-disks = pkgs.testers.runNixOSTest {
        name = "sinnix-labd-two-disks";
        nodes.machine = {
          virtualisation.memorySize = 1024;
          virtualisation.emptyDiskImages = [
            512
            512
          ];
          time.timeZone = "Europe/Warsaw";
          users.users.fixture.isNormalUser = true;
          environment.systemPackages = [
            labd
            pkgs.btrfs-progs
            pkgs.bubblewrap
            pkgs.python3
          ];
        };
        testScript = ''
          machine.wait_for_unit("multi-user.target")
          for disk, mount in [("vdb", "/fast"), ("vdc", "/big")]:
              machine.succeed(f"mkfs.btrfs -q /dev/{disk} && mkdir -p {mount} && mount /dev/{disk} {mount} && mkdir {mount}/state")
          machine.succeed(
              "mkdir -p /fast/development/work",
              "btrfs subvolume create /fast/state/sinex",
              "mkdir -p /fast/state/sinex/postgresql/{pg_tblspc,pg_wal,base,global} /fast/state/sinex/daemon/store",
          )

          def home(state, index=None):
              top = f"{state}/data/polylogue"
              machine.succeed(
                  f"btrfs subvolume create {state} && mkdir -p {top}",
                  f"btrfs subvolume create {top}/archive && btrfs subvolume create {top}/scratch",
                  f"echo archive-of-{state} > {top}/archive/inputs.db",
              )
              if index:
                  machine.succeed(f"btrfs subvolume create {index} && ln -s {index} {top}/index")
              else:
                  machine.succeed(f"mkdir {top}/index")
              machine.succeed(f"echo index-of-{state} > {top}/index/index.db", f"chown -R fixture:users {state} {index or state}")
              return top

          def live(state):
              machine.succeed(f"echo -n {state} > /etc/fixture-home")

          def parts(token):
              return machine.succeed(f"cd / && ls -d fast/state/.labd/{token}/* big/state/.labd/{token}/* 2>/dev/null || true").split()

          def snapshot():
              return machine.succeed("labd snapshot").strip()

          old = home("/fast/state/polylogue")
          whole = home("/big/state/polylogue")
          split = home("/big/state/split", index="/fast/state/split-index")

          with subtest("one disk: as before"):
              live("/fast/state/polylogue")
              first = snapshot()
              machine.succeed(f"labd commit {first}")
              assert parts(first) == [f"fast/state/.labd/{first}/{n}" for n in ["archive", "polylogue", "scratch", "sinex"]], parts(first)

          with subtest("home on the other disk: every part beside its source, index first"):
              live("/big/state/polylogue")
              second = snapshot()
              machine.succeed(f"labd commit {second}")
              expected = [f"fast/state/.labd/{second}/sinex"] + [f"big/state/.labd/{second}/{n}" for n in ["archive", "polylogue", "scratch"]]
              assert sorted(parts(second)) == sorted(expected), parts(second)
              ids = [
                  int(machine.succeed(f"btrfs subvolume show /big/state/.labd/{second}/{n} | sed -n 's/.*Subvolume ID:[^0-9]*//p'"))
                  for n in ["polylogue", "archive"]
              ]
              assert ids[0] < ids[1], ids
              assert parts(first) == [], "the displaced cut must go"

          with subtest("index on the fast disk, archive on the other"):
              live("/big/state/split")
              third = snapshot()
              machine.succeed(f"labd commit {third}")
              assert f"fast/state/.labd/{third}/index" in parts(third), parts(third)
              assert f"big/state/.labd/{third}/archive" in parts(third), parts(third)
              assert machine.succeed(f"cat /fast/state/.labd/{third}/index/index.db").strip() == "index-of-/big/state/split"
              assert parts(second) == [], "the displaced cut must go from both disks"
              machine.succeed(f"test $(readlink /fast/state/.labd/rollback) = {third}")

          probe = (
              "set -e; for f in index/index.db archive/inputs.db; do cat $1/data/polylogue/$f; echo lab >> $1/data/polylogue/$f; done; "
              "test -z \"$(ls -A $1/data/polylogue/scratch)\"; test ! -e /fast/state; test ! -e /big"
          )

          with subtest("a lab reads and writes copies, never the live index"):
              out = machine.succeed(
                  f"cd /fast/development/work && labd run $$ polylogue -- /run/current-system/sw/bin/sh -c '{probe}' sh /lab"
              )
              assert "index-of-/big/state/split" in out and "archive-of-/big/state/split" in out, out
              machine.fail(f"grep -r '^lab$' {split}/index/ {split}/archive")

          with subtest("old and new home on different disks, as rehearse-store needs"):
              live("/fast/state/polylogue")
              for new in ["/big/state/polylogue", "/big/state/split"]:
                  out = machine.succeed(
                      f"labd root && cd /fast/development/work && python3 ${beside} {new} "
                      f"/run/current-system/sw/bin/sh -c '{probe}' sh /lab/new"
                  )
                  assert f"index-of-{new}" in out and f"archive-of-{new}" in out, out
              machine.fail(f"grep -r '^lab$' {old} {whole} {split}/index/ {split}/archive")
              machine.succeed("test -z \"$(ls -d /fast/state/.labd/lab-* /big/state/.labd/lab-* 2>/dev/null)\"")

          with subtest("the index leaves an old cut, the archive stays"):
              machine.succeed("labd expire-index 24")
              assert f"fast/state/.labd/{third}/index" in parts(third)
              machine.succeed("labd expire-index 0")
              left = [p.rsplit("/", 1)[1] for p in parts(third)]
              assert sorted(left) == ["archive", "polylogue", "scratch", "sinex"], left

          with subtest("a missing disk: a clear refusal and nothing left behind"):
              live("/big/state/polylogue")
              machine.succeed("umount /big")
              machine.fail("labd snapshot")
              assert machine.succeed("ls -d /fast/state/.labd/cut-*").split() == [f"/fast/state/.labd/{third}"]
              machine.succeed("test -z \"$(ls -A /big)\"")
        '';
      };
    };
}
