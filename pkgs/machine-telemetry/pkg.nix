{
  lib,
  python3Packages,
  sinnix-lib,
}:
python3Packages.buildPythonPackage {
  pname = "machine-telemetry";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./machine_telemetry
    ];
  };
  doCheck = false;

  build-system = [ python3Packages.setuptools ];
  dependencies = [
    python3Packages.nvidia-ml-py
    python3Packages.systemd-python
    sinnix-lib
  ];
  pythonImportsCheck = [
    "machine_telemetry.collector"
    "machine_telemetry.segments"
  ];

  meta = {
    description = "Canonical host machine telemetry collector";
    mainProgram = "machine-telemetry";
    license = lib.licenses.mit;
  };
}
