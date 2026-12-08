"""Self-update support for portman (and optional isolated Gentoo Portage runtime upgrade)."""

from __future__ import annotations

import compileall
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from portman.config import PortmanConfig, load_custom_repos

DEFAULT_REPO_URL = "https://github.com/st0nie/portman.git"
DEFAULT_BRANCH = "main"
DEFAULT_PREFIX = Path("/opt/portman")
DEFAULT_BIN_DIR = Path("/usr/local/bin")


@dataclass
class SelfUpdateResult:
    old_commit: str = ""
    new_commit: str = ""
    updated: bool = False
    portage_upgraded: str = ""
    refreshed: list[str] = field(default_factory=list)
    eclass_changed: bool = False


def _git_output(repo_dir: Path, *args: str) -> str:
    if not (repo_dir / ".git").exists():
        return ""
    res = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _detect_repo_and_branch(
    install_dir: Path, repo_url: str | None, branch: str | None
) -> tuple[str, str]:
    detected_url = _git_output(install_dir, "remote", "get-url", "origin")
    detected_branch = _git_output(install_dir, "rev-parse", "--abbrev-ref", "HEAD")
    if detected_branch == "HEAD":
        detected_branch = ""
    return (
        repo_url or detected_url or DEFAULT_REPO_URL,
        branch or detected_branch or DEFAULT_BRANCH,
    )


def _remote_head_commit(repo_url: str, branch: str) -> str:
    res = subprocess.run(
        ["git", "ls-remote", repo_url, f"refs/heads/{branch}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git ls-remote failed for {repo_url} ({branch}): {res.stderr.strip()}")
    for line in res.stdout.splitlines():
        parts = line.split()
        if parts:
            return parts[0]
    return ""


def _read_version_from_dir(src_dir: Path) -> str:
    init_py = src_dir / "portman" / "__init__.py"
    if not init_py.is_file():
        return "unknown"
    for line in init_py.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip().startswith("__version__"):
            _, rhs = line.split("=", 1)
            return rhs.strip().strip("\"'")
    return "unknown"


def _validate_staged_source(stage_dir: Path) -> None:
    required = [
        stage_dir / "portman" / "__init__.py",
        stage_dir / "portman" / "cli.py",
        stage_dir / "portman" / "eclass" / "arch.eclass",
    ]
    for path in required:
        if not path.is_file():
            raise RuntimeError(f"Staged portman source missing required file: {path.name}")
    ok = compileall.compile_dir(str(stage_dir / "portman"), quiet=1, force=True)
    if not ok:
        raise RuntimeError("Staged portman source failed Python syntax compilation check.")


def write_cli_wrappers(prefix: Path = DEFAULT_PREFIX, bin_dir: Path = DEFAULT_BIN_DIR) -> list[str]:
    """Install/refresh `/usr/local/bin/{portman,emerge,fixpackages,emaint,eselect}` wrappers."""
    py_wrapper = prefix / "bin" / "python3"
    if not py_wrapper.exists():
        return []

    bin_dir.mkdir(parents=True, exist_ok=True)
    wrappers: dict[str, str] = {
        "portman": (
            "#!/bin/sh\n"
            f'export PYTHONPATH="{prefix}/src/portman${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{prefix}/bin/python3" -P -m portman.cli "$@"\n'
        ),
        "emerge": (
            "#!/bin/sh\n"
            f'export PORTAGE_PYTHON="{prefix}/bin/python3"\n'
            "if command -v portman >/dev/null 2>&1; then\n"
            '    portman _ensure-aur "$@" || true\n'
            "fi\n"
            'TX_FILE="/run/portman-tx-$$.jsonl"\n'
            "if [ -w /run ]; then\n"
            '    printf \'%s\\n\' "$TX_FILE" > /run/portman-active-tx\n'
            '    trap \'rm -f /run/portman-active-tx; if [ -f "$TX_FILE" ] && command -v portman >/dev/null 2>&1; then portman hooks flush --tx-file "$TX_FILE" || true; fi\' EXIT\n'
            "fi\n"
            f'"{prefix}/bin/python3" "{prefix}/bin/emerge.py" "$@"\n'
        ),
        "fixpackages": (
            "#!/bin/sh\n"
            f'export PORTAGE_PYTHON="{prefix}/bin/python3"\n'
            f'exec "{prefix}/bin/python3" "{prefix}/bin/fixpackages.py" "$@"\n'
        ),
        "emaint": (
            "#!/bin/sh\n"
            f'export PORTAGE_PYTHON="{prefix}/bin/python3"\n'
            f'exec "{prefix}/bin/python3" "{prefix}/bin/emaint.py" "$@"\n'
        ),
        "eselect": (
            "#!/bin/sh\n"
            f'export PYTHONPATH="{prefix}/src/portman${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{prefix}/bin/python3" -P -m portman.eselect "$@"\n'
        ),
    }

    written: list[str] = []
    for name, content in wrappers.items():
        target = bin_dir / name
        target.write_text(content, encoding="utf-8")
        target.chmod(0o755)
        written.append(str(target))
    return written


def refresh_installed_assets(
    cfg: PortmanConfig,
    *,
    prefix: Path = DEFAULT_PREFIX,
    bin_dir: Path = DEFAULT_BIN_DIR,
    scanelf_bin: Path = Path("/usr/bin/scanelf"),
) -> tuple[list[str], bool]:
    """Refresh portman-owned hooks/plugins/eclasses/wrappers without touching user config or VDB.

    Never modifies `/etc/portage/make.conf`, `/etc/portage/repos.conf/*`,
    `/etc/portage/package.*`, `/var/db/pkg`, or `/var/lib/portage/world`.
    """
    from portman.migrate import write_portman_bashrc
    from portman.portage_sync import install_portage_sync_plugin

    refreshed: list[str] = []
    eclass_changed = False

    # 1. Portage sync plugin (`portage.sync.modules.portman`)
    plugin_dir = install_portage_sync_plugin()
    if plugin_dir is not None:
        refreshed.append(f"sync-plugin:{plugin_dir}")

    # 2. arch.eclass in ::arch (and any repo containing eclass/arch.eclass)
    src_eclass = Path(__file__).parent / "eclass" / "arch.eclass"
    if src_eclass.is_file():
        new_bytes = src_eclass.read_bytes()
        new_hash = hashlib.md5(new_bytes).hexdigest()
        repo_dirs = [cfg.arch_repo_dir, cfg.aur_repo_dir]
        for crepo in load_custom_repos(cfg.portage_conf_dir).values():
            repo_dirs.append(crepo.location)
        for rdir in dict.fromkeys(repo_dirs):
            dst = rdir / "eclass" / "arch.eclass"
            if dst.is_file() or (rdir == cfg.arch_repo_dir and rdir.is_dir()):
                old_hash = hashlib.md5(dst.read_bytes()).hexdigest() if dst.is_file() else ""
                if old_hash != new_hash:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(new_bytes)
                    refreshed.append(f"eclass:{dst}")
                    eclass_changed = True

    # 3. /etc/portage/bashrc (only if absent or portman-managed)
    if cfg.portage_conf_dir.is_dir():
        if write_portman_bashrc(cfg.portage_conf_dir, only_if_managed=True):
            refreshed.append(f"bashrc:{cfg.portage_conf_dir / 'bashrc'}")

    # 4. /usr/local/bin wrappers (only if isolated /opt/portman runtime exists)
    for w in write_cli_wrappers(prefix=prefix, bin_dir=bin_dir):
        refreshed.append(f"wrapper:{w}")

    # 5. /usr/bin/scanelf shim if absent (never overwrite real pax-utils scanelf)
    if scanelf_bin.parent.is_dir() and not scanelf_bin.exists():
        scanelf_bin.write_text("#!/bin/sh\nexec portman _scanelf \"$@\"\n", encoding="utf-8")
        scanelf_bin.chmod(0o755)
        refreshed.append(f"shim:{scanelf_bin}")

    return refreshed, eclass_changed


def upgrade_isolated_portage(
    version: str,
    *,
    prefix: Path = DEFAULT_PREFIX,
) -> None:
    """Upgrade Gentoo Portage inside `/opt/portman` (and `/usr/lib/portage`, `/usr/share/portage`) without pacman/gcc."""
    from portman.archdb import download_bytes

    py_wrapper = prefix / "bin" / "python3"
    if not py_wrapper.exists():
        raise RuntimeError(
            f"Isolated portman Python runtime not found at {py_wrapper}; "
            "cannot upgrade isolated Portage."
        )

    for tool in ("meson", "ninja"):
        if not shutil.which(tool):
            raise RuntimeError(f"Required build tool '{tool}' not found in PATH.")

    url = f"https://github.com/gentoo/portage/archive/refs/tags/portage-{version}.tar.gz"
    print(f"[portman] Downloading Gentoo Portage {version} from {url}...", flush=True)
    tarball = download_bytes(url, timeout=180)

    py_ver = subprocess.check_output(
        [str(py_wrapper), "-c", 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'],
        text=True,
    ).strip()

    with tempfile.TemporaryDirectory(prefix="portman-portage-upgrade.") as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / "portage.tar.gz"
        tar_path.write_bytes(tarball)
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tmp_path)

        src_dir = tmp_path / f"portage-portage-{version}"
        if not src_dir.is_dir():
            raise RuntimeError(f"Unexpected Portage tarball layout (missing {src_dir.name})")

        # Allow pure-Python Portage install without requiring gcc
        meson_file = src_dir / "meson.build"
        s = meson_file.read_text(encoding="utf-8")
        s = s.replace("'c',\n", "")
        s = s.replace("cc = meson.get_compiler('c')", "if false\ncc = meson.get_compiler('c')")
        s = s.replace("language : 'c'\n)", "language : 'c'\n)\nendif")
        meson_file.write_text(s, encoding="utf-8")

        build_dir = src_dir / "build"
        destdir = tmp_path / "stage"
        print(f"[portman] Building Portage {version} (pure-Python)...", flush=True)
        subprocess.run(
            [
                "meson",
                "setup",
                str(build_dir),
                str(src_dir),
                "--prefix=/usr",
                "--sysconfdir=/etc",
                "--localstatedir=/var",
                "-Dsystem-wide=true",
                "-Dnative-extensions=false",
                "-Drsync-verify=false",
                "-Ddoc=false",
                "-Dapidoc=false",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(["ninja", "-C", str(build_dir)], check=True, stdout=subprocess.PIPE)
        env = dict(os.environ, DESTDIR=str(destdir))
        subprocess.run(["ninja", "-C", str(build_dir), "install"], check=True, env=env, stdout=subprocess.PIPE)

        # Copy pure-Python Portage modules into isolated /opt/portman site-packages
        stage_site_candidates = list((destdir / "usr" / "lib").glob("python*/site-packages"))
        if not stage_site_candidates:
            raise RuntimeError("Built Portage did not produce python*/site-packages")
        stage_site = stage_site_candidates[0]
        target_site = prefix / "lib" / f"python{py_ver}" / "site-packages"
        target_site.mkdir(parents=True, exist_ok=True)

        for mod_name in ("portage", "_emerge"):
            src_mod = stage_site / mod_name
            dst_mod = target_site / mod_name
            if src_mod.is_dir():
                if dst_mod.exists():
                    shutil.rmtree(dst_mod)
                shutil.copytree(src_mod, dst_mod)

        # Update isolated entrypoint scripts
        script_map = {
            destdir / "usr" / "sbin" / "emerge": prefix / "bin" / "emerge.py",
            destdir / "usr" / "bin" / "ebuild": prefix / "bin" / "ebuild.py",
            destdir / "usr" / "sbin" / "fixpackages": prefix / "bin" / "fixpackages.py",
            destdir / "usr" / "sbin" / "emaint": prefix / "bin" / "emaint.py",
        }
        for src_bin, dst_bin in script_map.items():
            if src_bin.is_file():
                shutil.copy2(src_bin, dst_bin)
                dst_bin.chmod(0o755)

        # Update Portage runtime helpers under /usr/lib/portage and /usr/share/portage (preserving repos.conf!)
        for rel in ("usr/lib/portage", "usr/share/portage"):
            src_tree = destdir / rel
            dst_tree = Path("/") / rel
            if not src_tree.is_dir():
                continue
            saved_repos_conf = None
            repos_conf_path = dst_tree / "config" / "repos.conf"
            if rel == "usr/share/portage" and repos_conf_path.is_file():
                saved_repos_conf = repos_conf_path.read_bytes()
            shutil.copytree(src_tree, dst_tree, dirs_exist_ok=True)
            if saved_repos_conf is not None:
                repos_conf_path.write_bytes(saved_repos_conf)


def run_self_update(
    cfg: PortmanConfig,
    *,
    repo_url: str | None = None,
    branch: str | None = None,
    source_dir: Path | None = None,
    portage_version: str | None = None,
    prefix: Path = DEFAULT_PREFIX,
    bin_dir: Path = DEFAULT_BIN_DIR,
    scanelf_bin: Path = Path("/usr/bin/scanelf"),
    check_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
) -> SelfUpdateResult:
    """Update portman in place (atomic swap + refresh sync plugin/eclass/bashrc/wrappers)."""
    install_dir = prefix / "src" / "portman"
    url, br = _detect_repo_and_branch(install_dir, repo_url, branch)
    old_commit = _git_output(install_dir, "rev-parse", "--short", "HEAD")
    old_full_commit = _git_output(install_dir, "rev-parse", "HEAD")
    old_ver = _read_version_from_dir(install_dir) if install_dir.is_dir() else "not-installed"

    result = SelfUpdateResult(old_commit=old_commit)

    if check_only:
        if source_dir is not None:
            new_ver = _read_version_from_dir(source_dir)
            new_full = _git_output(source_dir, "rev-parse", "HEAD")
            result.new_commit = new_full[:7] if new_full else ""
            result.updated = bool(new_full != old_full_commit or new_ver != old_ver)
            print(
                f"[portman] Installed: {old_ver} ({old_commit or 'local'}) | "
                f"Source: {new_ver} ({result.new_commit or 'local'})",
                flush=True,
            )
            return result

        remote_full = _remote_head_commit(url, br)
        result.new_commit = remote_full[:7] if remote_full else ""
        if remote_full and old_full_commit and remote_full == old_full_commit:
            print(
                f"[portman] Up to date: {old_ver} ({old_commit}) on {br} ({url})",
                flush=True,
            )
            result.updated = False
        else:
            print(
                f"[portman] Update available on {br} ({url}): "
                f"{old_commit or 'unknown'} -> {result.new_commit or 'unknown'}",
                flush=True,
            )
            result.updated = True
        return result

    # Quick up-to-date check when pulling from git (unless --force or --portage-version)
    if source_dir is None and not force and not portage_version and old_full_commit:
        try:
            remote_full = _remote_head_commit(url, br)
            if remote_full and remote_full == old_full_commit:
                result.new_commit = old_commit
                print(
                    f"[portman] Already up to date ({old_ver} @ {old_commit}). "
                    "Use --force to re-apply and refresh assets.",
                    flush=True,
                )
                return result
        except Exception:
            pass

    if dry_run:
        target_desc = str(source_dir) if source_dir else f"{url} ({br})"
        print(f"[portman] [dry-run] Would update {install_dir} from {target_desc}", flush=True)
        if portage_version:
            print(f"[portman] [dry-run] Would upgrade isolated Portage -> {portage_version}", flush=True)
        print("[portman] [dry-run] Would refresh sync plugin, arch.eclass, bashrc, and wrappers.", flush=True)
        return result

    # Stage new source into sibling directory under prefix/src for atomic rename
    src_parent = install_dir.parent
    src_parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".portman-stage.", dir=str(src_parent)))
    backup_dir = src_parent / ".portman-backup"

    try:
        if source_dir is not None:
            if not source_dir.is_dir():
                raise RuntimeError(f"Source directory not found: {source_dir}")
            print(f"[portman] Staging update from local directory {source_dir}...", flush=True)
            shutil.rmtree(stage_dir)
            shutil.copytree(
                source_dir,
                stage_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv", ".pytest_cache"),
            )
        else:
            print(f"[portman] Fetching portman ({br}) from {url}...", flush=True)
            shutil.rmtree(stage_dir)
            res = subprocess.run(
                ["git", "clone", "--depth=1", "--branch", br, url, str(stage_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f"git clone failed: {res.stderr.strip()}")

        _validate_staged_source(stage_dir)
        new_commit = _git_output(stage_dir, "rev-parse", "--short", "HEAD")
        new_ver = _read_version_from_dir(stage_dir)
        result.new_commit = new_commit

        # Atomic swap with automatic rollback on failure
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        had_existing = install_dir.exists()
        if had_existing:
            install_dir.rename(backup_dir)
        try:
            stage_dir.rename(install_dir)
        except Exception:
            if had_existing and backup_dir.exists() and not install_dir.exists():
                backup_dir.rename(install_dir)
            raise

        # Optional isolated Portage runtime upgrade
        if portage_version:
            upgrade_isolated_portage(portage_version, prefix=prefix)
            result.portage_upgraded = portage_version

        # Invoke _post-update using the NEWLY installed source tree so new hooks/wrappers apply!
        py_exec = str(prefix / "bin" / "python3") if (prefix / "bin" / "python3").exists() else sys.executable
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{install_dir}" + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
        post_cmd = [
            py_exec,
            "-P",
            "-m",
            "portman.cli",
            "_post-update",
            "--prefix",
            str(prefix),
            "--bin-dir",
            str(bin_dir),
            "--conf-dir",
            str(cfg.portage_conf_dir),
            "--arch-repo-dir",
            str(cfg.arch_repo_dir),
            "--aur-repo-dir",
            str(cfg.aur_repo_dir),
            "--scanelf-bin",
            str(scanelf_bin),
        ]
        post_res = subprocess.run(
            post_cmd,
            cwd=str(install_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if post_res.returncode != 0:
            raise RuntimeError(f"Post-update refresh failed: {post_res.stderr.strip() or post_res.stdout.strip()}")

        for line in post_res.stdout.splitlines():
            if line.startswith("REFRESHED:"):
                result.refreshed.append(line[len("REFRESHED:") :])
            elif line.strip() == "ECLASS_CHANGED=1":
                result.eclass_changed = True

        # Everything succeeded — discard backup
        if backup_dir.exists():
            shutil.rmtree(backup_dir)

        result.updated = True
        print(
            f"[portman] Self-update complete: {old_ver} ({old_commit or 'none'}) -> "
            f"{new_ver} ({new_commit or 'local'})",
            flush=True,
        )
        if result.portage_upgraded:
            print(f"[portman] Upgraded isolated Portage runtime -> {result.portage_upgraded}", flush=True)
        if result.refreshed:
            print(f"[portman] Refreshed {len(result.refreshed)} runtime asset(s).", flush=True)
        if result.eclass_changed:
            print(
                "[portman] Note: arch.eclass was updated; run `emerge --sync` to refresh repository metadata cache.",
                flush=True,
            )
        return result

    except Exception:
        # Roll back install_dir if swap already happened and backup exists
        if backup_dir.exists():
            if install_dir.exists():
                shutil.rmtree(install_dir, ignore_errors=True)
            backup_dir.rename(install_dir)
        raise
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
