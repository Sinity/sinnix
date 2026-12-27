# The one way a Sinnix tool receives an agenix secret: at its own launch.
#
# No secret value is exported to login shells or the user manager. A launcher
# names the secrets it needs; this builder reads each from its decrypted file
# into the variable the tool expects, then execs the tool. The variable names
# and paths come from modules/secrets.nix (`sinnix.secrets.envNames` and
# `sinnix.secrets.paths`), so there is one table for the Nix launchers below
# and the `with-secrets` command people and agents use for anything else.
#
# A value already present in the caller's environment wins, so a tool can be
# pointed at another key for one run. A missing file is skipped: the tool then
# reports its own missing-credential error, and pure evaluations with an empty
# declaration fixture still build.
#
# Plain helper (not a NixOS module): import it with the evaluated
# `config.sinnix.secrets`.
{
  lib,
  pkgs,
  secrets,
}:
let
  envNameOf =
    name:
    secrets.envNames.${name}
      or (throw "secret-wrapper: ${name} is not a declared Sinnix secret (modules/secrets.nix)");
  pathOf = name: secrets.paths.${name};

  # Shell that loads `names` (secret names, not variable names) into the
  # environment of the script it is embedded in, for its final exec.
  exports =
    names:
    lib.concatMapStringsSep "\n" (
      name:
      let
        envName = envNameOf name;
        path = pathOf name;
      in
      ''
        if [ -z "''${${envName}:-}" ] && [ -r ${lib.escapeShellArg path} ]; then
          ${envName}="$(<${lib.escapeShellArg path})"
          export ${envName}
        fi
      ''
    ) names;

  mkSecretWrapper =
    name:
    {
      command,
      args ? [ ],
      secretNames ? [ ],
      env ? { },
    }:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      ${lib.concatStringsSep "\n" (
        lib.mapAttrsToList (envName: value: "export ${envName}=${lib.escapeShellArg value}") env
      )}
      ${exports secretNames}
      exec ${lib.escapeShellArgs ([ command ] ++ args)} "$@"
    '';

  # A service's command with secrets systemd hands it as credentials
  # (`LoadCredential`), for a program that reads only its environment. `env`
  # maps each variable to its credential name. A missing credential stops the
  # start.
  mkCredentialCommand =
    name:
    { command, env }:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      ${lib.concatStrings (
        lib.mapAttrsToList (envName: credential: ''
          ${envName}="$(<"$CREDENTIALS_DIRECTORY/${credential}")"
          export ${envName}
        '') env
      )}
      exec ${lib.escapeShellArg command} "$@"
    '';

  # `with-secrets NAME... -- COMMAND [ARG...]`: run one command with the named
  # secrets, for product commands run by hand and scripts that are not Nix
  # launchers. An unknown name is an error. So is an unreadable file, because
  # the caller asked for that secret, unless the name ends in `?` (a tool
  # that also works without it).
  table = lib.concatStringsSep "\n" (
    lib.mapAttrsToList (
      name: envName:
      "    ${lib.escapeShellArg name}) env_name=${envName}; path=${lib.escapeShellArg (pathOf name)} ;;"
    ) secrets.envNames
  );
  withSecrets = pkgs.writeShellApplication {
    name = "with-secrets";
    text = ''
      usage() {
        echo "usage: with-secrets SECRET[?]... -- COMMAND [ARG...]" >&2
        echo "secrets: ${lib.concatStringsSep " " (lib.attrNames secrets.envNames)}" >&2
        exit 2
      }
      names=()
      while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
        names+=("$1")
        shift
      done
      [ "$#" -gt 1 ] && [ "''${#names[@]}" -gt 0 ] || usage
      shift
      for name in "''${names[@]}"; do
        optional=
        if [ "''${name%\?}" != "$name" ]; then
          optional=1
          name=''${name%\?}
        fi
        case "$name" in
      ${table}
          *)
            echo "with-secrets: unknown secret: $name" >&2
            usage
            ;;
        esac
        if [ -z "''${!env_name:-}" ]; then
          if [ ! -r "$path" ]; then
            [ -n "$optional" ] && continue
            echo "with-secrets: $path is not readable" >&2
            exit 1
          fi
          printf -v "$env_name" '%s' "$(<"$path")"
          export "''${env_name?}"
        fi
      done
      exec "$@"
    '';
  };
in
{
  inherit
    exports
    mkCredentialCommand
    mkSecretWrapper
    withSecrets
    ;
}
