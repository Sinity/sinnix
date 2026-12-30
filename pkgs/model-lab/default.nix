{
  stdenv,
  llama-cpp-cuda,
  python3,
  makeWrapper,
  loomPort,
  uv,
  python312,
}:
let
  python = python3.withPackages (ps: [ ps.numpy ]);
in
stdenv.mkDerivation {
  pname = "sinnix-model-lab";
  version = "1";
  src = ./.;
  nativeBuildInputs = [ makeWrapper ];
  buildInputs = [ llama-cpp-cuda ];
  buildPhase = ''
    $CXX -DGGML_PATH='"${llama-cpp-cuda}/bin"' -std=c++17 -O2 -shared -fPIC bridge.cpp -o bridge.so -L${llama-cpp-cuda}/lib -lllama -lggml
  '';
  doCheck = true;
  checkPhase = "${python}/bin/python test_lab.py";
  installPhase = ''
    mkdir -p $out/lib $out/bin
    cp lab.py forecast.py read_page.py *.json *.html *.so requirements.txt $out/lib/
    makeWrapper ${python}/bin/python $out/bin/sinnix-model-lab \
      --add-flags "$out/lib/lab.py" \
      --prefix LD_LIBRARY_PATH : ${stdenv.cc.cc.lib}/lib \
      --set LAB_PORT ${toString loomPort} \
      --set LAB_MTMD ${llama-cpp-cuda}/bin/llama-mtmd-cli \
      --set LAB_PYTHON ${python312}/bin/python3 \
      --prefix PATH : ${uv}/bin:${python3.pkgs.huggingface-hub}/bin
  '';
}
