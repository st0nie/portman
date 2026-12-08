"""Native Portage sync-type plugin (`sync-type = portman`) for `emerge --sync`."""

from __future__ import annotations

from pathlib import Path

PLUGIN_INIT_PY = '''"""Portage sync module for portman (enables `emerge --sync` for ::arch and ::aur)."""

from portage.sync.config_checks import CheckSyncConfig

doc = "Sync Arch Linux official repos and AUR overlay via portman."
__doc__ = doc

module_spec = {
    "name": "portman",
    "description": doc,
    "provides": {
        "portman-module": {
            "name": "portman",
            "sourcefile": "portman",
            "class": "PortmanSync",
            "description": doc,
            "functions": ["sync", "new", "exists"],
            "func_desc": {
                "sync": "Sync Arch official DBs or AUR overlay via portman",
                "new": "Initialize a portman repository",
                "exists": "Check whether repository exists",
            },
            "validate_config": CheckSyncConfig,
            "module_specific_options": (
                "sync-portman-aur-full",
                "sync-portman-mirrors",
                "sync-portman-keyring",
                "sync-portman-verify-sig",
                "sync-portman-pkgbuild-uri",
                "sync-portman-branch",
                "sync-portman-subdir",
            ),
        },
    },
}
'''

PLUGIN_SYNC_PY = '''"""PortmanSync implementation for Portage `emerge --sync`."""

import logging
import os
import portage
from portage.sync.syncbase import NewBase
from portage.util import writemsg_level


class PortmanSync(NewBase):
    short_desc = "Sync Arch Linux official repos and AUR overlay via portman"

    @staticmethod
    def name():
        return "PortmanSync"

    def __init__(self):
        NewBase.__init__(self, "portman", "app-portage/portman")

    def exists(self, **kwargs):
        if kwargs:
            self._kwargs(kwargs)
        return os.path.isdir(self.repo.location)

    def new(self, **kwargs):
        if kwargs:
            self._kwargs(kwargs)
        os.makedirs(self.repo.location, exist_ok=True)
        return self.sync(**kwargs)

    def sync(self, **kwargs):
        if kwargs:
            self._kwargs(kwargs)

        if not self.has_bin:
            return (1, False)

        # Strip uid/gid overrides that break in rootless containers & preserve proxy env
        spawn_kwargs = dict(self.spawn_kwargs or {})
        for var in ("uid", "gid", "groups"):
            spawn_kwargs.pop(var, None)
        env = dict(spawn_kwargs.get("env") or os.environ)
        for k in ("no_proxy", "NO_PROXY", "http_proxy", "https_proxy", "PORTMAN_MIRROR", "PORTMAN_REPOS"):
            if k in os.environ and k not in env:
                env[k] = os.environ[k]
        spawn_kwargs["env"] = env

        repo_name = getattr(self.repo, "name", "arch")
        if repo_name == "aur":
            aur_full = (
                self.repo.module_specific_options.get("sync-portman-aur-full", "false").lower()
                in ("true", "yes", "1")
            )
            cmd = [self.bin_command, "sync", "--aur-only"]
            if aur_full:
                cmd.append("--aur-full")
        elif repo_name == "arch":
            cmd = [self.bin_command, "sync", "--arch-only"]
        else:
            cmd = [self.bin_command, "sync", "--repo", repo_name]

        exitcode = portage.process.spawn(cmd, **spawn_kwargs)
        if exitcode != os.EX_OK:
            writemsg_level(
                f"!!! portman sync failed for repo {repo_name} (exit {exitcode})\\n",
                level=logging.ERROR,
                noiselevel=-1,
            )
            return (exitcode, False)
        return (os.EX_OK, False)
'''


def install_portage_sync_plugin() -> Path | None:
    """Install `portage.sync.modules.portman` into the active Portage installation."""
    try:
        import portage.sync.modules as sync_mods
    except ImportError:
        return None

    target_dir = Path(sync_mods.__file__).parent / "portman"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "__init__.py").write_text(PLUGIN_INIT_PY, encoding="utf-8")
    (target_dir / "portman.py").write_text(PLUGIN_SYNC_PY, encoding="utf-8")
    return target_dir
