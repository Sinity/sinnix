# Interactive disk isolation

Chrome uses its persistent `~/.config/chrome-ws` profile and two private tmpfs mounts declared by `modules/features/desktop/browser.nix`:

| Purpose                 | Path                       | File-data limit | Behavior                                                                                |
| ----------------------- | -------------------------- | --------------- | --------------------------------------------------------------------------------------- |
| HTTP and generated code | `/run/sinnix-chrome-cache` | 512 MiB         | Chrome targets 192 MiB per cache. The filesystem bounds aggregate data across profiles. |
| Temporary files         | `/run/sinnix-chrome-tmp`   | 512 MiB         | The wrapper sets `TMPDIR` for direct launches and the desktop entry.                    |

Chrome uses its disk cache preference for [generated code](https://chromium.googlesource.com/chromium/src/+/main/chrome/browser/chrome_content_browser_client.cc) as well as HTTP data. Two 256 MiB targets filled this mount. The two main caches now leave 128 MiB of nominal headroom for indexes, allocation overhead and eviction.

Both mounts allocate on demand, use `noswap`, and are accessible only to the configured desktop user. Maximum added file-data RAM is 1 GiB (3.1% of 32 GiB), plus filesystem metadata. Unused capacity consumes no file-data RAM. `noswap` prevents these files competing for the zram swap tier. See the [kernel tmpfs contract](https://docs.kernel.org/filesystems/tmpfs.html).

The temporary-files override removes Chrome's dependency on the user manager's agent-oriented `/mnt/nvme-1tb/development/scratch`. The mount keeps cache writes off the root SSD. Cache contents can be fetched again after reboot. Temporary allocations can fail at 512 MiB; monitor usage during large browser workloads. Downloads, profile databases, cookies, extension storage, shader caches and capture destinations retain their existing locations. Activation copies or deletes no existing browser files. Existing Chrome processes keep their original paths until a full normal browser exit and relaunch.

Realm's NVMe filesystem uses asynchronous discard. Btrfs coalesces freed data extents and issues discard outside transaction commit. [Btrfs mount options](https://btrfs.readthedocs.io/en/stable/Administration.html#mount-options)

## Verification

Source checks, without activation:

```sh
nix build --no-link -L .#checks.x86_64-linux.browser-ram-cache
nix build --no-link -L .#checks.x86_64-linux.sinnix-realm-discard
```

The browser fixture exercises the evaluated package override through both direct aliases and `sinnix-chrome`, including argument preservation and an inherited slow-disk `TMPDIR`. It checks the evaluated mount limits.

After a separately authorized activation, compare the installed revision with the integrated commit and inspect the new policy:

```sh
nixos-version --configuration-revision
findmnt --mountpoint /run/sinnix-chrome-cache -o TARGET,SOURCE,FSTYPE,SIZE,OPTIONS
findmnt --mountpoint /run/sinnix-chrome-tmp -o TARGET,SOURCE,FSTYPE,SIZE,OPTIONS
stat -c '%a %u %n' /run/sinnix-chrome-cache /run/sinnix-chrome-tmp
```

Expect tmpfs sizes of 512 MiB with `noswap`, mode 700 owned by the desktop UID.

After a full normal Chrome exit and relaunch through the installed package, use `chrome://version` to check `--disk-cache-dir=/run/sinnix-chrome-cache`, `--disk-cache-size=201326592`, and the original profile path. During normal browsing and the same sort of agent disk load, check open Chrome files and capacity:

```sh
df -B1 /run/sinnix-chrome-cache /run/sinnix-chrome-tmp
sudo python3 - <<'PY'
from pathlib import Path
import collections
import os
paths = collections.Counter()
for proc in Path('/proc').glob('[0-9]*'):
    try:
        if (proc / 'comm').read_text().strip() != 'chrome':
            continue
        for fd in (proc / 'fd').glob('*'):
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            for root in ('/run/sinnix-chrome-cache/', '/run/sinnix-chrome-tmp/', '/mnt/nvme-1tb/development/scratch/'):
                if target.startswith(root):
                    paths[root] += 1
    except OSError:
        continue
print(dict(paths))
assert not paths['/mnt/nvme-1tb/development/scratch/'], 'Chrome still has files open on Realm scratch'
PY
```

Repeat 50 ms D-state thread sampling with stacks and current syscall paths under high host IO PSI. Rank concurrent thread observations separately from elapsed wall time and from per-cgroup PSI. Attribute fsync/read/write descriptors at the time of the sample; a process-wide descriptor list captured earlier can become stale. For `openat`/`unlink`, inspect the pathname argument rather than inferring its filesystem from the profile path. Expected result: Chrome temporary-file operations no longer enter Btrfs on Realm. Low-pressure idle use and the static fixtures do not establish that result or prove operator-visible responsiveness under load.
