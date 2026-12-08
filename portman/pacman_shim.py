"""Read-only `pacman -Q/-Qo/-Qoq/-Ql/-T` compatibility shim backed by Portage VDB.

Allows Arch scripts and hooks (such as `/usr/share/libalpm/scripts/mkinitcpio` calling
`pacman -Qoq`, `dkms`, or status bar widgets calling `pacman -Q`) to work seamlessly
even after `/usr/bin/pacman` has been replaced by `portman` (`emerge`).

Mutating operations (`-S`, `-R`, `-U`) are refused with a clear `emerge` hint.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from portman.config import ARCH_CATEGORY, PortmanConfig


def _iter_vdb_arch_packages(vdb_dir: Path) -> list[tuple[str, str, Path]]:
    """Return sorted list of `(arch_pkgname, arch_ver, pkg_dir)` from `/var/db/pkg/arch/*`."""
    arch_dir = vdb_dir / ARCH_CATEGORY
    if not arch_dir.is_dir():
        return []
    out: list[tuple[str, str, Path]] = []
    for entry in sorted(arch_dir.iterdir()):
        if not entry.is_dir():
            continue
        name_f = entry / "ARCH_PKGNAME"
        ver_f = entry / "ARCH_VER"
        name = name_f.read_text(encoding="utf-8").strip() if name_f.is_file() else entry.name
        ver = ver_f.read_text(encoding="utf-8").strip() if ver_f.is_file() else "0"
        out.append((name, ver, entry))
    return out


def _read_pkg_files(pkg_dir: Path) -> list[str]:
    cf = pkg_dir / "CONTENTS"
    if not cf.is_file():
        return []
    files: list[str] = []
    for line in cf.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        kind, path = parts[0], parts[1]
        if kind == "dir":
            files.append(path.rstrip("/") + "/")
        elif kind in ("obj", "sym"):
            files.append(path)
    return files


def run_pacman_shim(cfg: PortmanConfig, argv: list[str]) -> int:
    """Handle read-only `pacman -Q*` queries against Portage VDB; block mutating ops."""
    flags: set[str] = set()
    targets: list[str] = []
    end_of_opts = False

    for arg in argv:
        if end_of_opts:
            targets.append(arg)
            continue
        if arg == "--":
            end_of_opts = True
            continue
        if arg.startswith("--"):
            if arg == "--query":
                flags.add("Q")
            elif arg == "--owns":
                flags.add("o")
            elif arg == "--quiet":
                flags.add("q")
            elif arg == "--list":
                flags.add("l")
            elif arg == "--explicit":
                flags.add("e")
            elif arg == "--deptest":
                flags.add("T")
            elif arg in ("--sync", "--remove", "--upgrade"):
                flags.add("MUTATE")
        elif arg.startswith("-") and len(arg) > 1:
            for ch in arg[1:]:
                if ch in ("S", "R", "U"):
                    flags.add("MUTATE")
                else:
                    flags.add(ch)
        else:
            targets.append(arg)

    if "MUTATE" in flags or ("Q" not in flags and "T" not in flags):
        print(
            "pacman has been replaced by portman (emerge).\n"
            "Use: emerge -av <pkg>  |  emerge -avuDN @world  |  emerge --sync",
            file=sys.stderr,
        )
        return 1

    pkgs = _iter_vdb_arch_packages(cfg.vdb_dir)
    by_name = {name: (ver, pdir) for name, ver, pdir in pkgs}

    # `pacman -T <dep1> <dep2>` (deptest: prints unsatisfied deps, returns 127 if any missing)
    if "T" in flags:
        missing = []
        for dep in targets:
            dep_name = dep.split(">=")[0].split("<=")[0].split("=")[0].split("<")[0].split(">")[0].strip()
            if dep_name not in by_name:
                missing.append(dep)
        for m in missing:
            print(m)
        return 127 if missing else 0

    quiet = "q" in flags

    # `pacman -Qo / -Qoq <filepath>` (file ownership lookup — used by mkinitcpio!)
    if "o" in flags:
        if not targets:
            return 1
        rc = 0
        for raw_target in targets:
            cand = os.path.abspath(raw_target)
            cand_real = os.path.realpath(cand)
            found_owner: tuple[str, str] | None = None
            for name, ver, pdir in pkgs:
                for owned in _read_pkg_files(pdir):
                    norm = owned.rstrip("/")
                    if norm == cand or norm == cand_real:
                        found_owner = (name, ver)
                        break
                if found_owner is not None:
                    break
            if found_owner is None:
                if not quiet:
                    print(f"error: No package owns {raw_target}", file=sys.stderr)
                rc = 1
            else:
                if quiet:
                    print(found_owner[0])
                else:
                    print(f"{raw_target} is owned by {found_owner[0]} {found_owner[1]}")
        return rc

    # `pacman -Ql <pkg>` (list files owned by package)
    if "l" in flags:
        selected = targets or [name for name, _, _ in pkgs]
        rc = 0
        for t in selected:
            if t not in by_name:
                print(f"error: package '{t}' was not found", file=sys.stderr)
                rc = 1
                continue
            _, pdir = by_name[t]
            for f in _read_pkg_files(pdir):
                print(f if quiet else f"{t} {f}")
        return rc

    # `pacman -Qe` (explicitly installed -> @world)
    world_names: set[str] | None = None
    if "e" in flags and cfg.world_file.is_file():
        world_names = {
            line.strip().split("/", 1)[-1]
            for line in cfg.world_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }

    # `pacman -Q / -Qq [pkg...]`
    if targets:
        rc = 0
        for t in targets:
            if t not in by_name:
                if not quiet:
                    print(f"error: package '{t}' was not found", file=sys.stderr)
                rc = 1
                continue
            ver, _ = by_name[t]
            print(t if quiet else f"{t} {ver}")
        return rc

    for name, ver, _ in pkgs:
        if world_names is not None and name not in world_names:
            continue
        print(name if quiet else f"{name} {ver}")
    return 0
