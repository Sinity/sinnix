{
  lib,
  python3Packages,
  sinnix-lib,
  sinnix-phone-dispatcher,
  sinnix-runtime,
  nodejs,
}:

python3Packages.buildPythonApplication {
  pname = "sinnix-hub-server";
  version = "0.1.0";
  pyproject = true;
  src = ./.;
  build-system = [ python3Packages.setuptools ];
  # Sinnix's shared primitives (atomic state, ledgers, locks, desktop
  # notification, batched systemd probes) the health sweep and the action
  # receipts are written against, rather than private copies of each.
  dependencies = [
    sinnix-lib
    sinnix-runtime
  ];
  makeWrapperArgs = [
    "--prefix"
    "PATH"
    ":"
    (lib.makeBinPath [ sinnix-phone-dispatcher ])
  ];
  nativeCheckInputs = [
    python3Packages.pytest
    nodejs
  ];
  # Python packages build with structured attributes now, which export only
  # `env` to the builder.
  env.SINNIX_CAPABILITIES_WRAPPER = "${../../scripts/sinnix-capabilities}";
  checkPhase = ''
    runHook preCheck
    pytest -q
    runHook postCheck
  '';
  meta = {
    description = "Current-state snapshot and bounded action contract for Sinnix operator surfaces";
    mainProgram = "sinnix-hub-server";
    license = lib.licenses.mit;
  };
}
