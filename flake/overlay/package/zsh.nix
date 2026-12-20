# Intermediate wildcard components build a directory list before descending.
# recheck: drop when upstream Zsh grows the scanner buffer in linear space
# (proposed upstream as https://github.com/zsh-users/zsh/pull/190).
_: _final: prev: {
  zsh = prev.zsh.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ./zsh-glob.patch ];
  });
}
