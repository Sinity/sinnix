{
  lib,
  python3Packages,
  bash,
  coreutils,
  findutils,
  git,
  openssh,
  gh,
  beads,
  pueue,
  nix,
  systemd,
  libnotify,
  tmux,
  util-linux,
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
    openssh
    gh
    beads
    pueue
    nix
    systemd
    libnotify
    tmux
    util-linux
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
  postFixup = ''
    mkdir -p "$out/share/zsh/site-functions" "$out/share/bash-completion/completions"
    "$out/bin/agentctl" completion zsh > "$out/share/zsh/site-functions/_agentctl"
    "$out/bin/agentctl" completion bash > "$out/share/bash-completion/completions/agentctl"
  '';
  passthru = { inherit runtimeDependencies; };

  pythonImportsCheck = [ "agentctl" ];

  meta = {
    description = "agentctl: interactive engineering owners, declared project jobs, their retained results, and checkout cleanup";
    mainProgram = "agentctl";
  };
}
