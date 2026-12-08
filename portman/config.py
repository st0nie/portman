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
