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
    wrapProgram "$out/bin/sinnix-media" --set FONTCONFIG_FILE ${fonts} --prefix PATH : ${
      lib.makeBinPath [
        ffmpeg-full
        fontconfig
        yt-dlp
      ]
    }
  '';
  passthru = { inherit fonts; };
  doCheck = false;
  pythonImportsCheck = [ "sinnix_media.cli" ];
  meta.mainProgram = "sinnix-media";
}
