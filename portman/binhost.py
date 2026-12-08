"""Local HTTP Portage Binhost proxy (portman-binhost).

Serves official Arch Linux `.pkg.tar.zst` packages directly to `emerge --getbinpkg`
by converting them on-the-fly into Gentoo GLEP 78 GPKG (`.gpkg.tar`) binary packages
with local disk caching.
"""

from __future__ import annotations

import bz2
import hashlib
import http.server
import io
import json
import socketserver
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from portman.archdb import download_bytes
from portman.config import PortmanConfig

ARCH_META_FILES = {".PKGINFO", ".BUILDINFO", ".MTREE", ".INSTALL", ".CHANGELOG"}
DEFAULT_USE = "amd64 elibc_glibc kernel_linux"
DEFAULT_CHOST = "x86_64-pc-linux-gnu"


def _tar_add_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(time.time())
    tf.addfile(info, io.BytesIO(data))


def _decompress_arch_pkg(pkg_bytes: bytes) -> bytes:
    """Decompress Arch `.pkg.tar.zst` / `.pkg.tar.xz` / `.pkg.tar.gz` into raw tar bytes."""
    if pkg_bytes[:4] == b"\x28\xb5\x2f\xfd":  # zstd
        proc = subprocess.run(
            ["zstd", "-d", "-q", "-c"],
            input=pkg_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout
    elif pkg_bytes[:6] == b"\xfd7zXZ\x00":  # xz
        proc = subprocess.run(
            ["xz", "-d", "-c"],
            input=pkg_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout
    elif pkg_bytes[:2] == b"\x1f\x8b":  # gzip
        proc = subprocess.run(
            ["gzip", "-d", "-c"],
            input=pkg_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout
    return pkg_bytes


def _compress_zstd(raw_bytes: bytes) -> bytes:
    proc = subprocess.run(
        ["zstd", "-1", "-q", "-c"],
        input=raw_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def _build_environment_bz2(rec: dict[str, Any], install_script: str) -> bytes:
    """Create a minimal Portage `environment.bz2` for the binary package.

    If the Arch package includes a `.INSTALL` scriptlet, wire it into
    `pkg_preinst`/`pkg_postinst`/`pkg_prerm`/`pkg_postrm` via `portman _run-install`.
    """
    env_lines = [
        f'CATEGORY="arch"',
        f'PF="{rec["pn"]}-{rec["pvr"]}"',
        f'PN="{rec["pn"]}"',
        f'PVR="{rec["pvr"]}"',
        f'EAPI="8"',
        f'SLOT="0"',
        f'CHOST="{DEFAULT_CHOST}"',
        f'ARCH="amd64"',
        f'ARCH_PKGNAME="{rec["arch_name"]}"',
        f'ARCH_VER="{rec["arch_version"]}"',
        f'USE="{DEFAULT_USE}"',
    ]
    if install_script.strip():
        # Embed Arch .INSTALL hooks so Portage runs them during merge/unmerge
        env_lines.append("pkg_postinst() { portman _run-install post_install || true; }")
        env_lines.append("pkg_postrm() { portman _run-install post_remove || true; }")
    return bz2.compress(("\n".join(env_lines) + "\n").encode("utf-8"))


def convert_arch_pkg_to_gpkg(
    arch_pkg_bytes: bytes,
    rec: dict[str, Any],
    build_id: int = 1,
) -> bytes:
    """Convert raw Arch `.pkg.tar.*` bytes into a GLEP 78 `.gpkg.tar` archive.

    Structure inside `.gpkg.tar`:
      <pf>-<build_id>/gpkg-1
      <pf>-<build_id>/metadata.tar.zst   (contains metadata/<KEY>)
      <pf>-<build_id>/image.tar.zst      (contains image/<files>)
      <pf>-<build_id>/Manifest           (GLEP 78 BLAKE2B + SHA512 manifest)
    """
    raw_tar = _decompress_arch_pkg(arch_pkg_bytes)
    pf = f"{rec['pn']}-{rec['pvr']}"
    top_dir = f"{pf}-{build_id}"

    install_script = ""
    image_tar_buf = io.BytesIO()
    total_size = 0

    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as src_tf, tarfile.open(
        fileobj=image_tar_buf, mode="w:", format=tarfile.PAX_FORMAT
    ) as img_tf:
        # Ensure top-level `image` directory entry exists
        root_dir_info = tarfile.TarInfo(name="image")
        root_dir_info.type = tarfile.DIRTYPE
        root_dir_info.mode = 0o755
        root_dir_info.mtime = int(time.time())
        img_tf.addfile(root_dir_info)

        for member in src_tf.getmembers():
            clean_name = member.name.lstrip("./")
            if not clean_name:
                continue
            top_seg = clean_name.split("/", 1)[0]
            if top_seg in ARCH_META_FILES:
                if top_seg == ".INSTALL" and member.isfile():
                    f = src_tf.extractfile(member)
                    if f is not None:
                        install_script = f.read().decode("utf-8", errors="replace")
                continue

            # Reparent entry under `image/`
            new_info = tarfile.TarInfo(name=f"image/{clean_name}")
            new_info.type = member.type
            new_info.mode = member.mode
            new_info.uid = member.uid
            new_info.gid = member.gid
            new_info.uname = member.uname
            new_info.gname = member.gname
            new_info.mtime = member.mtime
            new_info.size = member.size
            new_info.linkname = member.linkname
            new_info.devmajor = member.devmajor
            new_info.devminor = member.devminor
            new_info.pax_headers = dict(member.pax_headers) if member.pax_headers else {}

            if member.islnk():
                # Hardlink target must also be prefixed with `image/`
                hl = member.linkname.lstrip("./")
                new_info.linkname = f"image/{hl}"

            if member.isfile():
                total_size += member.size
                f = src_tf.extractfile(member)
                img_tf.addfile(new_info, f)
            else:
                img_tf.addfile(new_info)

    image_tar_zst = _compress_zstd(image_tar_buf.getvalue())

    # Build `metadata.tar.zst`
    meta_tar_buf = io.BytesIO()
    build_time = str(rec.get("builddate") or int(time.time()))
    meta_fields: dict[str, str] = {
        "CATEGORY": "arch",
        "PF": pf,
        "EAPI": "8",
        "SLOT": "0",
        "KEYWORDS": "amd64",
        "CHOST": DEFAULT_CHOST,
        "USE": DEFAULT_USE,
        "IUSE": rec.get("iuse", ""),
        "RDEPEND": rec.get("rdepend", ""),
        "BDEPEND": rec.get("bdepend", ""),
        "DESCRIPTION": rec.get("desc", ""),
        "HOMEPAGE": rec.get("url", ""),
        "LICENSE": rec.get("license", "all-rights-reserved"),
        "BUILD_ID": str(build_id),
        "BUILD_TIME": build_time,
        "SIZE": str(rec.get("isize") or total_size),
        "repository": "arch",
        "BINPKG_FORMAT": "gpkg",
        "DEFINED_PHASES": "postinst postrm" if install_script.strip() else "-",
        "ARCH_PKGNAME": rec["arch_name"],
        "ARCH_VER": rec["arch_version"],
    }

    with tarfile.open(fileobj=meta_tar_buf, mode="w:", format=tarfile.PAX_FORMAT) as mtf:
        mdir = tarfile.TarInfo(name="metadata")
        mdir.type = tarfile.DIRTYPE
        mdir.mode = 0o755
        mdir.mtime = int(time.time())
        mtf.addfile(mdir)

        for k, v in meta_fields.items():
            if v != "":
                _tar_add_bytes(mtf, f"metadata/{k}", (v + "\n").encode("utf-8"))

        env_bz2 = _build_environment_bz2(rec, install_script)
        _tar_add_bytes(mtf, "metadata/environment.bz2", env_bz2)

        if install_script.strip():
            _tar_add_bytes(mtf, "metadata/arch.install", install_script.encode("utf-8"))

    metadata_tar_zst = _compress_zstd(meta_tar_buf.getvalue())

    # Build GLEP 78 Manifest
    def _manifest_line(fname: str, payload: bytes) -> str:
        b2 = hashlib.blake2b(payload).hexdigest()
        s512 = hashlib.sha512(payload).hexdigest()
        return f"DATA {fname} {len(payload)} BLAKE2B {b2} SHA512 {s512}"

    manifest_text = (
        _manifest_line("metadata.tar.zst", metadata_tar_zst)
        + "\n"
        + _manifest_line("image.tar.zst", image_tar_zst)
        + "\n"
    ).encode("utf-8")

    # Assemble outer `.gpkg.tar` (uncompressed tar per GLEP 78)
    gpkg_buf = io.BytesIO()
    with tarfile.open(fileobj=gpkg_buf, mode="w:", format=tarfile.PAX_FORMAT) as gtf:
        tdir = tarfile.TarInfo(name=top_dir)
        tdir.type = tarfile.DIRTYPE
        tdir.mode = 0o755
        tdir.mtime = int(time.time())
        gtf.addfile(tdir)

        _tar_add_bytes(gtf, f"{top_dir}/gpkg-1", b"")
        _tar_add_bytes(gtf, f"{top_dir}/metadata.tar.zst", metadata_tar_zst)
        _tar_add_bytes(gtf, f"{top_dir}/image.tar.zst", image_tar_zst)
        _tar_add_bytes(gtf, f"{top_dir}/Manifest", manifest_text)

    return gpkg_buf.getvalue()


class BinhostState:
    """Loads `arch_index.json` and manages Arch -> GPKG on-demand conversion & caching."""

    def __init__(self, cfg: PortmanConfig) -> None:
        self.cfg = cfg
        self.arch_pkg_cache = cfg.cache_dir / "arch_pkgs"
        self.gpkg_cache = cfg.cache_dir / "gpkg"
        self.arch_pkg_cache.mkdir(parents=True, exist_ok=True)
        self.gpkg_cache.mkdir(parents=True, exist_ok=True)
        self.index: dict[str, dict[str, Any]] = {}
        self.path_to_cpv: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        idx_file = self.cfg.state_dir / "arch_index.json"
        if not idx_file.is_file():
            self.index = {}
            self.path_to_cpv = {}
            return
        self.index = json.loads(idx_file.read_text(encoding="utf-8"))
        self.path_to_cpv = {}
        for cpv, rec in self.index.items():
            rel = f"arch/{rec['pn']}/{rec['pn']}-{rec['pvr']}-1.gpkg.tar"
            self.path_to_cpv[rel] = cpv

    def render_packages_index(self) -> bytes:
        """Render the Portage `Packages` binhost index file."""
        ts = int(time.time())
        header = [
            "VERSION: 0",
            f"TIMESTAMP: {ts}",
            f"PACKAGES: {len(self.index)}",
            "ACCEPT_KEYWORDS: amd64",
            f"CHOST: {DEFAULT_CHOST}",
            f"USE: {DEFAULT_USE}",
            "FEATURES: getbinpkg",
            "BINPKG_FORMAT: gpkg",
        ]
        blocks = ["\n".join(header)]

        for cpv, rec in self.index.items():
            rel_path = f"arch/{rec['pn']}/{rec['pn']}-{rec['pvr']}-1.gpkg.tar"
            cached_gpkg = self.gpkg_cache / rel_path
            size = cached_gpkg.stat().st_size if cached_gpkg.is_file() else max(rec.get("csize", 1), 1)
            lines = [
                f"CPV: {cpv}",
                "BUILD_ID: 1",
                f"BUILD_TIME: {rec.get('builddate') or ts}",
                "EAPI: 8",
                "SLOT: 0",
                "KEYWORDS: amd64",
                f"CHOST: {DEFAULT_CHOST}",
                f"USE: {DEFAULT_USE}",
                f"SIZE: {size}",
                f"PATH: {rel_path}",
                "REPO: arch",
            ]
            if rec.get("rdepend"):
                lines.append(f"RDEPEND: {rec['rdepend']}")
            if rec.get("bdepend"):
                lines.append(f"BDEPEND: {rec['bdepend']}")
            if rec.get("iuse"):
                lines.append(f"IUSE: {rec['iuse']}")
            if rec.get("license"):
                lines.append(f"LICENSE: {rec['license']}")
            if rec.get("desc"):
                lines.append(f"DESC: {rec['desc'].replace(chr(10), ' ')}")
            blocks.append("\n".join(lines))

        return ("\n\n".join(blocks) + "\n").encode("utf-8")

    def get_or_build_gpkg(self, rel_path: str) -> Path | None:
        """Download official Arch `.pkg.tar.zst` (verified by SHA256), convert to `.gpkg.tar`."""
        cpv = self.path_to_cpv.get(rel_path)
        if not cpv:
            return None
        rec = self.index[cpv]
        gpkg_path = self.gpkg_cache / rel_path
        if gpkg_path.is_file():
            return gpkg_path

        filename = rec["filename"]
        repo = rec["repo"]
        arch_pkg_path = self.arch_pkg_cache / filename

        if not arch_pkg_path.is_file():
            last_err: Exception | None = None
            for mirror in self.cfg.mirrors:
                url = self.cfg.pkg_url(mirror, repo, filename)
                try:
                    data = download_bytes(url, timeout=120)
                    expected_sha = rec.get("sha256sum", "")
                    if expected_sha:
                        actual_sha = hashlib.sha256(data).hexdigest()
                        if actual_sha.lower() != expected_sha.lower():
                            raise ValueError(
                                f"SHA256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}"
                            )
                    arch_pkg_path.write_bytes(data)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
            if last_err is not None:
                raise RuntimeError(f"Failed to download {filename}: {last_err}")

        gpkg_bytes = convert_arch_pkg_to_gpkg(arch_pkg_path.read_bytes(), rec, build_id=1)
        gpkg_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write
        with tempfile.NamedTemporaryFile(dir=gpkg_path.parent, delete=False) as tmp:
            tmp.write(gpkg_bytes)
            tmp_name = tmp.name
        Path(tmp_name).replace(gpkg_path)
        return gpkg_path


def serve_binhost(cfg: PortmanConfig, host: str | None = None, port: int | None = None) -> None:
    """Start the local HTTP portman-binhost server."""
    state = BinhostState(cfg)
    bind_host = host or cfg.binhost_host
    bind_port = port or cfg.binhost_port

    class BinhostHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            path = self.path.lstrip("/")
            if path == "Packages":
                body = state.render_packages_index()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return
            if path in state.path_to_cpv:
                try:
                    gpkg_path = state.get_or_build_gpkg(path)
                except Exception as exc:
                    self.send_error(502, str(exc))
                    return
                if gpkg_path and gpkg_path.is_file():
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(gpkg_path.stat().st_size))
                    self.end_headers()
                    return
            self.send_error(404, "Not Found")

        def do_GET(self) -> None:
            path = self.path.lstrip("/")
            if path in ("Packages", "Packages.gz"):
                state.reload()
                body = state.render_packages_index()
                if path == "Packages.gz":
                    import gzip
                    body = gzip.compress(body)
                    ctype = "application/gzip"
                else:
                    ctype = "text/plain; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "health":
                body = json.dumps({"status": "ok", "packages": len(state.index)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path in state.path_to_cpv:
                try:
                    gpkg_path = state.get_or_build_gpkg(path)
                except Exception as exc:
                    self.send_error(502, str(exc))
                    return
                if gpkg_path and gpkg_path.is_file():
                    data = gpkg_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self.send_error(404, f"Unknown binpkg path: {path}")

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[portman-binhost] {self.address_string()} - {fmt % args}", flush=True)

    class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    with ReusableThreadingTCPServer((bind_host, bind_port), BinhostHandler) as httpd:
        print(
            f"[portman-binhost] Serving {len(state.index)} Arch binary packages at http://{bind_host}:{bind_port}",
            flush=True,
        )
        httpd.serve_forever()
