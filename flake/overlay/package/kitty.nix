# A recursive preview is a pipeline. The terminal must be able to slow
# down decoding, including after an input error or a very slow first image.
# recheck: drop when icat bounds decoded frames and unconsumed shared transfers
_: _final: prev: {
  kitty = prev.kitty.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ./icat-backpressure.patch ];
  });
}
