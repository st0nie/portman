"""Configuration and filesystem layout for portman."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MIRRORS = [
    "https://mirrors.aliyun.com/archlinux/$repo/os/$arch",
    "https://mirror.sjtu.edu.cn/archlinux/$repo/os/$arch",
    "https://mirrors.cloud.tencent.com/archlinux/$repo/os/$arch",
    "https://mirrors.ustc.edu.cn/archlinux/$repo/os/$arch",
]

DEFAULT_REPOS = ["core", "extra"]
ARCH_CATEGORY = "arch"
VIRTUAL_CATEGORY = "virtual"
AUR_META_URL = "https://aur.archlinux.org/packages-meta-ext-v1.json.gz"
AUR_RPC_URL = "https://aur.archlinux.org/rpc/v5"
AUR_GIT_BASE = "https://aur.archlinux.org"
ARCH_PACKAGING_GIT_BASE = "https://gitlab.archlinux.org/archlinux/packaging/packages"


@dataclass
class CustomArchRepo:
    """Third-party Arch binary repository declared natively in `/etc/portage/repos.conf/*.conf`.

    Example `/etc/portage/repos.conf/archlinuxcn.conf`:
        [archlinuxcn]
        location = /var/db/repos/archlinuxcn
        priority = 45
        sync-type = portman
        sync-uri = https://mirrors.ustc.edu.cn/archlinuxcn/$arch
        auto-sync = yes
        sync-portman-keyring = /usr/share/pacman/keyrings/archlinuxcn.gpg
        sync-portman-verify-sig = yes
    """

    name: str
    urls: list[str]
    location: Path
    priority: int = 45
    keyring: str = ""
    verify_sig: bool = True
    pkgbuild_uris: list[str] = field(default_factory=list)
    branch: str = ""
    subdir: str = ""

    @property
    def is_git_pkgbuild_repo(self) -> bool:
        """True when `sync-uri` points to an online/git PKGBUILD overlay (`git+...` or `*.git`)."""
        if not self.urls:
            return False
        raw = self.urls[0]
        if raw.startswith(("git+", "ssh://")):
            return True
        base_url = raw.split("::", 1)[0].rstrip("/")
        return base_url.endswith(".git")

    @property
    def is_local_pkgbuild_repo(self) -> bool:
        """True when `sync-uri` points to a local directory of PKGBUILDs (`file:///...`)."""
        return bool(self.urls) and self.urls[0].startswith("file://") and not self.is_git_pkgbuild_repo

    @property
    def is_pkgbuild_overlay(self) -> bool:
        return self.is_local_pkgbuild_repo or self.is_git_pkgbuild_repo

    @property
    def local_pkgbuild_root(self) -> Path:
        raw = self.urls[0]
        base = Path(raw[len("file://") :]) if raw.startswith("file://") else Path(raw)
        return base / self.subdir.strip("/") if self.subdir.strip("/") else base

    @property
    def git_pkgbuild_url_and_subdir(self) -> tuple[str, str]:
        raw = self.urls[0]
        if raw.startswith("git+"):
            raw = raw[len("git+") :]
        inline_sub = ""
        if "::" in raw:
            raw, inline_sub = raw.rsplit("::", 1)
        sub = self.subdir.strip("/") or inline_sub.strip("/")
        return raw, sub

    def git_checkout_dir(self, cache_dir: Path = Path("/var/cache/portman")) -> Path:
        return cache_dir / "overlays" / self.name

    def pkgbuild_scan_root(self, cache_dir: Path = Path("/var/cache/portman")) -> Path:
        if self.is_git_pkgbuild_repo:
            _, sub = self.git_pkgbuild_url_and_subdir
            co = self.git_checkout_dir(cache_dir)
            return co / sub if sub else co
        return self.local_pkgbuild_root

    def db_url(self, mirror: str, arch: str) -> str:
        base = mirror.replace("$repo", self.name).replace("$arch", arch).rstrip("/")
        return f"{base}/{self.name}.db"

    def pkg_url(self, mirror: str, arch: str, filename: str) -> str:
        base = mirror.replace("$repo", self.name).replace("$arch", arch).rstrip("/")
        return f"{base}/{filename}"


def load_custom_repos(conf_dir: Path = Path("/etc/portage")) -> dict[str, CustomArchRepo]:
    """Discover third-party Arch binary repos natively from `/etc/portage/repos.conf/*.conf`.

    Any section with `sync-type = portman` and an HTTP/HTTPS `sync-uri` (not the
    built-in `arch` or `aur` repos) is automatically treated as an Arch binary overlay.
    """
    import configparser

    repos_conf = conf_dir / "repos.conf"
    files: list[Path] = []
    if repos_conf.is_dir():
        files = sorted(p for p in repos_conf.iterdir() if p.is_file() and not p.name.startswith("."))
    elif repos_conf.is_file():
        files = [repos_conf]

    repos: dict[str, CustomArchRepo] = {}
    for fpath in files:
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(fpath, encoding="utf-8")
        except configparser.Error:
            continue
        for name in cp.sections():
            if name in ("DEFAULT", "arch", "aur"):
                continue
            sec = cp[name]
            if sec.get("sync-type", "").strip() != "portman":
                continue
            sync_uri = sec.get("sync-uri", "").strip()
            extra_mirrors = sec.get("sync-portman-mirrors", "").strip()
            raw_urls = [u for u in ([sync_uri] + extra_mirrors.replace(",", " ").split()) if u]
            urls = [
                u for u in raw_urls if u.startswith(("http://", "https://", "file://", "git+", "ssh://"))
            ]
            if not urls:
                continue
            loc = Path(sec.get("location", f"/var/db/repos/{name}").strip())
            verify_raw = sec.get("sync-portman-verify-sig", "yes").strip().lower()
            raw_pb_uris = sec.get("sync-portman-pkgbuild-uri", "").strip()
            pb_uris = [u.strip() for u in raw_pb_uris.replace(",", " ").split() if u.strip()]
            repos[name] = CustomArchRepo(
                name=name,
                urls=urls,
                location=loc,
                priority=int(sec.get("priority", "45").strip()),
                keyring=sec.get("sync-portman-keyring", "").strip(),
                verify_sig=verify_raw not in ("0", "false", "no"),
                pkgbuild_uris=pb_uris,
                branch=sec.get("sync-portman-branch", "").strip(),
                subdir=sec.get("sync-portman-subdir", "").strip(),
            )
    return repos


def read_pacman_mirrors(mirrorlist_path: Path = Path("/etc/pacman.d/mirrorlist")) -> list[str]:
    """Parse active Server = ... entries from Arch's mirrorlist."""
    mirrors: list[str] = []
    if mirrorlist_path.is_file():
        for raw_line in mirrorlist_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("Server"):
                parts = line.split("=", 1)
                if len(parts) == 2:
                    url = parts[1].strip()
                    if url:
                        mirrors.append(url)
    return mirrors or list(DEFAULT_MIRRORS)


@dataclass
class PortmanConfig:
    arch: str = "x86_64"
    repos: list[str] = field(default_factory=lambda: list(DEFAULT_REPOS))
    mirrors: list[str] = field(default_factory=read_pacman_mirrors)

    # Storage paths
    state_dir: Path = Path("/var/lib/portman")
    cache_dir: Path = Path("/var/cache/portman")
    repos_dir: Path = Path("/var/db/repos")
    arch_repo_dir: Path = Path("/var/db/repos/arch")
    aur_repo_dir: Path = Path("/var/db/repos/aur")
    portage_conf_dir: Path = Path("/etc/portage")
    vdb_dir: Path = Path("/var/db/pkg")
    pacman_local_dir: Path = Path("/var/lib/pacman/local")
    world_file: Path = Path("/var/lib/portage/world")
    alpm_hooks_dir: Path = Path("/usr/share/libalpm/hooks")
    alpm_etc_hooks_dir: Path = Path("/etc/pacman.d/hooks")

    # Binhost settings
    binhost_host: str = "127.0.0.1"
    binhost_port: int = 8321

    # Container-friendly default (disable kernel namespaces/sandbox if needed)
    container_mode: bool = field(
        default_factory=lambda: os.environ.get("PORTMAN_CONTAINER", "0") == "1"
        or Path("/run/.containerenv").exists()
        or Path("/.dockerenv").exists()
    )

    @property
    def binhost_url(self) -> str:
        return f"http://{self.binhost_host}:{self.binhost_port}"

    def repo_db_url(self, mirror: str, repo: str) -> str:
        base = mirror.replace("$repo", repo).replace("$arch", self.arch).rstrip("/")
        return f"{base}/{repo}.db"

    def pkg_url(self, mirror: str, repo: str, filename: str) -> str:
        base = mirror.replace("$repo", repo).replace("$arch", self.arch).rstrip("/")
        return f"{base}/{filename}"

    @classmethod
    def from_env(cls) -> "PortmanConfig":
        cfg = cls()
        if env_mirror := os.environ.get("PORTMAN_MIRROR"):
            cfg.mirrors = [env_mirror] + cfg.mirrors
        if env_repos := os.environ.get("PORTMAN_REPOS"):
            cfg.repos = [r.strip() for r in env_repos.split(",") if r.strip()]
        if env_port := os.environ.get("PORTMAN_BINHOST_PORT"):
            cfg.binhost_port = int(env_port)
        return cfg
