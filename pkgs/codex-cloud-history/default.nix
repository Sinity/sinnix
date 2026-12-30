# Reads the stored history of one Codex Cloud thread (src/main.rs), for AgentCTL's capture.
#
# The program is built as a member of the pinned Codex workspace. Upstream publishes neither
# the client library nor the login library on its own, and their types decode the history, so
# the version here is a property of the output: AgentCTL accepts only the one it knows
# (`VERSION` in pkgs/agentctl/agentctl/codex_history.py). Move both together.
{
  lib,
  rustPlatform,
  fetchFromGitHub,
  aws-lc,
  cacert,
  openssl,
  pkg-config,
  zstd,
}:
rustPlatform.buildRustPackage (finalAttrs: {
  pname = "codex-cloud-history";
  version = "0.180.0";

  src = fetchFromGitHub {
    owner = "openai";
    repo = "codex";
    tag = "rust-v${finalAttrs.version}";
    hash = "sha256-IrqQhxqJkGYSq58Ve0Tm8qFMx3lUIv/nmCOewzOuFM4=";
  };
  sourceRoot = "${finalAttrs.src.name}/codex-rs";
  cargoDeps = rustPlatform.fetchCargoVendor {
    name = "codex-${finalAttrs.version}";
    inherit (finalAttrs) src sourceRoot;
    hash = "sha256-Es5DHPT3fowbo0voRp9+vQxUPLGrbb1qZt3cL8Y5PxM=";
  };

  # The program uses only packages that upstream has locked, so the lock stays upstream's.
  postPatch = ''
    cp -r --no-preserve=mode ${
      lib.fileset.toSource {
        root = ./.;
        fileset = lib.fileset.unions [
          ./Cargo.toml
          ./src
        ];
      }
    } codex-cloud-history
    substituteInPlace Cargo.toml \
      --replace-fail '"cloud-client",' '"cloud-client", "codex-cloud-history",'
  '';

  nativeBuildInputs = [ pkg-config ];
  buildInputs = [
    aws-lc
    openssl
    zstd
  ];
  # Upstream's client reads the certificates before it connects, also to loopback.
  nativeCheckInputs = [ cacert ];

  cargoBuildFlags = [ "--package=codex-cloud-history" ];
  cargoTestFlags = [ "--package=codex-cloud-history" ];
  # Upstream's release profile is tuned for its shipped client and costs a multiple in time.
  env = {
    CARGO_PROFILE_RELEASE_LTO = "off";
    CARGO_PROFILE_RELEASE_CODEGEN_UNITS = "16";
    CARGO_PROFILE_RELEASE_DEBUG = "none";
    CARGO_PROFILE_RELEASE_OPT_LEVEL = "1";
  };

  # Without a login the program has to say so and end before it asks anybody.
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    status=0
    CODEX_HOME=$(mktemp -d) $out/bin/codex-cloud-history \
      00000000-0000-4000-8000-000000000001 2>report || status=$?
    cat report
    [[ $status == 3 ]] && grep -q '"reason":"no_login"' report
    runHook postInstallCheck
  '';

  meta = {
    description = "Read-only export of one Codex Cloud thread through the pinned client library";
    homepage = "https://github.com/openai/codex";
    license = lib.licenses.asl20;
    mainProgram = "codex-cloud-history";
    platforms = [ "x86_64-linux" ];
  };
})
