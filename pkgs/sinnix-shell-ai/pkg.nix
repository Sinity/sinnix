{
  lib,
  python3,
  callPackage,
  makeWrapper,
  stdenvNoCC,
  coreutils,
  zsh,
  kitty,
  less,
}:
let
  dependencies = [
    python3.pkgs.httpx
    (callPackage ../sinnix-lib/pkg.nix { })
  ];
  python = python3.withPackages (_: dependencies);
in
stdenvNoCC.mkDerivation {
  pname = "sinnix-shell-ai";
  version = "0.1.0";
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.difference (lib.fileset.fileFilter (file: file.hasExt "py") ./.) ./tests;
  };
  nativeBuildInputs = [ makeWrapper ];
  passthru = { inherit dependencies; };
  installPhase = ''
    runHook preInstall
    install -d "$out/libexec/sinnix-shell-ai"
    install -m 444 ./*.py "$out/libexec/sinnix-shell-ai/"
    makeWrapper ${python}/bin/python3 "$out/bin/sinnix-shell-ai" \
      --add-flags "$out/libexec/sinnix-shell-ai/main.py" \
      --prefix PATH : ${
        lib.makeBinPath [
          coreutils
          zsh
          kitty
          less
        ]
      }
    runHook postInstall
  '';
}
