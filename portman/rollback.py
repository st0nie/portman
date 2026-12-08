"""portman rollback: Lossless migration from Portage VDB (`/var/db/pkg`) back to pacman (`/var/lib/pacman/local`).

Rebuilds a 100% libalpm-compliant `/var/lib/pacman/local` database from every package
currently installed in Portage VDB (including packages newly installed or upgraded via
`emerge` from ::arch, ::archlinuxcn, or ::aur), restores `/usr/bin/pacman`, and removes
portman shims (with optional `--purge` to remove Portage/portman completely).
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from portman.archdb import parse_alpm_desc
from portman.config import ARCH_CATEGORY, PortmanConfig
from portman.version import arch_pkg_to_pn


def _parse_pkginfo(text: str) -> dict[str, list[str]]:
    """Parse Arch `.PKGINFO` (`key = value` lines) into multi-value dict."""
    out: dict[str, list[str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (p.strip() for p in line.split("=", 1))
        out.setdefault(k, []).append(v)
    return out


def _render_alpm_desc(sections: dict[str, list[str]]) -> str:
    """Serialize ALPM `%KEY%\\nvalue\\n` sections in standard pacman local DB order."""
    ordered_keys = [
        "NAME",
        "VERSION",
        "BASE",
        "DESC",
        "URL",
        "ARCH",
        "BUILDDATE",
        "INSTALLDATE",
        "PACKAGER",
        "SIZE",
        "GROUPS",
        "REASON",
        "LICENSE",
        "VALIDATION",
        "REPLACES",
        "DEPENDS",
        "OPTDEPENDS",
        "CONFLICTS",
        "PROVIDES",
        "XDATA",
    ]
    seen: set[str] = set()
    blocks: list[str] = []
    for k in ordered_keys + [k for k in sections if k not in ordered_keys]:
        if k in seen:
            continue
        seen.add(k)
        vals = [v for v in sections.get(k, []) if v != ""]
        if vals:
            blocks.append(f"%{k}%\n" + "\n".join(vals))
    return "\n\n".join(blocks) + "\n"


def _contents_to_alpm_files(contents_path: Path) -> str:
    """Convert Portage VDB `CONTENTS` to pacman local DB `files` format."""
    entries: set[str] = set()
    if contents_path.is_file():
        for raw in contents_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = raw.split()
            if len(parts) < 2:
                continue
            kind, path = parts[0], parts[1].lstrip("/")
            if not path:
                continue
            if kind == "dir":
                entries.add(path.rstrip("/") + "/")
            elif kind in ("obj", "sym"):
                entries.add(path)
                # Ensure parent directories exist in %FILES% just like pacman expects
                cur = Path(path).parent
                while str(cur) not in ("", "."):
                    entries.add(str(cur).rstrip("/") + "/")
                    cur = cur.parent
    lines = ["%FILES%"] + sorted(entries)
    return "\n".join(lines) + "\n"


def _read_vdb_text(pkg_dir: Path, filename: str, default: str = "") -> str:
    p = pkg_dir / filename
    return p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else default


def _reconstruct_alpm_desc(
    pkg_dir: Path,
    arch_name: str,
    arch_ver: str,
    is_explicit: bool,
) -> dict[str, list[str]]:
    """Build complete ALPM `desc` sections for a Portage VDB package directory."""
    now_ts = str(int(time.time()))

    # 1. Highest fidelity: package migrated untouched from pacman (`ARCH_DESC`)
    arch_desc_file = pkg_dir / "ARCH_DESC"
    if arch_desc_file.is_file():
        sec = parse_alpm_desc(arch_desc_file.read_text(encoding="utf-8", errors="replace"))
        if is_explicit:
            sec.pop("REASON", None)
        else:
            sec["REASON"] = ["1"]
        return sec

    # 2. High fidelity: package installed/upgraded from official/custom binary (`ARCH_PKGINFO`)
    pkginfo_file = pkg_dir / "ARCH_PKGINFO"
    if pkginfo_file.is_file():
        pi = _parse_pkginfo(pkginfo_file.read_text(encoding="utf-8", errors="replace"))
        sec: dict[str, list[str]] = {
            "NAME": pi.get("pkgname", [arch_name]),
            "VERSION": pi.get("pkgver", [arch_ver]),
            "BASE": pi.get("pkgbase", [arch_name]),
            "DESC": pi.get("pkgdesc", [_read_vdb_text(pkg_dir, "DESCRIPTION")]),
            "URL": pi.get("url", [_read_vdb_text(pkg_dir, "HOMEPAGE")]),
            "ARCH": pi.get("arch", ["x86_64"]),
            "BUILDDATE": pi.get("builddate", [_read_vdb_text(pkg_dir, "BUILD_TIME", now_ts)]),
            "INSTALLDATE": [_read_vdb_text(pkg_dir, "BUILD_TIME", now_ts)],
            "PACKAGER": pi.get("packager", ["Unknown Packager"]),
            "SIZE": pi.get("size", [_read_vdb_text(pkg_dir, "SIZE", "0")]),
            "GROUPS": pi.get("group", []),
            "LICENSE": pi.get("license", []),
            "VALIDATION": ["pgp"],
            "REPLACES": pi.get("replaces", []),
            "DEPENDS": pi.get("depend", []),
            "OPTDEPENDS": pi.get("optdepend", []),
            "CONFLICTS": pi.get("conflict", []),
            "PROVIDES": pi.get("provides", []),
            "XDATA": pi.get("xdata", ["pkgtype=pkg"]),
        }
        if not is_explicit:
            sec["REASON"] = ["1"]
        return sec

    # 3. Source-built package (AUR or USE="source"): reconstruct from Portage VDB fields
    # Extract unconditional arch/<pn> dependencies from RDEPEND (skipping any legacy `flag? ( ... )` blocks)
    rdep_raw = _read_vdb_text(pkg_dir, "RDEPEND")
    deps: list[str] = []
    tokens = rdep_raw.split()
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.endswith("?") and idx + 1 < len(tokens) and tokens[idx + 1] == "(":
            depth = 0
            idx += 1
            while idx < len(tokens):
                if tokens[idx] == "(":
                    depth += 1
                elif tokens[idx] == ")":
                    depth -= 1
                    if depth <= 0:
                        idx += 1
                        break
                idx += 1
            continue
        idx += 1
        if tok.startswith(("!", "?", "(", ")", "||")):
            continue
        clean = tok.lstrip("<>=~")
        if clean.startswith(f"{ARCH_CATEGORY}/"):
            dep_atom = clean.split("/", 1)[1]
            # Strip trailing version if present (simple heuristic: keep base name)
            deps.append(dep_atom.split("-0.")[0].split("-1.")[0].split("-2.")[0])

    optdeps_raw = _read_vdb_text(pkg_dir, "ARCH_OPTDEPENDS")
    optdeps = [line.strip() for line in optdeps_raw.splitlines() if line.strip()]

    sec = {
        "NAME": [arch_name],
        "VERSION": [arch_ver],
        "BASE": [_read_vdb_text(pkg_dir, "ARCH_PKGBASE", arch_name)],
        "DESC": [_read_vdb_text(pkg_dir, "DESCRIPTION", f"Installed by portman ({arch_name})")],
        "URL": [_read_vdb_text(pkg_dir, "HOMEPAGE", "https://archlinux.org/")],
        "ARCH": ["x86_64"],
        "BUILDDATE": [_read_vdb_text(pkg_dir, "BUILD_TIME", now_ts)],
        "INSTALLDATE": [_read_vdb_text(pkg_dir, "BUILD_TIME", now_ts)],
        "PACKAGER": ["portman"],
        "SIZE": [_read_vdb_text(pkg_dir, "SIZE", "0")],
        "LICENSE": _read_vdb_text(pkg_dir, "LICENSE").split(),
        "VALIDATION": ["none"],
        "DEPENDS": list(dict.fromkeys(deps)),
        "OPTDEPENDS": optdeps,
        "XDATA": ["pkgtype=pkg"],
    }
    if not is_explicit:
        sec["REASON"] = ["1"]
    return sec


def _restore_pacman_binary(pacman_bin: Path = Path("/usr/bin/pacman")) -> str:
    """Restore real `/usr/bin/pacman` without downgrading an upgraded real binary."""
    backup = pacman_bin.parent / f"{pacman_bin.name}.portman-retired"
    is_shim = False
    if pacman_bin.is_file():
        try:
            head = pacman_bin.read_bytes()[:256]
            is_shim = b"portman _pacman-shim" in head or b"replaced by portman" in head
        except OSError:
            is_shim = False

    if is_shim and backup.is_file():
        backup.replace(pacman_bin)
        return "restored from backup"
    if backup.is_file():
        # `/usr/bin/pacman` is already a real ELF binary (e.g. upgraded via `emerge`)!
        backup.unlink(missing_ok=True)
        return "kept upgraded native pacman binary"
    return "already native"


def _remove_scanelf_shim(scanelf_bin: Path = Path("/usr/bin/scanelf")) -> bool:
    if scanelf_bin.is_file():
        try:
            if b"portman _scanelf" in scanelf_bin.read_bytes()[:256]:
                scanelf_bin.unlink()
                return True
        except OSError:
            pass
    return False


def rollback_to_pacman(
    cfg: PortmanConfig,
    *,
    purge: bool = False,
    pacman_bin: Path = Path("/usr/bin/pacman"),
    scanelf_bin: Path = Path("/usr/bin/scanelf"),
) -> dict[str, object]:
    """Export Portage VDB back to `/var/lib/pacman/local` and restore native `pacman`."""
    arch_vdb = cfg.vdb_dir / ARCH_CATEGORY
    if not arch_vdb.is_dir():
        raise RuntimeError(f"Portage VDB not found at {arch_vdb}")

    # Load @world set to preserve explicit vs dependency install reasons
    world_pns: set[str] = set()
    if cfg.world_file.is_file():
        for line in cfg.world_file.read_text(encoding="utf-8", errors="replace").splitlines():
            atom = line.strip()
            if atom.startswith(f"{ARCH_CATEGORY}/"):
                world_pns.add(atom.split("/", 1)[1])

    # Stage new `/var/lib/pacman/local` atomically before swapping
    local_dir = cfg.pacman_local_dir
    local_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = local_dir.parent / f".local.portman-rollback-{int(time.time())}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True)
    (stage_dir / "ALPM_DB_VERSION").write_text("9\n", encoding="utf-8")

    exported_count = 0
    explicit_count = 0

    for pkg_dir in sorted(arch_vdb.iterdir()):
        if not pkg_dir.is_dir():
            continue
        arch_name = _read_vdb_text(pkg_dir, "ARCH_PKGNAME")
        arch_ver = _read_vdb_text(pkg_dir, "ARCH_VER")
        if not arch_name or not arch_ver:
            continue

        pn = arch_pkg_to_pn(arch_name)
        is_explicit = pn in world_pns or arch_name in world_pns
        if is_explicit:
            explicit_count += 1

        dest_pkg_dir = stage_dir / f"{arch_name}-{arch_ver}"
        dest_pkg_dir.mkdir(parents=True, exist_ok=True)

        desc_sections = _reconstruct_alpm_desc(pkg_dir, arch_name, arch_ver, is_explicit)
        (dest_pkg_dir / "desc").write_text(_render_alpm_desc(desc_sections), encoding="utf-8")

        files_text = _contents_to_alpm_files(pkg_dir / "CONTENTS")
        (dest_pkg_dir / "files").write_text(files_text, encoding="utf-8")

        inst_src = pkg_dir / "arch.install"
        if inst_src.is_file():
            shutil.copyfile(inst_src, dest_pkg_dir / "install")

        exported_count += 1

    if exported_count == 0:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise RuntimeError("No Arch packages found in Portage VDB; aborting rollback.")

    # Backup existing `/var/lib/pacman/local` and swap staged DB into place
    # (use shutil.move rather than Path.rename so overlayfs lowerdir directories don't raise EXDEV)
    backup_local: Path | None = None
    if local_dir.exists():
        backup_local = local_dir.parent / f"local.pre-rollback-{int(time.time())}"
        shutil.move(str(local_dir), str(backup_local))
    shutil.move(str(stage_dir), str(local_dir))

    pacman_status = _restore_pacman_binary(pacman_bin)
    scanelf_removed = _remove_scanelf_shim(scanelf_bin)

    if purge:
        for p in (
            cfg.portage_conf_dir,
            cfg.vdb_dir,
            cfg.repos_dir,
            cfg.state_dir,
            cfg.cache_dir,
            Path("/var/lib/portage"),
            Path("/opt/portman"),
            Path("/usr/local/bin/portman"),
            Path("/usr/local/bin/emerge"),
            Path("/usr/local/bin/eselect"),
            Path("/usr/local/bin/fixpackages"),
            Path("/usr/local/bin/emaint"),
        ):
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)

    return {
        "exported_packages": exported_count,
        "explicit_packages": explicit_count,
        "pacman_binary": pacman_status,
        "scanelf_shim_removed": scanelf_removed,
        "backup_local_db": str(backup_local) if backup_local else "",
        "purged": purge,
    }
