{
  python3Packages,
  lib,
  sinnix-lib,
  sinnix-rank-core,
  sinnix-rank-learn,
}:
python3Packages.buildPythonPackage {
  pname = "sinnix-playlist";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./sinnix_playlist
    ];
  };
  # flake/tests/pkg-suites.nix runs the suite against this output.
  doCheck = false;
  build-system = [ python3Packages.setuptools ];
  dependencies = [
    sinnix-lib
    sinnix-rank-core
    sinnix-rank-learn
    python3Packages.numpy
  ];
  pythonImportsCheck = [ "sinnix_playlist.cli" ];
}
