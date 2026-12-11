{
  mkServiceModule,
  pkgs,
  lib,
  ...
}@args:
mkServiceModule {
  name = "shell-ai";
  description = "Interactive shell assistance in Kitty and Zsh";
  extraOptions.allowExecutionContents = lib.mkEnableOption ''
    sending credential-filtered Sinex command and output excerpts to the
    cloud for an explicitly requested diagnosis
  '';
  configFn =
    { config, cfg, ... }:
    let
      runtime = pkgs.callPackage ../../pkgs/sinnix-shell-ai/pkg.nix { };
    in
    {
      home-manager.users.${config.sinnix.user.name} =
        { lib, ... }:
        {
          home.packages = [ runtime ];
          programs.zsh.initContent = lib.mkOrder 1600 ''
            if [[ -n ''${KITTY_WINDOW_ID:-} && ''${SINNIX_SHELL_AI_DISABLE:-0} != 1 ]]; then
              SINNIX_SHELL_AI_RUNTIME=${runtime}/bin/sinnix-shell-ai
              export SINNIX_SHELL_AI_EXECUTION_CONTENTS=${if cfg.allowExecutionContents then "1" else "0"}
              source ${../../dots/zsh/shell-ai.zsh}
            fi
          '';
        };
    };
} args
