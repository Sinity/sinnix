{
  pkgs,
  lib,
  privateFacts,
  ...
}:
let
  tailnet = privateFacts.tailnet or { };
in
{
  system.stateVersion = "24.05";

  environment.packages = with pkgs; [
    bat
    curl
    fd
    file
    git
    htop
    jq
    mosh
    openssh
    ripgrep
    rsync
    tmux
    tree
    unzip
    wget
    zip
  ];

  environment.sessionVariables = {
    EDITOR = "nvim";
    PAGER = "less -FR";
  };

  android-integration = {
    am.enable = true;
    termux-open.enable = true;
    termux-open-url.enable = true;
    termux-reload-settings.enable = true;
  };

  # The userland resolver has no MagicDNS; the address comes from the
  # private facts that `sinnix-phone nix-switch` supplies.
  networking.hosts = lib.optionalAttrs (tailnet ? primeAddress) {
    ${tailnet.primeAddress} = [
      "sinnix-prime"
    ]
    ++ lib.optional (tailnet ? domain) "sinnix-prime.${tailnet.domain}";
  };

  home-manager.config = {
    home.stateVersion = "24.05";

    programs = {
      bash = {
        enable = true;
        shellAliases = {
          l = "ls -lah";
          prime = "ssh sinnix-prime";
        };
      };
      git.enable = true;
      neovim = {
        enable = true;
        defaultEditor = true;
        withPython3 = false;
        withRuby = false;
      };
    };
  };
}
