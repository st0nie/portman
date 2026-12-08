"""Gentoo `eselect`-style CLI for portman (`eselect provider`, `eselect repository`, `eselect profile`).

Examples:
  eselect provider list jack
  eselect provider set jack 2
  eselect provider set jack pipewire-jack
  eselect provider show jack
  eselect provider unset jack
  eselect repository list
  eselect profile show
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from portman.config import ARCH_CATEGORY, VIRTUAL_CATEGORY, PortmanConfig, load_custom_repos
from portman.repo_gen import (
    _render_virtual_and_cache,
    _write_if_changed,
    read_provider_prefs,
    update_single_virtual,
)


def _installed_arch_names(cfg: PortmanConfig) -> set[str]:
    names: set[str] = set()
    arch_vdb = cfg.vdb_dir / ARCH_CATEGORY
    if not arch_vdb.is_dir():
        return names
    for entry in arch_vdb.iterdir():
        if not entry.is_dir():
            continue
        an = entry / "ARCH_PKGNAME"
        if an.is_file():
            names.add(an.read_text(encoding="utf-8", errors="replace").strip())
    return names


def _load_virtual_data(cfg: PortmanConfig) -> tuple[dict[str, list[str]], dict[str, str]]:
    vp_file = cfg.state_dir / "virtual_providers.json"
    if not vp_file.is_file():
        raise RuntimeError("No synced repository data found. Run `emerge --sync` first.")
    vprov: dict[str, list[str]] = json.loads(vp_file.read_text(encoding="utf-8"))

    descs: dict[str, str] = {}
    idx_file = cfg.state_dir / "arch_index.json"
    if idx_file.is_file():
        for rec in json.loads(idx_file.read_text(encoding="utf-8")).values():
            descs[rec["arch_name"]] = rec.get("desc", "")
    return vprov, descs


def _unset_virtual_pref(cfg: PortmanConfig, virt_name: str) -> bool:
    prefs = read_provider_prefs(cfg.portage_conf_dir)
    if virt_name not in prefs:
        return False
    del prefs[virt_name]
    pref_file = cfg.portage_conf_dir / "portman-providers.conf"
    if prefs:
        lines = ["# Managed by eselect provider"] + [f"{k} = {v}" for k, v in sorted(prefs.items())]
        pref_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif pref_file.is_file():
        pref_file.unlink()

    # Re-sort providers using default ordering (sync will also maintain it)
    vp_file = cfg.state_dir / "virtual_providers.json"
    if vp_file.is_file():
        vprov: dict[str, list[str]] = json.loads(vp_file.read_text(encoding="utf-8"))
        if virt_name in vprov:
            plist = sorted(dict.fromkeys(vprov[virt_name]), key=lambda n: (0 if n == virt_name else 1, n))
            vprov[virt_name] = plist
            vp_file.write_text(json.dumps(vprov, indent=None), encoding="utf-8")
            vpn, pvr, eb_bytes, cache_bytes = _render_virtual_and_cache(virt_name, plist)
            pf = f"{vpn}-{pvr}"
            _write_if_changed(cfg.arch_repo_dir / VIRTUAL_CATEGORY / vpn / f"{pf}.ebuild", eb_bytes)
            _write_if_changed(
                cfg.arch_repo_dir / "metadata" / "md5-cache" / VIRTUAL_CATEGORY / pf, cache_bytes
            )
    return True


def _cmd_provider(cfg: PortmanConfig, args: list[str]) -> int:
    if not args or args[0] in ("-h", "--help", "help", "usage"):
        print(
            "Usage: eselect provider <action> [options]\n\n"
            "Standard actions:\n"
            "  list [virtual]               List pinned virtuals, or providers for <virtual>\n"
            "  show <virtual>               Show active/default provider for <virtual>\n"
            "  set <virtual> <num|pkg>      Select provider by index number or package name\n"
            "  unset <virtual>              Remove custom provider pin for <virtual>"
        )
        return 0

    action = args[0]
    rest = args[1:]
    vprov, descs = _load_virtual_data(cfg)
    prefs = read_provider_prefs(cfg.portage_conf_dir)
    installed = _installed_arch_names(cfg)

    if action == "list":
        if not rest:
            # Show pinned virtuals + count of multi-provider virtuals
            multi = sorted(k for k, v in vprov.items() if len(v) > 1 and ".so" not in k)
            if prefs:
                print("Pinned virtual providers (/etc/portage/portman-providers.conf):")
                for idx, (k, v) in enumerate(sorted(prefs.items()), 1):
                    print(f"  [{idx}]   {k:24s} -> {v} *")
                print()
            print(f"Multi-provider Arch virtuals ({len(multi)} total; run `eselect provider list <name>`):")
            sample = [v for v in ("sh", "awk", "initramfs", "jack", "java-runtime", "dbus-units", "cron", "libgl") if v in vprov]
            for name in sample:
                cur = prefs.get(name) or vprov[name][0]
                print(f"  {name:20s} ({len(vprov[name])} providers, active: {cur})")
            return 0

        virt = rest[0]
        if virt not in vprov:
            print(f"!!! Error: Unknown virtual '{virt}'", file=sys.stderr)
            return 1
        plist = vprov[virt]
        active = prefs.get(virt) or plist[0]
        print(f"Available providers for virtual '{virt}':")
        for idx, pname in enumerate(plist, 1):
            star = " *" if pname == active else ""
            inst = " [installed]" if pname in installed else ""
            desc = descs.get(pname, "")
            label = f"{pname}{star}{inst}"
            print(f"  [{idx}]   {label}" + (f"  -- {desc}" if desc else ""))
        return 0

    if action == "show":
        if not rest:
            print("!!! Error: `eselect provider show <virtual>` requires a virtual name", file=sys.stderr)
            return 1
        virt = rest[0]
        if virt not in vprov:
            print(f"!!! Error: Unknown virtual '{virt}'", file=sys.stderr)
            return 1
        active = prefs.get(virt) or vprov[virt][0]
        print(active)
        return 0

    if action == "set":
        if len(rest) < 2:
            print("!!! Error: Usage: eselect provider set <virtual> <number|pkgname>", file=sys.stderr)
            return 1
        virt, target = rest[0], rest[1]
        if virt not in vprov:
            print(f"!!! Error: Unknown virtual '{virt}'", file=sys.stderr)
            return 1
        plist = vprov[virt]
        if target.isdigit():
            idx = int(target)
            if idx < 1 or idx > len(plist):
                print(f"!!! Error: Index {idx} out of range (1..{len(plist)})", file=sys.stderr)
                return 1
            chosen = plist[idx - 1]
        else:
            chosen = target
        try:
            atom, _ = update_single_virtual(cfg, virt, chosen)
        except ValueError as exc:
            print(f"!!! Error: {exc}", file=sys.stderr)
            return 1
        print(f"Selected '{chosen}' for {atom}")
        return 0

    if action == "unset":
        if not rest:
            print("!!! Error: Usage: eselect provider unset <virtual>", file=sys.stderr)
            return 1
        virt = rest[0]
        if _unset_virtual_pref(cfg, virt):
            print(f"Cleared custom provider pin for '{virt}'")
        else:
            print(f"No custom pin set for '{virt}'")
        return 0

    print(f"!!! Error: Unknown provider action '{action}'", file=sys.stderr)
    return 1


def _cmd_repository(cfg: PortmanConfig, args: list[str]) -> int:
    if not args or args[0] == "list":
        print("Available repositories:")
        entries: list[tuple[str, Path, int]] = [("arch", cfg.arch_repo_dir, 50)]
        for cname, crepo in sorted(load_custom_repos(cfg.portage_conf_dir).items()):
            entries.append((cname, crepo.location, crepo.priority))
        entries.append(("aur", cfg.aur_repo_dir, 40))

        for idx, (name, loc, prio) in enumerate(entries, 1):
            cache = loc / "metadata" / "md5-cache" / ARCH_CATEGORY
            cnt = len(list(cache.iterdir())) if cache.is_dir() else 0
            mark = " *" if loc.is_dir() else ""
            print(f"  [{idx}]   {name}{mark:2s}  ({loc}, priority={prio}, packages={cnt})")
        return 0
    print(f"!!! Error: Unknown repository action '{args[0]}'", file=sys.stderr)
    return 1


def _cmd_profile(cfg: PortmanConfig, args: list[str]) -> int:
    prof_link = cfg.portage_conf_dir / "make.profile"
    target = str(prof_link.resolve()) if prof_link.exists() else "(unset)"
    if not args or args[0] == "list":
        print("Available profile symlink targets:")
        arch_prof = cfg.arch_repo_dir / "profiles" / "arch"
        star = " *" if prof_link.exists() and prof_link.resolve() == arch_prof.resolve() else ""
        print(f"  [1]   arch:arch{star}")
        return 0
    if args[0] == "show":
        print("Current /etc/portage/make.profile symlink:")
        print(f"  {target}")
        return 0
    print(f"!!! Error: Unknown profile action '{args[0]}'", file=sys.stderr)
    return 1


def run_eselect(cfg: PortmanConfig, argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help", "modules"):
        print(
            "Usage: eselect <module> <action> [options]\n\n"
            "Built-in portman modules:\n"
            "  provider       Manage Arch Linux virtual package providers (jack, java-runtime, initramfs, ...)\n"
            "  repository     List configured Portage/Arch repositories (::arch, ::aur, custom repos.conf)\n"
            "  profile        Inspect active Portage profile symlink\n"
        )
        return 0

    mod = argv[0]
    rest = argv[1:]
    if mod == "provider":
        return _cmd_provider(cfg, rest)
    if mod in ("repository", "repo"):
        return _cmd_repository(cfg, rest)
    if mod == "profile":
        return _cmd_profile(cfg, rest)

    print(f"!!! Error: Unknown eselect module '{mod}' (available: provider, repository, profile)", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    cfg = PortmanConfig.from_env()
    return run_eselect(cfg, list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
