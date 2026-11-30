{ stdenv, lib }:
stdenv.mkDerivation {
  pname = "memory-stall-killer";
  version = "0.1.0";
  src = lib.fileset.toSource {
    root = ./.;
    fileset = ./memory-stall-killer.c;
  };
  buildPhase = ''
    runHook preBuild
    $CC -O2 -Wall -Wextra -Wconversion -Werror -std=gnu11 -o memory-stall-killer memory-stall-killer.c
    runHook postBuild
  '';
  installPhase = ''
    runHook preInstall
    install -Dm755 memory-stall-killer $out/bin/memory-stall-killer
    runHook postInstall
  '';
  meta = {
    description = "Kill the newest unit of agent work, whole, when the machine stalls on memory";
    mainProgram = "memory-stall-killer";
    platforms = lib.platforms.linux;
  };
}
