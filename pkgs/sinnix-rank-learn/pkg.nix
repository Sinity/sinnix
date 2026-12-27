{
  python3Packages,
  lib,
  sinnix-lib,
  sinnix-rank-core,
}:
python3Packages.buildPythonPackage {
  pname = "sinnix-rank-learn";
  version = "0.1.0";
  pyproject = true;
  src = lib.cleanSource ./.;
  build-system = [ python3Packages.setuptools ];
  dependencies = [
    sinnix-lib
    sinnix-rank-core
    python3Packages.numpy
    python3Packages.pillow
  ];
  nativeCheckInputs = [
    python3Packages.pytestCheckHook
    python3Packages.pytest-timeout
  ];
  pythonImportsCheck = [ "sinnix_rank_learn.cli" ];
}
