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
in
{
  inherit extendedLib;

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
      ../modules/default.nix
      { imports = [ ../hosts/sinnix-prime ]; }
    ];

    sinnix-ethereal = baseModules ++ [
      revisionModule
      inputs.disko.nixosModules.disko
      ../modules/default.nix
      { imports = [ ../hosts/sinnix-ethereal ]; }
    ];
  };
}
