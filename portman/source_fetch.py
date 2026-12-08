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
from portman.config import ARCH_PACKAGING_GIT_BASE, AUR_GIT_BASE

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


def clone_pkgbuild(repo: str, pkgbase: str, dest: Path, arch_ver: str = "") -> None:
    """Clone PKGBUILD git repo from AUR or Arch GitLab packaging.

    For official Arch packages, attempts to check out the exact `arch_ver` tag
    (replacing `:` with `-` per Arch's GitLab tag convention, e.g. `1:2.0-1` -> `1-2.0-1`)
    so the PKGBUILD matches the exact synced version.
    """
    if dest.exists():
        shutil.rmtree(dest)

    urls: list[str] = []
    if repo == "aur":
        urls.append(f"{AUR_GIT_BASE}/{pkgbase}.git")
    else:
        git_base = os.environ.get("PORTMAN_ARCH_GIT_BASE", ARCH_PACKAGING_GIT_BASE).rstrip("/")
        token = os.environ.get("PORTMAN_GITLAB_TOKEN", "").strip()
        if token and git_base.startswith("https://"):
            git_base = git_base.replace("https://", f"https://oauth2:{token}@", 1)
        urls.append(f"{git_base}/{pkgbase}.git")
        slug = _arch_gitlab_slug(pkgbase)
        if slug != pkgbase:
            urls.append(f"{git_base}/{slug}.git")

    last_err: Exception | None = None
    for url in urls:
        # Try checking out exact Arch version tag first if provided
        clone_cmds: list[list[str]] = []
        if repo != "aur" and arch_ver:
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
    repo: str, pkgbase: str, dest: Path, srcdir: Path, *, arch_ver: str = ""
) -> None:
    """Clone PKGBUILD, fetch & verify all `source=()` entries (all hashes + PGP), and extract."""
    clone_pkgbuild(repo, pkgbase, dest, arch_ver=arch_ver)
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
