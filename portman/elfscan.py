"""Pure-Python ELF64/ELF32 dynamic section scanner for Portage NEEDED.ELF.2.

Enables Portage `FEATURES="preserve-libs"` on Arch Linux without requiring `pax-utils` (`scanelf`).
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
PT_DYNAMIC = 2
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29

_MACHINE_NAMES = {
    3: "386",
    62: "X86_64",
    40: "ARM",
    183: "AARCH64",
    243: "RISCV",
}


def scan_elf_file(path: Path) -> tuple[str, str, list[str], list[str]] | None:
    """Parse ELF header + PT_DYNAMIC of a regular file.

    Returns `(arch, soname, runpaths, needed)` or `None` if not a dynamic ELF file.
    """
    try:
        with path.open("rb") as f:
            ident = f.read(16)
            if len(ident) < 16 or ident[:4] != ELF_MAGIC:
                return None

            ei_class = ident[4]  # 1 = 32-bit, 2 = 64-bit
            ei_data = ident[5]  # 1 = little-endian, 2 = big-endian
            if ei_class not in (1, 2) or ei_data not in (1, 2):
                return None

            endian = "<" if ei_data == 1 else ">"
            if ei_class == 2:
                hdr = f.read(48)
                if len(hdr) < 48:
                    return None
                e_type, e_machine, _e_ver, _e_entry, e_phoff, e_shoff, _e_flags, _e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, _e_shstrndx = struct.unpack(
                    endian + "HHIQQQIHHHHHH", hdr
                )
            else:
                hdr = f.read(36)
                if len(hdr) < 36:
                    return None
                e_type, e_machine, _e_ver, _e_entry, e_phoff, e_shoff, _e_flags, _e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, _e_shstrndx = struct.unpack(
                    endian + "HHIIIIIHHHHHH", hdr
                )

            # Only ET_EXEC (2) or ET_DYN (3)
            if e_type not in (2, 3) or e_phoff == 0 or e_phnum == 0:
                return None

            arch = _MACHINE_NAMES.get(e_machine, "X86_64")

            # Read program headers to locate PT_DYNAMIC and PT_LOAD vaddr->offset mappings
            f.seek(e_phoff)
            dyn_off = 0
            dyn_size = 0
            loads: list[tuple[int, int, int]] = []  # (vaddr, offset, filesz)

            for _ in range(e_phnum):
                ph = f.read(e_phentsize)
                if len(ph) < (56 if ei_class == 2 else 32):
                    break
                if ei_class == 2:
                    p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz, _p_memsz, _p_align = struct.unpack(
                        endian + "IIQQQQQQ", ph[:56]
                    )
                else:
                    p_type, p_offset, p_vaddr, _p_paddr, p_filesz, _p_memsz, _p_flags, _p_align = struct.unpack(
                        endian + "IIIIIIII", ph[:32]
                    )
                if p_type == 1:  # PT_LOAD
                    loads.append((p_vaddr, p_offset, p_filesz))
                elif p_type == PT_DYNAMIC:
                    dyn_off = p_offset
                    dyn_size = p_filesz

            if dyn_off == 0 or dyn_size == 0:
                return None

            # Parse dynamic entries
            f.seek(dyn_off)
            dyn_data = f.read(dyn_size)
            step = 16 if ei_class == 2 else 8
            fmt = endian + ("qQ" if ei_class == 2 else "iI")

            strtab_vaddr: int | None = None
            needed_offs: list[int] = []
            soname_off: int | None = None
            runpath_offs: list[int] = []

            for pos in range(0, len(dyn_data) - step + 1, step):
                d_tag, d_val = struct.unpack_from(fmt, dyn_data, pos)
                if d_tag == DT_NULL:
                    break
                elif d_tag == DT_STRTAB:
                    strtab_vaddr = d_val
                elif d_tag == DT_NEEDED:
                    needed_offs.append(d_val)
                elif d_tag == DT_SONAME:
                    soname_off = d_val
                elif d_tag in (DT_RUNPATH, DT_RPATH):
                    runpath_offs.append(d_val)

            if strtab_vaddr is None:
                return None

            # Translate DT_STRTAB virtual address to file offset via PT_LOAD
            strtab_off: int | None = None
            for vaddr, offset, filesz in loads:
                if vaddr <= strtab_vaddr < vaddr + filesz:
                    strtab_off = offset + (strtab_vaddr - vaddr)
                    break
            if strtab_off is None:
                return None

            def _read_cstr(rel_off: int) -> str:
                f.seek(strtab_off + rel_off)
                chunk = f.read(512)
                nul = chunk.find(b"\x00")
                if nul != -1:
                    chunk = chunk[:nul]
                return chunk.decode("utf-8", errors="replace")

            soname = _read_cstr(soname_off) if soname_off is not None else ""
            needed = [_read_cstr(o) for o in needed_offs]
            runpaths: list[str] = []
            for ro in runpath_offs:
                rp = _read_cstr(ro)
                if rp:
                    runpaths.extend(p for p in rp.split(":") if p)

            return arch, soname, runpaths, needed
    except OSError:
        return None


def build_needed_elf2_for_files(rel_files: list[str], root: Path = Path("/")) -> str:
    """Scan a list of package-owned relative paths under `root` and return NEEDED.ELF.2 text."""
    lines: list[str] = []
    for rel in rel_files:
        clean = rel.lstrip("/").rstrip("/")
        if not clean:
            continue
        full = root / clean
        try:
            st = os.lstat(full)
        except OSError:
            continue
        # Only scan regular non-symlink files
        if not (st.st_mode & 0o170000 == 0o100000):
            continue
        res = scan_elf_file(full)
        if res is None:
            continue
        arch, soname, runpaths, needed = res
        lines.append(f"{arch};/{clean};{soname};{':'.join(runpaths)};{','.join(needed)}")
    return "\n".join(lines) + ("\n" if lines else "")


def scan_image_dir_to_needed_elf2(image_dir: Path, out_file: Path) -> int:
    """Walk Portage `${ED}` directory and write `NEEDED.ELF.2` for all ELF files."""
    rel_files: list[str] = []
    if image_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(image_dir):
            for fname in filenames:
                p = Path(dirpath) / fname
                if not p.is_symlink() and p.is_file():
                    rel_files.append(str(p.relative_to(image_dir)))
    content = build_needed_elf2_for_files(rel_files, root=image_dir)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(content, encoding="utf-8")
    return len(content.splitlines())


def run_scanelf_compat(argv: list[str]) -> int:
    """Drop-in pure-Python `scanelf` implementation for Portage's misc-functions.sh & LinkageMapELF.

    Supports the exact flags Portage invokes:
      - `scanelf -yRBF '%a;%p;%S;%r;%n' /path/to/image/`
      - `scanelf -BF '%a;%F;%S;%r;%n' /usr/lib/libfoo.so ...`
    """
    recursive = False
    follow_symlinks = True
    fmt = "%a;%F;%S;%r;%n"
    paths: list[str] = []
    qa_skip = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-F" and i + 1 < len(argv):
            fmt = argv[i + 1]
            i += 2
            continue
        if arg.startswith("-") and len(arg) > 1 and not arg.startswith("--"):
            flags = arg[1:]
            j = 0
            while j < len(flags):
                ch = flags[j]
                if ch == "R":
                    recursive = True
                elif ch == "y":
                    follow_symlinks = False
                elif ch in ("t", "e", "x", "L"):
                    # QA textrel / execstack / rpath checks not emulated by minimal shim
                    qa_skip = True
                elif ch == "F":
                    rest = flags[j + 1 :]
                    if rest:
                        fmt = rest
                    elif i + 1 < len(argv):
                        i += 1
                        fmt = argv[i]
                    break
                j += 1
            i += 1
            continue
        paths.append(arg)
        i += 1

    if qa_skip or any(tok in fmt for tok in ("%t", "%e", "%x")):
        return 0

    def _emit(file_path: Path, base_dir: Path | None) -> None:
        try:
            st = os.stat(file_path) if follow_symlinks else os.lstat(file_path)
        except OSError:
            return
        if not (st.st_mode & 0o170000 == 0o100000):
            return
        res = scan_elf_file(file_path)
        if res is None:
            return
        arch, soname, runpaths, needed = res
        em_arch = f"EM_{arch}"
        full_str = str(file_path)
        if base_dir is not None:
            try:
                rel_str = str(file_path.relative_to(base_dir)).lstrip("/")
            except ValueError:
                rel_str = full_str
        else:
            rel_str = full_str

        out = fmt
        out = out.replace("%a", em_arch)
        out = out.replace("%p", rel_str)
        out = out.replace("%F", full_str)
        out = out.replace("%f", file_path.name)
        out = out.replace("%S", soname)
        out = out.replace("%r", ":".join(runpaths))
        out = out.replace("%n", ",".join(needed))
        print(out, flush=True)

    for raw_p in paths:
        p = Path(raw_p)
        if p.is_dir() and recursive:
            base = p
            for dirpath, _dirnames, filenames in os.walk(p, followlinks=follow_symlinks):
                dp = Path(dirpath)
                for fname in filenames:
                    _emit(dp / fname, base)
        else:
            _emit(p, None)
    return 0
