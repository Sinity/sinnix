# Host-specific boot configuration for sinnix-prime
{
  pkgs,
  lib,
  config,
  ...
}:
{
  boot = {
    loader = {
      # Hold a key during boot or use systemctl reboot --boot-loader-menu=30
      # to choose an older generation.
      timeout = 1;
      systemd-boot = {
        enable = true;
        memtest86.enable = true;
        edk2-uefi-shell.enable = true;
        # Keep the boot menu readable and leave the deeper rollback window to
        # the Nix profile itself.
        configurationLimit = 10;
        extraInstallCommands = ''
          loader_conf="${config.boot.loader.efi.efiSysMountPoint}/loader/loader.conf"
          default_entry="$(${pkgs.gawk}/bin/awk '$1 == "default" { print $2; exit }' "$loader_conf")"

          if [[ -n "$default_entry" ]]; then
            ${config.systemd.package}/bin/bootctl set-default "$default_entry"
          fi

          for entry in "${config.boot.loader.efi.efiSysMountPoint}"/loader/entries/nixos-generation-*.conf; do
            [[ -e "$entry" ]] || continue

            version_line="$(${pkgs.gawk}/bin/awk '$1 == "version" { sub(/^version[ \t]+/, ""); print; exit }' "$entry")"
            generation="$(${pkgs.gawk}/bin/awk '$1 == "version" { print $3; exit }' "$entry")"
            kernel="$(printf '%s\n' "$version_line" | ${pkgs.gnused}/bin/sed -n 's/.*(Linux \([^)]*\)).*/\1/p')"
            built="$(printf '%s\n' "$version_line" | ${pkgs.gnused}/bin/sed -n 's/.*built on \([0-9:+ TZ-]*\).*/\1/p')"
            if [[ -z "$built" ]]; then
              built="$(${pkgs.coreutils}/bin/stat -c '%y' "$entry" | ${pkgs.coreutils}/bin/cut -d. -f1)"
            fi

            title="Sinnix gen $generation"
            [[ -n "$built" ]] && title="$title - $built"
            [[ -n "$kernel" ]] && title="$title - Linux $kernel"
            ${pkgs.gnused}/bin/sed -i "s|^title .*|title $title|" "$entry"
          done

        '';
      };
      efi.canTouchEfiVariables = true;
    };

    # 7.3 carries the btrfs fix for COW amplification under memory pressure
    # (upstream "btrfs: inhibit extent buffer writeback to prevent COW
    # amplification"); 6.18, the default, does not, and sustained reclaim
    # forced the root filesystem read-only on it (docs/resource-control.md).
    # Pinned by series so a nixpkgs update cannot move to an untested major;
    # return to pkgs.linuxPackages once the default series carries the fix
    # (grep btrfs_inhibit_eb_writeback /proc/kallsyms).
    kernelPackages = pkgs.linuxPackages_7_3;

    # Profiling as the operator (operator decision, 2026-12-16): perf, samply
    # and friends sample kernel as well as user frames of the user's own
    # processes (paranoid 1 allows kernel profiling but not raw tracepoints
    # or CPU-wide events for other users), and kernel addresses resolve to
    # symbols. bpftrace still needs root: it loads BPF programs, which
    # unprivileged_bpf_disabled keeps to privileged users.
    kernel.sysctl = {
      "kernel.perf_event_paranoid" = 1;
      "kernel.kptr_restrict" = 0;

      # Under heavy page-cache churn free memory fragments, and the
      # compositor's 32 KiB kernel allocations (order 3) then invoke the OOM
      # killer while gigabytes are still reclaimable: twice on 2026-12-22,
      # each time killing a build. A larger reserve and earlier background
      # reclaim keep contiguous blocks free, at a cost of a few hundred MiB.
      "vm.min_free_kbytes" = 262144;
      "vm.watermark_scale_factor" = 100;
    };

    initrd.availableKernelModules = [
      "xhci_pci"
      "ahci"
      "nvme"
      "usbhid"
      "usb_storage"
      "sd_mod"
    ];

    # i915 blacklisted for pure-NVIDIA modes to prevent KMS init conflicts.
    # igpu: i915 handles UHD 770 (no xe in play without nvidia).
    # dual: xe loads as nvidia's transitive dep and claims the iGPU PCI ID first;
    #       xe.force_probe=a780 (below) makes it actually bind. i915 not needed.
    # Controlled by sinnix.gpu.mode — do not edit manually.
    # nouveau auto-probes any NVIDIA device it finds; on igpu mode the RTX 3080
    # is still physically on the PCIe bus, and nouveau + GA102 Ampere (GSP path)
    # is unstable enough to hard-reset the system. Blacklist it explicitly.
    blacklistedKernelModules =
      lib.optionals (config.sinnix.gpu.mode == "nvidia" || config.sinnix.gpu.mode == "nvidia-open") [
        "i915"
      ]
      ++ lib.optionals (config.sinnix.gpu.mode == "igpu") [ "nouveau" ];
    kernelModules = [ "kvm-intel" ] ++ lib.optionals (config.sinnix.gpu.mode == "igpu") [ "i915" ];

    consoleLogLevel = 4;

    kernelParams = [
      "rw"
      "vt.global_cursor_default=0"
      "rd.systemd.show_status=true"
      "rd.udev.log-priority=info"
      "acpi_enforce_resources=lax"
      "vga=current"
      # Low-latency: allow preemption of almost all kernel code paths.
      # ~2-5% throughput cost on heavy compilation, negligible on 24-thread CPU.
      "preempt=full"
      # Prevent USB device autosuspend — eliminates wakeup latency on mouse/keyboard
      "usbcore.autosuspend=-1"
      # Crucial P3 /realm policy: keep the storage controller in active states
      # so Btrfs metadata writeback has predictable command latency.
      "nvme_core.default_ps_max_latency_us=0"
      # Keep PCIe link power management out of the /realm storage path.
      "pcie_aspm=off"
      # Keep boot diagnostics visible without debug-level systemd spam.
      "loglevel=4"
    ]
    ++ lib.optionals (config.sinnix.gpu.mode == "dual") [
      # xe loads as a transitive dep of nvidia and claims the iGPU PCI ID (0xa780)
      # before i915 can bind. force_probe opts the UHD 770 into xe's binding path.
      "xe.force_probe=a780"
    ];
  };

  systemd.services.sinnix-disable-nvme-aspm = {
    description = "Disable ASPM on the /realm NVMe PCIe link";
    wantedBy = [ "multi-user.target" ];
    before = [ "multi-user.target" ];
    after = [ "local-fs.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = lib.getExe (
        pkgs.writeShellApplication {
          name = "sinnix-disable-nvme-aspm";
          runtimeInputs = [ pkgs.pciutils ];
          text = ''
            disable_aspm() {
              dev="$1"
              value="$(setpci -s "$dev" CAP_EXP+0x10.w)"
              masked="$(printf '%04x' "$((0x$value & ~0x3))")"
              setpci -s "$dev" CAP_EXP+0x10.w="$masked"
            }

            disable_aspm 00:06.0
            disable_aspm 02:00.0
          '';
        }
      );
    };
  };

  hardware.enableRedistributableFirmware = true;
  hardware.cpu.intel.updateMicrocode = true;
}
