# Agenix secret management from an explicit host declaration
#
# The host supplies `secretDeclarations`: a private deployment input mapping
# secret names to agenix ciphertext paths. This module never scans a private
# directory, so pure public evaluations use an explicit empty fixture instead
# of silently discovering no secrets.
#
# No secret is exported to login shells or the user manager: every value in
# an environment is one a process, shell snapshot or transcript can copy. A
# tool receives the secrets it uses at its own launch, through
# modules/lib/secret-wrapper.nix, which reads `envNames` and `paths` below;
# `with-secrets NAME... -- COMMAND` does the same for a command run by hand.
{
  lib,
  pkgs,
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
    "airvpn-seed-key"
    "airvpn-seed-psk"
    "assemblyai-api-key"
    "borg-passphrase"
    "cohere-api-key"
    "configstore-update-notifier"
    "context7-api-key"
    "deepgram-api-key"
    "factorio-token"
    "firecrawl-api-key"
    "github-runner-polylogue-token"
    "litellm-master-key"
    "mail-app-password"
    "open-webui-password"
    "openai-api-key"
    "openai-tunnel-id"
    "openai-tunnel-runtime-key"
    "phone-authorized-key"
    "private-project-catalog"
    "pypi-recovery-codes"
    "router-authorized-key"
    "router-sinnix-prime-mac"
    "sinex-nats-polylogue"
    "sinex-nats-session"
    "sinex-nats-shell"
    "tailscale-authkey"
    "voyage-api-key"
    "wifi-psk"
  ];

  # Declarative per-secret overrides. Any secret NOT listed here falls back to
  # the defaults below (owner = username, mode = "0400", the variable name
  # derived from the secret name). Add a special-cased secret by adding one
  # attrset entry -- no control flow.
  secretMeta = {
    "proton-openai-wireguard" = {
      owner = "root";
      group = "root";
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
    };
    ${userPasswordSecret} = {
      owner = "root";
      group = "root";
    };
    "root-password" = {
      owner = "root";
      group = "root";
    };
    "phone-authorized-key" = {
      path = "/run/sinnix/authorized_keys/${username}";
      owner = "root";
      group = "root";
      mode = "0444";
    };
    # The restic repositories' password: systemd hands it to Polylogue's
    # backup units and Sinex's as a credential.
    "restic-password" = {
      owner = "root";
      group = "root";
    };
    # ANTHROPIC_API_KEY would override Claude Code's subscription auth for any
    # `claude` started beneath a tool given this key; API consumers use this
    # alternate variable.
    "anthropic-api-key".envName = "ANTHROPIC_API_KEY_MANUAL";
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

  # Every declared secret has the variable a tool conventionally reads.
  envNames = lib.genAttrs declaredSecretNames (
    name:
    (secretMeta.${name} or { }).envName
      or (lib.toUpper (lib.replaceStrings [ "-" "." ] [ "_" "_" ] name))
  );

  secretWrapper = import ./lib/secret-wrapper.nix {
    inherit lib pkgs;
    secrets = {
      paths = secretPaths;
      inherit envNames;
    };
  };
in
{
  options.sinnix.secrets.enable =
    lib.mkEnableOption "Include agenix-managed secrets and their launch-time wrapper."
    // {
      default = true;
    };

  options.sinnix.secrets.envNames = lib.mkOption {
    type = lib.types.attrsOf lib.types.str;
    readOnly = true;
    description = "The environment variable each secret is given as when a launcher passes it to its tool.";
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
    sinnix.secrets.envNames = envNames;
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

    environment.systemPackages = lib.mkIf cfg.enable [ secretWrapper.withSecrets ];
  };
}
