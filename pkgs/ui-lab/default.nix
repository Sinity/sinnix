{ pkgs, skwir }:
let
  inherit (pkgs) lib;
  python = pkgs.python3.withPackages (p: [ p.pillow ]);
  tools = with pkgs; [
    bashInteractive
    coreutils
    findutils
    gnugrep
    gnused
    jq
    grim
    wtype
    wl-clipboard
    wlrctl
    sway-unwrapped
    dbus
    foot
    noctalia
    skwir
    (import ../skwir-decisions { inherit pkgs; })
    python
    procps
  ];
  fonts = pkgs.makeFontsConf {
    fontDirectories = with pkgs; [
      dejavu_fonts
      nerd-fonts.sauce-code-pro
      noto-fonts-color-emoji
    ];
  };
  pointer =
    pkgs.runCommand "lab-pointer"
      {
        nativeBuildInputs = with pkgs; [
          stdenv.cc
          pkg-config
          wayland-scanner
        ];
        buildInputs = [ pkgs.wayland ];
      }
      ''
        xml=${pkgs.wlr-protocols}/share/wlr-protocols/unstable/wlr-virtual-pointer-unstable-v1.xml
        wayland-scanner client-header "$xml" pointer.h
        wayland-scanner private-code "$xml" pointer.c
        $CC -I. ${./pointer.c} pointer.c $(pkg-config --cflags --libs wayland-client) -o "$out"
      '';
  config = pkgs.writeText "ui-config" (
    builtins.toJSON {
      path = lib.makeBinPath tools;
      inherit fonts pointer;
      drivers = "${pkgs.mesa}/lib/dri";
      bar = ../../dots/noctalia/plugins/sinnix-bar;
      settings = ../../dots/noctalia/config.toml;
      plugins = ../../dots/noctalia/plugins.toml;
      guest = ./guest.py;
      example = ./noctalia.py;
      env = "${pkgs.coreutils}/bin/env";
      shell = "${pkgs.bashInteractive}/bin/bash";
      bus = "${pkgs.dbus}/share/dbus-1/session.conf";
      data = lib.makeSearchPath "share" [
        pkgs.shared-mime-info
        pkgs.hicolor-icon-theme
      ];
    }
  );
  closure = pkgs.closureInfo { rootPaths = [ config ]; };
in
pkgs.writeShellScriptBin "sinnix-ui-run" ''
  exec ${pkgs.python3}/bin/python3 -I ${./run.py} ${pkgs.bubblewrap}/bin/bwrap ${closure}/store-paths ${config} "$@"
''
