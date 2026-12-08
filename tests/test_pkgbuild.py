"""Unit tests for PKGBUILD(5) metadata parsing, checksums (b2/sha512/sha256/md5), and VCS URIs."""

import hashlib
import tempfile
import unittest
from pathlib import Path

from portman.source_fetch import (
    _strip_vcs_query,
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
        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = Path(tmp) / "etc/portage"
            (conf_dir / "repos.conf").mkdir(parents=True)
            (conf_dir / "repos.conf/archlinuxcn.conf").write_text(
                "[archlinuxcn]\n"
                "location = /var/db/repos/archlinuxcn\n"
                "sync-type = portman\n"
                "sync-uri = https://mirrors.ustc.edu.cn/archlinuxcn/$arch\n"
                "sync-portman-pkgbuild-uri = git-subdir+https://github.com/archlinuxcn/repo.git#archlinuxcn/$pkgbase\n",
                encoding="utf-8",
            )
            cands = resolve_pkgbuild_candidates("archlinuxcn", "yay", conf_dir=conf_dir)
            self.assertEqual(
                cands,
                [
                    "git-subdir+https://github.com/archlinuxcn/repo.git#archlinuxcn/yay",
                    "https://aur.archlinux.org/yay.git",
                ],
            )


if __name__ == "__main__":
    unittest.main()
