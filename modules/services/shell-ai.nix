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
      polylogue = config.system.build.polylogueCli or null;
      sinex = config.services.sinex.package or null;
      nats = config.services.sinex.nats or { };
      passwordFile = nats.producers.sinnix-shell.passwordFile or null;
      executionReader =
        if sinex == null || passwordFile == null then
          null
        else
          pkgs.writeShellScript "sinnix-shell-execution" ''
            exec ${sinex}/bin/sinexctl "$@" ${
              lib.escapeShellArgs [
                "--nats"
                "nats://${nats.address}:${toString nats.port}"
                "--subject-root"
                nats.subjectRoot
                "--password-file"
                (toString passwordFile)
              ]
            }
          '';
    in
    {
      assertions = [
        {
          assertion = polylogue != null && config.sinnix.services.polylogue.enable;
          message = "Sinnix Shell requires the managed Polylogue CLI and archive service.";
        }
        {
          assertion = sinex != null && (config.services.sinex.enable or false);
          message = "Sinnix Shell requires the managed Sinex CLI and service.";
        }
      ];
      home-manager.users.${config.sinnix.user.name} =
        { lib, ... }:
        {
          home.packages = [ runtime ];
          programs.zsh.initContent = lib.mkOrder 1600 ''
            if [[ -n ''${KITTY_WINDOW_ID:-} && ''${SINNIX_SHELL_AI_DISABLE:-0} != 1 ]]; then
              SINNIX_SHELL_AI_RUNTIME=${runtime}/bin/sinnix-shell-ai
              ${lib.optionalString (polylogue != null) ''
                export SINNIX_SHELL_AI_POLYLOGUE=${polylogue}/bin/polylogue
              ''}
              ${
                if executionReader == null then
                  ''
                    unset SINNIX_SHELL_AI_SINEXCTL
                  ''
                else
                  ''
                    export SINNIX_SHELL_AI_SINEXCTL=${executionReader}
                  ''
              }
              export SINNIX_SHELL_AI_EXECUTION_CONTENTS=${if cfg.allowExecutionContents then "1" else "0"}
              source ${../../dots/zsh/shell-ai.zsh}
            fi
          '';
        };
    };
} args
