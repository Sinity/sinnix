# The owner's recipe, built in the shared package set on its default Python.
{ inputs, ... }:
final: prev: {
  inherit (inputs.yt-polisher.overlays.default final prev) yt-polisher;
}
