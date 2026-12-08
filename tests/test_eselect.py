"""Unit tests for Gentoo `eselect`-style provider/repository/profile management."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from portman.archdb import ArchPackage
from portman.config import PortmanConfig
from portman.eselect import run_eselect
from portman.repo_gen import generate_arch_repo


class TestEselect(unittest.TestCase):
    def test_eselect_provider_list_set_show_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = PortmanConfig(
                state_dir=root / "state",
                arch_repo_dir=root / "repos/arch",
                aur_repo_dir=root / "repos/aur",
                portage_conf_dir=root / "etc/portage",
                vdb_dir=root / "vdb",
            )
            official = {
                "jack2": ArchPackage(
                    name="jack2",
                    version="1.9.22-1",
                    repo="extra",
                    desc="JACK audio server",
                    filename="jack2.pkg.tar.zst",
                    provides=["jack"],
                ),
                "pipewire-jack": ArchPackage(
                    name="pipewire-jack",
                    version="1:1.6.5-1",
                    repo="extra",
                    desc="PipeWire JACK support",
                    filename="pipewire-jack.pkg.tar.zst",
                    provides=["jack"],
                ),
            }
            generate_arch_repo(cfg, official)

            # 1. `eselect provider list jack` -> jack2 is [1] *
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_eselect(cfg, ["provider", "list", "jack"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[1]   jack2 *", out)
            self.assertIn("[2]   pipewire-jack", out)

            # 2. `eselect provider set jack 2` (by index number!)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_eselect(cfg, ["provider", "set", "jack", "2"])
            self.assertEqual(rc, 0)

            # 3. `eselect provider show jack` -> pipewire-jack
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_eselect(cfg, ["provider", "show", "jack"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "pipewire-jack")

            # Verify virtual ebuild was updated immediately
            veb = (cfg.arch_repo_dir / "virtual/arch-jack/arch-jack-1.ebuild").read_text()
            self.assertIn("|| ( arch/pipewire-jack arch/jack2 )", veb)

            # 4. `eselect provider unset jack` -> back to jack2
            rc = run_eselect(cfg, ["provider", "unset", "jack"])
            self.assertEqual(rc, 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                run_eselect(cfg, ["provider", "show", "jack"])
            self.assertEqual(buf.getvalue().strip(), "jack2")

            # 5. `eselect repository list`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_eselect(cfg, ["repository", "list"])
            self.assertEqual(rc, 0)
            self.assertIn("arch *", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
