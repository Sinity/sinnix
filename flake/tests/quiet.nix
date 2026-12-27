{
  perSystem =
    { pkgs, ... }:
    {
      # A build sandbox cannot nest bubblewrap, so a stand-in that hides nothing
      # checks the part that must never fail: sound still reachable, no start.
      checks.quiet-refuses-sound =
        pkgs.runCommand "quiet-refuses-sound"
          {
            nativeBuildInputs = [ pkgs.python3 ];
            QUIET = ../../scripts/sinnix-quiet;
          }
          ''
            python3 ${./quiet.py}
            touch "$out"
          '';
    };
}
