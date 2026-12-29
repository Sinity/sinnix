# Only project the inputs already present in a generation. The private
# manifest itself and its local paths must stay out of the store. Coercing
# each age path copies the ciphertext exactly as agenix interpolation does.
{
  environment = ''
    # Live host builds use the established private agenix declaration map.
    # Pure evaluations omit it, so public checks remain reproducible.
    export SINNIX_SECRET_DECLARATIONS="''${SINNIX_SECRET_DECLARATIONS:-/realm/state/secrets/sinnix/runtime.nix}"
    if [[ ! -r "$SINNIX_SECRET_DECLARATIONS" ]]; then
      echo "sinnix: secret declaration manifest is not readable: $SINNIX_SECRET_DECLARATIONS" >&2
      exit 66
    fi
    export SINNIX_PRIVATE_FACTS="''${SINNIX_PRIVATE_FACTS:-/realm/state/secrets/sinnix/facts.json}"
    if [[ ! -r "$SINNIX_PRIVATE_FACTS" ]]; then
      echo "sinnix: private facts are not readable: $SINNIX_PRIVATE_FACTS" >&2
      exit 66
    fi
  '';

  snapshot =
    revision: declarations: facts:
    builtins.toFile "sinnix-host.json" (
      builtins.toJSON {
        inherit revision facts;
        files = builtins.mapAttrs (
          _: declaration:
          let
            file = "${declaration.file}";
          in
          if builtins.hasContext file then
            file
          else
            throw "host activation requires a ciphertext path, not a literal string"
        ) declarations;
      }
    );

  # JSON drops string context. Restore each file's own dependency so Nix
  # retains exactly the same ciphertexts as in a direct impure evaluation.
  declarations =
    files:
    builtins.mapAttrs (_: file: {
      file = builtins.appendContext file { ${file}.path = true; };
    }) files;
}
