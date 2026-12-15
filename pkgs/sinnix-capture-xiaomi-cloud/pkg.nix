# Xiaomi cloud capture runs the pinned upstream TypeScript client through Bun;
# its node builtins need no dependency installation or build step.
{
  lib,
  stdenvNoCC,
  fetchFromGitHub,
  bun,
  makeWrapper,
  python3,
  util-linux,
}:

stdenvNoCC.mkDerivation {
  pname = "sinnix-capture-xiaomi-cloud";
  version = "0.1.0";

  src = ./.;

  upstream = fetchFromGitHub {
    owner = "alexgetmancom";
    repo = "miband-bot";
    rev = "99a22e11bd045b18375f89e3439c120b747573bc";
    hash = "sha256-Ao+vO2h2//lXze3GpP5hafuE8q0zZreir1b71qhPfgc=";
  };

  nativeBuildInputs = [ makeWrapper ];
  nativeCheckInputs = [
    bun
    python3
  ];
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    BUN=${lib.getExe bun} ${lib.getExe python3} test_cli.py
    BUN=${lib.getExe bun} ${lib.getExe python3} test_sync.py
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    mkdir -p $out/share/sinnix-capture-xiaomi-cloud $out/bin
    cp xiaomi-sync.ts xiaomi-login.ts $out/share/sinnix-capture-xiaomi-cloud/
    cp -r $upstream $out/share/sinnix-capture-xiaomi-cloud/upstream
    chmod -R u+w $out/share/sinnix-capture-xiaomi-cloud/upstream
    substituteInPlace $out/share/sinnix-capture-xiaomi-cloud/upstream/src/xiaomi/client.ts \
      --replace-fail \
        'const XIAOMI_REQUEST_TIMEOUT_MS = 30_000;' \
        'const XIAOMI_REQUEST_TIMEOUT_MS = 120_000;'
    # Every writer (timer, backfill, manual run) shares one lock on the
    # sync state, taken here rather than by each caller.
    cat > $out/bin/sinnix-capture-xiaomi-cloud <<EOF
    #!${stdenvNoCC.shell}
    set -eu
    case "\''${1:-}" in
      -h|--help) exec ${lib.getExe bun} run $out/share/sinnix-capture-xiaomi-cloud/xiaomi-sync.ts "\$@" ;;
    esac
    state="\''${XIAOMI_CLOUD_STATE:-/realm/state/xiaomi-witness}"
    mkdir -p "\$state"
    exec ${util-linux}/bin/flock --exclusive "\$state/sync.lock" \\
      ${lib.getExe bun} run $out/share/sinnix-capture-xiaomi-cloud/xiaomi-sync.ts "\$@"
    EOF
    chmod +x $out/bin/sinnix-capture-xiaomi-cloud
    makeWrapper ${lib.getExe bun} $out/bin/sinnix-xiaomi-cloud-login \
      --add-flags "run $out/share/sinnix-capture-xiaomi-cloud/xiaomi-login.ts"
    runHook postInstall
  '';

  meta = {
    description = "Xiaomi cloud health capture: band data fetched from Xiaomi's servers into the lake (second witness beside Health Connect)";
    mainProgram = "sinnix-capture-xiaomi-cloud";
    # Combined work with the GPL-3 upstream client at runtime.
    license = lib.licenses.gpl3Plus;
  };
}
