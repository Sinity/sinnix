{ pkgs }:
let
  python = pkgs.python3.withPackages (p: [ p.pyside6 ]);
in
pkgs.stdenvNoCC.mkDerivation {
  name = "skwir-decisions";
  src = ./.;
  nativeBuildInputs = [
    pkgs.qt6.wrapQtAppsHook
    pkgs.copyDesktopItems
  ];
  buildInputs = [
    pkgs.qt6.qtbase
    pkgs.qt6.qtwayland
  ];
  desktopItems = [
    (pkgs.makeDesktopItem {
      name = "skwir-decisions";
      desktopName = "Skwir Decisions";
      exec = "skwir-decisions";
      icon = "document-properties";
      categories = [ "Utility" ];
    })
  ];
  dontWrapQtApps = true;
  doCheck = true;
  checkPhase = "${python}/bin/python -m unittest -v";
  installPhase = ''
    mkdir -p "$out/bin" "$out/share/skwir-decisions"
    cp decisions.py review.py "$out/share/skwir-decisions/"
    makeWrapper ${python}/bin/python "$out/bin/skwir-decisions" \
      --add-flags "$out/share/skwir-decisions/review.py" "''${qtWrapperArgs[@]}"
    runHook postInstall
  '';
}
