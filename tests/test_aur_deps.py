"""Unit tests for transitive AUR -> AUR dependencies and AUR-only virtual provides."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portman.archdb import ArchPackage, fetch_aur_rpc_recursive
from portman.config import PortmanConfig
from portman.repo_gen import generate_arch_repo, generate_aur_overlay


class TestAurToAurDependencies(unittest.TestCase):
    def test_recursive_aur_and_virtual_provides(self) -> None:
        fake_aur = {
            "aur-app": ArchPackage(
                name="aur-app",
                version="1.0-1",
                repo="aur",
                depends=["glibc", "aur-mid", "my-aur-virt"],
            ),
            "aur-mid": ArchPackage(
                name="aur-mid",
                version="0.5-1",
                repo="aur",
                depends=["aur-leaf"],
            ),
            "aur-leaf": ArchPackage(
                name="aur-leaf",
                version="0.1-1",
                repo="aur",
                depends=["glibc"],
            ),
            "aur-virt-provider": ArchPackage(
                name="aur-virt-provider",
                version="2.0-1",
                repo="aur",
                provides=["my-aur-virt"],
                depends=["glibc"],
            ),
        }

        def fake_fetch(names: list[str]) -> dict[str, ArchPackage]:
            return {n: fake_aur[n] for n in names if n in fake_aur}

        def fake_search_prov(prov: str) -> list[str]:
            if prov == "my-aur-virt":
                return ["aur-virt-provider"]
            return []

        with patch("portman.archdb.fetch_aur_rpc_packages", side_effect=fake_fetch), patch(
            "portman.archdb.search_aur_by_provides", side_effect=fake_search_prov
        ):
            resolved = fetch_aur_rpc_recursive(["aur-app"], {"glibc", "base-devel"}, set())

        self.assertEqual(
            set(resolved.keys()),
            {"aur-app", "aur-mid", "aur-leaf", "aur-virt-provider"},
        )

        # Verify generate_aur_overlay writes BOTH arch/* ebuilds AND ::aur/virtual/arch-my-aur-virt
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = PortmanConfig(
                state_dir=root / "state",
                arch_repo_dir=root / "repos/arch",
                aur_repo_dir=root / "repos/aur",
                portage_conf_dir=root / "etc/portage",
            )
            official = {
                "glibc": ArchPackage(name="glibc", version="2.44-1", repo="core", filename="glibc.pkg.tar.zst"),
                "base-devel": ArchPackage(name="base-devel", version="1-2", repo="core", filename="base-devel.pkg.tar.zst"),
            }
            generate_arch_repo(cfg, official)
            count = generate_aur_overlay(cfg, resolved, official_pkgs=official)
            self.assertEqual(count, 4)

            app_eb = (cfg.aur_repo_dir / "arch/aur-app/aur-app-0.1.0-r1000.ebuild").read_text()
            self.assertIn("arch/aur-mid", app_eb)
            self.assertIn("virtual/arch-my-aur-virt", app_eb)
            self.assertIn("arch/base-devel", app_eb)

            virt_eb = cfg.aur_repo_dir / "virtual/arch-my-aur-virt/arch-my-aur-virt-1.ebuild"
            self.assertTrue(virt_eb.is_file())
            self.assertIn("arch/aur-virt-provider", virt_eb.read_text())


if __name__ == "__main__":
    unittest.main()
