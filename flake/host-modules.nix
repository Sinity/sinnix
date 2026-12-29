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
    {
      system.checks = lib.optional (config.sinnix.secrets.enable && secretDeclarations == { }) (
        pkgs.runCommand "secret-declarations-present" { } ''
          echo "This system was evaluated without the private secrets map (SINNIX_SECRET_DECLARATIONS)" >&2
          echo "and would leave out every step that installs a secret. Build it with the declared" >&2
          echo "build-system, switch, boot or test-system command, or set the variable and pass --impure." >&2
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
