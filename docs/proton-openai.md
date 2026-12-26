# Proton/OpenAI scoped egress

The temporary workstation Proton/OpenAI tunnel and loopback proxy were removed
from Sinnix; desktop Chrome, ChatGPT, and Codex use ordinary direct egress.

## Rooted Android phone

`pkgs/phone-openai-vpn/route.sh` creates a kernel WireGuard interface and routes
only the installed `com.openai.chatgpt` UID through table 201. It derives the
UID from Package Manager at each start. Tailscale keeps the Android VPN slot,
and other applications keep their existing routes. Interface-scoped IPv4
masquerading handles source addresses retained by Android's network service.
App IPv6 is terminal because the phone kernel does not provide IPv6 NAT.
Android's VPN routing carries ChatGPT's queries to Tailscale's DNS resolver
whenever Tailscale installs its route. If Tailscale is unavailable, an output
rule blocks the app's resolver packets from leaving through a non-VPN
interface. Internet destinations use the Proton tunnel.

The phone needs root, kernel WireGuard support, and `wireguard-tools` in the
existing Sinnix Debian chroot. Use a separate Proton-generated profile from
the desktop's profile. The root-only deployment lives in
`/data/adb/sinnix/proton-openai/`: `profile.conf` mode 0600 and `route.sh`
mode 0700. `service.sh` is installed as
`/data/adb/service.d/sinnix-proton-openai.sh` mode 0700. Magisk invokes it
once at boot and retains errors in that private directory's `boot.log`.

With an explicitly selected ADB device, root can invoke `route.sh up`,
`route.sh status`, or `route.sh down`. Down intentionally restores ordinary
ChatGPT routing; a failed tunnel while enabled keeps the app's terminal
routes. Redeploy the tracked scripts when changing them. Verify both a request
under the app UID and an ordinary request, plus an outage test and invocation
of the boot hook. A successful hook invocation does not verify a reboot.
