# Private, non-secret deployment facts (tailnet addresses and domain): not
# credentials, but not for this public source either. Live host builds read
# the operator's file through this narrow impure seam; pure evaluations get
# an empty set and consumers fall back to their public defaults.
{
  factsPath ? builtins.getEnv "SINNIX_PRIVATE_FACTS",
}:
if factsPath == "" then
  { }
else
  let
    facts = builtins.fromJSON (builtins.readFile factsPath);
  in
  if builtins.isAttrs facts then facts else throw "SINNIX_PRIVATE_FACTS must hold a JSON object"
