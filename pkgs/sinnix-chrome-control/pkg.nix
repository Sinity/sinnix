{
  lib,
  python3Packages,
  hyprland,
}:
python3Packages.buildPythonApplication {
  pname = "sinnix-chrome-control";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./sinnix_chrome_control
    ];
  };
  doCheck = false;
  build-system = [ python3Packages.setuptools ];
  pythonImportsCheck = [ "sinnix_chrome_control" ];
  # The compositor is found through PATH first, then the per-user and system
  # profiles, so a caller outside the session still reaches the live hyprctl.
  makeWrapperArgs = [
    "--suffix"
    "PATH"
    ":"
    (lib.makeBinPath [ hyprland ])
  ];

  meta = {
    description = "Drive the operator's Chrome over the DevTools protocol and park agent windows on a hidden Hyprland workspace";
    mainProgram = "sinnix-chrome-control";
    license = lib.licenses.mit;
  };
}
