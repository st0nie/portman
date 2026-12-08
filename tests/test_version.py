"""Unit tests for Arch <-> Gentoo PMS version, name, and dependency translation."""

import unittest

from portman.version import (
    arch_dep_to_portage_atom,
    arch_pkg_to_pn,
    arch_provide_to_virtual_pn,
    arch_ver_to_pv,
)


class TestVersionTranslation(unittest.TestCase):
    def test_basic_versions(self) -> None:
        self.assertEqual(arch_ver_to_pv("2.45.1-1"), "0.2.45.1-r1000")
        self.assertEqual(arch_ver_to_pv("1:24.3.1-2"), "1.24.3.1-r2000")
        self.assertEqual(arch_ver_to_pv("2024b-1"), "0.2024b-r1000")
        self.assertEqual(arch_ver_to_pv("1.0rc2-1"), "0.1.0_rc2-r1000")
        self.assertEqual(arch_ver_to_pv("6.12.1.arch1-1"), "0.6.12.1_p1-r1000")
        self.assertEqual(arch_ver_to_pv("2.40+r16+gaa533d58ff-2"), "0.2.40_p16-r2000")

    def test_decimal_pkgrel_ordering(self) -> None:
        v1 = arch_ver_to_pv("1.0-1")
        v11 = arch_ver_to_pv("1.0-1.1")
        v2 = arch_ver_to_pv("1.0-2")
        self.assertEqual(v1, "0.1.0-r1000")
        self.assertEqual(v11, "0.1.0-r1001")
        self.assertEqual(v2, "0.1.0-r2000")

    def test_package_names(self) -> None:
        self.assertEqual(arch_pkg_to_pn("glibc"), "glibc")
        self.assertEqual(arch_pkg_to_pn("libsigc++"), "libsigc++")
        self.assertEqual(arch_pkg_to_pn("gtk-4"), "gtk_4")
        self.assertEqual(arch_pkg_to_pn("foo@bar"), "foo_at_bar")
        self.assertEqual(arch_pkg_to_pn("python-3.14"), "python-3_14")
        self.assertEqual(arch_pkg_to_pn("db5.3"), "db5_3")

    def test_virtual_provides_and_deps(self) -> None:
        known = {"bash", "glibc", "openssl", "jq"}
        vprov = {
            "sh": ["bash", "dash"],
            "libssl.so=3-64": ["openssl"],
            "libssl.so": ["openssl"],
        }
        self.assertEqual(
            arch_dep_to_portage_atom("glibc>=2.38", known, vprov),
            ">=arch/glibc-0.2.38",
        )
        self.assertEqual(
            arch_dep_to_portage_atom("sh", known, vprov),
            "virtual/arch-sh",
        )
        self.assertEqual(
            arch_dep_to_portage_atom("libssl.so=3-64", known, vprov),
            f"virtual/{arch_provide_to_virtual_pn('libssl.so=3-64')}",
        )
        self.assertEqual(
            arch_dep_to_portage_atom("openssl=3.4", known, vprov),
            "~arch/openssl-0.3.4",
        )


if __name__ == "__main__":
    unittest.main()
