{
  python3Packages,
  lib,
  makeWrapper,
  ffmpeg-full,
  fontconfig,
  makeFontsConf,
  inter,
  atkinson-hyperlegible,
  dejavu_fonts,
  yt-dlp,
  uv,
  curl,
  python312,
  stdenv,
  zlib,
}:
let
  # Caption widths and line breaks depend on the exact font, so the package
  # carries its own instead of taking whatever the system substitutes.
  fonts = makeFontsConf {
    fontDirectories = [
      inter
      atkinson-hyperlegible
      dejavu_fonts
    ];
  };
  # Inference runs outside this package, in environments built from lock files.
  workers = lib.fileset.toSource {
    root = ./workers;
    fileset = lib.fileset.unions [
      ./workers/speech/pyproject.toml
      ./workers/speech/uv.lock
      ./workers/speech/speak.py
    ];
  };
  # What the published wheels expect from the system, and the GPU driver.
  libraries = "${
    lib.makeLibraryPath [
      stdenv.cc.cc
      zlib
    ]
  }:/run/opengl-driver/lib";
in
python3Packages.buildPythonPackage {
  pname = "sinnix-media";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./sinnix_media
    ];
  };
  build-system = [ python3Packages.setuptools ];
  dependencies = with python3Packages; [
    numpy
    pillow
    soundfile
  ];
  nativeBuildInputs = [ makeWrapper ];
  # ffmpeg-full has librubberband, which shortens a take without raising its pitch.
  postFixup = ''
    wrapProgram "$out/bin/sinnix-media" --set FONTCONFIG_FILE ${fonts} \
      --set SINNIX_MEDIA_WORKERS ${workers} --set-default SINNIX_MEDIA_MODELS ${./models.json} \
      --set SINNIX_MEDIA_PYTHON ${python312}/bin/python3.12 --set SINNIX_MEDIA_LIBRARIES ${libraries} \
      --prefix PATH : ${
        lib.makeBinPath [
          ffmpeg-full
          fontconfig
          yt-dlp
          uv
          curl
        ]
      }
  '';
  passthru = { inherit fonts; };
  doCheck = false;
  pythonImportsCheck = [ "sinnix_media.cli" ];
  meta.mainProgram = "sinnix-media";
}
