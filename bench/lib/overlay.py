"""Pure-Python SVR4 newc cpio.gz overlay builder and managed SSH keypair helper."""

from __future__ import annotations

import gzip
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import BinaryIO

from bench.lib import SECURE_SSH_DIR
from bench.lib.config import BenchConfig

_CPIO_NEWC_MAGIC = b"070701"
_CPIO_TRAILER = "TRAILER!!!"


def _pad4(n: int) -> bytes:
    rem = n % 4
    return b"" if rem == 0 else b"\x00" * (4 - rem)


def _normalize_cpio_path(rel_path: str) -> str:
    cleaned = rel_path.strip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or cleaned == ".":
        raise ValueError(f"Invalid empty cpio entry path: {rel_path!r}")
    parts = cleaned.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Invalid relative cpio entry path: {rel_path!r}")
    return "/".join(parts)


class CpioNewcWriter:
    """Write Linux-compatible SVR4 newc (070701) cpio archives with uid=0/gid=0."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._ino = 1
        self._seen_dirs: set[str] = set()
        self._finished = False

    def _write_entry(self, name: str, mode: int, data: bytes, nlink: int = 1, mtime: int = 0) -> None:
        if self._finished:
            raise RuntimeError("Cannot write entries after CpioNewcWriter.finish().")
        name_bytes = name.encode("utf-8") + b"\x00"
        header = (
            f"070701"
            f"{self._ino:08X}"
            f"{mode & 0xFFFFFFFF:08X}"
            f"{0:08X}"  # uid = 0 (root)
            f"{0:08X}"  # gid = 0 (root)
            f"{nlink:08X}"
            f"{int(mtime) & 0xFFFFFFFF:08X}"
            f"{len(data):08X}"
            f"{0:08X}"  # devmajor
            f"{0:08X}"  # devminor
            f"{0:08X}"  # rdevmajor
            f"{0:08X}"  # rdevminor
            f"{len(name_bytes):08X}"
            f"{0:08X}"  # check
        ).encode("ascii")
        self._ino += 1
        self._stream.write(header)
        self._stream.write(name_bytes)
        self._stream.write(_pad4(len(header) + len(name_bytes)))
        if data:
            self._stream.write(data)
            self._stream.write(_pad4(len(data)))

    def _ensure_parents(self, rel_path: str) -> None:
        parts = rel_path.split("/")[:-1]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            if cur not in self._seen_dirs:
                self._seen_dirs.add(cur)
                self._write_entry(cur, stat.S_IFDIR | 0o755, b"", nlink=2)

    def add_dir(self, rel_path: str, mode: int = 0o755, mtime: int = 0) -> None:
        norm = _normalize_cpio_path(rel_path)
        if norm in self._seen_dirs:
            return
        self._ensure_parents(norm)
        self._seen_dirs.add(norm)
        self._write_entry(norm, stat.S_IFDIR | (mode & 0o7777), b"", nlink=2, mtime=mtime)

    def add_file(self, rel_path: str, data: bytes, mode: int = 0o644, mtime: int = 0) -> None:
        norm = _normalize_cpio_path(rel_path)
        self._ensure_parents(norm)
        self._write_entry(norm, stat.S_IFREG | (mode & 0o7777), data, nlink=1, mtime=mtime)

    def add_symlink(self, rel_path: str, target: str, mtime: int = 0) -> None:
        norm = _normalize_cpio_path(rel_path)
        self._ensure_parents(norm)
        self._write_entry(norm, stat.S_IFLNK | 0o777, target.encode("utf-8"), nlink=1, mtime=mtime)

    def add_tree(self, root_dir: Path) -> None:
        if not root_dir.is_dir():
            raise FileNotFoundError(f"Overlay directory not found: {root_dir}")
        for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            cur_dir = Path(dirpath)
            rel_dir = cur_dir.relative_to(root_dir)
            if rel_dir != Path("."):
                st = cur_dir.lstat()
                self.add_dir(rel_dir.as_posix(), mode=stat.S_IMODE(st.st_mode), mtime=int(st.st_mtime))
            for fname in filenames:
                fpath = cur_dir / fname
                rel_file = fpath.relative_to(root_dir).as_posix()
                st = fpath.lstat()
                if stat.S_ISLNK(st.st_mode):
                    self.add_symlink(rel_file, os.readlink(fpath), mtime=int(st.st_mtime))
                elif stat.S_ISREG(st.st_mode):
                    self.add_file(
                        rel_file,
                        fpath.read_bytes(),
                        mode=stat.S_IMODE(st.st_mode),
                        mtime=int(st.st_mtime),
                    )

    def finish(self) -> None:
        if not self._finished:
            self._write_entry(_CPIO_TRAILER, 0, b"", nlink=1, mtime=0)
            self._finished = True


def read_concatenated_cpio_gz(path: Path) -> list[tuple[str, int, bytes]]:
    """Parse one or more concatenated gzip-compressed SVR4 newc cpio streams."""
    raw = gzip.decompress(path.read_bytes())
    entries: list[tuple[str, int, bytes]] = []
    pos = 0
    total = len(raw)

    while pos < total:
        # Skip NUL padding between concatenated cpio streams (matching Linux init/initramfs.c)
        while pos < total and raw[pos] == 0:
            pos += 1
        if pos >= total:
            break
        if pos + 110 > total or raw[pos : pos + 6] != _CPIO_NEWC_MAGIC:
            raise ValueError(f"Invalid cpio newc header at offset {pos} in {path}")

        hdr = raw[pos : pos + 110].decode("ascii")
        mode = int(hdr[14:22], 16)
        filesize = int(hdr[54:62], 16)
        namesize = int(hdr[94:102], 16)
        pos += 110

        name_raw = raw[pos : pos + namesize]
        name = name_raw.rstrip(b"\x00").decode("utf-8")
        pos += namesize
        pos += (4 - ((110 + namesize) % 4)) % 4

        data = raw[pos : pos + filesize]
        pos += filesize
        pos += (4 - (filesize % 4)) % 4

        if name == _CPIO_TRAILER:
            continue
        entries.append((name, mode, data))

    return entries


def ensure_ssh_keypair(
    privkey: Path | None,
    pubkey: Path | None,
    *,
    managed_dir: Path = SECURE_SSH_DIR,
) -> Path | None:
    """Return the SSH public key path, auto-generating Ed25519 keys when inside managed_dir."""
    if pubkey is None:
        return None

    managed_res = managed_dir.resolve(strict=False)
    pubkey_res = pubkey.resolve(strict=False)

    if pubkey_res.is_relative_to(managed_res):
        target_priv = privkey if privkey is not None else pubkey.with_suffix("")
        priv_res = target_priv.resolve(strict=False)
        if not priv_res.is_relative_to(managed_res):
            raise ValueError(f"Managed SSH private key must reside inside {managed_dir}: {target_priv}")

        if pubkey.is_file() and target_priv.is_file():
            return pubkey

        target_priv.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target_priv.parent, 0o700)
        target_priv.unlink(missing_ok=True)
        pubkey.unlink(missing_ok=True)
        generated_pub = target_priv.with_name(f"{target_priv.name}.pub")
        generated_pub.unlink(missing_ok=True)

        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "openwrt-bench", "-f", str(target_priv)],
            check=True,
        )
        os.chmod(target_priv, 0o600)
        if generated_pub != pubkey:
            generated_pub.replace(pubkey)
        os.chmod(pubkey, 0o644)
        return pubkey

    if not pubkey.is_file():
        raise FileNotFoundError(f"Configured SSH public key not found: {pubkey}")
    return pubkey


def build_overlay_cpio_gz(
    cfg: BenchConfig,
    dest: Path,
    *,
    managed_ssh_dir: Path = SECURE_SSH_DIR,
) -> Path:
    """Build overlay.cpio.gz atomically from extra_dirs, SSH key, ctrl env, and extra_kmods."""
    for extra_dir in cfg.overlay.extra_dirs:
        if not extra_dir.is_dir():
            raise FileNotFoundError(f"Overlay directory not found: {extra_dir}")
    for kmod in cfg.overlay.extra_kmods:
        if not kmod.is_file():
            raise FileNotFoundError(f"Extra kernel module not found: {kmod}")

    pubkey_path = ensure_ssh_keypair(
        cfg.overlay.ssh_privkey,
        cfg.overlay.ssh_pubkey,
        managed_dir=managed_ssh_dir,
    )

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)

    try:
        with gzip.open(tmp_path, "wb", compresslevel=6) as gz:
            writer = CpioNewcWriter(gz)
            for extra_dir in cfg.overlay.extra_dirs:
                writer.add_tree(extra_dir)

            ctrl_env = (
                f"CONTROL_LAN={'1' if cfg.router.control_lan else '0'}\n"
                f"CTRL_IP={cfg.router.ctrl_ip}\n"
                f"CTRL_NETMASK={cfg.router.ctrl_netmask}\n"
            ).encode("utf-8")
            writer.add_file("etc/bench-ctrl.env", ctrl_env, mode=0o644)

            if pubkey_path is not None:
                writer.add_file(
                    "etc/dropbear/authorized_keys",
                    pubkey_path.read_bytes(),
                    mode=0o600,
                )

            for kmod in cfg.overlay.extra_kmods:
                writer.add_file(
                    f"lib/modules/bench-extra/{kmod.name}",
                    kmod.read_bytes(),
                    mode=0o644,
                )

            writer.finish()
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return dest


def assemble_initramfs(
    base_cpio_gz: Path,
    overlay_cpio_gz: Path,
    dest: Path,
    *,
    compress: bool = True,
) -> Path:
    """Concatenate base-rootfs.cpio.gz and overlay.cpio.gz atomically for Linux initramfs boot.

    When compress=False, decompresses both gzip members and writes a 4-byte-aligned raw SVR4
    newc cpio stream so kernels compiled without CONFIG_RD_GZIP (e.g. OpenWrt armsr/armv8)
    unpack both base and overlay natively.
    """
    if not base_cpio_gz.is_file():
        raise FileNotFoundError(f"Base initramfs archive not found: {base_cpio_gz}")
    if not overlay_cpio_gz.is_file():
        raise FileNotFoundError(f"Overlay archive not found: {overlay_cpio_gz}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)

    try:
        with tmp_path.open("wb") as out:
            if compress:
                for src in (base_cpio_gz, overlay_cpio_gz):
                    with src.open("rb") as inp:
                        shutil.copyfileobj(inp, out, length=1024 * 1024)
            else:
                for src in (base_cpio_gz, overlay_cpio_gz):
                    raw = gzip.decompress(src.read_bytes())
                    out.write(raw)
                    out.write(_pad4(len(raw)))
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return dest
