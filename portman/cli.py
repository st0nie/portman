"""CLI entry point for portman."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from portman import __version__
from portman.archdb import (
    fetch_aur_full_dump,
    fetch_aur_rpc_recursive,
    fetch_custom_repo_db,
    fetch_sync_dbs,
    read_local_pacman_db,
    scan_local_pkgbuild_repo,
    sync_git_pkgbuild_repo,
)
from portman.binhost import serve_binhost
from portman.config import PortmanConfig, load_custom_repos
from portman.hooks import (
    flush_alpm_transaction,
    load_alpm_hooks,
    run_alpm_hooks_for_cpv,
    run_arch_install_script,
)
from portman.migrate import migrate_from_pacman
from portman.rollback import rollback_to_pacman
from portman.repo_gen import (
    generate_arch_repo,
    generate_aur_overlay,
    generate_custom_repo_overlay,
    init_aur_overlay,
    read_provider_prefs,
    update_single_virtual,
)
from portman.source_fetch import fetch_and_unpack_pkgbuild


def _sync_one_custom_repo(cfg: PortmanConfig, crepo: object, *, force: bool) -> int:
    if crepo.is_local_pkgbuild_repo:
        scan_root = crepo.pkgbuild_scan_root(cfg.cache_dir)
        print(
            f"[portman] Scanning local PKGBUILD overlay '{crepo.name}' ({scan_root})...",
            flush=True,
        )
        rpkgs = scan_local_pkgbuild_repo(scan_root, crepo.name)
        count = generate_custom_repo_overlay(
            cfg, crepo.name, rpkgs, overlay_dir=crepo.location, is_binary_repo=False
        )
    elif crepo.is_git_pkgbuild_repo:
        git_url, subdir = crepo.git_pkgbuild_url_and_subdir
        suffix = f" (subdir={subdir})" if subdir else ""
        print(
            f"[portman] Syncing Git PKGBUILD overlay '{crepo.name}' ({git_url}{suffix})...",
            flush=True,
        )
        rpkgs = sync_git_pkgbuild_repo(cfg, crepo, force=force)
        count = generate_custom_repo_overlay(
            cfg, crepo.name, rpkgs, overlay_dir=crepo.location, is_binary_repo=False
        )
    else:
        print(f"[portman] Syncing custom Arch repo '{crepo.name}'...", flush=True)
        rpkgs = fetch_custom_repo_db(cfg, crepo, force=force)
        count = generate_custom_repo_overlay(
            cfg, crepo.name, rpkgs, overlay_dir=crepo.location, is_binary_repo=True
        )
    print(
        f"[portman] Generated ::{crepo.name} overlay ({count} packages) at {crepo.location}",
        flush=True,
    )
    return count


def cmd_sync(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    # Single custom repo sync (invoked by `emerge --sync` for e.g. ::archlinuxcn or ::local)
    if args.repo:
        custom_repos = load_custom_repos(cfg.portage_conf_dir)
        crepo = custom_repos.get(args.repo)
        if crepo is None:
            print(f"[portman] Unknown custom repo: {args.repo}", file=sys.stderr)
            return 1
        _sync_one_custom_repo(cfg, crepo, force=not args.no_download)
        return 0

    official_pkgs = None
    if not args.aur_only:
        print(f"[portman] Syncing Arch official repos ({', '.join(cfg.repos)})...", flush=True)
        official_pkgs = fetch_sync_dbs(cfg, force=not args.no_download)
        print(f"[portman] Parsed {len(official_pkgs)} official Arch packages.", flush=True)

        # Also include currently installed local packages in known_packages if present
        local_pkgs = read_local_pacman_db(cfg.pacman_local_dir)
        index = generate_arch_repo(cfg, official_pkgs, extra_known_names=set(local_pkgs.keys()))
        init_aur_overlay(cfg.aur_repo_dir)
        print(
            f"[portman] Generated ::arch repo ({len(index)} packages) at {cfg.arch_repo_dir}",
            flush=True,
        )

        # Sync configured third-party Arch binary & local PKGBUILD overlays unless --arch-only
        if not args.arch_only:
            for crepo in load_custom_repos(cfg.portage_conf_dir).values():
                _sync_one_custom_repo(cfg, crepo, force=not args.no_download)

    if args.aur_full:
        print("[portman] Syncing full AUR metadata dump (packages-meta-ext-v1.json.gz)...", flush=True)
        aur_pkgs = fetch_aur_full_dump(cfg, force=not args.no_download)
        count = generate_aur_overlay(cfg, aur_pkgs, official_pkgs=official_pkgs)
        print(f"[portman] Generated ::aur overlay ({count} packages) at {cfg.aur_repo_dir}", flush=True)
    elif args.aur_only:
        # Refresh metadata of any AUR packages currently tracked in ::aur overlay via RPC
        aur_cat = cfg.aur_repo_dir / "arch"
        tracked = [d.name for d in aur_cat.iterdir() if d.is_dir()] if aur_cat.is_dir() else []
        if tracked:
            print(f"[portman] Refreshing {len(tracked)} tracked ::aur package(s) via RPC...", flush=True)
            idx_file = cfg.state_dir / "arch_index.json"
            vp_file = cfg.state_dir / "virtual_providers.json"
            official_names = (
                {rec["arch_name"] for rec in json.loads(idx_file.read_text()).values()}
                if idx_file.is_file()
                else set()
            )
            official_provides = (
                set(json.loads(vp_file.read_text()).keys()) if vp_file.is_file() else set()
            )
            aur_pkgs = fetch_aur_rpc_recursive(tracked, official_names, official_provides)
            count = generate_aur_overlay(cfg, aur_pkgs)
            print(f"[portman] Refreshed {count} ::aur package(s).", flush=True)
        else:
            init_aur_overlay(cfg.aur_repo_dir)
            print("[portman] ::aur overlay is ready (add packages with `portman aur add <pkg>` or enable sync-portman-aur-full = yes).", flush=True)

    return 0


def cmd_aur_add(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    idx_file = cfg.state_dir / "arch_index.json"
    vp_file = cfg.state_dir / "virtual_providers.json"
    official_names: set[str] = set()
    official_provides: set[str] = set()
    if idx_file.is_file():
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
        official_names = {rec["arch_name"] for rec in idx.values()}
    if vp_file.is_file():
        official_provides = set(json.loads(vp_file.read_text(encoding="utf-8")).keys())

    print(f"[portman] Fetching AUR metadata via RPC for: {', '.join(args.packages)}...", flush=True)
    aur_pkgs = fetch_aur_rpc_recursive(args.packages, official_names, official_provides)
    if not aur_pkgs:
        print("[portman] No matching AUR packages found.", file=sys.stderr)
        return 1

    count = generate_aur_overlay(cfg, aur_pkgs)
    print(
        f"[portman] Added {count} package(s) to ::aur overlay ({', '.join(sorted(aur_pkgs))}).",
        flush=True,
    )
    print(f"[portman] You can now run: emerge -av arch/{args.packages[0]}::aur", flush=True)
    return 0


def cmd_migrate(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    if not (cfg.state_dir / "arch_index.json").is_file() and not args.skip_sync:
        print("[portman] No arch_index.json found; running initial sync first...", flush=True)
        official_pkgs = fetch_sync_dbs(cfg, force=False)
        local_pkgs = read_local_pacman_db(cfg.pacman_local_dir)
        generate_arch_repo(cfg, official_pkgs, extra_known_names=set(local_pkgs.keys()))
        init_aur_overlay(cfg.aur_repo_dir)

    print(f"[portman] Migrating {cfg.pacman_local_dir} -> Portage VDB ({cfg.vdb_dir})...", flush=True)
    stats = migrate_from_pacman(cfg, retire_pacman=args.retire_pacman)
    print(
        f"[portman] Migration complete:\n"
        f"  • Migrated packages : {stats['migrated_packages']}\n"
        f"  • Virtuals synced   : {stats['virtuals_registered']}\n"
        f"  • @world entries    : {stats['world_entries']}\n"
        f"  • Profile           : {cfg.portage_conf_dir / 'make.profile'}\n"
        f"  • Binhost URL       : {cfg.binhost_url}",
        flush=True,
    )
    if args.retire_pacman:
        print("[portman] pacman has been retired (/usr/bin/pacman.portman-retired).", flush=True)
    return 0


def cmd_rollback(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    print(f"[portman] Exporting Portage VDB ({cfg.vdb_dir}) -> pacman local DB ({cfg.pacman_local_dir})...", flush=True)
    stats = rollback_to_pacman(cfg, purge=args.purge)
    print(
        f"[portman] Rollback to pacman complete:\n"
        f"  • Exported packages : {stats['exported_packages']}\n"
        f"  • Explicit packages : {stats['explicit_packages']}\n"
        f"  • /usr/bin/pacman   : {stats['pacman_binary']}\n"
        f"  • Previous DB backup: {stats['backup_local_db'] or '(none)'}\n"
        f"  • Purged portman    : {stats['purged']}",
        flush=True,
    )
    print("[portman] You can now run `pacman -Dk` and `pacman -Qk` to verify database integrity.", flush=True)
    return 0


def cmd_self_update(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    from portman.self_update import DEFAULT_BIN_DIR, DEFAULT_PREFIX, run_self_update

    prefix = Path(args.prefix) if args.prefix else DEFAULT_PREFIX
    bin_dir = Path(args.bin_dir) if args.bin_dir else DEFAULT_BIN_DIR
    source_dir = Path(args.source_dir) if args.source_dir else None
    res = run_self_update(
        cfg,
        repo_url=args.repo_url,
        branch=args.branch,
        source_dir=source_dir,
        portage_version=args.portage_version,
        prefix=prefix,
        bin_dir=bin_dir,
        check_only=args.check,
        dry_run=args.dry_run,
        force=args.force,
    )
    if args.check:
        return 0 if not res.updated else 2
    return 0


def cmd_internal_post_update(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    from portman.self_update import DEFAULT_BIN_DIR, DEFAULT_PREFIX, refresh_installed_assets

    eff_cfg = PortmanConfig(
        arch_repo_dir=Path(args.arch_repo_dir) if args.arch_repo_dir else cfg.arch_repo_dir,
        aur_repo_dir=Path(args.aur_repo_dir) if args.aur_repo_dir else cfg.aur_repo_dir,
        portage_conf_dir=Path(args.conf_dir) if args.conf_dir else cfg.portage_conf_dir,
        state_dir=cfg.state_dir,
        cache_dir=cfg.cache_dir,
        vdb_dir=cfg.vdb_dir,
        world_file=cfg.world_file,
        pacman_local_dir=cfg.pacman_local_dir,
        container_mode=cfg.container_mode,
    )
    prefix = Path(args.prefix) if args.prefix else DEFAULT_PREFIX
    bin_dir = Path(args.bin_dir) if args.bin_dir else DEFAULT_BIN_DIR
    scanelf_bin = Path(args.scanelf_bin) if args.scanelf_bin else Path("/usr/bin/scanelf")

    refreshed, eclass_changed = refresh_installed_assets(
        eff_cfg,
        prefix=prefix,
        bin_dir=bin_dir,
        scanelf_bin=scanelf_bin,
    )
    for item in refreshed:
        print(f"REFRESHED:{item}")
    if eclass_changed:
        print("ECLASS_CHANGED=1")
    return 0


def cmd_binhost(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    serve_binhost(cfg, host=args.host, port=args.port)
    return 0


def cmd_hooks(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    if args.hooks_cmd == "list":
        hooks = load_alpm_hooks(cfg)
        for h in hooks:
            flags = []
            if h.needs_targets:
                flags.append("NeedsTargets")
            if h.abort_on_fail:
                flags.append("AbortOnFail")
            fstr = f" ({','.join(flags)})" if flags else ""
            print(f"{h.name:40s} [{h.when}]{fstr} {h.description or h.exec_cmd}")
        return 0
    if args.hooks_cmd == "trigger":
        tx_env = os.environ.get("PORTMAN_TX_FILE")
        active_tx_marker = Path("/run/portman-active-tx")
        if args.tx_file:
            tx_file: Path | None = Path(args.tx_file)
        elif tx_env:
            tx_file = Path(tx_env)
        elif active_tx_marker.is_file():
            marker_val = active_tx_marker.read_text(encoding="utf-8").strip()
            tx_file = Path(marker_val) if marker_val else None
        else:
            tx_file = None
        img_dir = Path(args.image_dir) if args.image_dir else None
        _executed, rc = run_alpm_hooks_for_cpv(
            cfg,
            args.cpv,
            args.phase,
            op_override=args.op,
            image_dir=img_dir,
            arch_pkgname=args.arch_pkgname,
            tx_file=tx_file,
            dry_run=args.dry_run,
        )
        return rc
    if args.hooks_cmd == "flush":
        tx_file = Path(args.tx_file)
        _executed, rc = flush_alpm_transaction(cfg, tx_file, dry_run=args.dry_run)
        return rc
    return 1


def cmd_status(cfg: PortmanConfig, _args: argparse.Namespace) -> int:
    idx_file = cfg.state_dir / "arch_index.json"
    official_count = len(json.loads(idx_file.read_text())) if idx_file.is_file() else 0
    vdb_arch = cfg.vdb_dir / "arch"
    vdb_count = len(list(vdb_arch.iterdir())) if vdb_arch.is_dir() else 0
    aur_cache = cfg.aur_repo_dir / "metadata" / "md5-cache" / "arch"
    aur_count = len(list(aur_cache.iterdir())) if aur_cache.is_dir() else 0
    world_count = (
        len([l for l in cfg.world_file.read_text().splitlines() if l.strip()])
        if cfg.world_file.is_file()
        else 0
    )
    print(f"portman {__version__}")
    print(f"  Mirrors           : {', '.join(cfg.mirrors[:2])}")
    print(f"  ::arch repo pkgs  : {official_count}")
    for cname, crepo in sorted(load_custom_repos(cfg.portage_conf_dir).items()):
        ccache = crepo.location / "metadata" / "md5-cache" / "arch"
        ccount = len(list(ccache.iterdir())) if ccache.is_dir() else 0
        print(f"  ::{cname:14s} : {ccount} (priority={crepo.priority})")
    print(f"  ::aur overlay pkgs: {aur_count}")
    print(f"  Installed (VDB)   : {vdb_count}")
    print(f"  @world set        : {world_count}")
    print(f"  Container mode    : {cfg.container_mode}")
    return 0


def _ensure_binary_keyring(keyring_path: Path, cache_dir: Path) -> Path:
    """Convert ASCII-armored keyrings (like archlinuxcn.gpg) to binary format for `gpgv`."""
    import hashlib
    import shutil
    import subprocess

    try:
        head = keyring_path.read_bytes()[:32]
    except OSError:
        return keyring_path
    if not head.startswith(b"-----BEGIN "):
        return keyring_path

    gpg = shutil.which("gpg")
    if not gpg:
        return keyring_path

    kr_cache = cache_dir / "keyrings"
    kr_cache.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(keyring_path.read_bytes()).hexdigest()[:16]
    bin_kr = kr_cache / f"{keyring_path.stem}-{digest}.gpg"
    if not bin_kr.is_file():
        res = subprocess.run(
            [gpg, "--dearmor", "--output", str(bin_kr), str(keyring_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if res.returncode != 0:
            return keyring_path
    return bin_kr


def _verify_arch_pgp_sig(
    pkg_path: Path, sig_path: Path, extra_keyring: str = "", cache_dir: Path = Path("/var/cache/portman")
) -> bool:
    """Verify an Arch `.pkg.tar.zst.sig` using gpgv against archlinux/custom keyrings."""
    import shutil
    import subprocess

    gpgv = shutil.which("gpgv")
    if not gpgv:
        return True

    cand_keyrings = [
        Path("/etc/pacman.d/gnupg/pubring.gpg"),
        Path("/usr/share/pacman/keyrings/archlinux.gpg"),
    ]
    if extra_keyring:
        cand_keyrings.insert(0, Path(extra_keyring))
    keyrings = [_ensure_binary_keyring(p, cache_dir) for p in cand_keyrings if p.is_file()]
    if not keyrings:
        return True

    cmd = [gpgv]
    for kr in keyrings:
        cmd.extend(["--keyring", str(kr)])
    cmd.extend([str(sig_path), str(pkg_path)])
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        print(f"[portman] PGP verification failed: {res.stderr.strip()}", file=sys.stderr, flush=True)
        return False
    return True


def cmd_internal_fetch_binpkg(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    import hashlib
    from portman.archdb import download_bytes

    cache_dir = cfg.cache_dir / "arch_pkgs"
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / args.filename
    sig_target = cache_dir / f"{args.filename}.sig"

    custom_repos = load_custom_repos(cfg.portage_conf_dir)
    crepo = custom_repos.get(args.repo)
    extra_keyring = crepo.keyring if crepo else ""

    verify_sig = os.environ.get("PORTMAN_VERIFY_SIG", "1") != "0"
    if crepo is not None:
        verify_sig = verify_sig and crepo.verify_sig
        # When bootstrapping a third-party keyring package (e.g. archlinuxcn-keyring),
        # its keyring file won't exist on disk yet — allow SHA256-only until installed.
        if extra_keyring and not Path(extra_keyring).is_file():
            verify_sig = False
            print(
                f"[portman] Note: {extra_keyring} not installed yet; verifying {args.filename} by SHA256 "
                f"(install arch/{crepo.name}-keyring to enable PGP verification).",
                flush=True,
            )

    def _verify_sha(path: Path) -> bool:
        if not path.is_file():
            return False
        if not args.sha256:
            return True
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        return actual.lower() == args.sha256.lower()

    if _verify_sha(target) and (
        not verify_sig
        or (sig_target.is_file() and _verify_arch_pgp_sig(target, sig_target, extra_keyring))
    ):
        print(f"[portman] Using cached & verified binary: {target}", flush=True)
        return 0

    mirror_urls = (
        [crepo.pkg_url(m, cfg.arch, args.filename) for m in crepo.urls]
        if crepo is not None
        else [cfg.pkg_url(m, args.repo, args.filename) for m in cfg.mirrors]
    )

    last_err: Exception | None = None
    for url in mirror_urls:
        sig_url = url + ".sig"
        try:
            if not _verify_sha(target):
                print(f"[portman] Downloading binary {url} ...", flush=True)
                data = download_bytes(url, timeout=180)
                if args.sha256:
                    actual = hashlib.sha256(data).hexdigest()
                    if actual.lower() != args.sha256.lower():
                        raise ValueError(
                            f"SHA256 mismatch for {args.filename}: expected {args.sha256}, got {actual}"
                        )
                target.write_bytes(data)

            if verify_sig:
                if not sig_target.is_file():
                    sig_data = download_bytes(sig_url, timeout=60)
                    sig_target.write_bytes(sig_data)
                if not _verify_arch_pgp_sig(target, sig_target, extra_keyring):
                    target.unlink(missing_ok=True)
                    sig_target.unlink(missing_ok=True)
                    raise ValueError(f"PGP signature verification failed for {args.filename}")
                print(
                    f"[portman] Verified SHA256 + PGP .sig OK ({target.stat().st_size // 1024} KiB)",
                    flush=True,
                )
            else:
                print(f"[portman] Verified SHA256 OK ({target.stat().st_size // 1024} KiB)", flush=True)
            return 0
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Failed to fetch/verify {args.filename} from all mirrors: {last_err}")


def cmd_provider(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    vp_file = cfg.state_dir / "virtual_providers.json"
    idx_file = cfg.state_dir / "arch_index.json"
    if not vp_file.is_file():
        print("[portman] Run `portman sync` first.", file=sys.stderr)
        return 1
    vprov: dict[str, list[str]] = json.loads(vp_file.read_text(encoding="utf-8"))
    descs: dict[str, str] = {}
    if idx_file.is_file():
        for rec in json.loads(idx_file.read_text(encoding="utf-8")).values():
            descs[rec["arch_name"]] = rec.get("desc", "")
    prefs = read_provider_prefs(cfg.portage_conf_dir)

    if args.prov_cmd == "list":
        virt = args.virtual
        if virt not in vprov:
            print(f"[portman] Unknown virtual provide: {virt}", file=sys.stderr)
            return 1
        plist = vprov[virt]
        pinned = prefs.get(virt)
        print(f":: Providers for virtual '{virt}' (virtual/{virt}):")
        for idx, pname in enumerate(plist, 1):
            mark = " [default/pinned]" if pname == pinned or (pinned is None and idx == 1) else ""
            d = descs.get(pname, "")
            print(f"  {idx}) {pname}{mark}" + (f" — {d}" if d else ""))
        return 0

    if args.prov_cmd == "set":
        atom, plist = update_single_virtual(cfg, args.virtual, args.package)
        print(f"[portman] Pinned '{args.package}' as default provider for {atom} ({' | '.join(plist[:5])})")
        return 0

    if args.prov_cmd == "choose":
        virt = args.virtual
        if virt not in vprov:
            print(f"[portman] Unknown virtual provide: {virt}", file=sys.stderr)
            return 1
        plist = vprov[virt]
        print(f":: There are {len(plist)} providers available for {virt}:")
        for idx, pname in enumerate(plist, 1):
            d = descs.get(pname, "")
            print(f"  {idx}) {pname}" + (f" — {d}" if d else ""))
        raw = input(f"Enter a number (default=1): ").strip()
        choice_idx = int(raw) if raw else 1
        if choice_idx < 1 or choice_idx > len(plist):
            print("Invalid choice.", file=sys.stderr)
            return 1
        chosen = plist[choice_idx - 1]
        atom, _ = update_single_virtual(cfg, virt, chosen)
        print(f"[portman] Selected '{chosen}' for {atom}.")
        if args.install:
            import subprocess
            return subprocess.run(["emerge", "-av", f"arch/{chosen}"]).returncode
        print(f"[portman] Run `emerge -av arch/{chosen}` to install it now.")
        return 0
    return 1


def cmd_internal_scanelf(_cfg: PortmanConfig, args: argparse.Namespace) -> int:
    from portman.elfscan import run_scanelf_compat

    return run_scanelf_compat(args.scanelf_args)


def cmd_internal_fetch_pkgbuild(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    fetch_and_unpack_pkgbuild(
        repo=args.repo,
        pkgbase=args.pkgbase,
        dest=Path(args.dest),
        srcdir=Path(args.srcdir),
        arch_ver=args.arch_ver,
        cfg=cfg,
    )
    return 0


def cmd_internal_ensure_aur(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    """Transparently materialize requested AUR packages into ::aur right before `emerge` runs.

    Lets users run `emerge -av pfetch` or `emerge -av arch/paru::aur` directly
    without ever needing a separate `portman aur add` step.
    """
    raw_args: list[str] = args.emerge_args
    skip_actions = {
        "--sync",
        "-s",
        "-S",
        "--search",
        "--searchdesc",
        "--version",
        "-V",
        "--help",
        "-h",
        "--info",
        "--depclean",
        "-c",
        "--unmerge",
        "-C",
        "--prune",
        "-P",
        "--config",
        "--regen",
        "--metadata",
        "--resume",
    }
    if any(a in skip_actions for a in raw_args):
        return 0

    idx_file = cfg.state_dir / "arch_index.json"
    if not idx_file.is_file():
        return 0

    candidates: list[str] = []
    skip_next = False
    opts_taking_val = {
        "--root",
        "--sysroot",
        "--config-root",
        "--jobs",
        "-j",
        "--load-average",
        "-l",
        "--backtrack",
        "--usepkg-exclude",
        "--buildpkg-exclude",
        "--exclude",
        "--rebuilt-binaries-timestamp",
        "--color",
        "--columns",
        "--with-bdeps",
        "--complete-graph",
        "--autounmask",
        "--binpkg-respect-use",
    }

    for tok in raw_args:
        if skip_next:
            skip_next = False
            continue
        if tok in opts_taking_val:
            skip_next = True
            continue
        if not tok or tok.startswith("-") or tok.startswith("@"):
            continue
        if tok.startswith("virtual/"):
            continue

        atom = tok.lstrip("!<>=~")
        force_aur = atom.endswith("::aur")
        if "::" in atom:
            atom_base, repo_part = atom.rsplit("::", 1)
            if repo_part != "aur":
                continue
        else:
            atom_base = atom

        # Strip :slot
        if ":" in atom_base:
            atom_base = atom_base.split(":", 1)[0]

        if "/" in atom_base:
            cat, name = atom_base.split("/", 1)
            if cat != "arch":
                continue
        else:
            name = atom_base

        if not name:
            continue

        from portman.version import arch_pkg_to_pn

        pn = arch_pkg_to_pn(name)
        in_arch = (cfg.arch_repo_dir / "arch" / pn).is_dir()
        in_custom = any(
            (crepo.location / "arch" / pn).is_dir()
            for crepo in load_custom_repos(cfg.portage_conf_dir).values()
        )
        in_aur = (cfg.aur_repo_dir / "arch" / pn).is_dir()

        if force_aur:
            if not in_aur:
                candidates.append(name)
        elif not in_arch and not in_custom and not in_aur:
            candidates.append(name)

    if not candidates:
        return 0

    vp_file = cfg.state_dir / "virtual_providers.json"
    official_names = {rec["arch_name"] for rec in json.loads(idx_file.read_text()).values()}
    official_provides = set(json.loads(vp_file.read_text()).keys()) if vp_file.is_file() else set()

    try:
        aur_pkgs = fetch_aur_rpc_recursive(candidates, official_names, official_provides)
        if aur_pkgs:
            count = generate_aur_overlay(cfg, aur_pkgs)
            print(
                f"[portman] Auto-fetched {count} AUR package(s) into ::aur ({', '.join(sorted(aur_pkgs))})",
                flush=True,
            )
    except Exception:
        # Never block emerge on transient AUR RPC errors; let Portage report normally
        pass
    return 0


def cmd_internal_scan_elf(_cfg: PortmanConfig, args: argparse.Namespace) -> int:
    from portman.elfscan import scan_image_dir_to_needed_elf2

    scan_image_dir_to_needed_elf2(Path(args.image_dir), Path(args.out_file))
    return 0


def cmd_internal_run_install(cfg: PortmanConfig, args: argparse.Namespace) -> int:
    cat = os.environ.get("CATEGORY", "arch")
    pf = os.environ.get("PF", "")
    arch_ver = os.environ.get("ARCH_VER", "")
    if not pf:
        return 0
    return run_arch_install_script(cfg, f"{cat}/{pf}", args.func, arch_ver=arch_ver)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="portman",
        description="Use Gentoo Portage (emerge) on Arch Linux with AUR overlay & official binary cache.",
    )
    p.add_argument("--version", action="version", version=f"portman {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # sync
    ps = sub.add_parser("sync", help="Sync Arch official DBs, custom repos.conf overlays, and AUR")
    ps.add_argument("--aur-full", action="store_true", help="Also sync full AUR packages-meta-ext-v1.json.gz")
    ps.add_argument("--aur-only", action="store_true", help="Only sync ::aur overlay (used by emerge --sync)")
    ps.add_argument("--arch-only", action="store_true", help="Only sync ::arch official repo (used by emerge --sync)")
    ps.add_argument("--repo", default=None, help="Sync a single custom repo declared in /etc/portage/repos.conf/")
    ps.add_argument("--no-download", action="store_true", help="Reuse cached .db files without downloading")
    ps.set_defaults(handler=cmd_sync)

    # aur
    pa = sub.add_parser("aur", help="Manage ::aur overlay packages")
    pa_sub = pa.add_subparsers(dest="aur_cmd", required=True)
    pa_add = pa_sub.add_parser("add", help="Add specific AUR package(s) and transitive AUR deps via RPC")
    pa_add.add_argument("packages", nargs="+", help="AUR package name(s)")
    pa_add.set_defaults(handler=cmd_aur_add)

    # migrate
    pm = sub.add_parser("migrate", help="Migrate /var/lib/pacman/local into Portage VDB + @world")
    pm.add_argument("--retire-pacman", action="store_true", help="Replace /usr/bin/pacman with read-only VDB shim")
    pm.add_argument("--skip-sync", action="store_true", help="Do not auto-run sync before migrating")
    pm.set_defaults(handler=cmd_migrate)

    # rollback (migrate back to pacman at any time!)
    prb = sub.add_parser("rollback", help="Migrate cleanly from Portage VDB back to native pacman")
    prb.add_argument(
        "--purge",
        action="store_true",
        help="Also remove /etc/portage, /var/db/pkg, /var/db/repos, and /opt/portman after restoring pacman",
    )
    prb.set_defaults(handler=cmd_rollback)

    # self-update (upgrade portman & optionally isolated Portage runtime in place)
    psu = sub.add_parser("self-update", help="Upgrade portman itself (and optionally isolated Portage runtime)")
    psu.add_argument("--repo-url", default=None, help="Git repository URL (default: detected origin or st0nie/portman)")
    psu.add_argument("--branch", default=None, help="Git branch to pull (default: detected branch or main)")
    psu.add_argument("--source-dir", default=None, help="Update from a local directory instead of git remote")
    psu.add_argument("--portage-version", default=None, help="Also upgrade isolated Gentoo Portage runtime (e.g. 3.0.84)")
    psu.add_argument("--prefix", default=None, help="portman installation prefix (default: /opt/portman)")
    psu.add_argument("--bin-dir", default=None, help="CLI wrapper directory (default: /usr/local/bin)")
    psu.add_argument("--check", action="store_true", help="Check if an update is available (exit 2 if update available)")
    psu.add_argument("--dry-run", action="store_true", help="Preview update without modifying files")
    psu.add_argument("--force", action="store_true", help="Re-apply update and refresh assets even if commit matches")
    psu.set_defaults(handler=cmd_self_update)

    # binhost
    pb = sub.add_parser("binhost", help="Run local HTTP Arch->GPKG binary cache server")
    pb.add_argument("--host", default=None, help="Bind address (default 127.0.0.1)")
    pb.add_argument("--port", type=int, default=None, help="Bind port (default 8321)")
    pb.set_defaults(handler=cmd_binhost)

    # hooks
    ph = sub.add_parser("hooks", help="List or execute Arch ALPM hooks")
    ph_sub = ph.add_subparsers(dest="hooks_cmd", required=True)
    ph_list = ph_sub.add_parser("list", help="List installed ALPM hooks")
    ph_list.set_defaults(handler=cmd_hooks)
    ph_trig = ph_sub.add_parser("trigger", help="Trigger hooks matching a Portage CPV")
    ph_trig.add_argument("--phase", choices=["preinst", "postinst", "prerm", "postrm"], required=True)
    ph_trig.add_argument("--cpv", required=True)
    ph_trig.add_argument("--op", choices=["Install", "Upgrade", "Remove"], default=None)
    ph_trig.add_argument("--image-dir", default=None)
    ph_trig.add_argument("--arch-pkgname", default=None)
    ph_trig.add_argument("--tx-file", default=None)
    ph_trig.add_argument("--dry-run", action="store_true")
    ph_trig.set_defaults(handler=cmd_hooks)
    ph_flush = ph_sub.add_parser("flush", help="Flush deduplicated PostTransaction hooks for an emerge run")
    ph_flush.add_argument("--tx-file", required=True)
    ph_flush.add_argument("--dry-run", action="store_true")
    ph_flush.set_defaults(handler=cmd_hooks)

    # provider (virtual provider selection & pinning)
    ppr = sub.add_parser("provider", help="Inspect or select default providers for Arch virtual packages")
    ppr_sub = ppr.add_subparsers(dest="prov_cmd", required=True)
    ppr_list = ppr_sub.add_parser("list", help="List available providers for an Arch virtual provide")
    ppr_list.add_argument("virtual", help="Virtual provide name (e.g. jack, java-runtime, sh, awk)")
    ppr_list.set_defaults(handler=cmd_provider)
    ppr_set = ppr_sub.add_parser("set", help="Pin preferred provider in /etc/portage/portman-providers.conf")
    ppr_set.add_argument("virtual", help="Virtual provide name")
    ppr_set.add_argument("package", help="Arch package name to prefer")
    ppr_set.set_defaults(handler=cmd_provider)
    ppr_choose = ppr_sub.add_parser("choose", help="Interactively choose a provider (pacman-style)")
    ppr_choose.add_argument("virtual", help="Virtual provide name")
    ppr_choose.add_argument("--install", action="store_true", help="Immediately run emerge on the chosen package")
    ppr_choose.set_defaults(handler=cmd_provider)

    # status
    pst = sub.add_parser("status", help="Show portman repository, VDB, and binhost status")
    pst.set_defaults(handler=cmd_status)

    # Internal helpers called by arch.eclass / GPKG environment
    pfb = sub.add_parser("_fetch-binpkg", help=argparse.SUPPRESS)
    pfb.add_argument("--repo", required=True)
    pfb.add_argument("--filename", required=True)
    pfb.add_argument("--sha256", default="")
    pfb.set_defaults(handler=cmd_internal_fetch_binpkg)

    pf = sub.add_parser("_fetch-pkgbuild", help=argparse.SUPPRESS)
    pf.add_argument("--repo", required=True)
    pf.add_argument("--pkgbase", required=True)
    pf.add_argument("--arch-ver", default="")
    pf.add_argument("--dest", required=True)
    pf.add_argument("--srcdir", required=True)
    pf.set_defaults(handler=cmd_internal_fetch_pkgbuild)

    pscan = sub.add_parser("_scan-elf", help=argparse.SUPPRESS)
    pscan.add_argument("image_dir")
    pscan.add_argument("out_file")
    pscan.set_defaults(handler=cmd_internal_scan_elf)

    pscanelf = sub.add_parser("_scanelf", help=argparse.SUPPRESS)
    pscanelf.add_argument("scanelf_args", nargs=argparse.REMAINDER)
    pscanelf.set_defaults(handler=cmd_internal_scanelf)

    pi = sub.add_parser("_run-install", help=argparse.SUPPRESS)
    pi.add_argument("func")
    pi.set_defaults(handler=cmd_internal_run_install)

    ppu = sub.add_parser("_post-update", help=argparse.SUPPRESS)
    ppu.add_argument("--prefix", default=None)
    ppu.add_argument("--bin-dir", default=None)
    ppu.add_argument("--conf-dir", default=None)
    ppu.add_argument("--arch-repo-dir", default=None)
    ppu.add_argument("--aur-repo-dir", default=None)
    ppu.add_argument("--scanelf-bin", default=None)
    ppu.set_defaults(handler=cmd_internal_post_update)

    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Fast-paths so arbitrary flags (`-yRBF`, `-av`, `--oneshot`) aren't parsed by argparse
    if raw_argv and raw_argv[0] == "_scanelf":
        from portman.elfscan import run_scanelf_compat

        return run_scanelf_compat(raw_argv[1:])
    if raw_argv and raw_argv[0] == "_ensure-aur":
        cfg = PortmanConfig.from_env()
        ns = argparse.Namespace(emerge_args=raw_argv[1:])
        return cmd_internal_ensure_aur(cfg, ns)
    if raw_argv and raw_argv[0] == "_pacman-shim":
        from portman.pacman_shim import run_pacman_shim

        cfg = PortmanConfig.from_env()
        return run_pacman_shim(cfg, raw_argv[1:])

    cfg = PortmanConfig.from_env()
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    return int(args.handler(cfg, args))


if __name__ == "__main__":
    raise SystemExit(main())
