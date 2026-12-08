"""Parsers and fetchers for Arch Linux sync DBs, local pacman DB, and AUR metadata."""

from __future__ import annotations

import gzip
import io
import json
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from portman.config import AUR_META_URL, AUR_RPC_URL, PortmanConfig


@dataclass
class ArchPackage:
    name: str
    version: str
    repo: str  # 'core', 'extra', 'multilib', 'aur', or 'local'
    base: str = ""
    desc: str = ""
    url: str = ""
    filename: str = ""
    csize: int = 0
    isize: int = 0
    sha256sum: str = ""
    arch: str = "x86_64"
    builddate: int = 0
    installdate: int = 0
    reason: int = 0  # 0 = explicit, 1 = dependency
    licenses: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    optdepends: list[str] = field(default_factory=list)
    makedepends: list[str] = field(default_factory=list)
    checkdepends: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    replaces: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    install_script: str = ""

    def __post_init__(self) -> None:
        if not self.base:
            self.base = self.name


def parse_alpm_desc(text: str) -> dict[str, list[str]]:
    """Parse Arch ALPM %KEY% / value lines format."""
    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        if line.startswith("%") and line.endswith("%") and len(line) > 2:
            current_key = line[1:-1]
            sections.setdefault(current_key, [])
        elif current_key is not None and line != "":
            sections[current_key].append(line)
    return sections


def _first(sections: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = sections.get(key)
    return vals[0] if vals else default


def _first_int(sections: dict[str, list[str]], key: str, default: int = 0) -> int:
    v = _first(sections, key, "")
    try:
        return int(v)
    except ValueError:
        return default


def _pkg_from_sections(sections: dict[str, list[str]], repo: str) -> ArchPackage:
    return ArchPackage(
        name=_first(sections, "NAME"),
        version=_first(sections, "VERSION"),
        repo=repo,
        base=_first(sections, "BASE") or _first(sections, "NAME"),
        desc=_first(sections, "DESC"),
        url=_first(sections, "URL"),
        filename=_first(sections, "FILENAME"),
        csize=_first_int(sections, "CSIZE"),
        isize=_first_int(sections, "ISIZE") or _first_int(sections, "SIZE"),
        sha256sum=_first(sections, "SHA256SUM"),
        arch=_first(sections, "ARCH", "x86_64"),
        builddate=_first_int(sections, "BUILDDATE"),
        installdate=_first_int(sections, "INSTALLDATE"),
        reason=_first_int(sections, "REASON", 0),
        licenses=sections.get("LICENSE", []),
        groups=sections.get("GROUPS", []),
        depends=sections.get("DEPENDS", []),
        optdepends=sections.get("OPTDEPENDS", []),
        makedepends=sections.get("MAKEDEPENDS", []),
        checkdepends=sections.get("CHECKDEPENDS", []),
        conflicts=sections.get("CONFLICTS", []),
        provides=sections.get("PROVIDES", []),
        replaces=sections.get("REPLACES", []),
    )


def _open_maybe_compressed_tar(data: bytes) -> tarfile.TarFile:
    """Open an Arch .db archive (gzip, xz, zstd, or uncompressed tar)."""
    if data[:4] == b"\x28\xb5\x2f\xfd":  # zstd magic
        proc = subprocess.run(
            ["zstd", "-d", "-q", "-c"],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:")
    return tarfile.open(fileobj=io.BytesIO(data), mode="r:*")


def parse_sync_db_bytes(data: bytes, repo: str) -> dict[str, ArchPackage]:
    """Parse an Arch sync DB tarball (`core.db`, `extra.db`, etc.)."""
    pkgs: dict[str, ArchPackage] = {}
    with _open_maybe_compressed_tar(data) as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if not member.name.endswith("/desc"):
                continue
            f = tf.extractfile(member)
            if f is None:
                continue
            text = f.read().decode("utf-8", errors="replace")
            sections = parse_alpm_desc(text)
            pkg = _pkg_from_sections(sections, repo=repo)
            if pkg.name:
                pkgs[pkg.name] = pkg
    return pkgs


def _should_bypass_proxy(url: str) -> bool:
    import os

    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    for item in no_proxy.split(","):
        pat = item.strip().lower()
        if not pat:
            continue
        if pat == "*":
            return True
        clean = pat.lstrip(".")
        if host == clean or host.endswith("." + clean):
            return True
    return False


def download_bytes(url: str, timeout: int = 60) -> bytes:
    """Download URL via curl (supports HTTP/2, Happy Eyeballs/IPv4, proper no_proxy)."""
    cmd = [
        "curl",
        "-4",
        "-fsSL",
        "--connect-timeout",
        "15",
        "--max-time",
        str(timeout),
        "-A",
        "portman/0.1",
    ]
    if _should_bypass_proxy(url):
        cmd.extend(["--noproxy", "*"])
    cmd.append(url)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(f"curl failed ({proc.returncode}) for {url}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def parse_local_pkgbuild_dir(pb_dir: Path, repo_name: str) -> list[ArchPackage]:
    """Source a local `PKGBUILD` in a clean bash subshell and return ArchPackage(s) (supports split packages)."""
    pb_file = pb_dir / "PKGBUILD"
    if not pb_file.is_file():
        return []

    script = r"""
set -e
export CARCH=x86_64
cd "$1"
source ./PKGBUILD
"$3" - "$2" <<'PY' \
  --pkgname "${pkgname[@]}" \
  --pkgbase "${pkgbase:-}" \
  --epoch "${epoch:-}" \
  --pkgver "${pkgver:-0}" \
  --pkgrel "${pkgrel:-1}" \
  --pkgdesc "${pkgdesc:-}" \
  --url "${url:-}" \
  --license "${license[@]}" \
  --groups "${groups[@]}" \
  --depends "${depends[@]}" \
  --makedepends "${makedepends[@]}" \
  --checkdepends "${checkdepends[@]}" \
  --optdepends "${optdepends[@]}" \
  --provides "${provides[@]}" \
  --conflicts "${conflicts[@]}" \
  --replaces "${replaces[@]}"
import json, sys

KNOWN_KEYS = {
    "pkgname", "pkgbase", "epoch", "pkgver", "pkgrel", "pkgdesc", "url",
    "license", "groups", "depends", "makedepends", "checkdepends",
    "optdepends", "provides", "conflicts", "replaces",
}
args = sys.argv[2:]
data = {}
cur = None
for a in args:
    if a.startswith("--") and a[2:] in KNOWN_KEYS:
        cur = a[2:]
        data[cur] = []
    elif cur is not None:
        data[cur].append(a)

names = [x for x in data.get("pkgname", []) if x]
pkgbase = (data.get("pkgbase") or [""])[0] or (names[0] if names else "")
epoch = (data.get("epoch") or [""])[0]
pkgver = (data.get("pkgver") or ["0"])[0]
pkgrel = (data.get("pkgrel") or ["1"])[0]
full_ver = f"{epoch}:{pkgver}-{pkgrel}" if epoch else f"{pkgver}-{pkgrel}"

out = []
for n in names:
    out.append({
        "name": n,
        "base": pkgbase,
        "version": full_ver,
        "desc": (data.get("pkgdesc") or [""])[0],
        "url": (data.get("url") or [""])[0],
        "licenses": data.get("license", []),
        "groups": data.get("groups", []),
        "depends": data.get("depends", []),
        "makedepends": data.get("makedepends", []),
        "checkdepends": data.get("checkdepends", []),
        "optdepends": data.get("optdepends", []),
        "provides": data.get("provides", []),
        "conflicts": data.get("conflicts", []),
        "replaces": data.get("replaces", []),
    })
print(json.dumps(out))
PY
"""
    res = subprocess.run(
        ["bash", "-c", script, "_", str(pb_dir), repo_name, sys.executable],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    items = json.loads(res.stdout)
    pkgs: list[ArchPackage] = []
    for it in items:
        pkgs.append(
            ArchPackage(
                name=it["name"],
                version=it["version"],
                repo=repo_name,
                base=it["base"],
                desc=it["desc"],
                url=it["url"],
                licenses=it["licenses"],
                groups=it["groups"],
                depends=it["depends"],
                optdepends=it["optdepends"],
                makedepends=it["makedepends"],
                checkdepends=it["checkdepends"],
                conflicts=it["conflicts"],
                provides=it["provides"],
                replaces=it["replaces"],
            )
        )
    return pkgs


def scan_local_pkgbuild_repo(root_dir: Path, repo_name: str) -> dict[str, ArchPackage]:
    """Scan a local directory tree of PKGBUILDs (`<root>/<pkg>/PKGBUILD` or `<root>/<cat>/<pkg>/PKGBUILD`)."""
    pkgs: dict[str, ArchPackage] = {}
    if not root_dir.is_dir():
        return pkgs

    pb_dirs: list[Path] = []
    for child in sorted(root_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / "PKGBUILD").is_file():
            pb_dirs.append(child)
        else:
            for sub in sorted(child.iterdir()):
                if sub.is_dir() and not sub.name.startswith(".") and (sub / "PKGBUILD").is_file():
                    pb_dirs.append(sub)

    for pb_dir in pb_dirs:
        try:
            for pkg in parse_local_pkgbuild_dir(pb_dir, repo_name):
                pkgs[pkg.name] = pkg
        except Exception as exc:
            print(f"[portman] warning: failed to parse {pb_dir / 'PKGBUILD'}: {exc}", flush=True)
    return pkgs


def sync_git_pkgbuild_repo(
    cfg: PortmanConfig, custom_repo: Any, *, force: bool = True
) -> dict[str, ArchPackage]:
    """Clone or shallow-update an online Git PKGBUILD overlay into `/var/cache/portman/overlays/<name>`
    and scan its `PKGBUILD`s (supports `sync-portman-branch` and `sync-portman-subdir` / `::subdir`)."""
    checkout_dir: Path = custom_repo.git_checkout_dir(cfg.cache_dir)
    git_url, _subdir = custom_repo.git_pkgbuild_url_and_subdir
    branch: str = getattr(custom_repo, "branch", "") or ""

    checkout_dir.parent.mkdir(parents=True, exist_ok=True)
    if force or not (checkout_dir / ".git").exists():
        if (checkout_dir / ".git").exists():
            # Keep origin URL in sync if user edited repos.conf
            cur_url = subprocess.run(
                ["git", "-C", str(checkout_dir), "remote", "get-url", "origin"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            if cur_url != git_url:
                subprocess.run(
                    ["git", "-C", str(checkout_dir), "remote", "set-url", "origin", git_url],
                    check=True,
                )
            fetch_ref = branch if branch else "HEAD"
            subprocess.run(
                ["git", "-C", str(checkout_dir), "fetch", "--depth=1", "origin", fetch_ref],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(checkout_dir), "reset", "--hard", "FETCH_HEAD"],
                check=True,
                stdout=subprocess.PIPE,
            )
            subprocess.run(
                ["git", "-C", str(checkout_dir), "clean", "-fdx"],
                check=True,
                stdout=subprocess.PIPE,
            )
        else:
            if checkout_dir.exists():
                import shutil

                shutil.rmtree(checkout_dir)
            cmd = ["git", "clone", "--depth=1"]
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend([git_url, str(checkout_dir)])
            subprocess.run(cmd, check=True)

    scan_root: Path = custom_repo.pkgbuild_scan_root(cfg.cache_dir)
    return scan_local_pkgbuild_repo(scan_root, custom_repo.name)


def fetch_custom_repo_db(
    cfg: PortmanConfig, custom_repo: Any, *, force: bool = False
) -> dict[str, ArchPackage]:
    """Download and parse a third-party Arch `.db` (e.g. archlinuxcn, chaotic-aur, multilib)."""
    db_cache = cfg.cache_dir / "sync"
    db_cache.mkdir(parents=True, exist_ok=True)
    db_file = db_cache / f"{custom_repo.name}.db"
    if force or not db_file.is_file():
        last_err: Exception | None = None
        for mirror in custom_repo.urls:
            url = custom_repo.db_url(mirror, cfg.arch)
            try:
                print(f"[portman] Downloading {url} ...", flush=True)
                data = download_bytes(url, timeout=60)
                db_file.write_bytes(data)
                print(f"[portman] Downloaded {custom_repo.name}.db ({len(data) // 1024} KiB)", flush=True)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            raise RuntimeError(f"Failed to download {custom_repo.name}.db: {last_err}")
    return parse_sync_db_bytes(db_file.read_bytes(), repo=custom_repo.name)


def fetch_sync_dbs(cfg: PortmanConfig, *, force: bool = False) -> dict[str, ArchPackage]:
    """Download and parse all configured Arch official sync DBs."""
    db_cache = cfg.cache_dir / "sync"
    db_cache.mkdir(parents=True, exist_ok=True)

    all_pkgs: dict[str, ArchPackage] = {}
    for repo in cfg.repos:
        db_file = db_cache / f"{repo}.db"
        if force or not db_file.is_file():
            last_err: Exception | None = None
            for mirror in cfg.mirrors:
                url = cfg.repo_db_url(mirror, repo)
                try:
                    print(f"[portman] Downloading {url} ...", flush=True)
                    data = download_bytes(url, timeout=60)
                    db_file.write_bytes(data)
                    print(f"[portman] Downloaded {repo}.db ({len(data) // 1024} KiB)", flush=True)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
            if last_err is not None:
                raise RuntimeError(f"Failed to download {repo}.db from all mirrors: {last_err}")
        data = db_file.read_bytes()
        repo_pkgs = parse_sync_db_bytes(data, repo=repo)
        # Earlier repos (e.g. core) take precedence over later repos (e.g. extra)
        for name, pkg in repo_pkgs.items():
            all_pkgs.setdefault(name, pkg)
    return all_pkgs


def read_local_pacman_db(local_dir: Path) -> dict[str, ArchPackage]:
    """Parse `/var/lib/pacman/local` into ArchPackage objects (with files & install scriptlets)."""
    pkgs: dict[str, ArchPackage] = {}
    if not local_dir.is_dir():
        return pkgs

    for entry in sorted(local_dir.iterdir()):
        if not entry.is_dir():
            continue
        desc_path = entry / "desc"
        if not desc_path.is_file():
            continue
        sections = parse_alpm_desc(desc_path.read_text(encoding="utf-8", errors="replace"))
        pkg = _pkg_from_sections(sections, repo="local")
        if not pkg.name:
            continue

        files_path = entry / "files"
        if files_path.is_file():
            fsec = parse_alpm_desc(files_path.read_text(encoding="utf-8", errors="replace"))
            pkg.files = fsec.get("FILES", [])

        inst_path = entry / "install"
        if inst_path.is_file():
            pkg.install_script = inst_path.read_text(encoding="utf-8", errors="replace")

        pkgs[pkg.name] = pkg
    return pkgs


def _pkg_from_aur_dict(item: dict[str, Any]) -> ArchPackage:
    return ArchPackage(
        name=item["Name"],
        version=item.get("Version", "0-1"),
        repo="aur",
        base=item.get("PackageBase") or item["Name"],
        desc=item.get("Description") or "",
        url=item.get("URL") or "",
        licenses=item.get("License") or [],
        groups=item.get("Groups") or [],
        depends=item.get("Depends") or [],
        optdepends=item.get("OptDepends") or [],
        makedepends=item.get("MakeDepends") or [],
        checkdepends=item.get("CheckDepends") or [],
        conflicts=item.get("Conflicts") or [],
        provides=item.get("Provides") or [],
        replaces=item.get("Replaces") or [],
    )


def fetch_aur_rpc_packages(pkg_names: list[str]) -> dict[str, ArchPackage]:
    """Fetch metadata for specific AUR packages via AUR RPC v5."""
    if not pkg_names:
        return {}
    params = [("arg[]", n) for n in pkg_names]
    qs = urllib.parse.urlencode(params)
    url = f"{AUR_RPC_URL}/info?{qs}"
    raw = download_bytes(url, timeout=30)
    payload = json.loads(raw.decode("utf-8"))
    pkgs: dict[str, ArchPackage] = {}
    for item in payload.get("results", []):
        pkg = _pkg_from_aur_dict(item)
        pkgs[pkg.name] = pkg
    return pkgs


def search_aur_by_provides(provide_name: str) -> list[str]:
    """Query AUR RPC v5 for AUR packages whose `Provides` matches `provide_name`."""
    qs = urllib.parse.urlencode({"by": "provides"})
    url = f"{AUR_RPC_URL}/search/{urllib.parse.quote(provide_name)}?{qs}"
    try:
        raw = download_bytes(url, timeout=20)
        payload = json.loads(raw.decode("utf-8"))
        return [item["Name"] for item in payload.get("results", []) if "Name" in item]
    except Exception:
        return []


def fetch_aur_rpc_recursive(
    seed_names: list[str], official_names: set[str], official_provides: set[str]
) -> dict[str, ArchPackage]:
    """Recursively resolve AUR packages and their transitive AUR dependencies via RPC.

    Handles:
    - Direct AUR -> AUR `Depends` and `MakeDepends` (arbitrary depth, cycle-safe)
    - AUR -> AUR virtual `Provides` fallback via AUR RPC `search?by=provides`
    """
    from portman.version import parse_arch_dep

    resolved: dict[str, ArchPackage] = {}
    queue: list[str] = list(dict.fromkeys(seed_names))
    seen: set[str] = set()

    while queue:
        batch = [n for n in queue[:100] if n not in seen]
        queue = queue[100:]
        if not batch:
            continue
        seen.update(batch)
        fetched = fetch_aur_rpc_packages(batch)

        # Fallback: for any requested dep not found by exact AUR package name,
        # search AUR packages by `Provides` (e.g. dep on `foo` provided by `foo-git`/`foo-bin`)
        missing = [n for n in batch if n not in fetched]
        for miss in missing:
            providers = search_aur_by_provides(miss)
            if providers:
                # Prefer shortest / non-git / exact-prefix provider first
                providers.sort(key=lambda s: (1 if s.endswith("-git") else 0, len(s), s))
                top = providers[0]
                if top not in seen:
                    queue.append(top)

        for name, pkg in fetched.items():
            resolved[name] = pkg
            for dep_list in (pkg.depends, pkg.makedepends):
                for dep_str in dep_list:
                    dep_name = parse_arch_dep(dep_str).name
                    if (
                        dep_name not in official_names
                        and dep_name not in official_provides
                        and dep_name not in seen
                        and ".so" not in dep_name
                    ):
                        queue.append(dep_name)
    return resolved


def fetch_aur_full_dump(cfg: PortmanConfig, *, force: bool = False) -> dict[str, ArchPackage]:
    """Download and parse AUR's `packages-meta-ext-v1.json.gz` full metadata dump."""
    aur_cache = cfg.cache_dir / "aur"
    aur_cache.mkdir(parents=True, exist_ok=True)
    dump_path = aur_cache / "packages-meta-ext-v1.json.gz"
    if force or not dump_path.is_file():
        data = download_bytes(AUR_META_URL, timeout=120)
        dump_path.write_bytes(data)

    with gzip.open(dump_path, "rt", encoding="utf-8") as f:
        items = json.load(f)

    pkgs: dict[str, ArchPackage] = {}
    for item in items:
        pkg = _pkg_from_aur_dict(item)
        pkgs[pkg.name] = pkg
    return pkgs


def build_virtual_providers(pkgs: dict[str, ArchPackage]) -> dict[str, list[str]]:
    """Build mapping from provide token (e.g. `sh`, `libssl.so=3-64`) -> list of Arch pkgnames.

    Providers are ordered deterministically: matching real package name first,
    then `core` packages before `extra`, then alphabetical (matching Arch defaults).
    """
    from portman.version import parse_arch_dep

    repo_rank = {"core": 0, "extra": 1, "multilib": 2, "local": 3, "aur": 4}
    providers: dict[str, list[str]] = {}
    for pkg_name, pkg in pkgs.items():
        for prov in pkg.provides:
            parsed = parse_arch_dep(prov)
            if ".so" in parsed.name:
                providers.setdefault(prov.strip(), []).append(pkg_name)
                providers.setdefault(parsed.name, []).append(pkg_name)
            else:
                providers.setdefault(parsed.name, []).append(pkg_name)
                if parsed.op == "=":
                    providers.setdefault(prov.strip(), []).append(pkg_name)

    for vname, plist in providers.items():
        unique = list(dict.fromkeys(plist))
        if vname in pkgs and vname not in unique:
            unique.append(vname)
        unique.sort(
            key=lambda name: (
                0 if name == vname else 1,
                repo_rank.get(pkgs[name].repo, 9) if name in pkgs else 9,
                name,
            )
        )
        providers[vname] = unique
    return providers
