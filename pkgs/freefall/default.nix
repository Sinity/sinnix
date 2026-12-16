{ lib, pkgs }:
pkgs.stdenv.mkDerivation rec {
  pname = "freefall";
  version = "0.7.0";

  src = pkgs.fetchurl {
    url = "https://github.com/colonelpanic8/freefall/releases/download/v${version}/freefall-v${version}-linux-x86_64.tar.gz";
    hash = "sha256-PbbhYjWTuQ2VYiFoq2xxgINEooL7o/QeNS+n9GTr21Q=";
  };

  nativeBuildInputs = with pkgs; [
    autoPatchelfHook
    makeWrapper
  ];
  buildInputs = with pkgs; [
    libgbm
    libxcb
    libxkbcommon
    pipewire
    libopus
    stdenv.cc.cc.lib
  ];

  installPhase = ''
    runHook preInstall
    install -Dm755 -t "$out/bin" freefall freefall-rtc freefall-wayland
    install -Dm644 freefall.svg "$out/share/icons/hicolor/scalable/apps/freefall.svg"
    install -Dm644 freefall.desktop "$out/share/applications/freefall.desktop"
    substituteInPlace "$out/share/applications/freefall.desktop" \
      --replace-fail 'Exec=freefall --mode linux --bar' "Exec=$out/bin/freefall-bar" \
      --replace-fail 'Exec=freefall --mode linux --demo' "Exec=$out/bin/freefall --mode linux --demo"
    runHook postInstall
  '';

  # The overlay and bar load Wayland and GL dynamically.
  postFixup = ''
    wrapProgram "$out/bin/freefall" \
      --prefix PATH : "${
        lib.makeBinPath (
          with pkgs;
          [
            grim
            wtype
            pulseaudio
          ]
        )
      }" \
      --suffix LD_LIBRARY_PATH : "${
        lib.makeLibraryPath (
          with pkgs;
          [
            wayland
            libGL
            libxkbcommon
          ]
        )
      }"
    makeWrapper "$out/bin/freefall" "$out/bin/freefall-bar" \
      --add-flags "--mode linux --bar --timeout 60 --no-wake-word --no-planner --no-hyprland-bindings"
  '';

  meta = {
    description = "Unofficial Skydive client with a Wayland overlay";
    homepage = "https://github.com/colonelpanic8/freefall";
    license = lib.licenses.mit;
    platforms = [ "x86_64-linux" ];
    mainProgram = "freefall";
  };
}
