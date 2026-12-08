"""portman migrate: Convert an existing Arch Linux system from pacman to Portage (emerge).

Reads `/var/lib/pacman/local/*`, writes full Portage VDB entries under `/var/db/pkg/`,
populates `/var/lib/portage/world`, and configures `/etc/portage/` (profile, repos.conf,
make.conf, bashrc ALPM hook runner).
"""

from __future__ import annotations

import bz2
import hashlib
import json
import os
import stat
import time
from pathlib import Path

from portman.archdb import ArchPackage, build_virtual_providers, read_local_pacman_db
from portman.config import ARCH_CATEGORY, VIRTUAL_CATEGORY, PortmanConfig
from portman.repo_gen import compute_pkg_deps, _sanitize_license
from portman.version import (
    arch_pkg_to_pn,
    arch_provide_to_virtual_pn,
    arch_ver_to_pv,
)

DEFAULT_USE = "amd64 elibc_glibc kernel_linux"
DEFAULT_CHOST = "x86_64-pc-linux-gnu"


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _build_vdb_contents(files: list[str], root: Path = Path("/")) -> str:
    """Convert pacman local DB `%FILES%` paths into Portage VDB `CONTENTS` lines."""
    lines: list[str] = []
    for rel in files:
        rel_clean = rel.rstrip("/")
        if not rel_clean:
            continue
        abs_path = root / rel_clean
        try:
            st = os.lstat(abs_path)
        except OSError:
            continue

        mode = st.st_mode
        mtime = int(st.st_mtime)
        if stat.S_ISDIR(mode):
            lines.append(f"dir /{rel_clean}")
        elif stat.S_ISLNK(mode):
            try:
                target = os.readlink(abs_path)
            except OSError:
                continue
            lines.append(f"sym /{rel_clean} -> {target} {mtime}")
        elif stat.S_ISREG(mode):
            try:
                md5 = _file_md5(abs_path)
            except OSError:
                continue
            lines.append(f"obj /{rel_clean} {md5} {mtime}")
    return "\n".join(lines) + ("\n" if lines else "")


def _write_vdb_entry(
    vdb_dir: Path,
    category: str,
    pn: str,
    pvr: str,
    fields: dict[str, str],
    contents: str = "",
    install_script: str = "",
) -> None:
    pf = f"{pn}-{pvr}"
    pkg_dir = vdb_dir / category / pf
    pkg_dir.mkdir(parents=True, exist_ok=True)

    for key, val in fields.items():
        if val != "":
            (pkg_dir / key).write_text(val + "\n", encoding="utf-8")

    (pkg_dir / "CONTENTS").write_text(contents, encoding="utf-8")

    # Minimal environment.bz2 so Portage unmerge/query works cleanly
    env_text = (
        f'CATEGORY="{category}"\n'
        f'PF="{pf}"\n'
        f'PN="{pn}"\n'
        f'PVR="{pvr}"\n'
        f'EAPI="8"\n'
        f'SLOT="0"\n'
        f'CHOST="{DEFAULT_CHOST}"\n'
        f'USE="{DEFAULT_USE}"\n'
    )
    (pkg_dir / "environment.bz2").write_bytes(bz2.compress(env_text.encode("utf-8")))

    if install_script.strip():
        (pkg_dir / "arch.install").write_text(install_script, encoding="utf-8")


def write_portage_config(cfg: PortmanConfig) -> None:
    """Write `/etc/portage/` configuration files for portman."""
    conf_dir = cfg.portage_conf_dir
    conf_dir.mkdir(parents=True, exist_ok=True)

    # 1. make.profile symlink -> /var/db/repos/arch/profiles/arch
    profile_link = conf_dir / "make.profile"
    profile_target = cfg.arch_repo_dir / "profiles" / "arch"
    if profile_link.is_symlink() or profile_link.exists():
        if profile_link.is_dir() and not profile_link.is_symlink():
            raise RuntimeError(f"{profile_link} is a real directory; refusing to overwrite")
        profile_link.unlink()
    profile_link.symlink_to(profile_target)

    # 2. repos.conf/portman.conf (wired to native `emerge --sync` via sync-type = portman!)
    from portman.portage_sync import install_portage_sync_plugin

    install_portage_sync_plugin()

    # Disable Portage's built-in default [gentoo] repo so emerge --sync never tries Gentoo rsync
    default_repos_conf = Path("/usr/share/portage/config/repos.conf")
    if default_repos_conf.is_file():
        default_repos_conf.write_text(
            "# Replaced by portman (/etc/portage/repos.conf/portman.conf)\n"
            "[DEFAULT]\n"
            "main-repo = arch\n",
            encoding="utf-8",
        )

    repos_conf_dir = conf_dir / "repos.conf"
    repos_conf_dir.mkdir(parents=True, exist_ok=True)
    (repos_conf_dir / "portman.conf").write_text(
        "[DEFAULT]\n"
        "main-repo = arch\n\n"
        "[arch]\n"
        f"location = {cfg.arch_repo_dir}\n"
        "priority = 50\n"
        "sync-type = portman\n"
        "sync-uri = portman://arch\n"
        "auto-sync = yes\n\n"
        "[aur]\n"
        f"location = {cfg.aur_repo_dir}\n"
        "priority = 40\n"
        "sync-type = portman\n"
        "sync-uri = portman://aur\n"
        "auto-sync = yes\n",
        encoding="utf-8",
    )

    # 3. make.conf (zero-daemon design + preserve-libs for safe rolling .so upgrades!)
    features = ["preserve-libs", "-network-sandbox"]
    if cfg.container_mode:
        features.extend(
            [
                "-sandbox",
                "-usersandbox",
                "-userpriv",
                "-userfetch",
                "-pid-sandbox",
                "-ipc-sandbox",
                "-mount-sandbox",
                "-cgroup",
            ]
        )

    extra_container_conf = ""
    if cfg.container_mode:
        extra_container_conf = (
            'PORTAGE_USERNAME="root"\n'
            'PORTAGE_GRPNAME="root"\n'
            'PORTAGE_INST_UID="0"\n'
            'PORTAGE_INST_GID="0"\n'
            'INSTALL_MASK="/etc/hosts /etc/resolv.conf /etc/hostname"\n'
        )

    proxy_lines = ""
    for pvar in ("http_proxy", "https_proxy", "no_proxy"):
        if pval := os.environ.get(pvar):
            proxy_lines += f'{pvar}="{pval}"\n'

    ncpu = os.cpu_count() or 2
    (conf_dir / "make.conf").write_text(
        "# Auto-generated by portman migrate\n"
        'COMMON_FLAGS="-O2 -pipe"\n'
        'CFLAGS="${COMMON_FLAGS}"\n'
        'CXXFLAGS="${COMMON_FLAGS}"\n'
        f'MAKEOPTS="-j{ncpu}"\n\n'
        f'FEATURES="{" ".join(features)}"\n'
        'ACCEPT_LICENSE="*"\n'
        'PORTDIR="/var/db/repos/arch"\n'
        'DISTDIR="/var/cache/distfiles"\n'
        'PKGDIR="/var/cache/binpkgs"\n'
        r'FETCHCOMMAND="curl -4 -fSL -o \"\${DISTDIR}/\${FILE}\" \"\${URI}\""' + "\n"
        r'RESUMECOMMAND="curl -4 -fSL -C - -o \"\${DISTDIR}/\${FILE}\" \"\${URI}\""' + "\n"
        f"{proxy_lines}"
        f"{extra_container_conf}",
        encoding="utf-8",
    )

    # 4. /etc/portage/bashrc -> scan ELF NEEDED for preserve-libs & 100% ALPM hooks bridge
    (conf_dir / "bashrc").write_text(
        "# Auto-generated by portman: ELF NEEDED.ELF.2 scanner + 100% alpm-hooks(5) bridge\n"
        "post_src_install() {\n"
        '    if command -v portman >/dev/null 2>&1 && [[ -n "${PORTAGE_BUILDDIR:-}" && -d "${ED:-}" ]]; then\n'
        '        if [[ ! -s "${PORTAGE_BUILDDIR}/build-info/NEEDED.ELF.2" ]]; then\n'
        '            portman _scan-elf "${ED}" "${PORTAGE_BUILDDIR}/build-info/NEEDED.ELF.2" || true\n'
        "        fi\n"
        "    fi\n"
        "}\n"
        "pre_pkg_preinst() {\n"
        '    if command -v portman >/dev/null 2>&1; then\n'
        '        portman hooks trigger --phase preinst --cpv "${CATEGORY}/${PF}" \\\n'
        '            --image-dir "${ED:-}" --arch-pkgname "${ARCH_PKGNAME:-${PN}}" \\\n'
        '            || die "ALPM PreTransaction hook aborted transaction"\n'
        "    fi\n"
        "}\n"
        "pre_pkg_prerm() {\n"
        '    if command -v portman >/dev/null 2>&1; then\n'
        '        portman hooks trigger --phase prerm --cpv "${CATEGORY}/${PF}" \\\n'
        '            || die "ALPM PreTransaction hook aborted transaction"\n'
        "    fi\n"
        "}\n"
        "post_pkg_postinst() {\n"
        '    if command -v portman >/dev/null 2>&1; then\n'
        '        portman hooks trigger --phase postinst --cpv "${CATEGORY}/${PF}" || true\n'
        "    fi\n"
        "}\n"
        "post_pkg_postrm() {\n"
        '    if command -v portman >/dev/null 2>&1; then\n'
        '        portman hooks trigger --phase postrm --cpv "${CATEGORY}/${PF}" || true\n'
        "    fi\n"
        "}\n",
        encoding="utf-8",
    )

    # 5. Install pure-Python /usr/bin/scanelf shim if pax-utils scanelf is not installed
    # (prevents Portage from disabling preserve-libs / PROVIDES checks on Arch Linux)
    scanelf_bin = Path("/usr/bin/scanelf")
    if not scanelf_bin.exists():
        scanelf_bin.write_text(
            "#!/bin/sh\n"
            'exec portman _scanelf "$@"\n',
            encoding="utf-8",
        )
        scanelf_bin.chmod(0o755)

    # Ensure standard Portage cache/tmp directories exist
    for d in (
        Path("/var/cache/distfiles"),
        Path("/var/cache/binpkgs"),
        Path("/var/tmp/portage"),
        Path("/var/lib/portage"),
        cfg.vdb_dir / ARCH_CATEGORY,
        cfg.vdb_dir / VIRTUAL_CATEGORY,
    ):
        d.mkdir(parents=True, exist_ok=True)


def migrate_from_pacman(cfg: PortmanConfig, *, retire_pacman: bool = False) -> dict[str, int]:
    """Migrate `/var/lib/pacman/local` into Portage VDB + `@world` and configure `/etc/portage`."""
    local_pkgs = read_local_pacman_db(cfg.pacman_local_dir)
    if not local_pkgs:
        raise RuntimeError(f"No packages found in {cfg.pacman_local_dir}")

    # Load repo index & virtual providers (so RDEPENDs match repo metadata accurately)
    known_packages: set[str] = set(local_pkgs.keys())
    official_names: set[str] = set()
    virtual_providers: dict[str, list[str]] = {}

    idx_file = cfg.state_dir / "arch_index.json"
    if idx_file.is_file():
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
        official_names = {rec["arch_name"] for rec in idx.values()}
        known_packages |= official_names

    vp_file = cfg.state_dir / "virtual_providers.json"
    if vp_file.is_file():
        virtual_providers = json.loads(vp_file.read_text(encoding="utf-8"))

    local_virt = build_virtual_providers(local_pkgs)
    for k, v in local_virt.items():
        if k not in virtual_providers:
            virtual_providers[k] = list(v)
        else:
            for item in v:
                if item not in virtual_providers[k]:
                    virtual_providers[k].append(item)

    world_atoms: list[str] = []
    migrated_count = 0
    counter = int(time.time())

    for pkg in local_pkgs.values():
        is_official = pkg.name in official_names
        rdepend, bdepend, iuse, _ = compute_pkg_deps(
            pkg, known_packages, virtual_providers, is_official_bin=is_official
        )
        pn = arch_pkg_to_pn(pkg.name)
        pvr = arch_ver_to_pv(pkg.version, include_revision=True)
        repo_name = "arch" if is_official else "aur"
        counter += 1

        fields = {
            "CATEGORY": ARCH_CATEGORY,
            "PF": f"{pn}-{pvr}",
            "EAPI": "8",
            "SLOT": "0",
            "KEYWORDS": "amd64",
            "CHOST": DEFAULT_CHOST,
            "USE": DEFAULT_USE,
            "IUSE": iuse,
            "RDEPEND": rdepend,
            "BDEPEND": bdepend,
            "DESCRIPTION": pkg.desc or f"Arch Linux package {pkg.name}",
            "HOMEPAGE": pkg.url or "https://archlinux.org/",
            "LICENSE": _sanitize_license(pkg.licenses),
            "SIZE": str(pkg.isize),
            "BUILD_TIME": str(pkg.builddate or int(time.time())),
            "COUNTER": str(counter),
            "repository": repo_name,
            "ARCH_PKGNAME": pkg.name,
            "ARCH_VER": pkg.version,
        }
        from portman.elfscan import build_needed_elf2_for_files

        contents = _build_vdb_contents(pkg.files)
        needed_elf2 = build_needed_elf2_for_files(pkg.files)
        _write_vdb_entry(
            cfg.vdb_dir,
            ARCH_CATEGORY,
            pn,
            pvr,
            fields,
            contents=contents,
            install_script=pkg.install_script,
        )
        if needed_elf2:
            (cfg.vdb_dir / ARCH_CATEGORY / f"{pn}-{pvr}" / "NEEDED.ELF.2").write_text(
                needed_elf2, encoding="utf-8"
            )
        migrated_count += 1

        # Explicitly installed packages (pacman REASON == 0) belong in @world
        if pkg.reason == 0:
            world_atoms.append(f"{ARCH_CATEGORY}/{pn}")

    # Materialize satisfied `virtual/arch-*` entries into VDB so Portage knows they're already met
    virt_count = 0
    seen_vpns: set[str] = set()
    for token, plist in virtual_providers.items():
        # Check if any installed package satisfies this provide
        installed_satisfiers = [p for p in plist if p in local_pkgs]
        if not installed_satisfiers:
            continue
        vpn = arch_provide_to_virtual_pn(token)
        if vpn in seen_vpns:
            continue
        seen_vpns.add(vpn)

        atoms = [f"{ARCH_CATEGORY}/{arch_pkg_to_pn(p)}" for p in dict.fromkeys(plist)]
        rdep = atoms[0] if len(atoms) == 1 else f"|| ( {' '.join(atoms)} )"
        counter += 1
        _write_vdb_entry(
            cfg.vdb_dir,
            VIRTUAL_CATEGORY,
            vpn,
            "1",
            {
                "CATEGORY": VIRTUAL_CATEGORY,
                "PF": f"{vpn}-1",
                "EAPI": "8",
                "SLOT": "0",
                "KEYWORDS": "amd64",
                "CHOST": DEFAULT_CHOST,
                "USE": DEFAULT_USE,
                "RDEPEND": rdep,
                "DESCRIPTION": f"Arch virtual provide for {token}",
                "COUNTER": str(counter),
                "repository": "arch",
            },
        )
        virt_count += 1

    # Write /var/lib/portage/world
    cfg.world_file.parent.mkdir(parents=True, exist_ok=True)
    sorted_world = sorted(set(world_atoms))
    cfg.world_file.write_text("\n".join(sorted_world) + "\n", encoding="utf-8")

    # Configure /etc/portage
    write_portage_config(cfg)

    # Optionally retire pacman binary
    if retire_pacman:
        pacman_bin = Path("/usr/bin/pacman")
        pacman_bak = Path("/usr/bin/pacman.portman-retired")
        if pacman_bin.is_file() and not pacman_bak.exists():
            pacman_bin.rename(pacman_bak)
            pacman_bin.write_text(
                "#!/bin/sh\n"
                'echo "pacman has been replaced by portman (emerge)." >&2\n'
                'echo "Use: emerge -av arch/<pkg>  |  emerge -avuDN @world" >&2\n'
                "exit 1\n",
                encoding="utf-8",
            )
            pacman_bin.chmod(0o755)

    return {
        "migrated_packages": migrated_count,
        "virtuals_registered": virt_count,
        "world_entries": len(sorted_world),
    }
