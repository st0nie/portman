"""Deterministic Arch Linux <-> Gentoo Portage (PMS) name, version, and atom translator.

Key invariants:
1. Every translated PN is valid per PMS 3.1.2 (never ends in `-<version-like>`).
2. Every translated PV passes `portage.versions.ververify()`.
3. Epoch is encoded as the leading numeric version component (`<epoch>.<ver>`),
   preserving strict monotonic ordering across epoch bumps:
   `0:9.9 < 1:0.1`  =>  `0.9.9 < 1.0.1`.
4. `pkgrel` is encoded into `-r<major*1000 + minor>` so decimal pkgrels like
   `1 < 1.1 < 2` preserve strict ordering: `-r1000 < -r1001 < -r2000`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from portman.config import ARCH_CATEGORY, VIRTUAL_CATEGORY

# PMS version suffix detector (used to guard PN from ending in `-<version>`)
_PMS_VER_RE = re.compile(
    r"^\d+(?:\.\d+)*[a-z]?(?:_(?:alpha|beta|pre|rc|p)\d*)*(?:-r\d+)?$"
)
_PMS_FULL_VER_RE = re.compile(
    r"^\d+(?:\.\d+)*[a-z]?(?:_(?:alpha|beta|pre|rc|p)\d*)*(?:-r\d+)?$"
)
_DEP_OP_RE = re.compile(r"^([^<>=]+?)(<=|>=|=|<|>)(.+)$")

# Known prerelease / patch keywords in Arch pkgver
_SUFFIX_MAP = {
    "alpha": "alpha",
    "a": "alpha",
    "beta": "beta",
    "b": "beta",
    "pre": "pre",
    "rc": "rc",
    "post": "p",
    "patch": "p",
    "p": "p",
    "r": "p",
    "pl": "p",
}


def arch_pkg_to_pn(arch_name: str) -> str:
    """Convert an Arch package name to a PMS-compliant Portage PN.

    Per PMS 3.1.2: PN characters are `[A-Za-z0-9+_-]` (no dots `.` or `@`),
    must not begin with `-` or `+`, and must not end in `-<version>`.
    """
    name = arch_name.strip()
    name = name.replace("@", "_at_").replace(".", "_")
    name = re.sub(r"[^A-Za-z0-9+_-]", "_", name)
    if not name or name[0] in "-+":
        name = "pkg_" + name

    # PMS forbids PN from ending in `-<version>` (or `-r<digits>`)
    while "-" in name:
        prefix, tail = name.rsplit("-", 1)
        if _PMS_VER_RE.match(tail) or re.match(r"^r\d+$", tail):
            name = f"{prefix}_{tail}"
        else:
            break
    return name


def arch_provide_to_virtual_pn(provide_name: str) -> str:
    """Convert an Arch provide token (e.g. `sh`, `libssl.so=3-64`) to a `virtual/` PN."""
    clean = provide_name.strip()
    if ".so" in clean:
        norm = re.sub(r"[^A-Za-z0-9+_]", "_", clean)
        pn = f"arch-so-{norm}"
    else:
        norm = arch_pkg_to_pn(clean)
        pn = f"arch-{norm}"
    return arch_pkg_to_pn(pn)


def _encode_pkgrel(pkgrel: str) -> int:
    """Encode Arch pkgrel (e.g. '1', '2', '1.1', '3.02') into an order-preserving int."""
    parts = re.findall(r"\d+", pkgrel)
    if not parts:
        return 1000
    major = int(parts[0])
    minor = int(parts[1][:3]) if len(parts) > 1 else 0
    return max(1, major * 1000 + minor)


def _sanitize_digits(s: str, max_len: int = 12) -> str:
    """Keep numeric component within safe length while preserving leading zeros semantics."""
    if len(s) <= max_len:
        return s
    return s[:max_len]


def arch_ver_to_pv(arch_ver: str, *, include_revision: bool = True) -> str:
    """Translate an Arch version (`[epoch:]pkgver[-pkgrel]`) into a PMS-valid PV/PVR.

    Examples:
      '2.45.1-1'               -> '0.2.45.1-r1000'
      '1:24.3.1-2'             -> '1.24.3.1-r2000'
      '2024b-1'                -> '0.2024b-r1000'
      '6.12.1.arch1-1'         -> '0.6.12.1_p1-r1000'
      '2.40+r16+gaa533d58ff-2' -> '0.2.40_p16-r2000'
      '1.0rc2-1'               -> '0.1.0_rc2-r1000'
      '2.38' (constraint)      -> '0.2.38'
    """
    raw = arch_ver.strip()
    if not raw:
        return "0.0"

    # 1. Extract optional epoch
    epoch = "0"
    if ":" in raw:
        ep_part, rest = raw.split(":", 1)
        ep_digits = re.sub(r"\D", "", ep_part)
        epoch = str(int(ep_digits)) if ep_digits else "0"
    else:
        rest = raw

    # 2. Extract optional pkgrel (last '-' segment if numeric-ish)
    pkgver = rest
    pkgrel: str | None = None
    if "-" in rest:
        cand_ver, cand_rel = rest.rsplit("-", 1)
        if re.match(r"^\d+(?:\.\d+)*$", cand_rel):
            pkgver = cand_ver
            pkgrel = cand_rel

    # 3. Parse pkgver into leading numeric components, optional single letter, and PMS suffixes
    # Strip trailing git commit hash markers like `+gabcdef` or `.gabcdef`
    pkgver_clean = re.sub(r"[+._-]g[0-9a-fA-F]{6,}$", "", pkgver)
    # Also handle embedded `+gabcdef` before another separator
    pkgver_clean = re.sub(r"[+._-]g[0-9a-fA-F]{6,}(?=[+._-])", "", pkgver_clean)

    # Split into alphanumeric tokens
    tokens = re.findall(r"\d+|[A-Za-z]+", pkgver_clean)
    if not tokens:
        h = int(hashlib.sha256(raw.encode()).hexdigest()[:8], 16)
        pv = f"{epoch}.{h}"
    else:
        num_parts: list[str] = [epoch]
        letter_suffix: str = ""
        pms_suffixes: list[str] = []

        idx = 0
        # If version starts with letters (rare, e.g., 'r123' or 'v1.2'), skip leading 'v'
        if tokens and tokens[0].lower() == "v" and len(tokens) > 1 and tokens[1].isdigit():
            idx = 1

        # Collect leading numeric dotted segments
        while idx < len(tokens) and tokens[idx].isdigit():
            num_parts.append(_sanitize_digits(tokens[idx]))
            idx += 1

        # If no numeric segment was found at start, insert 0
        if len(num_parts) == 1:
            num_parts.append("0")

        # Handle remaining alpha/num tokens
        while idx < len(tokens):
            tok = tokens[idx]
            if tok.isdigit():
                if not letter_suffix and not pms_suffixes:
                    num_parts.append(_sanitize_digits(tok))
                else:
                    pms_suffixes.append(f"_p{_sanitize_digits(tok)}")
                idx += 1
                continue

            low = tok.lower()
            next_num = ""
            if idx + 1 < len(tokens) and tokens[idx + 1].isdigit():
                next_num = _sanitize_digits(tokens[idx + 1])

            # Single trailing letter right after numeric components (e.g. 2024b, 1.1.1w)
            if (
                len(low) == 1
                and low.isalpha()
                and not letter_suffix
                and not pms_suffixes
                and idx == len(tokens) - 1
            ):
                letter_suffix = low
                idx += 1
                continue

            if low in _SUFFIX_MAP:
                mapped = _SUFFIX_MAP[low]
                if next_num:
                    pms_suffixes.append(f"_{mapped}{next_num}")
                    idx += 2
                else:
                    pms_suffixes.append(f"_{mapped}")
                    idx += 1
                continue

            # Unknown word like 'arch1', 'final', 'git', 'dfsg2'
            # Encode deterministically as `_p<num>` (if followed by digits) or small hash
            if next_num:
                pms_suffixes.append(f"_p{next_num}")
                idx += 2
            else:
                # Stable short numeric tag for words like 'arch', 'lts', etc.
                if low in ("final", "release", "rel", "stable"):
                    idx += 1
                    continue
                tag = int(hashlib.sha1(low.encode()).hexdigest()[:4], 16)
                pms_suffixes.append(f"_p{tag}")
                idx += 1

        pv = ".".join(num_parts) + letter_suffix + "".join(pms_suffixes)

    if include_revision and pkgrel is not None:
        rev = _encode_pkgrel(pkgrel)
        pv = f"{pv}-r{rev}"

    assert _PMS_FULL_VER_RE.match(pv), f"Invalid PMS version {pv!r} from Arch {arch_ver!r}"
    return pv


@dataclass(frozen=True)
class ParsedArchDep:
    name: str
    op: str | None = None
    version: str | None = None


def parse_arch_dep(dep_str: str) -> ParsedArchDep:
    """Parse an Arch dependency string like 'glibc>=2.38', 'libssl.so=3-64', or 'bash'."""
    s = dep_str.strip()
    m = _DEP_OP_RE.match(s)
    if not m:
        return ParsedArchDep(name=s)
    return ParsedArchDep(name=m.group(1).strip(), op=m.group(2), version=m.group(3).strip())


def arch_dep_to_portage_atom(
    dep_str: str,
    known_packages: set[str],
    virtual_providers: dict[str, list[str]],
    *,
    is_blocker: bool = False,
) -> str | None:
    """Translate an Arch dependency/conflict string into a Portage dependency atom.

    - Soname deps (`libfoo.so=3-64`) map directly to `virtual/arch-so-libfoo_so_3_64`
      (because Arch treats `libfoo.so=3-64` as an exact token provide, not a semver!).
    - Real packages in `known_packages` map to `arch/<pn>` with version operator.
    - Virtual-only names (like `sh`, `awk`, `dbus-units`) map to `virtual/arch-<name>`.
    - If a package exists BOTH as a real package AND as a virtual provided by alternatives
      (e.g. `awk` or `cron` or `libgl`), we use the virtual if multiple providers exist and
      no exact version constraint needs the real package; otherwise real package or virtual.
    """
    parsed = parse_arch_dep(dep_str)
    prefix = "!" if is_blocker else ""

    # 1. Soname dependencies (e.g. `libssl.so=3-64` or `libz.so`)
    if ".so" in parsed.name:
        token = dep_str.strip() if parsed.op == "=" else parsed.name
        if token in virtual_providers:
            vpn = arch_provide_to_virtual_pn(token)
            return f"{prefix}{VIRTUAL_CATEGORY}/{vpn}"
        if parsed.name in virtual_providers:
            vpn = arch_provide_to_virtual_pn(parsed.name)
            return f"{prefix}{VIRTUAL_CATEGORY}/{vpn}"
        return None

    # 2. Decide target category/pn (real package vs virtual)
    has_real = parsed.name in known_packages
    has_virt = parsed.name in virtual_providers

    # If blockers target a real package, block the real package directly
    if is_blocker:
        if has_real:
            cat = ARCH_CATEGORY
            pn = arch_pkg_to_pn(parsed.name)
        elif has_virt:
            cat = VIRTUAL_CATEGORY
            pn = arch_provide_to_virtual_pn(parsed.name)
        else:
            return None
    else:
        # Prefer virtual when multiple packages provide this name (e.g. `sh`, `iptables`, `jack`),
        # UNLESS a version constraint is specified on a real package (virtuals have fixed v1).
        if has_virt and (not has_real or (len(virtual_providers[parsed.name]) > 1 and not parsed.op)):
            cat = VIRTUAL_CATEGORY
            pn = arch_provide_to_virtual_pn(parsed.name)
            # Virtual ebuilds use version 1, so drop version constraint unless exact match
            return f"{prefix}{cat}/{pn}"
        elif has_real:
            cat = ARCH_CATEGORY
            pn = arch_pkg_to_pn(parsed.name)
        elif has_virt:
            cat = VIRTUAL_CATEGORY
            pn = arch_provide_to_virtual_pn(parsed.name)
            return f"{prefix}{cat}/{pn}"
        else:
            # Unknown package (e.g. optional/removed/AUR-only dep not yet indexed)
            return None

    # 3. Apply version constraint for real packages
    if not parsed.op or not parsed.version:
        return f"{prefix}{cat}/{pn}"

    has_pkgrel = "-" in parsed.version and bool(
        re.match(r"^\d+(?:\.\d+)*$", parsed.version.rsplit("-", 1)[1])
    )
    pv = arch_ver_to_pv(parsed.version, include_revision=has_pkgrel)

    op = parsed.op
    if op == "=":
        if has_pkgrel:
            return f"{prefix}={cat}/{pn}-{pv}"
        # Arch `foo=1.2` matches `1.2-1`, `1.2-2`, etc. -> Portage `~cat/pn-pv`
        return f"{prefix}~{cat}/{pn}-{pv}"
    elif op == "<=":
        if has_pkgrel:
            return f"{prefix}<={cat}/{pn}-{pv}"
        # Arch `foo<=1.2` matches `1.2-1`, `1.2-5`, etc.
        return f"{prefix}<={cat}/{pn}-{pv}-r9999999"
    elif op in (">=", "<", ">"):
        return f"{prefix}{op}{cat}/{pn}-{pv}"

    return f"{prefix}{cat}/{pn}"
