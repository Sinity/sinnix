# Agenix secret management from an explicit host declaration
#
# The host supplies `secretDeclarations`: a private deployment input mapping
# secret names to agenix ciphertext paths. This module never scans a private
# directory, so pure public evaluations use an explicit empty fixture instead
# of silently discovering no secrets.
{
  lib,
  config,
  secretDeclarations,
  ...
}:
let
  username = config.sinnix.user.name;
  userPasswordSecret = "${username}-password";
  cfg = config.sinnix.secrets;

  secretNames = builtins.attrNames secretDeclarations;

  # Public runtime contracts referenced by this configuration. Listing a name
  # here only makes its conventional /run/agenix path available during pure
  # evaluation; it does not declare a secret or assert that ciphertext exists.
  runtimeSecretContracts = [
    "assemblyai-api-key"
    "cohere-api-key"
    "deepgram-api-key"
    "firecrawl-api-key"
    "openai-api-key"
    "openai-tunnel-id"
    "openai-tunnel-runtime-key"
    "open-webui-password"
    "phone-authorized-key"
    "private-project-catalog"
    "voyage-api-key"
  ];

  # Declarative per-secret overrides. Any secret NOT listed here falls back to
  # the defaults below (owner = username, mode = "0400", exportEnv = true).
  # Add a special-cased secret by adding one attrset entry -- no control flow.
  secretMeta = {
    "proton-openai-wireguard" = {
      owner = "root";
      group = "root";
      exportEnv = false;
    };
    "github-token" = {
      group = "nixbld";
      mode = "0440";
    };
    # Sinex's NATS users. systemd hands the daemon's password to sinex-nats
    # and sinexd as a credential, so root reads it; the session service and
    # Polylogue run as the operator.
    "sinex-nats-daemon" = {
      owner = "root";
      group = "root";
      exportEnv = false;
    };
    "sinex-nats-session".exportEnv = false;
    "sinex-nats-polylogue".exportEnv = false;
    "sinex-nats-shell".exportEnv = false;
    ${userPasswordSecret} = {
      owner = "root";
      group = "root";
      exportEnv = false;
    };
    "root-password" = {
      owner = "root";
      group = "root";
      exportEnv = false;
    };
    "router-sinnix-prime-mac".exportEnv = false;
    "router-authorized-key".exportEnv = false;
    "phone-authorized-key" = {
      path = "/run/sinnix/authorized_keys/${username}";
      owner = "root";
      group = "root";
      mode = "0444";
      exportEnv = false;
    };
    "private-project-catalog".exportEnv = false;
    "borg-passphrase".exportEnv = false;
    # The restic repositories' password: systemd hands it to Polylogue's
    # backup units and Sinex's as a credential.
    "restic-password" = {
      owner = "root";
      group = "root";
      exportEnv = false;
    };
    "configstore-update-notifier".exportEnv = false;
    "factorio-token".exportEnv = false;
    "wifi-psk".exportEnv = false;
    "pypi-recovery-codes".exportEnv = false;
    # Exporting this to every shell silently overrides Claude Code's
    # subscription auth for every `claude`/`claude -p` invocation on the host.
    # API consumers can explicitly opt in using this alternate variable.
    "anthropic-api-key".envName = "ANTHROPIC_API_KEY_MANUAL";
    # An account password with no consumer here; it stays out of login
    # shells until the operator retires it.
    "mail-app-password".exportEnv = false;
    # Retained former runner registration material stays out of login shells.
    "github-runner-polylogue-token".exportEnv = false;
    # Read from their files by the services that use them; no interactive
    # tool needs them in every shell and user service.
    "tailscale-authkey".exportEnv = false;
    "airvpn-seed-key".exportEnv = false;
    "airvpn-seed-psk".exportEnv = false;
    "openai-tunnel-runtime-key".exportEnv = false;
    "openai-tunnel-id".exportEnv = false;
    # The operator's Open WebUI login, kept where the operator can read it.
    "open-webui-password".exportEnv = false;
  };

  secretSpecs = lib.mapAttrs (
    secretName: declaration:
    let
      meta = secretMeta.${secretName} or { };
    in
    {
      file = declaration.file;
      path = meta.path or "/run/agenix/${secretName}";
      owner = meta.owner or username;
      mode = meta.mode or "0400";
    }
    // lib.optionalAttrs (meta ? group) { inherit (meta) group; }
  ) secretDeclarations;

  # Consumers need stable runtime paths during public evaluations with their
  # explicit empty declaration fixture. A host only materializes the entries
  # in its private declaration input.
  declaredSecretNames = lib.unique (
    secretNames ++ runtimeSecretContracts ++ builtins.attrNames secretMeta
  );
  secretPaths = lib.genAttrs declaredSecretNames (
    name: (secretMeta.${name} or { }).path or "/run/agenix/${name}"
  );

  mkSecretExport =
    secretName:
    let
      envName =
        (secretMeta.${secretName} or { }).envName
          or (lib.toUpper (lib.replaceStrings [ "-" "." ] [ "_" "_" ] secretName));
      exportEnv = (secretMeta.${secretName} or { }).exportEnv or true;
    in
    lib.optionalString exportEnv ''
      if [[ -r "${secretPaths.${secretName}}" ]]; then
        export ${envName}="$(<${secretPaths.${secretName}})"
      fi
    '';

  secretsExportScript = lib.concatStringsSep "\n" (
    lib.filter (s: s != "") (map mkSecretExport secretNames)
  );
in
{
  options.sinnix.secrets.enable =
    lib.mkEnableOption "Include agenix-managed secrets and export helpers."
    // {
      default = true;
    };

  options.sinnix.secrets.exportScript = lib.mkOption {
    type = lib.types.str;
    description = "Shell function snippet for exporting decrypted agenix secrets to the environment.";
    default = "";
  };

  options.sinnix.secrets.paths = lib.mkOption {
    type = lib.types.attrsOf lib.types.str;
    description = "Resolved file paths for decrypted secrets managed by agenix.";
    default = { };
  };

  config = {
    assertions = [
      {
        assertion = lib.all (declaration: builtins.isAttrs declaration && declaration ? file) (
          lib.attrValues secretDeclarations
        );
        message = "secretDeclarations must map every secret name to an attrset with a ciphertext file path";
      }
    ];
    # mkForce: Ensure these options are authoritative regardless of module import order
    sinnix.secrets.exportScript = lib.mkForce (if cfg.enable then secretsExportScript else "");
    sinnix.secrets.paths = lib.mkForce (if cfg.enable then secretPaths else { });

    age = {
      # With impermanence, /etc/ssh and ~/.ssh are empty at activation time
      # (bind-mounts from /persist haven't run yet). Point directly at /persist
      # paths so agenix can decrypt before bind-mounts complete.
      identityPaths =
        if cfg.enable then
          [
            "/persist/etc/ssh/ssh_host_ed25519_key"
            "/persist/home/${username}/.ssh/id_ed25519"
          ]
        else
          [ ];
      secrets = if cfg.enable then secretSpecs else { };
    };

    environment.etc."profile.d/agenix-secrets.sh" = lib.mkIf (cfg.enable && secretNames != [ ]) {
      mode = "0444";
      text = ''
        # shellcheck shell=bash
        ${secretsExportScript}
      '';
    };

    environment.shellInit = lib.mkIf cfg.enable ''
      if [ -f /etc/profile.d/agenix-secrets.sh ]; then
        # shellcheck disable=SC1091
        . /etc/profile.d/agenix-secrets.sh
      fi
    '';
  };
}
