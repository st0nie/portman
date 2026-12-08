"""Portage repository generator for Arch official repos (::arch) and AUR overlay (::aur).

Generates:
  - /var/db/repos/arch/
      profiles/repo_name, profiles/categories, profiles/arch/ (merged-usr profile)
      metadata/layout.conf
      eclass/arch.eclass
      arch/<pn>/<pn>-<pvr>.ebuild
      virtual/<vpn>/<vpn>-1.ebuild
      metadata/md5-cache/{arch,virtual}/...
  - /var/db/repos/aur/
      profiles/repo_name, metadata/layout.conf (masters = arch)
      arch/<pn>/<pn>-<pvr>.ebuild
      metadata/md5-cache/arch/...
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from portman.archdb import ArchPackage, build_virtual_providers
from portman.config import (
    ARCH_CATEGORY,
    VIRTUAL_CATEGORY,
    PortmanConfig,
    load_custom_repos,
)
from portman.version import (
    arch_dep_to_portage_atom,
    arch_pkg_to_pn,
    arch_provide_to_virtual_pn,
    arch_ver_to_pv,
)

ECLASS_SOURCE = Path(__file__).parent / "eclass" / "arch.eclass"


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _escape_bash(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("\n", " ")
        .strip()
    )


def _sanitize_license(licenses: list[str]) -> str:
    """Convert Arch SPDX/custom license strings to a valid Portage LICENSE token."""
    # Portage LICENSE uses space-separated tokens matching [A-Za-z0-9+_.-]+
    # We keep a catch-all license entry `arch-license` registered in profiles/license_groups
    # or clean tokens so Portage never rejects unknown license strings.
    tokens: list[str] = []
    for lic in licenses:
        tok = re.sub(r"[^A-Za-z0-9+_.-]", "_", lic.strip())
        if tok and tok[0] not in ".-":
            tokens.append(tok)
    return " ".join(dict.fromkeys(tokens)) if tokens else "all-rights-reserved"


def _parse_optfeature(
    optdep: str,
    known_packages: set[str],
    virtual_providers: dict[str, list[str]],
) -> tuple[str, str] | None:
    """Parse Arch optdepend `'pkg: description'` -> `(portage_atom, description)` for Gentoo-style optfeature."""
    if ":" in optdep:
        dep_part, desc_part = optdep.split(":", 1)
        dep_part = dep_part.strip()
        desc_part = desc_part.strip()
    else:
        dep_part = optdep.strip()
        desc_part = ""
    if not dep_part:
        return None
    atom = arch_dep_to_portage_atom(dep_part, known_packages, virtual_providers)
    if not atom:
        # Optional dep may live in AUR or an unconfigured overlay; still format cleanly as arch/<pn>
        base_name = re.split(r"[<>=]", dep_part, maxsplit=1)[0].strip()
        if not base_name:
            return None
        atom = f"{ARCH_CATEGORY}/{arch_pkg_to_pn(base_name)}"
    return atom, desc_part


def compute_pkg_deps(
    pkg: ArchPackage,
    known_packages: set[str],
    virtual_providers: dict[str, list[str]],
    *,
    is_official_bin: bool | None = None,
) -> tuple[str, str, str, list[tuple[str, str]]]:
    """Compute `(RDEPEND, BDEPEND, IUSE, optfeatures)` for an ArchPackage.

    Arch `optdepends` are mapped to Gentoo-style `optfeature` notices in `pkg_postinst`
    rather than `IUSE`, matching Gentoo's `optfeature.eclass` semantics and preventing
    spurious `emerge -N` reinstalls whenever upstream tweaks optional dependencies.
    """
    rdeps: list[str] = []
    bdeps: list[str] = []
    iuse_flags: list[str] = []
    optfeatures: list[tuple[str, str]] = []

    self_pn = arch_pkg_to_pn(pkg.name)
    self_atom = f"{ARCH_CATEGORY}/{self_pn}"

    for dep in pkg.depends:
        atom = arch_dep_to_portage_atom(dep, known_packages, virtual_providers)
        if atom and atom != self_atom:
            rdeps.append(atom)

    # Note: Conflicts in Arch often include packages that are also in replaces/provides
    # (e.g. `coreutils` conflicting with old packages). Only emit blockers for known distinct packages.
    for conf in pkg.conflicts:
        atom = arch_dep_to_portage_atom(conf, known_packages, virtual_providers, is_blocker=True)
        if atom and atom != f"!{self_atom}":
            # Do not emit blocker on a virtual that this package itself provides!
            if atom.startswith(f"!{VIRTUAL_CATEGORY}/"):
                vpn = atom.split("/", 1)[1]
                provided_vpns = {
                    arch_provide_to_virtual_pn(p.split("=", 1)[0] if ".so" not in p else p)
                    for p in pkg.provides
                }
                if vpn in provided_vpns:
                    continue
            rdeps.append(atom)

    # Handle Arch %REPLACES% via EAPI 8 soft blockers (`!arch/<old>` or `!<=arch/<old>-<pv>`)
    # when the replaced target has a version constraint or still exists in known_packages.
    # (Unversioned 1-to-1 disappeared packages are also handled by `profiles/updates/` move rules.)
    for repl in pkg.replaces:
        atom = arch_dep_to_portage_atom(repl, known_packages, virtual_providers, is_blocker=True)
        if atom and atom != f"!{self_atom}":
            if atom.startswith(f"!{VIRTUAL_CATEGORY}/"):
                continue
            rdeps.append(atom)

    # Map Arch optdepends -> Gentoo-style optfeature entries (displayed via elog in pkg_postinst)
    seen_opt_atoms: set[str] = set()
    for opt in pkg.optdepends:
        parsed = _parse_optfeature(opt, known_packages, virtual_providers)
        if not parsed:
            continue
        atom, desc_part = parsed
        if atom != self_atom and atom not in seen_opt_atoms:
            seen_opt_atoms.add(atom)
            optfeatures.append((atom, desc_part))

    for mdep in pkg.makedepends:
        atom = arch_dep_to_portage_atom(mdep, known_packages, virtual_providers)
        if atom and atom != self_atom:
            bdeps.append(atom)

    # Per Arch Linux AUR / local PKGBUILD guidelines, source-only PKGBUILDs implicitly require `base-devel`.
    if not is_official_bin and "base-devel" in known_packages and self_atom != f"{ARCH_CATEGORY}/base-devel":
        bdeps.append(f"{ARCH_CATEGORY}/base-devel")

    if is_official_bin is None:
        is_official_bin = pkg.repo != "aur" and bool(pkg.filename)
    if is_official_bin:
        iuse_flags = ["source"]

    rdepend_str = " ".join(dict.fromkeys(rdeps))
    bdeps_unique = " ".join(dict.fromkeys(bdeps))
    if is_official_bin and bdeps_unique:
        bdepend_str = f"source? ( {bdeps_unique} )"
    else:
        bdepend_str = bdeps_unique
    iuse_str = " ".join(iuse_flags)
    return rdepend_str, bdepend_str, iuse_str, optfeatures


def _render_ebuild_and_cache(
    pkg: ArchPackage,
    rdepend: str,
    bdepend: str,
    iuse: str,
    eclass_md5: str,
    optfeatures: list[tuple[str, str]] | None = None,
) -> tuple[str, str, bytes, bytes]:
    """Return (pn, pvr, ebuild_bytes, md5_cache_bytes)."""
    pn = arch_pkg_to_pn(pkg.name)
    pvr = arch_ver_to_pv(pkg.version, include_revision=True)
    desc = _escape_bash(pkg.desc or f"Arch Linux package {pkg.name}")
    homepage = _escape_bash(pkg.url or "https://archlinux.org/")
    lic = _sanitize_license(pkg.licenses)

    bin_meta = ""
    if pkg.repo != "aur" and pkg.filename:
        bin_meta = (
            f'ARCH_FILENAME="{_escape_bash(pkg.filename)}"\n'
            f'ARCH_SHA256="{_escape_bash(pkg.sha256sum)}"\n'
        )

    opt_meta = ""
    if pkg.optdepends:
        raw_lines = "\n".join(f'\t"{_escape_bash(o)}"' for o in pkg.optdepends)
        opt_meta += f"ARCH_OPTDEPENDS=(\n{raw_lines}\n)\n"
    if optfeatures:
        feat_lines = "\n".join(
            f'\t"{_escape_bash(atom)}|{_escape_bash(fdesc)}"' for atom, fdesc in optfeatures
        )
        opt_meta += f"ARCH_OPTFEATURES=(\n{feat_lines}\n)\n"

    ebuild_text = (
        f"# Auto-generated by portman from Arch ({pkg.repo})\n"
        f"EAPI=8\n"
        f"inherit arch\n\n"
        f'ARCH_PKGNAME="{_escape_bash(pkg.name)}"\n'
        f'ARCH_PKGBASE="{_escape_bash(pkg.base)}"\n'
        f'ARCH_VER="{_escape_bash(pkg.version)}"\n'
        f'ARCH_REPO="{_escape_bash(pkg.repo)}"\n'
        f"{bin_meta}"
        f"{opt_meta}\n"
        f'DESCRIPTION="{desc}"\n'
        f'HOMEPAGE="{homepage}"\n'
        f'LICENSE="{lic}"\n'
        f'SLOT="0"\n'
        f'KEYWORDS="amd64"\n'
        f'IUSE="{iuse}"\n'
        f'RDEPEND="{rdepend}"\n'
        f'BDEPEND="{bdepend}"\n'
    )
    ebuild_bytes = ebuild_text.encode("utf-8")
    eb_md5 = _md5_bytes(ebuild_bytes)

    cache_entries: dict[str, str] = {
        "BDEPEND": bdepend,
        "DEFINED_PHASES": "compile install postinst prepare test unpack",
        "DESCRIPTION": pkg.desc.replace("\n", " ").strip() or f"Arch Linux package {pkg.name}",
        "EAPI": "8",
        "HOMEPAGE": pkg.url.replace("\n", " ").strip() or "https://archlinux.org/",
        "INHERIT": "arch",
        "IUSE": iuse,
        "KEYWORDS": "amd64",
        "LICENSE": lic,
        "PROPERTIES": "live",
        "RDEPEND": rdepend,
        "RESTRICT": "mirror network-sandbox strip",
        "SLOT": "0",
        "_eclasses_": f"arch\t{eclass_md5}",
        "_md5_": eb_md5,
    }
    cache_lines = [f"{k}={v}" for k, v in sorted(cache_entries.items()) if v != ""]
    cache_bytes = ("\n".join(cache_lines) + "\n").encode("utf-8")
    return pn, pvr, ebuild_bytes, cache_bytes


def _render_virtual_and_cache(
    provide_token: str,
    providers: list[str],
) -> tuple[str, str, bytes, bytes]:
    """Generate a `virtual/arch-*` ebuild with `|| ( arch/p1 arch/p2 ... )` RDEPEND."""
    vpn = arch_provide_to_virtual_pn(provide_token)
    pvr = "1"
    atoms = [f"{ARCH_CATEGORY}/{arch_pkg_to_pn(p)}" for p in dict.fromkeys(providers)]
    if len(atoms) == 1:
        rdepend = atoms[0]
    else:
        rdepend = f"|| ( {' '.join(atoms)} )"

    desc = _escape_bash(f"Arch virtual provide for {provide_token}")
    ebuild_text = (
        f"# Auto-generated by portman virtual provide\n"
        f"EAPI=8\n\n"
        f'DESCRIPTION="{desc}"\n'
        f'SLOT="0"\n'
        f'KEYWORDS="amd64"\n'
        f'RDEPEND="{rdepend}"\n'
    )
    ebuild_bytes = ebuild_text.encode("utf-8")
    eb_md5 = _md5_bytes(ebuild_bytes)

    cache_entries = {
        "DEFINED_PHASES": "-",
        "DESCRIPTION": f"Arch virtual provide for {provide_token}",
        "EAPI": "8",
        "KEYWORDS": "amd64",
        "RDEPEND": rdepend,
        "SLOT": "0",
        "_md5_": eb_md5,
    }
    cache_lines = [f"{k}={v}" for k, v in sorted(cache_entries.items()) if v != ""]
    cache_bytes = ("\n".join(cache_lines) + "\n").encode("utf-8")
    return vpn, pvr, ebuild_bytes, cache_bytes


def init_arch_profile(repo_dir: Path) -> None:
    """Create the self-contained Portage profile for Arch Linux (x86_64, merged-usr)."""
    profiles = repo_dir / "profiles"
    arch_prof = profiles / "arch"
    arch_prof.mkdir(parents=True, exist_ok=True)

    (profiles / "repo_name").write_text("arch\n", encoding="utf-8")
    (profiles / "categories").write_text(f"{ARCH_CATEGORY}\n{VIRTUAL_CATEGORY}\n", encoding="utf-8")
    (profiles / "arch.list").write_text("amd64\n", encoding="utf-8")
    (profiles / "eapi").write_text("8\n", encoding="utf-8")

    # Profile metadata for Arch Linux x86_64 merged-usr
    (arch_prof / "eapi").write_text("8\n", encoding="utf-8")
    (arch_prof / "make.defaults").write_text(
        'ARCH="amd64"\n'
        'ACCEPT_KEYWORDS="amd64"\n'
        'CHOST="x86_64-pc-linux-gnu"\n'
        'ABI="amd64"\n'
        'DEFAULT_ABI="amd64"\n'
        'MULTILIB_ABIS="amd64"\n'
        'LIBDIR_amd64="lib"\n'
        'SYMLINK_LIB="no"\n'
        'ELIBC="glibc"\n'
        'KERNEL="linux"\n'
        'USERLAND="GNU"\n'
        'USE="amd64 elibc_glibc kernel_linux"\n'
        'USE_EXPAND="ABI_X86"\n'
        'ABI_X86="64"\n'
        'PROFILE_ONLY_VARIABLES="ARCH ELIBC KERNEL USERLAND"\n'
        'CONFIG_PROTECT="/etc"\n'
        'CONFIG_PROTECT_MASK="/etc/ca-certificates /etc/fonts /etc/ssl/certs"\n',
        encoding="utf-8",
    )
    # Empty system set (installed packages are managed in @world from pacman migration)
    (arch_prof / "packages").write_text("# Managed via @world\n", encoding="utf-8")

    # Repository layout.conf (disable Manifests, enable md5-dict cache)
    meta_dir = repo_dir / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "layout.conf").write_text(
        "masters =\n"
        "cache-formats = md5-dict\n"
        "thin-manifests = true\n"
        "sign-manifests = false\n"
        "use-manifests = false\n",
        encoding="utf-8",
    )

    # Install arch.eclass
    eclass_dir = repo_dir / "eclass"
    eclass_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ECLASS_SOURCE, eclass_dir / "arch.eclass")


def init_aur_overlay(aur_dir: Path) -> None:
    """Initialize the ::aur Portage overlay structure (inherits from ::arch)."""
    (aur_dir / "profiles").mkdir(parents=True, exist_ok=True)
    (aur_dir / "metadata").mkdir(parents=True, exist_ok=True)
    (aur_dir / "profiles" / "repo_name").write_text("aur\n", encoding="utf-8")
    (aur_dir / "profiles" / "categories").write_text(
        f"{ARCH_CATEGORY}\n{VIRTUAL_CATEGORY}\n", encoding="utf-8"
    )
    (aur_dir / "metadata" / "layout.conf").write_text(
        "masters = arch\n"
        "cache-formats = md5-dict\n"
        "thin-manifests = true\n"
        "sign-manifests = false\n"
        "use-manifests = false\n",
        encoding="utf-8",
    )


def _write_if_changed(path: Path, data: bytes) -> None:
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def read_provider_prefs(conf_dir: Path) -> dict[str, str]:
    """Read user-pinned virtual provider preferences from `/etc/portage/portman-providers.conf`.

    Format:
      jack = pipewire-jack
      java-runtime = jre21-openjdk
    """
    prefs: dict[str, str] = {}
    pref_file = conf_dir / "portman-providers.conf"
    if not pref_file.is_file():
        return prefs
    for raw in pref_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (p.strip() for p in line.split("=", 1))
        if k and v:
            prefs[k] = v
    return prefs


def apply_provider_prefs(
    virtual_providers: dict[str, list[str]], prefs: dict[str, str]
) -> dict[str, list[str]]:
    """Reorder virtual provider lists so user-preferred providers come FIRST in `|| ( ... )`."""
    if not prefs:
        return virtual_providers
    for virt_name, preferred_pkg in prefs.items():
        if virt_name in virtual_providers:
            plist = virtual_providers[virt_name]
            if preferred_pkg in plist:
                plist.remove(preferred_pkg)
            plist.insert(0, preferred_pkg)
    return virtual_providers


def generate_arch_repo(
    cfg: PortmanConfig,
    official_pkgs: dict[str, ArchPackage],
    extra_known_names: set[str] | None = None,
) -> dict[str, dict]:
    """Generate the entire `::arch` Portage repository + `virtual/` provides + index JSON.

    Returns the serialized package index dict (used by portman-binhost).
    """
    repo_dir = cfg.arch_repo_dir
    init_arch_profile(repo_dir)

    eclass_md5 = _md5_bytes((repo_dir / "eclass" / "arch.eclass").read_bytes())
    known_packages = set(official_pkgs.keys()) | (extra_known_names or set())
    virtual_providers = apply_provider_prefs(
        build_virtual_providers(official_pkgs),
        read_provider_prefs(cfg.portage_conf_dir),
    )

    cache_arch_dir = repo_dir / "metadata" / "md5-cache" / ARCH_CATEGORY
    cache_virt_dir = repo_dir / "metadata" / "md5-cache" / VIRTUAL_CATEGORY
    cache_arch_dir.mkdir(parents=True, exist_ok=True)
    cache_virt_dir.mkdir(parents=True, exist_ok=True)

    # Track live files so stale versions from previous syncs can be cleaned
    live_arch_ebuilds: set[str] = set()
    index_records: dict[str, dict] = {}

    for pkg in official_pkgs.values():
        rdepend, bdepend, iuse, optfeatures = compute_pkg_deps(pkg, known_packages, virtual_providers)
        pn, pvr, eb_bytes, cache_bytes = _render_ebuild_and_cache(
            pkg, rdepend, bdepend, iuse, eclass_md5, optfeatures=optfeatures
        )
        pf = f"{pn}-{pvr}"
        cpv = f"{ARCH_CATEGORY}/{pf}"
        live_arch_ebuilds.add(pf)

        _write_if_changed(repo_dir / ARCH_CATEGORY / pn / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_arch_dir / pf, cache_bytes)

        index_records[cpv] = {
            "cpv": cpv,
            "pn": pn,
            "pvr": pvr,
            "arch_name": pkg.name,
            "arch_base": pkg.base,
            "arch_version": pkg.version,
            "repo": pkg.repo,
            "filename": pkg.filename,
            "csize": pkg.csize,
            "isize": pkg.isize,
            "sha256sum": pkg.sha256sum,
            "builddate": pkg.builddate,
            "desc": pkg.desc,
            "url": pkg.url,
            "license": _sanitize_license(pkg.licenses),
            "rdepend": rdepend,
            "bdepend": bdepend,
            "iuse": iuse,
        }

    # Generate virtual/ ebuilds for all Arch provides (including sonames)
    # Deduplicate by normalized virtual PN to avoid collisions
    virt_merged: dict[str, tuple[str, list[str]]] = {}
    for token, plist in virtual_providers.items():
        vpn = arch_provide_to_virtual_pn(token)
        if vpn not in virt_merged:
            virt_merged[vpn] = (token, list(plist))
        else:
            existing = virt_merged[vpn][1]
            for p in plist:
                if p not in existing:
                    existing.append(p)

    for vpn, (token, plist) in virt_merged.items():
        vpn_out, pvr, eb_bytes, cache_bytes = _render_virtual_and_cache(token, plist)
        pf = f"{vpn_out}-{pvr}"
        _write_if_changed(repo_dir / VIRTUAL_CATEGORY / vpn_out / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_virt_dir / pf, cache_bytes)

    # Generate Portage `profiles/updates/` `move` directives from unambiguous %REPLACES%
    # (1-to-1 replacements where the old package disappeared from official repos)
    from portman.version import parse_arch_dep

    repl_map: dict[str, list[str]] = {}
    for pkg in official_pkgs.values():
        for repl_str in pkg.replaces:
            parsed = parse_arch_dep(repl_str)
            if parsed.op is None and parsed.name not in official_pkgs:
                repl_map.setdefault(parsed.name, []).append(pkg.name)

    move_lines: list[str] = []
    for old_name, new_names in sorted(repl_map.items()):
        unique_new = list(dict.fromkeys(new_names))
        if len(unique_new) == 1:
            old_pn = arch_pkg_to_pn(old_name)
            new_pn = arch_pkg_to_pn(unique_new[0])
            if old_pn != new_pn:
                move_lines.append(f"move {ARCH_CATEGORY}/{old_pn} {ARCH_CATEGORY}/{new_pn}")

    updates_dir = repo_dir / "profiles" / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    _write_if_changed(
        updates_dir / "4Q-2026",
        ("\n".join(move_lines) + ("\n" if move_lines else "")).encode("utf-8"),
    )

    # Generate Portage package sets from Arch `%GROUPS%` (e.g. @xorg, @gnome, @base-devel)
    groups: dict[str, list[str]] = {}
    for pkg in official_pkgs.values():
        for grp in pkg.groups:
            groups.setdefault(grp, []).append(f"{ARCH_CATEGORY}/{arch_pkg_to_pn(pkg.name)}")

    sets_dir = cfg.portage_conf_dir / "sets"
    if cfg.portage_conf_dir.is_dir():
        sets_dir.mkdir(parents=True, exist_ok=True)
        for grp, members in groups.items():
            safe_grp = re.sub(r"[^A-Za-z0-9+_.-]", "_", grp)
            if safe_grp:
                _write_if_changed(
                    sets_dir / safe_grp,
                    ("\n".join(sorted(set(members))) + "\n").encode("utf-8"),
                )

    # Clean stale md5-cache entries for ::arch
    for existing_cache in cache_arch_dir.iterdir():
        if existing_cache.name not in live_arch_ebuilds:
            existing_cache.unlink(missing_ok=True)

    # Persist metadata index for portman-binhost and portman aur
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    (cfg.state_dir / "arch_index.json").write_text(
        json.dumps(index_records, indent=None), encoding="utf-8"
    )
    (cfg.state_dir / "virtual_providers.json").write_text(
        json.dumps(virtual_providers, indent=None), encoding="utf-8"
    )
    return index_records


def update_single_virtual(cfg: PortmanConfig, virt_name: str, preferred_pkg: str) -> tuple[str, list[str]]:
    """Pin `preferred_pkg` as default provider for `virt_name` in portman-providers.conf
    and immediately regenerate its `virtual/arch-*` ebuild + md5-cache.
    """
    vp_file = cfg.state_dir / "virtual_providers.json"
    if not vp_file.is_file():
        raise RuntimeError("virtual_providers.json missing; run `portman sync` first.")
    vprov: dict[str, list[str]] = json.loads(vp_file.read_text(encoding="utf-8"))
    if virt_name not in vprov:
        raise KeyError(f"Unknown Arch virtual provide: {virt_name}")

    plist = list(vprov[virt_name])
    if preferred_pkg not in plist:
        raise ValueError(f"{preferred_pkg!r} is not a provider of {virt_name!r} (choices: {', '.join(plist)})")

    # Persist to /etc/portage/portman-providers.conf
    prefs = read_provider_prefs(cfg.portage_conf_dir)
    prefs[virt_name] = preferred_pkg
    cfg.portage_conf_dir.mkdir(parents=True, exist_ok=True)
    pref_file = cfg.portage_conf_dir / "portman-providers.conf"
    lines = ["# Managed by portman provider set/choose"] + [
        f"{k} = {v}" for k, v in sorted(prefs.items())
    ]
    pref_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Reorder and immediately rewrite the virtual ebuild & md5-cache
    plist.remove(preferred_pkg)
    plist.insert(0, preferred_pkg)
    vprov[virt_name] = plist
    vp_file.write_text(json.dumps(vprov, indent=None), encoding="utf-8")

    vpn, pvr, eb_bytes, cache_bytes = _render_virtual_and_cache(virt_name, plist)
    pf = f"{vpn}-{pvr}"
    _write_if_changed(cfg.arch_repo_dir / VIRTUAL_CATEGORY / vpn / f"{pf}.ebuild", eb_bytes)
    _write_if_changed(cfg.arch_repo_dir / "metadata" / "md5-cache" / VIRTUAL_CATEGORY / pf, cache_bytes)
    return f"{VIRTUAL_CATEGORY}/{vpn}", plist


def write_repos_conf(cfg: PortmanConfig) -> None:
    """Write `/etc/portage/repos.conf/portman.conf` for built-in ::arch and ::aur repos.

    Users can add any third-party Arch binary repo (e.g. archlinuxcn, chaotic-aur, multilib)
    simply by creating `/etc/portage/repos.conf/<name>.conf` with `sync-type = portman`.
    """
    default_repos_conf = Path("/usr/share/portage/config/repos.conf")
    if default_repos_conf.is_file():
        default_repos_conf.write_text(
            "# Replaced by portman (/etc/portage/repos.conf/portman.conf)\n"
            "[DEFAULT]\n"
            "main-repo = arch\n",
            encoding="utf-8",
        )

    blocks = [
        "[DEFAULT]\nmain-repo = arch",
        (
            "[arch]\n"
            f"location = {cfg.arch_repo_dir}\n"
            "priority = 50\n"
            "sync-type = portman\n"
            "sync-uri = portman://arch\n"
            "auto-sync = yes"
        ),
        (
            "[aur]\n"
            f"location = {cfg.aur_repo_dir}\n"
            "priority = 40\n"
            "sync-type = portman\n"
            "sync-uri = portman://aur\n"
            "auto-sync = yes"
        ),
    ]

    repos_conf_dir = cfg.portage_conf_dir / "repos.conf"
    repos_conf_dir.mkdir(parents=True, exist_ok=True)
    (repos_conf_dir / "portman.conf").write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def generate_custom_repo_overlay(
    cfg: PortmanConfig,
    repo_name: str,
    repo_pkgs: dict[str, ArchPackage],
    overlay_dir: Path | None = None,
    *,
    is_binary_repo: bool = True,
) -> int:
    """Materialize a third-party Arch binary repo OR a local PKGBUILD overlay (`file://...`)
    declared in `/etc/portage/repos.conf/*.conf` as a Portage overlay inheriting from `::arch`.
    """
    overlay_dir = overlay_dir or (cfg.repos_dir / repo_name)
    (overlay_dir / "profiles").mkdir(parents=True, exist_ok=True)
    (overlay_dir / "metadata").mkdir(parents=True, exist_ok=True)
    (overlay_dir / "profiles" / "repo_name").write_text(f"{repo_name}\n", encoding="utf-8")
    (overlay_dir / "profiles" / "categories").write_text(
        f"{ARCH_CATEGORY}\n{VIRTUAL_CATEGORY}\n", encoding="utf-8"
    )
    (overlay_dir / "metadata" / "layout.conf").write_text(
        "masters = arch\n"
        "cache-formats = md5-dict\n"
        "thin-manifests = true\n"
        "sign-manifests = false\n"
        "use-manifests = false\n",
        encoding="utf-8",
    )

    eclass_path = cfg.arch_repo_dir / "eclass" / "arch.eclass"
    if not eclass_path.is_file():
        init_arch_profile(cfg.arch_repo_dir)
    eclass_md5 = _md5_bytes(eclass_path.read_bytes())

    known_packages: set[str] = set(repo_pkgs.keys())
    virtual_providers: dict[str, list[str]] = {}
    idx_file = cfg.state_dir / "arch_index.json"
    if idx_file.is_file():
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
        known_packages |= {rec["arch_name"] for rec in idx.values()}
    vp_file = cfg.state_dir / "virtual_providers.json"
    if vp_file.is_file():
        virtual_providers = json.loads(vp_file.read_text(encoding="utf-8"))

    official_virt_keys = set(virtual_providers.keys())
    custom_virt = build_virtual_providers(repo_pkgs)
    for k, v in custom_virt.items():
        virtual_providers.setdefault(k, []).extend(
            x for x in v if x not in virtual_providers.get(k, [])
        )

    cache_arch_dir = overlay_dir / "metadata" / "md5-cache" / ARCH_CATEGORY
    cache_virt_dir = overlay_dir / "metadata" / "md5-cache" / VIRTUAL_CATEGORY
    cache_arch_dir.mkdir(parents=True, exist_ok=True)
    cache_virt_dir.mkdir(parents=True, exist_ok=True)

    live_pfs: set[str] = set()
    count = 0
    for pkg in repo_pkgs.values():
        rdepend, bdepend, iuse, optfeatures = compute_pkg_deps(
            pkg, known_packages, virtual_providers, is_official_bin=is_binary_repo
        )
        pn, pvr, eb_bytes, cache_bytes = _render_ebuild_and_cache(
            pkg, rdepend, bdepend, iuse, eclass_md5, optfeatures=optfeatures
        )
        pf = f"{pn}-{pvr}"
        live_pfs.add(pf)
        _write_if_changed(overlay_dir / ARCH_CATEGORY / pn / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_arch_dir / pf, cache_bytes)
        count += 1

    for token in custom_virt:
        if token in official_virt_keys:
            continue
        vpn_out, pvr, eb_bytes, cache_bytes = _render_virtual_and_cache(
            token, virtual_providers[token]
        )
        pf = f"{vpn_out}-{pvr}"
        _write_if_changed(overlay_dir / VIRTUAL_CATEGORY / vpn_out / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_virt_dir / pf, cache_bytes)

    for existing_cache in cache_arch_dir.iterdir():
        if existing_cache.name not in live_pfs:
            existing_cache.unlink(missing_ok=True)

    return count


def generate_aur_overlay(
    cfg: PortmanConfig,
    aur_pkgs: dict[str, ArchPackage],
    official_pkgs: dict[str, ArchPackage] | None = None,
) -> int:
    """Materialize AUR packages into the `::aur` Portage overlay."""
    aur_dir = cfg.aur_repo_dir
    init_aur_overlay(aur_dir)

    eclass_path = cfg.arch_repo_dir / "eclass" / "arch.eclass"
    if not eclass_path.is_file():
        init_arch_profile(cfg.arch_repo_dir)
    eclass_md5 = _md5_bytes(eclass_path.read_bytes())

    # Load known official packages + virtual providers
    known_packages: set[str] = set(aur_pkgs.keys())
    virtual_providers: dict[str, list[str]] = {}

    if official_pkgs is not None:
        known_packages |= set(official_pkgs.keys())
        virtual_providers = build_virtual_providers(official_pkgs)
    else:
        idx_file = cfg.state_dir / "arch_index.json"
        if idx_file.is_file():
            idx = json.loads(idx_file.read_text(encoding="utf-8"))
            known_packages |= {rec["arch_name"] for rec in idx.values()}
        vp_file = cfg.state_dir / "virtual_providers.json"
        if vp_file.is_file():
            virtual_providers = json.loads(vp_file.read_text(encoding="utf-8"))

    # Merge AUR provides into virtual_providers for resolving intra-AUR deps,
    # and materialize virtual/arch-* ebuilds in ::aur for AUR-only provides!
    official_virt_keys = set(virtual_providers.keys())
    aur_virt = build_virtual_providers(aur_pkgs)
    for k, v in aur_virt.items():
        virtual_providers.setdefault(k, []).extend(
            x for x in v if x not in virtual_providers.get(k, [])
        )

    cache_aur_dir = aur_dir / "metadata" / "md5-cache" / ARCH_CATEGORY
    cache_aur_virt_dir = aur_dir / "metadata" / "md5-cache" / VIRTUAL_CATEGORY
    cache_aur_dir.mkdir(parents=True, exist_ok=True)
    cache_aur_virt_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    for pkg in aur_pkgs.values():
        rdepend, bdepend, iuse, optfeatures = compute_pkg_deps(pkg, known_packages, virtual_providers)
        pn, pvr, eb_bytes, cache_bytes = _render_ebuild_and_cache(
            pkg, rdepend, bdepend, iuse, eclass_md5, optfeatures=optfeatures
        )
        pf = f"{pn}-{pvr}"
        _write_if_changed(aur_dir / ARCH_CATEGORY / pn / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_aur_dir / pf, cache_bytes)
        count += 1

    # Write virtual/arch-* ebuilds into ::aur for AUR-only provides (enables AUR -> AUR virtual deps!)
    for token, plist in aur_virt.items():
        if token in official_virt_keys:
            continue
        vpn_out, pvr, eb_bytes, cache_bytes = _render_virtual_and_cache(
            token, virtual_providers[token]
        )
        pf = f"{vpn_out}-{pvr}"
        _write_if_changed(aur_dir / VIRTUAL_CATEGORY / vpn_out / f"{pf}.ebuild", eb_bytes)
        _write_if_changed(cache_aur_virt_dir / pf, cache_bytes)

    return count
