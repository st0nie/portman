"""100% alpm-hooks(5) compatible ALPM `.hook` engine & `.INSTALL` runner for Portage.

Implements full libalpm hook semantics:
- Directories: `/usr/share/libalpm/hooks/*.hook` overridden by `/etc/pacman.d/hooks/*.hook`
  (with symlink-to-`/dev/null` masking).
- Triggers: `Type = Path | File | Package`, `Operation = Install | Upgrade | Remove`,
  glob & directory prefix (`dir/`) matching, and `!negation` exclusion rules.
- Actions: `Description`, `When = PreTransaction | PostTransaction`, `Exec`,
  `Depends` (verified against Portage VDB), `AbortOnFail`, and `NeedsTargets`
  (deduplicated sorted targets piped via stdin).
- Transaction-level batching: when `PORTMAN_TX_FILE` is set by the `emerge`
  transaction wrapper, `PostTransaction` events are queued and flushed ONCE
  at the end of the entire `emerge` transaction (deduplicating hooks like
  `mkinitcpio`, `dkms`, `fontconfig`, `systemd-sysusers`, `ldconfig`).
"""

from __future__ import annotations

import fnmatch
import json
import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from portman.config import ARCH_CATEGORY, PortmanConfig
from portman.version import arch_pkg_to_pn


@dataclass
class AlpmTrigger:
    trigger_type: str = ""  # Path | Package
    operations: list[str] = field(default_factory=list)  # Install | Upgrade | Remove
    targets: list[str] = field(default_factory=list)


@dataclass
class AlpmHook:
    name: str
    path: Path
    description: str = ""
    when: str = "PostTransaction"  # PreTransaction | PostTransaction
    exec_cmd: str = ""
    needs_targets: bool = False
    abort_on_fail: bool = False
    depends: list[str] = field(default_factory=list)
    triggers: list[AlpmTrigger] = field(default_factory=list)


def parse_alpm_hook(hook_path: Path) -> AlpmHook:
    """Parse an INI-like `/usr/share/libalpm/hooks/*.hook` file per alpm-hooks(5)."""
    hook = AlpmHook(name=hook_path.name, path=hook_path)
    section: str | None = None
    cur_trigger: AlpmTrigger | None = None

    for raw in hook_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section == "Trigger":
                cur_trigger = AlpmTrigger()
                hook.triggers.append(cur_trigger)
            continue
        if "=" not in line:
            if section == "Action":
                if line == "NeedsTargets":
                    hook.needs_targets = True
                elif line == "AbortOnFail":
                    hook.abort_on_fail = True
            continue
        key, val = (p.strip() for p in line.split("=", 1))
        if section == "Trigger" and cur_trigger is not None:
            if key == "Type":
                # `File` is the legacy alias for `Path` in alpm-hooks(5)
                cur_trigger.trigger_type = "Path" if val == "File" else val
            elif key == "Operation":
                cur_trigger.operations.append(val)
            elif key == "Target":
                cur_trigger.targets.append(val)
        elif section == "Action":
            if key == "Description":
                hook.description = val
            elif key == "When":
                hook.when = val
            elif key == "Exec":
                hook.exec_cmd = val
            elif key == "Depends":
                hook.depends.append(val)
            elif key == "NeedsTargets":
                hook.needs_targets = val.lower() not in ("0", "false", "no")
            elif key == "AbortOnFail":
                hook.abort_on_fail = val.lower() not in ("0", "false", "no")
    return hook


def load_alpm_hooks(cfg: PortmanConfig) -> list[AlpmHook]:
    """Load all active ALPM hooks sorted lexically by filename per alpm-hooks(5)."""
    by_name: dict[str, AlpmHook] = {}
    for hook_dir in (cfg.alpm_hooks_dir, cfg.alpm_etc_hooks_dir):
        if not hook_dir.is_dir():
            continue
        for p in sorted(hook_dir.glob("*.hook")):
            try:
                if p.resolve() == Path("/dev/null"):
                    by_name.pop(p.name, None)
                    continue
                by_name[p.name] = parse_alpm_hook(p)
            except OSError:
                continue
    return [by_name[k] for k in sorted(by_name)]


def _match_target(pattern: str, candidate: str) -> bool:
    negated = pattern.startswith("!")
    pat = pattern[1:] if negated else pattern
    if pat.endswith("/"):
        cand_slash = candidate if candidate.endswith("/") else candidate + "/"
        matched = fnmatch.fnmatch(cand_slash, pat) or fnmatch.fnmatch(candidate, pat + "*")
    else:
        matched = fnmatch.fnmatch(candidate, pat)
    return not matched if negated else matched


def _check_hook_depends(cfg: PortmanConfig, hook: AlpmHook) -> bool:
    """Verify all `Depends = ...` packages listed by the hook are installed in Portage VDB."""
    if not hook.depends:
        return True
    arch_vdb = cfg.vdb_dir / ARCH_CATEGORY
    if not arch_vdb.is_dir():
        return False
    installed_pns = set()
    for d in arch_vdb.iterdir():
        if d.is_dir():
            # Strip -<version> using ARCH_PKGNAME if available
            an = d / "ARCH_PKGNAME"
            if an.is_file():
                installed_pns.add(an.read_text(encoding="utf-8").strip())
            installed_pns.add(d.name.rsplit("-", 2)[0])
    for dep in hook.depends:
        dep_name = dep.split(">=")[0].split("<=")[0].split("=")[0].strip()
        if dep_name not in installed_pns and arch_pkg_to_pn(dep_name) not in installed_pns:
            return False
    return True


def match_hook_targets_for_events(
    hook: AlpmHook, events: list[tuple[str, str, list[str]]]
) -> list[str]:
    """Evaluate a hook's triggers across one or more `(op, pkg_name, rel_paths)` events.

    Returns deduplicated sorted list of matched targets (non-empty iff hook should fire).
    """
    matched: set[str] = set()
    for trig in hook.triggers:
        pos = [t for t in trig.targets if not t.startswith("!")]
        neg = [t for t in trig.targets if t.startswith("!")]
        for op, pkg_name, rel_paths in events:
            if trig.operations and op not in trig.operations:
                continue
            if trig.trigger_type == "Package":
                if any(_match_target(pat, pkg_name) for pat in pos) and all(
                    _match_target(pat, pkg_name) for pat in neg
                ):
                    matched.add(pkg_name)
            elif trig.trigger_type == "Path":
                for rp in rel_paths:
                    if any(_match_target(pat, rp) for pat in pos) and all(
                        _match_target(pat, rp) for pat in neg
                    ):
                        matched.add(rp)
    return sorted(matched)


def _read_vdb_pkg_paths(vdb_pkg_dir: Path) -> tuple[str, list[str]]:
    arch_name_file = vdb_pkg_dir / "ARCH_PKGNAME"
    pkg_name = (
        arch_name_file.read_text(encoding="utf-8").strip()
        if arch_name_file.is_file()
        else vdb_pkg_dir.name
    )
    contents_file = vdb_pkg_dir / "CONTENTS"
    paths: list[str] = []
    if contents_file.is_file():
        for line in contents_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            kind, raw_path = parts[0], parts[1].lstrip("/")
            if not raw_path:
                continue
            # Per libalpm alpm-hooks(5), directory targets carry a trailing '/'
            # (required by scripts like /usr/share/libalpm/scripts/mkinitcpio for extramodules/).
            if kind == "dir":
                paths.append(raw_path.rstrip("/") + "/")
            elif kind in ("obj", "sym"):
                paths.append(raw_path)
    return pkg_name, paths


def _read_image_dir_paths(image_dir: Path, arch_pkgname: str) -> tuple[str, list[str]]:
    paths: list[str] = []
    if image_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(image_dir):
            dp = Path(dirpath)
            for d in dirnames:
                paths.append(str((dp / d).relative_to(image_dir)).rstrip("/") + "/")
            for f in filenames:
                paths.append(str((dp / f).relative_to(image_dir)))
    return arch_pkgname, paths


def _execute_hooks(
    cfg: PortmanConfig,
    when: str,
    events: list[tuple[str, str, list[str]]],
    *,
    dry_run: bool = False,
) -> tuple[list[str], int]:
    """Run all matching hooks for `when` (`PreTransaction` or `PostTransaction`).

    Returns `(executed_hook_names, exit_code)`. Non-zero `exit_code` occurs if an
    `AbortOnFail` hook fails during `PreTransaction`.
    """
    hooks = load_alpm_hooks(cfg)
    executed: list[str] = []

    for hook in hooks:
        if hook.when != when or not hook.exec_cmd:
            continue
        targets = match_hook_targets_for_events(hook, events)
        if not targets:
            continue
        if not _check_hook_depends(cfg, hook):
            continue

        executed.append(hook.name)
        desc = hook.description or hook.name
        print(f"[portman-hook] :: {desc}", flush=True)
        if dry_run:
            continue

        stdin_data = ("\n".join(targets) + "\n") if hook.needs_targets else None
        try:
            cmd = shlex.split(hook.exec_cmd)
            # Per alpm-hooks(5), hooks ALWAYS execute with cwd set to root ("/")
            # (critical for hooks like `11-glibc-ldconfig.hook` which runs `ldconfig -r .`).
            res = subprocess.run(cmd, input=stdin_data, text=True, cwd="/", check=False)
            if res.returncode != 0:
                print(
                    f"[portman-hook] warning: {hook.name} exited with code {res.returncode}",
                    flush=True,
                )
                if hook.abort_on_fail and when == "PreTransaction":
                    print(
                        f"[portman-hook] error: {hook.name} has AbortOnFail set; aborting transaction.",
                        flush=True,
                    )
                    return executed, res.returncode
        except Exception as exc:
            print(f"[portman-hook] warning: {hook.name} failed: {exc}", flush=True)
            if hook.abort_on_fail and when == "PreTransaction":
                return executed, 1

    return executed, 0


def run_alpm_hooks_for_cpv(
    cfg: PortmanConfig,
    cpv: str,
    phase: str,
    *,
    op_override: str | None = None,
    image_dir: Path | None = None,
    arch_pkgname: str | None = None,
    tx_file: Path | None = None,
    dry_run: bool = False,
) -> tuple[list[str], int]:
    """Handle ALPM hooks for a Portage ebuild phase (`preinst`, `postinst`, `prerm`, `postrm`).

    - Detects exact `Install` vs `Upgrade` vs `Remove` from Portage env vars
      (`REPLACING_VERSIONS`, `REPLACED_BY_VERSION`) unless `op_override` is given.
    - If `tx_file` is provided for `PostTransaction` phases, enqueues the event for
      deduplicated single-pass execution by `flush_alpm_transaction()`.
    """
    replacing = os.environ.get("REPLACING_VERSIONS", "").strip()
    replaced_by = os.environ.get("REPLACED_BY_VERSION", "").strip()

    if phase in ("preinst", "postinst"):
        op = op_override or ("Upgrade" if replacing else "Install")
        when = "PreTransaction" if phase == "preinst" else "PostTransaction"
    elif phase in ("prerm", "postrm"):
        # During an upgrade, Portage runs prerm/postrm on the OLD package with REPLACED_BY_VERSION set.
        # Per libalpm semantics, Upgrade hooks are triggered on the new package (not Remove!).
        if replaced_by and not op_override:
            return [], 0
        op = op_override or "Remove"
        when = "PreTransaction" if phase == "prerm" else "PostTransaction"
    else:
        return [], 0

    if image_dir is not None and image_dir.is_dir():
        pkg_name, rel_paths = _read_image_dir_paths(image_dir, arch_pkgname or cpv.split("/")[-1])
    else:
        vdb_pkg_dir = cfg.vdb_dir / cpv
        if not vdb_pkg_dir.is_dir():
            return [], 0
        pkg_name, rel_paths = _read_vdb_pkg_paths(vdb_pkg_dir)

    # Transaction-level batching for PostTransaction hooks
    if when == "PostTransaction" and tx_file is not None and not dry_run:
        tx_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"op": op, "pkg": pkg_name, "paths": rel_paths}
        with tx_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return [], 0

    return _execute_hooks(cfg, when, [(op, pkg_name, rel_paths)], dry_run=dry_run)


def flush_alpm_transaction(
    cfg: PortmanConfig, tx_file: Path, *, dry_run: bool = False
) -> tuple[list[str], int]:
    """Execute all deduplicated `PostTransaction` ALPM hooks queued during an `emerge` run."""
    if not tx_file.is_file():
        return [], 0

    events: list[tuple[str, str, list[str]]] = []
    for raw in tx_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            events.append((rec["op"], rec["pkg"], rec.get("paths", [])))
        except Exception:
            continue

    if not dry_run:
        tx_file.unlink(missing_ok=True)

    if not events:
        return [], 0

    print(
        f"[portman-hook] Running deduplicated PostTransaction ALPM hooks for {len(events)} package(s)...",
        flush=True,
    )
    return _execute_hooks(cfg, "PostTransaction", events, dry_run=dry_run)


def run_arch_install_script(cfg: PortmanConfig, cpv: str, func_name: str, arch_ver: str = "") -> int:
    """Execute an Arch `.INSTALL` function (`post_install`, `post_upgrade`, `post_remove`)."""
    inst_file = cfg.vdb_dir / cpv / "arch.install"
    if not inst_file.is_file():
        return 0
    script = (
        f'source "{inst_file}"\n'
        f'if declare -F "{func_name}" >/dev/null 2>&1; then\n'
        f'  "{func_name}" "{arch_ver}"\n'
        f"fi\n"
    )
    res = subprocess.run(["bash", "-c", script], cwd="/", check=False)
    return res.returncode
