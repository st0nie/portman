"""Unit tests for lossless `portman rollback` (Portage VDB -> /var/lib/pacman/local)."""

import tempfile
import unittest
from pathlib import Path

from portman.archdb import read_local_pacman_db
from portman.config import PortmanConfig
from portman.rollback import rollback_to_pacman


class TestRollbackToPacman(unittest.TestCase):
    def test_rollback_exports_migrated_binpkg_and_aur_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = PortmanConfig(
                vdb_dir=root / "vdb",
                pacman_local_dir=root / "pacman/local",
                world_file=root / "portage/world",
            )
            (cfg.vdb_dir / "arch").mkdir(parents=True)
            cfg.pacman_local_dir.mkdir(parents=True)
            cfg.world_file.parent.mkdir(parents=True)

            # 1. Migrated untouched package with ARCH_DESC
            d1 = cfg.vdb_dir / "arch/bash-0.5.3.20-r1000"
            d1.mkdir()
            (d1 / "ARCH_PKGNAME").write_text("bash\n")
            (d1 / "ARCH_VER").write_text("5.3.20-1\n")
            (d1 / "ARCH_DESC").write_text(
                "%NAME%\nbash\n\n%VERSION%\n5.3.20-1\n\n%PROVIDES%\nsh\n\n%REASON%\n1\n"
            )
            (d1 / "CONTENTS").write_text("dir /usr/bin\nobj /usr/bin/bash deadbeef 1234\n")

            # 2. Binary package installed via emerge with ARCH_PKGINFO
            d2 = cfg.vdb_dir / "arch/jq-0.1.8.2-r1000"
            d2.mkdir()
            (d2 / "ARCH_PKGNAME").write_text("jq\n")
            (d2 / "ARCH_VER").write_text("1.8.2-1\n")
            (d2 / "ARCH_PKGINFO").write_text(
                "pkgname = jq\npkgbase = jq\npkgver = 1.8.2-1\npkgdesc = JSON processor\n"
                "arch = x86_64\nsize = 500000\ndepend = glibc\ndepend = oniguruma\n"
            )
            (d2 / "CONTENTS").write_text("obj /usr/bin/jq abcdef 1234\n")

            # 3. AUR source-built package (no ARCH_DESC / ARCH_PKGINFO)
            d3 = cfg.vdb_dir / "arch/pfetch-0.1.11.0-r1000"
            d3.mkdir()
            (d3 / "ARCH_PKGNAME").write_text("pfetch\n")
            (d3 / "ARCH_VER").write_text("1.11.0-1\n")
            (d3 / "DESCRIPTION").write_text("Pretty system info\n")
            (d3 / "RDEPEND").write_text("arch/bash virtual/arch-sh legacy_flag? ( arch/unused-opt )\n")
            (d3 / "ARCH_OPTDEPENDS").write_text("pciutils: GPU detection\n")
            (d3 / "CONTENTS").write_text("obj /usr/bin/pfetch 112233 1234\n")

            # Mark jq and pfetch as explicit in @world; bash as dependency
            cfg.world_file.write_text("arch/jq\narch/pfetch\n")

            # Fake retired pacman shim + backup
            fake_pacman = root / "pacman_bin"
            fake_backup = root / "pacman_bin.portman-retired"
            fake_pacman.write_text("#!/bin/sh\nexec portman _pacman-shim \"$@\"\n")
            fake_backup.write_bytes(b"\x7fELF-real-pacman")
            fake_scanelf = root / "scanelf"
            fake_scanelf.write_text("#!/bin/sh\nexec portman _scanelf \"$@\"\n")

            stats = rollback_to_pacman(
                cfg,
                purge=False,
                pacman_bin=fake_pacman,
                scanelf_bin=fake_scanelf,
            )
            self.assertEqual(stats["exported_packages"], 3)
            self.assertEqual(stats["explicit_packages"], 2)
            self.assertEqual(stats["pacman_binary"], "restored from backup")
            self.assertTrue(stats["scanelf_shim_removed"])
            self.assertEqual(fake_pacman.read_bytes(), b"\x7fELF-real-pacman")
            self.assertFalse(fake_scanelf.exists())

            # Verify exported pacman local DB parses cleanly with read_local_pacman_db
            self.assertEqual((cfg.pacman_local_dir / "ALPM_DB_VERSION").read_text().strip(), "9")
            restored = read_local_pacman_db(cfg.pacman_local_dir)
            self.assertEqual(set(restored.keys()), {"bash", "jq", "pfetch"})
            self.assertEqual(restored["bash"].reason, 1)  # dep
            self.assertEqual(restored["jq"].reason, 0)  # explicit (@world)
            self.assertEqual(restored["pfetch"].reason, 0)  # explicit (@world)
            self.assertEqual(restored["jq"].depends, ["glibc", "oniguruma"])
            self.assertEqual(restored["pfetch"].depends, ["bash"])
            self.assertEqual(restored["pfetch"].optdepends, ["pciutils: GPU detection"])
            self.assertIn("usr/bin/jq", restored["jq"].files)
            self.assertIn("usr/bin/", restored["jq"].files)


if __name__ == "__main__":
    unittest.main()
