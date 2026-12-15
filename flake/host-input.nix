# Only project the inputs already present in a generation. The private
# manifest itself and its local paths must stay out of the store. Coercing
# each age path copies the ciphertext exactly as agenix interpolation does.
{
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
