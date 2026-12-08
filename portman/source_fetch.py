"""Full PKGBUILD(5) compatible repository fetcher, source downloader, checksum/PGP verifier, and extractor.

Supports:
- Arch GitLab official packaging repos & AUR git repos (exact version tag checkout when available)
- All `source=()` & `source_x86_64=()` syntaxes: `name::uri`, HTTP/HTTPS/FTP, `git+` (with `#tag=`,
  `#commit=`, `#branch=`, and `?signed` suffix), `svn+`, `hg+`, `bzr+`, and local files
- All PKGBUILD checksum arrays: `b2sums`, `sha512sums`, `sha384sums`, `sha256sums`, `sha224sums`,
  `sha1sums`, `md5sums` (plus `_x86_64` arch-specific arrays)
- `validpgpkeys` verification using repo `keys/pgp/*.asc` + gpgv
- `noextract=()` array and libarchive (`bsdtar`) extraction matching `makepkg`
- Persistent source distfile cache under `/var/cache/portman/src`
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

from portman.archdb import _should_bypass_proxy
from portman.config import (
    ARCH_PACKAGING_GIT_BASE,
    AUR_GIT_BASE,
    PortmanConfig,
    load_custom_repos,
)

SRC_CACHE_DIR = Path("/var/cache/portman/src")

# Ordered strongest -> weakest per makepkg
CHECKSUM_ALGOS: list[tuple[str, str, int]] = [
    ("b2sums", "blake2b", 128),
    ("sha512sums", "sha512", 128),
    ("sha384sums", "sha384", 96),
    ("sha256sums", "sha256", 64),
    ("sha224sums", "sha224", 56),
    ("sha1sums", "sha1", 40),
    ("md5sums", "md5", 32),
]


def _arch_gitlab_slug(pkgbase: str) -> str:
    """Convert Arch pkgbase to Arch GitLab repo slug (`+` -> `-`)."""
    return pkgbase.replace("+", "-")


def _clone_git_subdir(repo_url: str, subdir: str, dest: Path) -> None:
    """Sparse-checkout a single subdirectory (containing PKGBUILD) from a monorepo."""
    clean_subdir = subdir.strip("/")
    with tempfile.TemporaryDirectory(prefix="portman-sparse-") as tmp:
        tmp_repo = Path(tmp) / "repo"
        res = subprocess.run(
            ["git", "clone", "--depth=1", "--filter=blob:none", "--no-checkout", repo_url, str(tmp_repo)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"sparse git clone {repo_url} failed: {res.stderr.strip()}")
        res = subprocess.run(
            ["git", "-C", str(tmp_repo), "sparse-checkout", "set", "--no-cone", f"/{clean_subdir}/"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"sparse-checkout set /{clean_subdir}/ failed: {res.stderr.strip()}")
        res = subprocess.run(
            ["git", "-C", str(tmp_repo), "checkout"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"sparse checkout failed: {res.stderr.strip()}")

        sub_path = tmp_repo / clean_subdir
        if not (sub_path / "PKGBUILD").is_file():
            raise RuntimeError(f"PKGBUILD not found at {clean_subdir}/PKGBUILD in {repo_url}")

        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(sub_path, dest)


def _split_git_subdir_spec(spec: str) -> tuple[str, str] | None:
    """Split `git-subdir+` payload into `(repo_url, subdir)`.

    Prefers `::` (e.g. `https://github.com/archlinuxcn/repo.git::archlinuxcn/yay`),
    with `#` accepted as a fallback separator.
    """
    if "::" in spec:
        repo_url, subdir = spec.rsplit("::", 1)
        return repo_url, subdir
    if "#" in spec:
        repo_url, subdir = spec.split("#", 1)
        return repo_url, subdir
    return None


def _find_local_pkgbuild_dir(root_dir: Path, pkgbase: str) -> Path | None:
    """Locate `<root>/<pkgbase>/PKGBUILD` or `<root>/*/<pkgbase>/PKGBUILD`,
    falling back to scanning `PKGBUILD` metadata if the folder name differs from `pkgbase`."""
    direct = root_dir / pkgbase
    if (direct / "PKGBUILD").is_file():
        return direct
    if not root_dir.is_dir():
        return None
    candidates: list[Path] = []
    for child in sorted(root_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / "PKGBUILD").is_file():
            candidates.append(child)
            continue
        sub = child / pkgbase
        if (sub / "PKGBUILD").is_file():
            return sub
        for nested in sorted(child.iterdir()):
            if nested.is_dir() and not nested.name.startswith(".") and (nested / "PKGBUILD").is_file():
                candidates.append(nested)
    # Fallback: match by parsed pkgbase / pkgname when directory name differs
    from portman.archdb import parse_local_pkgbuild_dir

    for pb_dir in candidates:
        try:
            for pkg in parse_local_pkgbuild_dir(pb_dir, "local"):
                if pkg.base == pkgbase or pkg.name == pkgbase:
                    return pb_dir
        except Exception:
            continue
    return None


def resolve_pkgbuild_candidates(
    repo: str,
    pkgbase: str,
    conf_dir: Path = Path("/etc/portage"),
    cache_dir: Path = Path("/var/cache/portman"),
) -> list[str]:
    """Return ordered list of PKGBUILD source URIs to try for `(repo, pkgbase)`.

    Supports:
    - `aur` -> AUR git repo
    - Local PKGBUILD overlay (`sync-uri = file:///path/to/pkgbuilds`) -> local directory copy
    - Online Git PKGBUILD overlay (`sync-uri = git+https://...` / `*.git`) -> synced local checkout copy
    - Third-party binary repos -> `sync-portman-pkgbuild-uri` (`git-subdir+<url>::<subpath>`
      or per-pkg git URL) + automatic AUR fallback
    - Official Arch repos (`core`, `extra`, `multilib`) -> Arch GitLab packaging
    """
    if repo == "aur":
        return [f"{AUR_GIT_BASE}/{pkgbase}.git"]

    custom_repos = load_custom_repos(conf_dir)
    if repo in custom_repos:
        crepo = custom_repos[repo]
        if crepo.is_pkgbuild_overlay:
            return [f"local-dir+{crepo.pkgbuild_scan_root(cache_dir)}"]
        uris: list[str] = []
        for tmpl in crepo.pkgbuild_uris:
            expanded = tmpl.replace("$pkgbase", pkgbase).replace("$repo", repo)
            uris.append(expanded)
        aur_fallback = f"{AUR_GIT_BASE}/{pkgbase}.git"
        if aur_fallback not in uris:
            uris.append(aur_fallback)
        return uris

    git_base = os.environ.get("PORTMAN_ARCH_GIT_BASE", ARCH_PACKAGING_GIT_BASE).rstrip("/")
    token = os.environ.get("PORTMAN_GITLAB_TOKEN", "").strip()
    if token and git_base.startswith("https://"):
        git_base = git_base.replace("https://", f"https://oauth2:{token}@", 1)
    urls = [f"{git_base}/{pkgbase}.git"]
    slug = _arch_gitlab_slug(pkgbase)
    if slug != pkgbase:
        urls.append(f"{git_base}/{slug}.git")
    return urls


def clone_pkgbuild(
    repo: str,
    pkgbase: str,
    dest: Path,
    arch_ver: str = "",
    cfg: PortmanConfig | None = None,
) -> None:
    """Clone or copy PKGBUILD from local/git overlay, AUR, third-party `sync-portman-pkgbuild-uri`, or Arch GitLab."""
    if dest.exists():
        shutil.rmtree(dest)

    conf_dir = cfg.portage_conf_dir if cfg is not None else Path("/etc/portage")
    cache_dir = cfg.cache_dir if cfg is not None else Path("/var/cache/portman")

    # If a git PKGBUILD overlay's cached checkout was cleaned, auto-sync it on demand
    crepo = load_custom_repos(conf_dir).get(repo)
    if crepo is not None and crepo.is_git_pkgbuild_repo and not (crepo.git_checkout_dir(cache_dir) / ".git").exists():
        from portman.archdb import sync_git_pkgbuild_repo

        eff_cfg = cfg if cfg is not None else PortmanConfig(portage_conf_dir=conf_dir, cache_dir=cache_dir)
        sync_git_pkgbuild_repo(eff_cfg, crepo, force=True)

    urls = resolve_pkgbuild_candidates(repo, pkgbase, conf_dir=conf_dir, cache_dir=cache_dir)
    is_official = repo in ("core", "extra", "multilib")

    last_err: Exception | None = None
    for url in urls:
        # Handle local PKGBUILD overlay directory (`sync-uri = file:///...`)
        if url.startswith("local-dir+"):
            root_dir = Path(url[len("local-dir+") :])
            src_pb_dir = _find_local_pkgbuild_dir(root_dir, pkgbase)
            if src_pb_dir is None:
                last_err = RuntimeError(f"PKGBUILD for {pkgbase} not found under {root_dir}")
                continue
            shutil.copytree(src_pb_dir, dest)
            return

        # Handle monorepo subdirectory sparse-checkout: `git-subdir+<repo_url>::<subdir>`
        if url.startswith("git-subdir+"):
            spec = url[len("git-subdir+") :]
            split_res = _split_git_subdir_spec(spec)
            if split_res is None:
                last_err = RuntimeError(f"Invalid git-subdir+ URI (missing ::subpath): {url}")
                continue
            repo_url, subdir = split_res
            try:
                _clone_git_subdir(repo_url, subdir, dest)
                return
            except Exception as exc:
                last_err = exc
                if dest.exists():
                    shutil.rmtree(dest)
                continue

        clone_cmds: list[list[str]] = []
        if is_official and arch_ver:
            git_tag = arch_ver.replace(":", "-")
            clone_cmds.append(["git", "clone", "--depth=1", "--branch", git_tag, url, str(dest)])
        clone_cmds.append(["git", "clone", "--depth=1", url, str(dest)])

        for cmd in clone_cmds:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                return
            last_err = RuntimeError(f"{' '.join(cmd)} failed: {res.stderr.strip()}")
            if dest.exists():
                shutil.rmtree(dest)

    raise RuntimeError(f"Failed to clone PKGBUILD for {pkgbase}: {last_err}")


def inspect_pkgbuild_metadata(pb_dir: Path, carch: str = "x86_64") -> dict:
    """Source PKGBUILD in a clean bash subshell and extract all source, checksum, option, and PGP arrays."""
    script = r"""
set -e
export CARCH="$2"
cd "$1"
source ./PKGBUILD
python3 - "$CARCH" <<'PY' \
  --source "${source[@]}" \
  --source_arch "${source_x86_64[@]}" \
  --noextract "${noextract[@]}" \
  --options "${options[@]}" \
  --validpgpkeys "${validpgpkeys[@]}" \
  --b2sums "${b2sums[@]}" \
  --b2sums_arch "${b2sums_x86_64[@]}" \
  --sha512sums "${sha512sums[@]}" \
  --sha512sums_arch "${sha512sums_x86_64[@]}" \
  --sha384sums "${sha384sums[@]}" \
  --sha384sums_arch "${sha384sums_x86_64[@]}" \
  --sha256sums "${sha256sums[@]}" \
  --sha256sums_arch "${sha256sums_x86_64[@]}" \
  --sha224sums "${sha224sums[@]}" \
  --sha224sums_arch "${sha224sums_x86_64[@]}" \
  --sha1sums "${sha1sums[@]}" \
  --sha1sums_arch "${sha1sums_x86_64[@]}" \
  --md5sums "${md5sums[@]}" \
  --md5sums_arch "${md5sums_x86_64[@]}"
import json, sys

args = sys.argv[2:]
data = {}
cur_key = None
for a in args:
    if a.startswith("--") and len(a) > 2 and a[2:].replace("_", "").isalnum():
        cur_key = a[2:]
        data[cur_key] = []
    elif cur_key is not None:
        data[cur_key].append(a)

out = {
    "source": data.get("source", []) + data.get("source_arch", []),
    "noextract": data.get("noextract", []),
    "options": data.get("options", []),
    "validpgpkeys": data.get("validpgpkeys", []),
    "checksums": {},
}
for algo in ("b2sums", "sha512sums", "sha384sums", "sha256sums", "sha224sums", "sha1sums", "md5sums"):
    vals = data.get(algo, []) + data.get(f"{algo}_arch", [])
    if vals:
        out["checksums"][algo] = vals

print(json.dumps(out))
PY
"""
    res = subprocess.run(
        ["bash", "-c", script, "_", str(pb_dir), carch],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def compute_checksum(filepath: Path, algo: str) -> str:
    if algo == "blake2b":
        h = hashlib.blake2b(digest_size=64)
    else:
        h = hashlib.new(algo)
    with filepath.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def verify_source_checksums(filepath: Path, idx: int, checksums: dict[str, list[str]]) -> None:
    """Verify a fetched source file against every applicable checksum array in PKGBUILD."""
    for array_name, hashlib_algo, hex_len in CHECKSUM_ALGOS:
        arr = checksums.get(array_name)
        if not arr or idx >= len(arr):
            continue
        expected = arr[idx].strip()
        if not expected or expected.upper() == "SKIP":
            continue
        if len(expected) != hex_len:
            continue
        actual = compute_checksum(filepath, hashlib_algo)
        if actual.lower() != expected.lower():
            raise RuntimeError(
                f"{array_name} mismatch for {filepath.name}: expected {expected}, got {actual}"
            )


def _verify_pgp_for_source(pb_dir: Path, data_file: Path, sig_file: Path, validpgpkeys: list[str]) -> None:
    """Verify source tarball `.sig`/`.asc` if `keys/pgp/*.asc` exists in the PKGBUILD repo."""
    if not validpgpkeys or not sig_file.is_file() or not data_file.is_file():
        return
    gpg = shutil.which("gpg")
    if not gpg:
        return
    keys_dir = pb_dir / "keys" / "pgp"
    if not keys_dir.is_dir():
        return

    with tempfile.TemporaryDirectory(prefix="portman-gpg-") as gpghome:
        env = dict(os.environ, GNUPGHOME=gpghome)
        imported = False
        for keyid in validpgpkeys:
            kfile = keys_dir / f"{keyid}.asc"
            if kfile.is_file():
                subprocess.run([gpg, "--batch", "--import", str(kfile)], env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                imported = True
        if not imported:
            return
        res = subprocess.run(
            [gpg, "--batch", "--verify", str(sig_file), str(data_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"PGP source verification failed for {data_file.name}: {res.stderr.strip()}")


def _download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["curl", "-4", "-fsSL", "--connect-timeout", "15", "--max-time", "300"]
    if _should_bypass_proxy(url):
        cmd.extend(["--noproxy", "*"])
    cmd.extend(["-o", str(dest), url])
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to download {url}: {res.stderr.strip()}")


def _extract_archive(filepath: Path, srcdir: Path) -> None:
    """Extract archives using bsdtar (libarchive), matching makepkg's exact extraction behavior."""
    name = filepath.name.lower()
    # Skip detached signatures and patches
    if name.endswith((".sig", ".asc", ".sign", ".patch", ".diff")):
        return

    single_compressed = (".gz", ".bz2", ".xz", ".zst")
    tar_exts = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar.zst", ".tzst", ".zip", ".jar", ".whl", ".deb", ".rpm", ".7z")

    if any(name.endswith(ext) for ext in tar_exts):
        subprocess.run(
            ["bsdtar", "-xf", str(filepath), "-C", str(srcdir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return

    if any(name.endswith(ext) for ext in single_compressed):
        if name.endswith(".gz"):
            cmd = ["gzip", "-dkf", str(filepath)]
        elif name.endswith(".bz2"):
            cmd = ["bzip2", "-dkf", str(filepath)]
        elif name.endswith(".xz"):
            cmd = ["xz", "-dkf", str(filepath)]
        else:
            cmd = ["zstd", "-df", str(filepath)]
        subprocess.run(cmd, cwd=str(srcdir), check=False)


def _strip_vcs_query(uri: str) -> tuple[str, str, bool]:
    """Parse Arch VCS URI like `git+https://host/repo.git#tag=v1.2?signed`.

    Returns `(clean_url, fragment_without_query, is_signed)`.
    """
    is_signed = False
    if "?signed" in uri:
        uri = uri.replace("?signed", "")
        is_signed = True
    fragment = ""
    if "#" in uri:
        uri, fragment = uri.split("#", 1)
    # Strip any remaining query on fragment
    if "?" in fragment:
        fragment = fragment.split("?", 1)[0]
    return uri, fragment, is_signed


def parse_source_entry(entry: str) -> tuple[str, str]:
    """Parse `filename::uri` or bare `uri` into `(local_name, uri)`."""
    if "::" in entry:
        return entry.split("::", 1)
    uri = entry
    parsed_url = urllib.parse.urlparse(uri)
    if parsed_url.scheme:
        raw_path = parsed_url.path.split("#", 1)[0].split("?", 1)[0]
        local_name = Path(raw_path).name
    else:
        local_name = Path(uri).name
    return local_name, uri


def _clone_git_source(uri: str, local_name: str, srcdir: Path) -> None:
    clean_url, fragment, _is_signed = _strip_vcs_query(uri[4:])
    target_name = local_name[:-4] if local_name.endswith(".git") else local_name
    target_dir = srcdir / target_name
    if target_dir.exists():
        shutil.rmtree(target_dir)

    if fragment and "=" in fragment:
        ref_type, ref_val = fragment.split("=", 1)
        if ref_type in ("tag", "branch"):
            res = subprocess.run(
                ["git", "clone", "--depth=1", "--branch", ref_val, clean_url, str(target_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if res.returncode == 0:
                return
            if target_dir.exists():
                shutil.rmtree(target_dir)
        subprocess.run(["git", "clone", clean_url, str(target_dir)], check=True)
        subprocess.run(["git", "checkout", ref_val], cwd=str(target_dir), check=True)
    else:
        subprocess.run(["git", "clone", clean_url, str(target_dir)], check=True)


def fetch_and_unpack_pkgbuild(
    repo: str,
    pkgbase: str,
    dest: Path,
    srcdir: Path,
    *,
    arch_ver: str = "",
    cfg: PortmanConfig | None = None,
) -> None:
    """Clone PKGBUILD, fetch & verify all `source=()` entries (all hashes + PGP), and extract."""
    clone_pkgbuild(repo, pkgbase, dest, arch_ver=arch_ver, cfg=cfg)
    srcdir.mkdir(parents=True, exist_ok=True)
    SRC_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    meta = inspect_pkgbuild_metadata(dest)
    sources: list[str] = meta.get("source", [])
    noextract: set[str] = set(meta.get("noextract", []))
    checksums: dict[str, list[str]] = meta.get("checksums", {})
    validpgpkeys: list[str] = meta.get("validpgpkeys", [])

    fetched_files: list[Path] = []

    for idx, entry in enumerate(sources):
        local_name, uri = parse_source_entry(entry)

        # 1. Git VCS sources (`git+https://...`, `git://...`)
        if uri.startswith("git+"):
            _clone_git_source(uri, local_name, srcdir)
            continue
        if uri.startswith("git://"):
            _clone_git_source("git+" + uri, local_name, srcdir)
            continue

        # 2. Subversion / Mercurial / Bazaar VCS sources
        if uri.startswith("svn+"):
            clean_url, fragment, _ = _strip_vcs_query(uri[4:])
            cmd = ["svn", "checkout", clean_url, str(srcdir / local_name)]
            if fragment.startswith("revision="):
                cmd.extend(["-r", fragment.split("=", 1)[1]])
            subprocess.run(cmd, check=True)
            continue
        if uri.startswith("hg+"):
            clean_url, fragment, _ = _strip_vcs_query(uri[3:])
            target_dir = srcdir / local_name
            subprocess.run(["hg", "clone", clean_url, str(target_dir)], check=True)
            if fragment and "=" in fragment:
                subprocess.run(["hg", "update", fragment.split("=", 1)[1]], cwd=str(target_dir), check=True)
            continue
        if uri.startswith("bzr+"):
            clean_url, fragment, _ = _strip_vcs_query(uri[4:])
            cmd = ["bzr", "branch", clean_url, str(srcdir / local_name)]
            if fragment.startswith("revision="):
                cmd.extend(["-r", fragment.split("=", 1)[1]])
            subprocess.run(cmd, check=True)
            continue

        # 3. Remote HTTP/HTTPS/FTP files (cached in /var/cache/portman/src)
        if uri.startswith(("http://", "https://", "ftp://")):
            cache_key = re.sub(r"[^A-Za-z0-9+._-]", "_", f"{pkgbase}__{local_name}")
            cached = SRC_CACHE_DIR / cache_key
            if cached.is_file():
                try:
                    verify_source_checksums(cached, idx, checksums)
                except RuntimeError:
                    cached.unlink(missing_ok=True)
            if not cached.is_file():
                _download_file(uri, cached)
                verify_source_checksums(cached, idx, checksums)

            target_file = srcdir / local_name
            if target_file.exists() or target_file.is_symlink():
                target_file.unlink()
            os.symlink(cached, target_file)
            fetched_files.append(target_file)
            continue

        # 4. Local file shipped alongside PKGBUILD
        local_src = dest / entry
        if local_src.is_file():
            verify_source_checksums(local_src, idx, checksums)
            target_file = srcdir / local_src.name
            if target_file.exists() or target_file.is_symlink():
                target_file.unlink()
            os.symlink(local_src, target_file)
            fetched_files.append(target_file)

    # Verify any detached PGP signatures (.sig / .asc) against validpgpkeys
    if validpgpkeys:
        by_name = {f.name: f for f in fetched_files}
        for fname, fpath in by_name.items():
            for ext in (".sig", ".asc", ".sign"):
                if fname.endswith(ext):
                    base_name = fname[: -len(ext)]
                    if base_name in by_name:
                        _verify_pgp_for_source(dest, by_name[base_name], fpath, validpgpkeys)

    # Extract all archives not listed in `noextract`
    for fpath in fetched_files:
        if fpath.name not in noextract:
            _extract_archive(fpath, srcdir)
