# The package's generated tool manifest must match its running tool schemas.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
    in
    {
      checks = lib.optionalAttrs (system == "x86_64-linux") {
        agent-gateway-claude =
          let
            host = inputs.self.nixosConfigurations.sinnix-prime.config;
            proxy = host.systemd.services.sinnix-claude-proxy;
            funnel = host.systemd.services.sinnix-claude-funnel;
          in
          assert lib.hasSuffix "unix:${proxy.environment.CLAUDE_SOCKET}" funnel.serviceConfig.ExecStart;
          assert proxy.serviceConfig.User == host.sinnix.user.name;
          pkgs.runCommand "agent-gateway-claude"
            {
              nativeBuildInputs = [
                pkgs.caddy
                pkgs.curl
              ];
            }
            ''
              export HOME=$TMPDIR CLAUDE_SOCKET=$TMPDIR/edge.sock MCP_SOCKET=$TMPDIR/backend.sock
              export CLAUDE_VERIFIER=$TMPDIR/verifier
              echo "claude $(caddy hash-password --plaintext fixture --bcrypt-cost 5)" > "$CLAUDE_VERIFIER"
              caddy run --config ${../../modules/services/agent-gateway.Caddyfile} --adapter caddyfile &
              pid=$!
              trap 'kill "$pid"' EXIT
              for i in {1..100}; do [ ! -S "$CLAUDE_SOCKET" ] || break; sleep 0.05; done
              status() {
                curl --unix-socket "$CLAUDE_SOCKET" -sS -o /dev/null -w '%{http_code}' "$@"
              }
              for method in GET POST DELETE; do
                test "$(status -X "$method" http://localhost/mcp)" = 401
              done
              test "$(status -u claude:wrong http://localhost/mcp)" = 401
              test "$(status -u claude:fixture http://localhost/other)" = 404
              # Only a valid credential should reach the absent backend.
              test "$(status -u claude:fixture http://localhost/mcp)" = 502
              touch "$out"
            '';

        agent-gateway-runtime =
          pkgs.runCommand "agent-gateway-runtime-check"
            {
              nativeBuildInputs = [ pkgs.python3 ];
              gatewayPackage = inputs.self.packages.${system}.sinnix-agent-gateway;
            }
            ''
              python ${./gateway-runtime-path.py} "$gatewayPackage/bin/sinnix-agent-gateway"
              touch "$out"
            '';

        agent-gateway-manifest =
          pkgs.runCommand "agent-gateway-manifest-check"
            {
              nativeBuildInputs = [
                inputs.self.packages.${system}.sinnix-agent-gateway
                pkgs.jq
              ];
              gatewayPackage = inputs.self.packages.${system}.sinnix-agent-gateway;
            }
            ''
              export HOME="$TMPDIR/home"
              mkdir -p "$HOME"
              jq -n --arg state "$TMPDIR/state" --arg manifest "$gatewayPackage/share/sinnix-agent-gateway/manifest.json" \
                '{stateDir:$state,packageManifestPath:$manifest}' > "$TMPDIR/config.json"
              sinnix-agent-gateway --config "$TMPDIR/config.json" manifest-check
              touch "$out"
            '';
      };
    };
}
