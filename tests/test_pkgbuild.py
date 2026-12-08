"""Unit tests for PKGBUILD(5) metadata parsing, checksums (b2/sha512/sha256/md5), and VCS URIs."""

import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from portman.archdb import scan_local_pkgbuild_repo, sync_git_pkgbuild_repo
from portman.config import PortmanConfig, load_custom_repos
from portman.repo_gen import generate_custom_repo_overlay
from portman.source_fetch import (
    _split_git_subdir_spec,
    _strip_vcs_query,
    clone_pkgbuild,
    compute_checksum,
    inspect_pkgbuild_metadata,
    parse_source_entry,
    resolve_pkgbuild_candidates,
    verify_source_checksums,
)


class TestPkgbuildSupport(unittest.TestCase):
    def test_vcs_signed_query_and_fragment(self) -> None:
        url, frag, signed = _strip_vcs_query("https://github.com/org/repo.git#tag=v1.2.3?signed")
        self.assertEqual(url, "https://github.com/org/repo.git")
        self.assertEqual(frag, "tag=v1.2.3")
        self.assertTrue(signed)

        name, uri = parse_source_entry("custom-name.tar.gz::https://example.com/dl?id=1")
        self.assertEqual(name, "custom-name.tar.gz")
        self.assertEqual(uri, "https://example.com/dl?id=1")

    def test_all_checksum_algorithms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.tar.gz"
            payload = b"portman pkgbuild test payload"
            p.write_bytes(payload)

            checksums = {
                "b2sums": [hashlib.blake2b(payload, digest_size=64).hexdigest()],
                "sha512sums": [hashlib.sha512(payload).hexdigest()],
                "sha256sums": [hashlib.sha256(payload).hexdigest()],
                "md5sums": [hashlib.md5(payload).hexdigest()],
            }
            verify_source_checksums(p, 0, checksums)
            self.assertEqual(compute_checksum(p, "blake2b"), checksums["b2sums"][0])

            # Tampered b2sum must raise
            bad = dict(checksums, b2sums=["0" * 128])
            with self.assertRaises(RuntimeError):
                verify_source_checksums(p, 0, bad)

    def test_inspect_pkgbuild_arrays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pb_dir = Path(tmp)
            (pb_dir / "PKGBUILD").write_text(
                'pkgname=(foo foo-libs)\n'
                'pkgver=1.2.3\n'
                'pkgrel=1\n'
                'source=("https://example.com/foo-$pkgver.tar.gz" "local.patch")\n'
                'source_x86_64=("https://example.com/extra-x86_64.bin")\n'
                'noextract=("extra-x86_64.bin")\n'
                'b2sums=("SKIP" "SKIP")\n'
                'b2sums_x86_64=("SKIP")\n'
                'options=("!lto" "staticlibs")\n'
                'validpgpkeys=("DEADBEEF")\n',
                encoding="utf-8",
            )
            meta = inspect_pkgbuild_metadata(pb_dir)
            self.assertEqual(
                meta["source"],
                [
                    "https://example.com/foo-1.2.3.tar.gz",
                    "local.patch",
                    "https://example.com/extra-x86_64.bin",
                ],
            )
            self.assertEqual(meta["noextract"], ["extra-x86_64.bin"])
            self.assertEqual(meta["options"], ["!lto", "staticlibs"])
            self.assertEqual(meta["validpgpkeys"], ["DEADBEEF"])
            self.assertEqual(meta["checksums"]["b2sums"], ["SKIP", "SKIP", "SKIP"])

    def test_custom_repo_pkgbuild_uri_resolution(self) -> None:
        self.assertEqual(
            _split_git_subdir_spec("https://github.com/archlinuxcn/repo.git::archlinuxcn/yay"),
            ("https://github.com/archlinuxcn/repo.git", "archlinuxcn/yay"),
        )
        self.assertEqual(
            _split_git_subdir_spec("https://github.com/archlinuxcn/repo.git#archlinuxcn/yay"),
            ("https://github.com/archlinuxcn/repo.git", "archlinuxcn/yay"),
        )
        self.assertIsNone(_split_git_subdir_spec("https://github.com/archlinuxcn/repo.git"))

        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = Path(tmp) / "etc/portage"
            (conf_dir / "repos.conf").mkdir(parents=True)
            (conf_dir / "repos.conf/archlinuxcn.conf").write_text(
                "[archlinuxcn]\n"
                "location = /var/db/repos/archlinuxcn\n"
                "sync-type = portman\n"
                "sync-uri = https://mirrors.ustc.edu.cn/archlinuxcn/$arch\n"
                "sync-portman-pkgbuild-uri = git-subdir+https://github.com/archlinuxcn/repo.git::archlinuxcn/$pkgbase\n",
                encoding="utf-8",
            )
            cands = resolve_pkgbuild_candidates("archlinuxcn", "yay", conf_dir=conf_dir)
            self.assertEqual(
                cands,
                [
                    "git-subdir+https://github.com/archlinuxcn/repo.git::archlinuxcn/yay",
                    "https://aur.archlinux.org/yay.git",
                ],
            )

    def test_local_pkgbuild_overlay_scan_generate_and_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_src = root / "local-pkgbuilds"
            # 1) Direct `<root>/<pkg>/PKGBUILD` with companion source file
            p1 = local_src / "my-tool"
            p1.mkdir(parents=True)
            (p1 / "my-tool.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            (p1 / "PKGBUILD").write_text(
                'pkgname=my-tool\n'
                'pkgver=1.2.3\n'
                'pkgrel=1\n'
                'pkgdesc="Local test tool --with-flag"\n'
                'depends=(sh)\n'
                'optdepends=("bash: interactive shell support")\n'
                'source=("my-tool.sh")\n'
                'sha256sums=("SKIP")\n',
                encoding="utf-8",
            )
            # 2) Nested `<root>/<cat>/<dir>/PKGBUILD` with split packages & custom folder name
            p2 = local_src / "utils" / "custom-folder"
            p2.mkdir(parents=True)
            (p2 / "PKGBUILD").write_text(
                'pkgbase=split-demo\n'
                'pkgname=(split-demo split-demo-doc)\n'
                'epoch=2\n'
                'pkgver=0.5\n'
                'pkgrel=1\n'
                'pkgdesc="Split demo package"\n',
                encoding="utf-8",
            )

            pkgs = scan_local_pkgbuild_repo(local_src, "local")
            self.assertEqual(sorted(pkgs.keys()), ["my-tool", "split-demo", "split-demo-doc"])
            self.assertEqual(pkgs["my-tool"].desc, "Local test tool --with-flag")
            self.assertEqual(pkgs["split-demo-doc"].base, "split-demo")
            self.assertEqual(pkgs["split-demo"].version, "2:0.5-1")

            # Generate Portage overlay with is_binary_repo=False
            conf_dir = root / "etc/portage"
            (conf_dir / "repos.conf").mkdir(parents=True)
            overlay_dir = root / "var/db/repos/local"
            (conf_dir / "repos.conf/local.conf").write_text(
                "[local]\n"
                f"location = {overlay_dir}\n"
                "priority = 60\n"
                "sync-type = portman\n"
                f"sync-uri = file://{local_src}\n"
                "auto-sync = yes\n",
                encoding="utf-8",
            )
            cfg = PortmanConfig(
                arch_repo_dir=root / "var/db/repos/arch",
                aur_repo_dir=root / "var/db/repos/aur",
                state_dir=root / "var/lib/portman",
                cache_dir=root / "var/cache/portman",
                portage_conf_dir=conf_dir,
            )
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            (cfg.state_dir / "arch_index.json").write_text(
                '{"base-devel": {"arch_name": "base-devel"}, "bash": {"arch_name": "bash"}}',
                encoding="utf-8",
            )
            (cfg.state_dir / "virtual_providers.json").write_text(
                '{"sh": ["bash"]}',
                encoding="utf-8",
            )
            count = generate_custom_repo_overlay(
                cfg, "local", pkgs, overlay_dir=overlay_dir, is_binary_repo=False
            )
            self.assertEqual(count, 3)

            ebuild_text = (overlay_dir / "arch/my-tool/my-tool-0.1.2.3-r1000.ebuild").read_text(
                encoding="utf-8"
            )
            self.assertIn('ARCH_REPO="local"', ebuild_text)
            self.assertNotIn("ARCH_FILENAME=", ebuild_text)
            self.assertIn("virtual/arch-sh", ebuild_text)
            self.assertIn("arch/base-devel", ebuild_text)
            self.assertIn('IUSE=""', ebuild_text)
            self.assertIn('ARCH_OPTDEPENDS=(', ebuild_text)
            self.assertIn('"bash: interactive shell support"', ebuild_text)
            self.assertIn('ARCH_OPTFEATURES=(', ebuild_text)
            self.assertIn('"arch/bash|interactive shell support"', ebuild_text)
            self.assertNotIn("bash?", ebuild_text)

            # Resolve candidates & clone_pkgbuild (both direct & fallback folder name)
            self.assertEqual(
                resolve_pkgbuild_candidates("local", "my-tool", conf_dir=conf_dir),
                [f"local-dir+{local_src}"],
            )
            dest1 = root / "work1"
            clone_pkgbuild("local", "my-tool", dest1, cfg=cfg)
            self.assertTrue((dest1 / "PKGBUILD").is_file())
            self.assertTrue((dest1 / "my-tool.sh").is_file())

            dest2 = root / "work2"
            clone_pkgbuild("local", "split-demo", dest2, cfg=cfg)
            self.assertTrue((dest2 / "PKGBUILD").is_file())

    def test_online_git_pkgbuild_overlay_sync_update_and_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote-overlay.git-src"
            pkg_dir = remote / "packages" / "git-hello"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "hello.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
            (pkg_dir / "PKGBUILD").write_text(
                'pkgname=git-hello\n'
                'pkgver=1.0.0\n'
                'pkgrel=1\n'
                'pkgdesc="Git overlay package"\n'
                'source=("hello.sh")\n'
                'sha256sums=("SKIP")\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-b", "dev"], cwd=remote, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "test@portman.local"], cwd=remote, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=remote, check=True)
            subprocess.run(["git", "add", "."], cwd=remote, check=True)
            subprocess.run(["git", "commit", "-m", "v1"], cwd=remote, check=True, stdout=subprocess.PIPE)

            conf_dir = root / "etc/portage"
            (conf_dir / "repos.conf").mkdir(parents=True)
            overlay_dir = root / "var/db/repos/my-overlay"
            (conf_dir / "repos.conf/my-overlay.conf").write_text(
                "[my-overlay]\n"
                f"location = {overlay_dir}\n"
                "priority = 55\n"
                "sync-type = portman\n"
                f"sync-uri = git+file://{remote}::packages\n"
                "sync-portman-branch = dev\n"
                "auto-sync = yes\n",
                encoding="utf-8",
            )
            # Also verify plain `https://.../*.git` detection
            (conf_dir / "repos.conf/plain-git.conf").write_text(
                "[plain-git]\n"
                "sync-type = portman\n"
                "sync-uri = https://github.com/alice/my-pkgbuilds.git\n"
                "sync-portman-subdir = pkgs\n",
                encoding="utf-8",
            )

            crepos = load_custom_repos(conf_dir)
            crepo = crepos["my-overlay"]
            self.assertTrue(crepo.is_git_pkgbuild_repo)
            self.assertFalse(crepo.is_local_pkgbuild_repo)
            self.assertEqual(crepo.git_pkgbuild_url_and_subdir, (f"file://{remote}", "packages"))
            self.assertTrue(crepos["plain-git"].is_git_pkgbuild_repo)
            self.assertEqual(
                crepos["plain-git"].git_pkgbuild_url_and_subdir,
                ("https://github.com/alice/my-pkgbuilds.git", "pkgs"),
            )

            cfg = PortmanConfig(
                arch_repo_dir=root / "var/db/repos/arch",
                aur_repo_dir=root / "var/db/repos/aur",
                state_dir=root / "var/lib/portman",
                cache_dir=root / "var/cache/portman",
                portage_conf_dir=conf_dir,
            )

            # 1) Initial sync & overlay generation
            pkgs1 = sync_git_pkgbuild_repo(cfg, crepo, force=True)
            self.assertEqual(pkgs1["git-hello"].version, "1.0.0-1")
            count = generate_custom_repo_overlay(cfg, "my-overlay", pkgs1, overlay_dir=overlay_dir, is_binary_repo=False)
            self.assertEqual(count, 1)

            # 2) Upstream bumps version -> re-sync picks up 1.1.0-1
            (pkg_dir / "PKGBUILD").write_text(
                'pkgname=git-hello\n'
                'pkgver=1.1.0\n'
                'pkgrel=1\n'
                'pkgdesc="Git overlay package v2"\n'
                'source=("hello.sh")\n'
                'sha256sums=("SKIP")\n',
                encoding="utf-8",
            )
            (pkg_dir / "hello.sh").write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=remote, check=True)
            subprocess.run(["git", "commit", "-m", "v2"], cwd=remote, check=True, stdout=subprocess.PIPE)

            pkgs2 = sync_git_pkgbuild_repo(cfg, crepo, force=True)
            self.assertEqual(pkgs2["git-hello"].version, "1.1.0-1")

            # 3) clone_pkgbuild copies from synced checkout (and auto-recovers even if cache checkout is wiped!)
            shutil.rmtree(crepo.git_checkout_dir(cfg.cache_dir))
            dest = root / "work-git"
            clone_pkgbuild("my-overlay", "git-hello", dest, cfg=cfg)
            self.assertIn("echo v2", (dest / "hello.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
