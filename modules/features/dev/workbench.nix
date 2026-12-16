{
  mkFeatureModule,
  pkgs,
  lib,
  ...
}@args:
mkFeatureModule {
  path = [
    "dev"
    "workbench"
  ];
  description = "General development CLI tooling";
  configFn =
    {
      user,
      pkgs,
      ...
    }:
    {
      home-manager.users.${user}.home.packages = with pkgs; [
        stow
        csvkit
        httpie
        websocat
        # CI workflow authoring, validation, and local reproduction.
        circleci-cli
        act
        actionlint
        yamllint
        hadolint
        # Pre-push security and dependency/image scanning.
        gitleaks
        trivy
        tokei
        ast-grep
        mprocs
        dtach
        weechat
        graphviz
        mermaid-cli
        android-tools
        # Screen mirror/control for the phone; works over adb-tcp, so it
        # reaches the device through the tailnet, not just USB.
        scrcpy
        evtest
        gcc
        gdb
        git-filter-repo
        gnumake
        google-cloud-sdk
        lm_sensors
        meld
        nvitop
        nix-fast-build
        nix-prefetch-git
        nix-tree
        powertop
        bash-language-server
        yaml-language-server
        pyright
        sysstat
        # Profilers on the host, not only in a project's devshell. perf
        # comes from the running kernel's package set so it matches it;
        # the host lowers perf_event_paranoid so it can see kernel frames.
        args.config.boot.kernelPackages.perf
        samply
        heaptrack
        inferno
        hyperfine
        sqlite-analyzer
        rr
        # Attribute block latency and writeback to kernel paths as well as
        # processes; per-process I/O omits Btrfs worker writes.
        bpftrace
        strace
        py-spy
        gallery-dl
        vulkan-validation-layers
        wayland-utils
        wayland-protocols
      ];
    };
} args
