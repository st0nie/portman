"""Unit tests for 100% alpm-hooks(5) parity in portman.hooks."""

import os
import tempfile
import unittest
from pathlib import Path

from portman.config import PortmanConfig
from portman.hooks import (
    flush_alpm_transaction,
    load_alpm_hooks,
    run_alpm_hooks_for_cpv,
)


class TestAlpmHooksParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = PortmanConfig(
            alpm_hooks_dir=self.root / "usr_hooks",
            alpm_etc_hooks_dir=self.root / "etc_hooks",
            vdb_dir=self.root / "vdb",
        )
        self.cfg.alpm_hooks_dir.mkdir(parents=True)
        self.cfg.alpm_etc_hooks_dir.mkdir(parents=True)
        (self.cfg.vdb_dir / "arch").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _add_vdb_pkg(self, name: str, pvr: str, files: list[str]) -> str:
        cpv = f"arch/{name}-{pvr}"
        d = self.cfg.vdb_dir / cpv
        d.mkdir(parents=True, exist_ok=True)
        (d / "ARCH_PKGNAME").write_text(name + "\n", encoding="utf-8")
        lines = [f"obj /{f} deadbeef 1234" for f in files]
        (d / "CONTENTS").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return cpv

    def test_masking_and_override(self) -> None:
        (self.cfg.alpm_hooks_dir / "10-a.hook").write_text(
            "[Trigger]\nType = Package\nOperation = Install\nTarget = *\n"
            "[Action]\nWhen = PostTransaction\nExec = /bin/true\n",
            encoding="utf-8",
        )
        (self.cfg.alpm_hooks_dir / "20-b.hook").write_text(
            "[Trigger]\nType = Package\nOperation = Install\nTarget = *\n"
            "[Action]\nWhen = PostTransaction\nExec = /bin/true\n",
            encoding="utf-8",
        )
        # Mask 10-a.hook via symlink to /dev/null
        (self.cfg.alpm_etc_hooks_dir / "10-a.hook").symlink_to("/dev/null")
        # Override 20-b.hook description
        (self.cfg.alpm_etc_hooks_dir / "20-b.hook").write_text(
            "[Trigger]\nType = Package\nOperation = Install\nTarget = *\n"
            "[Action]\nDescription = Overridden\nWhen = PostTransaction\nExec = /bin/true\n",
            encoding="utf-8",
        )
        hooks = load_alpm_hooks(self.cfg)
        self.assertEqual([h.name for h in hooks], ["20-b.hook"])
        self.assertEqual(hooks[0].description, "Overridden")

    def test_transaction_deduplication_and_needs_targets(self) -> None:
        out_log = self.root / "hook_out.txt"
        (self.cfg.alpm_hooks_dir / "50-icons.hook").write_text(
            "[Trigger]\n"
            "Type = Path\n"
            "Operation = Install\n"
            "Operation = Upgrade\n"
            "Target = usr/share/icons/*\n"
            "Target = !usr/share/icons/ignored/*\n"
            "[Action]\n"
            "Description = Update icon cache\n"
            "When = PostTransaction\n"
            "NeedsTargets\n"
            f"Exec = /bin/sh -c 'cat >> {out_log}; echo --- >> {out_log}'\n",
            encoding="utf-8",
        )
        cpv1 = self._add_vdb_pkg("pkg1", "0.1-r1000", ["usr/share/icons/a.svg", "usr/share/icons/ignored/x.svg"])
        cpv2 = self._add_vdb_pkg("pkg2", "0.1-r1000", ["usr/share/icons/b.svg", "usr/share/icons/a.svg"])
        tx = self.root / "tx.jsonl"

        run_alpm_hooks_for_cpv(self.cfg, cpv1, "postinst", tx_file=tx)
        run_alpm_hooks_for_cpv(self.cfg, cpv2, "postinst", tx_file=tx)
        # Should NOT have executed yet
        self.assertFalse(out_log.exists())

        executed, rc = flush_alpm_transaction(self.cfg, tx)
        self.assertEqual(rc, 0)
        self.assertEqual(executed, ["50-icons.hook"])
        # Ran ONCE with sorted deduplicated targets and negation excluded!
        self.assertEqual(
            out_log.read_text(encoding="utf-8"),
            "usr/share/icons/a.svg\nusr/share/icons/b.svg\n---\n",
        )

    def test_abort_on_fail_and_depends(self) -> None:
        # Hook with unsatisfied Depends -> skipped
        (self.cfg.alpm_hooks_dir / "10-missing-dep.hook").write_text(
            "[Trigger]\nType = Package\nOperation = Install\nTarget = *\n"
            "[Action]\nWhen = PreTransaction\nDepends = nonexistent-pkg\nAbortOnFail\nExec = /bin/false\n",
            encoding="utf-8",
        )
        # Hook with AbortOnFail -> aborts PreTransaction
        (self.cfg.alpm_hooks_dir / "20-abort.hook").write_text(
            "[Trigger]\nType = Package\nOperation = Upgrade\nTarget = mypkg\n"
            "[Action]\nWhen = PreTransaction\nAbortOnFail\nExec = /bin/false\n",
            encoding="utf-8",
        )
        cpv = self._add_vdb_pkg("mypkg", "0.2-r1000", ["usr/bin/mypkg"])

        # Install does NOT match Operation = Upgrade -> passes
        os.environ.pop("REPLACING_VERSIONS", None)
        executed, rc = run_alpm_hooks_for_cpv(self.cfg, cpv, "preinst")
        self.assertEqual(rc, 0)
        self.assertEqual(executed, [])

        # Upgrade DOES match Operation = Upgrade -> aborts with non-zero rc
        os.environ["REPLACING_VERSIONS"] = "0.1-r1000"
        try:
            executed, rc = run_alpm_hooks_for_cpv(self.cfg, cpv, "preinst")
            self.assertNotEqual(rc, 0)
            self.assertEqual(executed, ["20-abort.hook"])
        finally:
            os.environ.pop("REPLACING_VERSIONS", None)

    def test_mkinitcpio_extramodules_trailing_slash_and_pacman_shim(self) -> None:
        from portman.pacman_shim import run_pacman_shim

        out_log = self.root / "mkinit.txt"
        (self.cfg.alpm_hooks_dir / "90-mkinitcpio-install.hook").write_text(
            "[Trigger]\n"
            "Type = Path\n"
            "Operation = Install\n"
            "Target = usr/lib/modules/*/extramodules/\n"
            "Target = usr/lib/modules/*/vmlinuz\n"
            "[Action]\n"
            "When = PostTransaction\n"
            "NeedsTargets\n"
            f"Exec = /bin/sh -c 'cat > {out_log}'\n",
            encoding="utf-8",
        )
        cpv = f"arch/linux-0.7.3.7_p1-r1000"
        d = self.cfg.vdb_dir / cpv
        d.mkdir(parents=True)
        (d / "ARCH_PKGNAME").write_text("linux\n", encoding="utf-8")
        (d / "ARCH_VER").write_text("7.3.7.arch1-1\n", encoding="utf-8")
        (d / "CONTENTS").write_text(
            "dir /usr/lib/modules/7.3.7-arch1-1/extramodules\n"
            "obj /usr/lib/modules/7.3.7-arch1-1/vmlinuz deadbeef 1234\n",
            encoding="utf-8",
        )

        tx = self.root / "tx_mk.jsonl"
        run_alpm_hooks_for_cpv(self.cfg, cpv, "postinst", tx_file=tx)
        executed, rc = flush_alpm_transaction(self.cfg, tx)
        self.assertEqual(rc, 0)
        self.assertEqual(executed, ["90-mkinitcpio-install.hook"])
        self.assertEqual(
            out_log.read_text(encoding="utf-8").splitlines(),
            [
                "usr/lib/modules/7.3.7-arch1-1/extramodules/",
                "usr/lib/modules/7.3.7-arch1-1/vmlinuz",
            ],
        )

        # Verify read-only pacman -Qoq / -Q work via Portage VDB while -S is refused
        self.assertEqual(run_pacman_shim(self.cfg, ["-Qoq", "--", "/usr/lib/modules/7.3.7-arch1-1/vmlinuz"]), 0)
        self.assertEqual(run_pacman_shim(self.cfg, ["-Qoq", "--", "/boot/vmlinuz-linux"]), 1)
        self.assertEqual(run_pacman_shim(self.cfg, ["-Q", "linux"]), 0)
        self.assertEqual(run_pacman_shim(self.cfg, ["-S", "vim"]), 1)


if __name__ == "__main__":
    unittest.main()
