{
  mkServiceModule,
  pkgs,
  lib,
  ...
}@args:
mkServiceModule {
  name = "shell-ai";
  description = "Interactive shell assistance in Kitty and Zsh";
  configFn =
    { config, ... }:
    let
      runtime = pkgs.callPackage ../../pkgs/sinnix-shell-ai/pkg.nix { };
      # The assistant's own process gets the provider key at launch; the
      # interactive shell that starts it does not hold it.
      launcher =
        (import ../lib/secret-wrapper.nix {
          inherit lib pkgs;
          inherit (config.sinnix) secrets;
        }).mkSecretWrapper
          "sinnix-shell-ai"
          {
            command = "${runtime}/bin/sinnix-shell-ai";
            secretNames = [ "openai-api-key" ];
          };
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
              SINNIX_SHELL_AI_RUNTIME=${launcher}/bin/sinnix-shell-ai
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
              source ${../../dots/zsh/shell-ai.zsh}
            fi
          '';
        };
    };
} args
