# Per-host NixOS module list + specialArgs.
#
# Direct system builds and Colmena use the same unevaluated module lists.
# Colmena cannot use system.build.toplevel as a module: a derivation is a
# store path, not module configuration.
{ inputs }:
let
  libContext = import ./lib-context.nix { inherit inputs; };
  inherit (libContext) extendedLib mkBaseModules mkSharedSpecialArgs;

  baseModules = mkBaseModules inputs;

  # A store snapshot has no Git metadata. Preserve its captured revision,
  # including the dirty suffix, in nixos-version --configuration-revision.
  hostInput = builtins.fromJSON (builtins.readFile inputs.host-input);
  revisionModule = {
    system.configurationRevision =
      hostInput.revision or inputs.self.rev or inputs.self.dirtyRev or "unknown";
  };

  # Without the private map a host would build green and install no secret.
  # Evaluation stays possible, so pure checks keep working; the build of the
  # system fails. Tests build their own hosts and do not take this module.
  requireSecretDeclarations =
    {
      lib,
      pkgs,
      config,
      secretDeclarations,
      ...
    }:
    let
      host = config.networking.hostName;
      command =
        if host == "sinnix-ethereal" then
          "nix run .#apply-all -- --on sinnix-ethereal (deploy-ethereal for first installation only)"
        else
          "build-system, switch, boot or test-system";
      # Follow the new generation's consumers. The public paths table also
      # includes optional tools and is deliberately larger than the manifest.
      credentials =
        units:
        lib.concatMap (
          unit:
          let
            service = unit.serviceConfig or unit.Service or { };
          in
          lib.optionals (unit.enable or true) (
            map (value: lib.last (lib.splitString ":" (toString value))) (
              lib.toList (service.LoadCredential or [ ])
            )
          )
        ) (lib.attrValues units);
      sinex = config.services.sinex or { };
      required =
        map (user: user.hashedPasswordFile or null) (lib.attrValues config.users.users)
        ++ credentials config.systemd.services
        ++ credentials config.systemd.user.services
        ++ lib.concatMap (home: credentials home.systemd.user.services) (
          lib.attrValues config.home-manager.users
        )
        ++ lib.optional config.services.tailscale.enable config.services.tailscale.authKeyFile
        ++ lib.optional config.sinnix.backup.enable config.sinnix.secrets.paths.borg-passphrase
        ++ lib.optionals (sinex.enable or false) (
          [
            sinex.nats.daemonPasswordFile
            sinex.session.passwordFile
          ]
          ++ lib.optional ((sinex.backup.repository or null) != null) sinex.backup.passwordFile
          ++ lib.optional ((sinex.exclude."code.github" or null) == null) (
            sinex.sources."code.github".options.token_file or null
          )
        );
      names =
        map (lib.removePrefix "/run/agenix/") (
          lib.filter (path: path != null && lib.hasPrefix "/run/agenix/" path) required
        )
        ++ lib.optional (
          config.services.openssh.enable
          && lib.elem "/run/sinnix/authorized_keys/%u" config.services.openssh.authorizedKeysFiles
        ) "phone-authorized-key";
      missing = lib.subtractLists (lib.attrNames secretDeclarations) (lib.unique names);
    in
    {
      system.checks =
        lib.optional (config.sinnix.secrets.enable && (secretDeclarations == { } || missing != [ ]))
          (
            pkgs.runCommand "secret-declarations-present" { } ''
              echo ${
                lib.escapeShellArg (
                  "${host}: check SINNIX_SECRET_DECLARATIONS. "
                  + (
                    if secretDeclarations == { } then
                      "No private secrets map."
                    else
                      "Missing required secrets: ${lib.concatStringsSep ", " missing}."
                  )
                  + " Use ${command}."
                )
              } >&2
              exit 1
            ''
          );
    };
in
{
  inherit extendedLib requireSecretDeclarations;

  # Same specialArgs every host is evaluated with directly (mkFeatureModule,
  # mkServiceModule, helpers.data, and the sinnix-extended `lib`).
  specialArgs = mkSharedSpecialArgs inputs // {
    lib = extendedLib;
    secretDeclarations =
      if hostInput ? files then
        (import ./host-input.nix).declarations hostInput.files
      else
        import ./secret-declarations.nix { };
    privateFacts = hostInput.facts or (import ./private-facts.nix { });
  };

  hosts = {
    sinnix-prime = baseModules ++ [
      revisionModule
      requireSecretDeclarations
      ../modules/default.nix
      { imports = [ ../hosts/sinnix-prime ]; }
    ];

    sinnix-ethereal = baseModules ++ [
      revisionModule
      requireSecretDeclarations
      inputs.disko.nixosModules.disko
      ../modules/default.nix
      { imports = [ ../hosts/sinnix-ethereal ]; }
    ];
  };
}
