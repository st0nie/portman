# portman

Run **Gentoo Portage (`emerge`)** natively on **Arch Linux** — replacing `pacman`, using **AUR as a Portage overlay (`::aur`)**, and installing **Arch official `.pkg.tar.zst` packages as a zero-daemon binary cache** by default (`USE="-source"`), with instant per-package opt-in to source compilation (`USE="source"`).

## One-Click Install (Arch Linux x86_64)

```bash
# Install isolated Portage 3.0.83 runtime + portman, sync Arch repos & migrate VDB
curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/install.sh | sudo bash

# Or install and immediately retire /usr/bin/pacman (replaces it with a read-only VDB query shim):
curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/install.sh | sudo bash -s -- --retire-pacman
```

### Upgrading `portman` Itself

`portman` supports safe in-place self-updates (atomic source swap with automatic rollback on syntax/post-update error, refreshing the Portage sync plugin, `arch.eclass`, portman-managed `bashrc`, and CLI wrappers without touching your `make.conf`, `repos.conf`, `@world`, or VDB):

```bash
# Check if an update is available
portman self-update --check

# Upgrade portman itself in place
sudo portman self-update

# Also upgrade the isolated Gentoo Portage runtime under /opt/portman (e.g. 3.0.83 -> 3.0.84)
sudo portman self-update --portage-version 3.0.84
```

Re-running `install.sh` on an already-migrated system (even with `pacman` retired) is also safe — it automatically detects the existing installation and performs an in-place upgrade without re-running `migrate`.

### Safe Rollback / One-Click Uninstall (Back to `pacman` Anytime)

Changed your mind? `portman` supports **lossless migration back to `pacman`** — every package you installed or upgraded via `emerge` is exported back into `/var/lib/pacman/local`, `/usr/bin/pacman` is restored, and `pacman -Dk` verifies database integrity:

```bash
# Option 1: Export VDB back to pacman & completely uninstall portman + Portage
curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/uninstall.sh | sudo bash

# Option 2: Just roll back to pacman while keeping portman installed
sudo portman rollback
```

> [!IMPORTANT]
> `install.sh` snapshots an isolated Python + Portage runtime under `/opt/portman` so future Arch rolling Python minor upgrades (e.g. `3.14 → 3.15`) never break `emerge` or `portman`. Test in a container or VM first before migrating a daily-driver host.

## Key Features

| Capability | Implementation |
|---|---|
| **Official Arch Repo (`::arch`)** | Syncs Arch `core.db` / `extra.db` (15,600+ packages) into `/var/db/repos/arch` with PMS-compliant names/versions (order-preserving epoch & decimal `pkgrel`), `virtual/` provides (including `.so` sonames), Arch `%GROUPS%` → Portage `@sets`, `merged-usr` profile, and pre-built `md5-cache`. |
| **Native `emerge --sync`** | Installs `portage.sync.modules.portman` (`sync-type = portman`) so `emerge --sync` natively updates both `::arch` and `::aur`. |
| **Zero-Daemon Binary Cache (`USE="-source"`)** | Official `::arch` ebuilds gate `BDEPEND` behind `source? ( ... )`. By default, `arch.eclass` fetches the official `.pkg.tar.zst` + `.sig`, verifies both **SHA256** and **Arch PGP signature (`gpgv` + `archlinux-keyring`)**, and extracts straight into `${ED}`. |
| **Full `PKGBUILD(5)` Source Builds (`USE="source"` & `::aur`)** | No `makepkg` or `pacman` needed, with `-network-sandbox` enabled for AUR builds that fetch crates/modules. Supports all checksums (`b2sums`/`sha512sums`/`sha256sums`/`md5sums` + `validpgpkeys`), `git+` (`#tag=`/`#commit=`/`#branch=`/`?signed`), `options=(!lto !buildflags !makeflags !libtool !staticlibs !emptydirs)`, dynamic `pkgver()`, split packages, Portage `CFLAGS`/`package.env`, and `/etc/portage/patches` (`eapply_user`). |
| **`%REPLACES%` Migration** | Unambiguous 1-to-1 renames generate Portage `profiles/updates/` `move` directives (850+ rules); versioned/coexisting replacements emit EAPI 8 soft blockers (`!`). |
| **100% `alpm-hooks(5)` Parity** | Supports `PreTransaction`/`PostTransaction`, `Install`/`Upgrade`/`Remove`, `AbortOnFail`, `Depends`, `NeedsTargets`, `/dev/null` masking, `cwd="/"`, and **transaction-level deduplication** (each hook runs once at the end of an `emerge` transaction). |
| **Virtual Provider Selection (`eselect`)** | Gentoo-native `eselect provider list/show/set/unset <virtual>` (by index or name), `eselect repository list`, and `eselect profile show`, persisted in `/etc/portage/portman-providers.conf`. |
| **`preserve-libs` Without `pax-utils`** | Pure-Python ELF64/ELF32 scanner (`elfscan.py` + `/usr/bin/scanelf` shim) populates `NEEDED.ELF.2` so Portage preserves `.so` libraries across rolling soname bumps (e.g. `openssl 3 → 4`). |

## Everyday Usage

```bash
# Sync Arch official repos & tracked AUR packages
emerge --sync

# Rolling upgrade (uses SHA256 + PGP verified official Arch binaries)
emerge -avuDN @world

# Install an official Arch package (instant binary cache)
emerge -av arch/jq

# Compile ANY official Arch package from upstream Arch GitLab PKGBUILD with custom flags/patches
USE="source" CFLAGS="-O3 -march=native -pipe" emerge -av arch/tree
# Or permanently in /etc/portage/package.use:
#   arch/mesa source

# Install ANY AUR package directly — portman auto-fetches AUR metadata into ::aur on demand!
emerge -av pfetch
emerge -av arch/tty-clock::aur

# Select / pin a virtual package provider (Gentoo eselect style!)
eselect provider list jack
eselect provider set jack 2              # by index number (or `pipewire-jack`)
eselect provider show jack
eselect repository list

# Manage /etc config changes & clean orphans
dispatch-conf
emerge --depclean
```

## Adding Third-Party Arch Repositories (ArchLinuxCN, Chaotic-AUR, multilib, etc.)

No presets or extra config files needed — just drop a standard Gentoo `/etc/portage/repos.conf/<name>.conf` file with `sync-type = portman` and an HTTP/HTTPS `sync-uri`!

For example, to add **ArchLinuxCN** (`/etc/portage/repos.conf/archlinuxcn.conf`):

```ini
[archlinuxcn]
location = /var/db/repos/archlinuxcn
priority = 45
sync-type = portman
sync-uri = https://mirrors.ustc.edu.cn/archlinuxcn/$arch
# Optional fallback mirrors (space-separated):
sync-portman-mirrors = https://mirrors.aliyun.com/archlinuxcn/$arch https://repo.archlinuxcn.org/$arch
sync-portman-keyring = /usr/share/pacman/keyrings/archlinuxcn.gpg
sync-portman-verify-sig = yes
# Optional: PKGBUILD sources when building ::archlinuxcn packages with USE="source"
# Supports `git-subdir+<monorepo_url>::<subpath>` sparse checkout & per-pkg git URLs (auto-falls back to AUR):
sync-portman-pkgbuild-uri = git-subdir+https://github.com/archlinuxcn/repo.git::archlinuxcn/$pkgbase https://aur.archlinux.org/$pkgbase.git
auto-sync = yes
```

Then sync and install directly with `emerge`:

```bash
emerge --sync
emerge -av archlinuxcn-keyring   # Enables PGP .sig verification for ::archlinuxcn
emerge -av yay                   # Installs prebuilt binary from ::archlinuxcn (priority 45 > ::aur 40)!
```

The exact same syntax works for `multilib`, `chaotic-aur`, `cachyos`, or your own private Arch repo (supports `$repo` and `$arch` placeholders in `sync-uri`).

## Creating Local or Online Git `PKGBUILD` Overlays

Want to maintain your own custom or patched `PKGBUILD`s (locally or in a GitHub/GitLab repo, just like a Gentoo overlay)? Declare it in `/etc/portage/repos.conf/<name>.conf`:

**Local `PKGBUILD` overlay** (`/etc/portage/repos.conf/local.conf`):

```ini
[local]
location = /var/db/repos/local
priority = 60
sync-type = portman
sync-uri = file:///var/db/portman-local
auto-sync = yes
```

**Online Git `PKGBUILD` overlay** (`/etc/portage/repos.conf/my-overlay.conf`):

```ini
[my-overlay]
location = /var/db/repos/my-overlay
priority = 55
sync-type = portman
sync-uri = git+https://github.com/alice/my-pkgbuilds.git
# Optional: pin branch or scan a subdirectory (also supports `git+<url>::<subdir>`)
# sync-portman-branch = main
# sync-portman-subdir = packages
auto-sync = yes
```

Put your `PKGBUILD` folders at `<root>/<pkg>/PKGBUILD` (or nested as `<root>/<cat>/<pkg>/PKGBUILD`), with any local source files or patches right next to `PKGBUILD`:

```bash
/var/db/portman-local/
├── my-tool/
│   ├── PKGBUILD
│   └── my-tool.sh
└── kernel/
    └── linux-custom/
        ├── PKGBUILD
        └── config
```

Then sync and emerge as usual — with `priority > 50` (`::arch`), your overlay `PKGBUILD`s can also cleanly override official or AUR packages:

```bash
emaint sync -r my-overlay   # or `emerge --sync`
emerge -av my-tool
```

## Reproducible Podman E2E Test Suites

```bash
# 1. Build Arch + Portage 3.0.83 base test image
podman build -t portman-test-base -f Containerfile .

# 2. Core E2E: 15,620 pkg validation, migrate, retire pacman, emerge --sync,
#    official binary install, AUR overlay install, unmerge
podman run --rm --tmpfs /var/db/repos:rw,size=512m \
  -v "$(pwd):/workspace:ro" -e PORTMAN_CONTAINER=1 \
  localhost/portman-test-base:latest bash /workspace/tests/e2e_podman.sh

# 3. Cross-month rolling upgrade stress test (51 core packages incl. glibc, openssl 3->4,
#    curl, systemd, preserve-libs, PGP .sig, deduplicated ALPM hooks, virtual providers)
podman build -t portman-upgrade-test -f Containerfile.upgrade-test .
podman run --rm --tmpfs /var/db/repos:rw,size=512m \
  -v "$(pwd):/workspace:ro" -e PORTMAN_CONTAINER=1 \
  localhost/portman-upgrade-test:latest bash /workspace/tests/e2e_rolling_upgrade.sh

# 4. Official C package source build test (`USE="source" CFLAGS="-O3 -pipe" emerge arch/tree`)
podman run --rm --tmpfs /var/db/repos:rw,size=512m \
  -v "$(pwd):/workspace:ro" -e PORTMAN_CONTAINER=1 \
  localhost/portman-test-base:latest bash /workspace/tests/e2e_source_build.sh
```
