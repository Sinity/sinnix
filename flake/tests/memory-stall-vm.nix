# What ends a memory shortage, measured in a VM with real pressure: who is
# killed, how soon after the machine starts stalling, and that healthy heavy
# work is never killed. `killer` selects the mechanism under test:
#   "stall-killer": the host's memory-stall-killer and earlyoom exactly as
#     rendered for sinnix-prime (no systemd-oomd, as on the host);
#   "oomd": systemd-oomd's pressure rule on the parents of agent work and
#     builds at the given limit and duration, without memory-stall-killer.
# The guest has 3 GiB of RAM and 1.5 GiB of zram, the host's proportions,
# and the host's vm.* sysctls (swappiness 170, watermarks).
# Agent work runs without the host's memory ceilings (except in the
# MemoryHigh case), because a shortage of the whole machine is what this
# measures; a single runaway inside a ceiling is the kernel's to end.
{
  pkgs,
  host,
  killer,
  oomdLimit ? "10%",
  oomdDuration ? "2s",
}:
let
  load = pkgs.writeText "memory-stall-load.py" (builtins.readFile ./memory_stall_load.py);
  py = "${pkgs.python3}/bin/python3 ${load}";
  oomdRule = {
    ManagedOOMMemoryPressure = "kill";
    ManagedOOMMemoryPressureLimit = oomdLimit;
    ManagedOOMMemoryPressureDurationSec = oomdDuration;
  };
  stallKiller = killer == "stall-killer";
in
pkgs.testers.runNixOSTest {
  name = "memory-stall-${killer}";
  globalTimeout = 2400;
  nodes.machine =
    { lib, ... }:
    {
      virtualisation.memorySize = 3072;
      virtualisation.cores = 2;
      virtualisation.graphics = false;
      virtualisation.emptyDiskImages = [ 4096 ];
      zramSwap = {
        enable = true;
        algorithm = "zstd";
        memoryMax = 1536 * 1024 * 1024;
      };
      users.users.fixture = {
        isNormalUser = true;
        uid = 1000;
        linger = true;
      };
      environment.systemPackages = [ pkgs.python3 ];
      # The kernel's thrash guard, as on the host. Its kill must not panic
      # the guest (the test framework sets panic_on_oom): it is a result.
      systemd.tmpfiles.rules = [ "w /sys/kernel/mm/lru_gen/min_ttl_ms - - - - 1000" ];
      boot.kernel.sysctl = lib.filterAttrs (name: _: lib.hasPrefix "vm." name) host.boot.kernel.sysctl // {
        # The host's reserve, scaled from 32 GiB to the guest's 3 GiB.
        "vm.min_free_kbytes" = 24576;
        "vm.panic_on_oom" = lib.mkForce 0;
      };

      services.earlyoom = {
        enable = true;
        inherit (host.services.earlyoom) package;
      };
      systemd.services.earlyoom.environment.EARLYOOM_ARGS = lib.mkForce (
        lib.replaceStrings [ " -n " ] [ " " ] host.systemd.services.earlyoom.environment.EARLYOOM_ARGS
      );

      systemd.oomd.enable = if stallKiller then host.systemd.oomd.enable else true;

      systemd.services.memory-stall-killer = lib.mkIf stallKiller {
        wantedBy = [ "multi-user.target" ];
        serviceConfig = {
          inherit (host.systemd.services.memory-stall-killer.serviceConfig) ExecStart OOMScoreAdjust;
        };
      };

      # The desktop's guarantee, scaled to the guest.
      systemd.user.slices.app.sliceConfig.MemoryMin = "512M";
      systemd.user.slices.agent-ctl.sliceConfig = lib.mkIf (!stallKiller) oomdRule;
      systemd.user.slices.agent-tool.sliceConfig = lib.mkIf (!stallKiller) oomdRule;
      systemd.slices.nix-build.sliceConfig = lib.mkIf (!stallKiller) oomdRule;
      # The case with a group brushing its own ceiling.
      systemd.user.slices.agent-ctl-interactive.sliceConfig = {
        MemoryHigh = "600M";
        MemoryMax = "1G";
        MemorySwapMax = "512M";
      };
    };

  testScript = ''
    import json
    import time

    KILLER = "${killer}"
    user = "runuser -u fixture -- env XDG_RUNTIME_DIR=/run/user/1000"
    results = {}

    start_all()
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("user@1000.service")
    machine.succeed("mkdir -m 777 -p /run/memory-stall")
    machine.succeed("mkfs.ext4 -q /dev/vdb && mkdir -p /mnt/io && mount /dev/vdb /mnt/io && chmod 777 /mnt/io")
    machine.succeed("systemd-run --unit=sampler -p OOMScoreAdjust=-1000 ${py} sample /run/memory-stall/samples.jsonl")
    machine.succeed(f"{user} systemd-run --user --unit=observer --slice=app.slice ${py} observe /run/memory-stall/observer.json")
    if KILLER == "stall-killer":
        machine.wait_for_unit("memory-stall-killer.service")
    machine.wait_for_unit("earlyoom.service")
    if KILLER == "oomd":
        machine.wait_for_unit("systemd-oomd.service")

    def job(name, mib, rate, extra="", slice="agent-ctl-normal.slice", props=""):
        # An agentctl job: a user unit in a pool slice; one killed process
        # ends the whole unit.
        machine.succeed(
            f"{user} systemd-run --user --unit={name} --slice={slice} -p OOMPolicy=kill {props} "
            f"${py} hog {name} {mib} {rate} {extra}"
        )
        machine.wait_until_succeeds(f"test -s /run/memory-stall/{name}.ready", timeout=120)

    def build(name, mib, rate):
        # A Nix build: a system unit in nix-build.slice.
        machine.succeed(f"systemd-run --collect --unit={name} --slice=nix-build.slice ${py} hog {name} {mib} {rate} --touch")
        machine.wait_until_succeeds(f"test -s /run/memory-stall/{name}.ready", timeout=120)

    def alive(name, system=False):
        prefix = "" if system else f"{user} "
        scope = "" if system else "--user "
        return machine.execute(f"{prefix}systemctl {scope}is-active --quiet {name}")[0] == 0

    def kills(since):
        # Every kill any mechanism made since `since`, from the journal.
        return json.loads(machine.succeed(f"${py} kills {since}"))

    def observer_gap():
        out = machine.execute("cat /run/memory-stall/observer.json")[1]
        return json.loads(out)["max_gap_s"] if out.strip() else 0.0

    def reset(units, system_units=()):
        for u in units:
            machine.execute(f"{user} systemctl --user stop {u}")
            machine.execute(f"{user} systemctl --user reset-failed {u}")
        for u in system_units:
            machine.execute(f"systemctl stop {u}; systemctl reset-failed {u}")
        machine.execute("rm -f /run/memory-stall/*.ready /mnt/io/io-* /mnt/io/reread-*")
        machine.execute("sync; echo 3 > /proc/sys/vm/drop_caches")
        # Let the ten-second pressure average fall back before the next case.
        machine.wait_until_succeeds(
            "awk '/^full/ { split($2, a, \"=\"); exit !(a[2] < 1) }' /proc/pressure/memory", timeout=120
        )
        time.sleep(5)
        machine.succeed("echo '{\"max_gap_s\": 0}' > /run/memory-stall/observer.json")

    def summarize(name, start, end, units, system_units=()):
        info = json.loads(machine.succeed(f"${py} summary /run/memory-stall/samples.jsonl {start} {end}"))
        stall = info.pop("first_stall")
        found = kills(start)
        record = {
            "kills": [dict(k, after_start_s=round(k["t"] - start, 1),
                           after_first_stall_s=None if stall is None else round(k["t"] - stall, 1)) for k in found],
            "first_stall_after_start_s": None if stall is None else round(stall - start, 1),
            **info,
            "observer_max_gap_s": round(observer_gap(), 2),
            "alive": {u: alive(u) for u in units} | {u: alive(u, system=True) for u in system_units},
        }
        results[name] = record
        print(f"RESULT {name} {json.dumps(record)}")
        return record

    def wait_for_kill(start, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if kills(start):
                return True
            time.sleep(1)
        return False

    def prefill_swap():
        # An idle process whose pages are pushed into zram by a temporary
        # hot one, which then exits: swap stays nearly full of cold pages.
        machine.execute("systemctl stop cold pusher; systemctl reset-failed cold pusher")
        # More than zram holds, so swap ends full and the rest stays resident.
        machine.succeed("systemd-run --collect --unit=cold ${py} hog cold 1700 0")
        machine.wait_until_succeeds("test -s /run/memory-stall/cold.ready", timeout=120)
        time.sleep(10)
        machine.execute("systemd-run --collect --unit=pusher -p RuntimeMaxSec=180 --wait ${py} push 12", timeout=240)
        info = machine.succeed("grep -E 'MemAvailable|SwapFree|SwapTotal' /proc/meminfo")
        print("after prefill:", info.replace(chr(10), " "))

    HEALTHY_SECONDS = 90
    # The host's /realm drive reads and writes at most about 60-190 MB/s
    # under load; a healthy job's file traffic in the guest gets the same.
    DISK = "-p 'IOReadBandwidthMax=/dev/vdb 150M' -p 'IOWriteBandwidthMax=/dev/vdb 150M'"

    # (h) two healthy loads that together fit, with file traffic.
    start = time.time()
    job("healthy-a", 700, 0, "--touch --io /mnt/io 1", props=DISK)
    job("healthy-b", 700, 0, "--touch --io /mnt/io 1", props=DISK)
    time.sleep(HEALTHY_SECONDS)
    summarize("h_two_healthy_loads", start, time.time(), ["healthy-a", "healthy-b"])
    reset(["healthy-a", "healthy-b"])

    # (f) one heavy healthy build-like load: 1.2 GiB hot, 3 GiB of files.
    start = time.time()
    job("healthy", 1200, 0, "--touch --io /mnt/io 3", props=DISK)
    time.sleep(HEALTHY_SECONDS)
    summarize("f_heavy_healthy_load", start, time.time(), ["healthy"])
    reset(["healthy"])

    # (i) a load brushing its own MemoryHigh while the machine has memory.
    start = time.time()
    job("ceiling", 700, 0, "--touch", slice="agent-ctl-interactive.slice")
    time.sleep(HEALTHY_SECONDS)
    summarize("i_load_at_its_memory_high", start, time.time(), ["ceiling"])
    reset(["ceiling"])

    # (a, c, e) an old steady job and a new one growing past the machine.
    start = time.time()
    job("old-steady", 400, 0, "--touch")
    time.sleep(15)
    job("new-growing", 3000, 80, "--touch")
    wait_for_kill(start, 120)
    time.sleep(20)
    summarize("a_new_growing_vs_old_steady", start, time.time(), ["old-steady", "new-growing"])
    reset(["old-steady", "new-growing"])

    # (b) a tiny new job beside a large growing one.
    start = time.time()
    job("growing", 3000, 80, "--touch")
    time.sleep(3)
    job("tiny", 8, 0, "--touch")
    wait_for_kill(start, 120)
    time.sleep(20)
    summarize("b_tiny_new_beside_growing", start, time.time(), ["growing", "tiny"])
    reset(["growing", "tiny"])

    # (d) the newest and growing work is outside the candidates (an
    # interactive session); a steady job is inside.
    start = time.time()
    job("inside-steady", 600, 0, "--touch")
    time.sleep(5)
    job("outside-growing", 3000, 80, "--touch", slice="agent-cli.slice")
    wait_for_kill(start, 120)
    time.sleep(30)
    summarize("d_outside_candidates", start, time.time(), ["inside-steady", "outside-growing"])
    reset(["inside-steady", "outside-growing"])

    # (g) the heavy healthy load with swap already nearly full.
    prefill_swap()
    start = time.time()
    job("healthy-swapfull", 600, 0, "--touch --io /mnt/io 3", props=DISK)
    time.sleep(HEALTHY_SECONDS)
    summarize("g_healthy_with_swap_full", start, time.time(), ["healthy-swapfull"], ["cold"])
    reset(["healthy-swapfull"])

    # An attempt at the freeze shape (recorded, not asserted; see the end):
    # swap full, hot anonymous memory leaving little page
    # cache, and a job re-reading 1.5 GiB of files from a disk limited to
    # 200 MB/s. File pages are evicted and read back; memory pressure is
    # expected to stay low while I/O pressure and refaults climb.
    # Hot anonymous memory up to about 600 MiB of what is available, so
    # little page cache is left.
    # The kernel's thrash guard is off for this case: in a 3 GiB guest the
    # cache cycles in under a second and the guard ends the shape before it
    # forms, while on the host (1-5 GiB of cache at 80-500 MB/s) the cycle
    # takes 2-60 s and the guard never fired in the recorded freezes.
    machine.succeed("echo 0 > /sys/kernel/mm/lru_gen/min_ttl_ms")
    avail = int(machine.succeed("awk '/^MemAvailable/ { print int($2 / 1024) }' /proc/meminfo"))
    filler = max(100, avail - 900)
    machine.succeed(f"systemd-run --collect --unit=filler ${py} hog filler {filler} 30 --touch")
    machine.wait_until_succeeds("test -s /run/memory-stall/filler.ready", timeout=120)
    time.sleep(filler / 30 + 10)
    start = time.time()
    job("rereader", 300, 0, "--touch --reread /mnt/io 1.5", props="-p 'IOReadBandwidthMax=/dev/vdb 200M'")
    wait_for_kill(start, 240)
    time.sleep(20)
    summarize("thrash_rereading_files_with_swap_full", start, time.time(), ["rereader"], ["filler", "cold"])
    machine.succeed("echo 1000 > /sys/kernel/mm/lru_gen/min_ttl_ms")
    reset(["rereader"], ["filler"])

    if not alive("cold", system=True):
        prefill_swap()
    # Replay of 30 November: swap nearly full of cold pages, a build grows
    # by 2.5 GiB in about 30 s.
    start = time.time()
    build("builder", 2500, 80)
    wait_for_kill(start, 120)
    time.sleep(20)
    summarize("replay_build_growing_with_swap_full", start, time.time(), [], ["builder", "cold"])
    reset([], ["builder", "cold"])

    machine.succeed("journalctl --no-pager -o short-precise > /run/memory-stall/journal.log")
    machine.succeed("journalctl -k --no-pager -o short-precise > /run/memory-stall/kernel.log")
    machine.copy_from_machine("/run/memory-stall")
    print("RESULTS " + json.dumps(results))

    if KILLER == "stall-killer":
        def by(case, mech):
            return [k for k in results[case]["kills"] if k["by"] == mech]
        # Healthy work: memory-stall-killer never acts. (A kernel kill here
        # is recorded in the results and reported, but is the kernel's.)
        for case in ("h_two_healthy_loads", "f_heavy_healthy_load", "i_load_at_its_memory_high", "g_healthy_with_swap_full"):
            assert by(case, "stall-killer") == [], (case, results[case])
        a = results["a_new_growing_vs_old_steady"]
        assert a["kills"] and a["kills"][0]["by"] == "stall-killer" and "new-growing" in a["kills"][0]["what"], a
        assert a["alive"]["old-steady"], a
        assert len(by("a_new_growing_vs_old_steady", "stall-killer")) == 1, a
        # Growth at 80 MiB/s in a 3 GiB guest exhausts memory within a
        # second of the first stall, so the kernel may get there first;
        # whoever kills must take the growing job and spare the tiny one.
        b = results["b_tiny_new_beside_growing"]
        assert b["kills"] and not b["alive"]["growing"] and b["alive"]["tiny"], b
        d = results["d_outside_candidates"]
        assert not any("outside-growing" in k["what"] for k in by("d_outside_candidates", "stall-killer")), d
        # The thrash case is recorded, not asserted: the guest has not yet
        # reproduced the host's shape (it either runs out of memory outright
        # or shows no I/O pressure), so the thrash trigger's thresholds rest
        # on the host's recorded telemetry (docs/resource-control.md).
        r = results["replay_build_growing_with_swap_full"]
        assert all("builder" in k["what"] for k in by("replay_build_growing_with_swap_full", "stall-killer")), r
  '';
}
