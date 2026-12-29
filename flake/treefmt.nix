# Multi-formatter configuration via treefmt-nix
#
# Run with: nix fmt
# Check with: nix flake check (includes formatting check)
_: {
  perSystem = _: {
    treefmt = {
      # Identify project root
      projectRootFile = "flake.nix";

      # Nix formatting
      programs.nixfmt.enable = true;

      # Shell script formatting
      programs.shfmt = {
        enable = true;
        indent_size = 2;
      };

      # YAML/JSON formatting
      programs.prettier = {
        enable = true;
        includes = [
          "*.json"
          "*.yaml"
          "*.yml"
          "*.md"
        ];
        settings = {
          tabWidth = 2;
          proseWrap = "preserve";
        };
      };

      # Python formatting for repository scripts
      programs.ruff = {
        enable = true;
        format = true;
      };

      # Exclude generated/external files
      settings.global.excludes = [
        "flake.lock"
        "*.age" # Encrypted secrets
        "result"
        ".direnv/*"
        "secret/*"
        # LazyVim rewrites its state file at runtime, without a final newline.
        "dots/nvim/lazyvim.json"
        # Names and descriptions there hold digests of these exact bytes.
        "docs/examples/hosted-delivery/*"
      ];
    };
  };
}
