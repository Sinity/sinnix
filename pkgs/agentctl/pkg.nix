{
  lib,
  python3Packages,
  bash,
  coreutils,
  findutils,
  git,
  gh,
  beads,
  pueue,
  nix,
  systemd,
  libnotify,
  sinnix-lib,
  sinnix-phone-dispatcher,
  ...
}:
let
  # Shared by the CLI wrapper and in-process consumers such as the gateway.
  # Importing this Python package does not execute its command-line wrapper.
  runtimeDependencies = [
    sinnix-phone-dispatcher
    bash
    coreutils
    findutils
    git
    gh
    beads
    pueue
    nix
    systemd
    libnotify
  ];
in
python3Packages.buildPythonApplication {
  pname = "agentctl";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./agentctl
    ];
  };
  doCheck = false;

  build-system = [ python3Packages.setuptools ];
  dependencies = [
    sinnix-lib
  ];
  # One argument per word: the wrapper hook no longer splits a single
  # string into options.
  makeWrapperArgs = [
    "--prefix"
    "PATH"
    ":"
    (lib.makeBinPath runtimeDependencies)
  ];
  passthru = { inherit runtimeDependencies; };

  pythonImportsCheck = [ "agentctl" ];

  meta = {
    description = "agentctl: declared project jobs, their retained results, and checkout cleanup";
    mainProgram = "agentctl";
  };
}
