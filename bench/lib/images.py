"""OpenWrt release image provisioning and x86_64 rootfs tar->cpio conversion."""

from __future__ import annotations

import gzip
import shutil
import tarfile
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path

from bench.lib import BENCH_IMAGES_CACHE_DIR, BENCH_IMAGES_DIR
from bench.lib.config import BenchConfig
from bench.lib.overlay import CpioNewcWriter

from _bench_lib import fetch_and_verify, log, parse_sha256sums, resolve_openwrt_version

OPENWRT_INITRAMFS_INIT = """#!/bin/sh
# Copyright (C) 2006 OpenWrt.org
export INITRAMFS=1

# switch to tmpfs to allow run daemons in jail on initramfs boot
DIRS=$(echo *)
NEW_ROOT=/new_root

mkdir -p $NEW_ROOT
mount -t tmpfs tmpfs $NEW_ROOT

cp -pr $DIRS $NEW_ROOT

exec switch_root $NEW_ROOT /sbin/init
""".encode("utf-8")


@dataclass(frozen=True)
class ArchArtifactSpec:
    openwrt_target: str
    kernel_regex: str
    rootfs_cpio_regex: str | None
    rootfs_tar_regex: str | None
    disk_regex_by_fstype: dict[str, str]


@dataclass(frozen=True)
class BenchArtifacts:
    version: str
    arch: str
    disk_fstype: str
    disk_image: Path
    kernel_image: Path
    base_initramfs: Path
    modules_dir: Path | None = None
    kernel_release: str | None = None


ARCH_SPECS: dict[str, ArchArtifactSpec] = {
    "x86_64": ArchArtifactSpec(
        openwrt_target="x86/64",
        kernel_regex=r"openwrt-.*-x86-64-generic-kernel\.bin$",
        rootfs_cpio_regex=None,
        rootfs_tar_regex=r"openwrt-.*-x86-64-rootfs\.tar\.gz$",
        disk_regex_by_fstype={
            "squashfs": r"openwrt-.*-x86-64-generic-squashfs-combined-efi\.img\.gz$",
            "ext4": r"openwrt-.*-x86-64-generic-ext4-combined-efi\.img\.gz$",
        },
    ),
    "aarch64": ArchArtifactSpec(
        openwrt_target="armsr/armv8",
        kernel_regex=r"openwrt-.*-armsr-armv8-generic-kernel\.bin$",
        rootfs_cpio_regex=r"openwrt-.*-armsr-armv8-rootfs\.cpio\.gz$",
        rootfs_tar_regex=None,
        disk_regex_by_fstype={
            "squashfs": r"openwrt-.*-armsr-armv8-generic-squashfs-combined-efi\.img\.gz$",
            "ext4": r"openwrt-.*-armsr-armv8-generic-ext4-combined-efi\.img\.gz$",
        },
    ),
}


def _normalize_tar_path(name: str) -> str | None:
    cleaned = name.strip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or cleaned == ".":
        return None
    return cleaned


def _copy_atomic(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)
    try:
        shutil.copy2(src, tmp_path)
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


def _gunzip_atomic(src_gz: Path, dest: Path) -> Path:
    """Decompress a single gzip stream atomically, ignoring OpenWrt trailing fwtool metadata."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)
    try:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        with src_gz.open("rb") as inp, tmp_path.open("wb") as out:
            while True:
                chunk = inp.read(1024 * 1024)
                if not chunk:
                    break
                data = decomp.decompress(chunk)
                if data:
                    out.write(data)
                if decomp.eof:
                    break
            tail = decomp.flush()
            if tail:
                out.write(tail)
            if not decomp.eof:
                raise gzip.BadGzipFile(f"Truncated or invalid gzip stream: {src_gz}")
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


def convert_rootfs_tar_to_cpio_gz(tar_gz: Path, dest: Path) -> Path:
    """Convert an OpenWrt rootfs.tar.gz into a Linux newc cpio.gz with /init ensured."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)

    try:
        with tarfile.open(tar_gz, "r:gz") as tf:
            members = tf.getmembers()
            file_payloads: dict[str, tuple[bytes, int, int]] = {}
            for member in members:
                rel = _normalize_tar_path(member.name)
                if rel is None or rel == "dev" or rel.startswith("dev/"):
                    continue
                if member.isreg():
                    extracted = tf.extractfile(member)
                    data = extracted.read() if extracted is not None else b""
                    file_payloads[rel] = (data, member.mode & 0o7777, int(member.mtime))

            has_init = False
            with gzip.open(tmp_path, "wb", compresslevel=6) as gz:
                writer = CpioNewcWriter(gz)
                for member in members:
                    rel = _normalize_tar_path(member.name)
                    if rel is None or rel.startswith("dev/"):
                        continue
                    if rel == "dev":
                        continue
                    if rel == "init":
                        has_init = True

                    if member.isdir():
                        writer.add_dir(rel, mode=member.mode & 0o7777, mtime=int(member.mtime))
                    elif member.isreg():
                        data, mode, mtime = file_payloads[rel]
                        writer.add_file(rel, data, mode=mode, mtime=mtime)
                    elif member.issym():
                        writer.add_symlink(rel, member.linkname, mtime=int(member.mtime))
                    elif member.islnk():
                        target_rel = _normalize_tar_path(member.linkname)
                        if target_rel is not None and target_rel in file_payloads:
                            data, mode, mtime = file_payloads[target_rel]
                            writer.add_file(rel, data, mode=mode, mtime=mtime)

                for required_dir in ("dev", "proc", "sys", "tmp", "work"):
                    writer.add_dir(required_dir, mode=0o755)

                if not has_init:
                    writer.add_file("init", OPENWRT_INITRAMFS_INIT, mode=0o755)

                writer.finish()

        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return dest


def ensure_bench_artifacts(
    cfg: BenchConfig,
    *,
    force: bool = False,
    force_kernel: bool = False,
    images_dir: Path = BENCH_IMAGES_DIR,
    cache_dir: Path = BENCH_IMAGES_CACHE_DIR,
    kernels_dir: Path | None = None,
) -> BenchArtifacts:
    """Download, verify, and unpack base disk, kernel (or custom kernel), and base initramfs."""
    from bench.lib.kernel import BENCH_KERNELS_DIR, resolve_bench_kernel

    arch = cfg.router.arch
    fstype = cfg.router.disk_fstype
    spec = ARCH_SPECS[arch]

    version = resolve_openwrt_version(cfg.router.openwrt_version)
    out_dir = images_dir / f"{version}-{arch}"
    disk_image = out_dir / f"disk-{fstype}.img"
    release_kernel_image = out_dir / "kernel.bin"
    base_initramfs = out_dir / "base-rootfs.cpio.gz"

    use_release_kernel = cfg.kernel.source == "release"
    need_disk = force or not disk_image.is_file()
    need_kernel = use_release_kernel and (force or not release_kernel_image.is_file())
    need_initramfs = force or not base_initramfs.is_file()

    if need_disk or need_kernel or need_initramfs:
        target_url = f"https://downloads.openwrt.org/releases/{version}/targets/{spec.openwrt_target}"
        log(f"Fetching OpenWrt bench release metadata from {target_url}...")
        sums_text = urllib.request.urlopen(f"{target_url}/sha256sums", timeout=30).read().decode("utf-8")

        if need_disk:
            disk_sha, disk_fname = parse_sha256sums(sums_text, spec.disk_regex_by_fstype[fstype])
            disk_archive = cache_dir / disk_fname
            fetch_and_verify(f"{target_url}/{disk_fname}", disk_archive, disk_sha, force=force)
            log(f"Unpacking base disk image into {disk_image}...")
            _gunzip_atomic(disk_archive, disk_image)

        if need_kernel:
            kernel_sha, kernel_fname = parse_sha256sums(sums_text, spec.kernel_regex)
            kernel_archive = cache_dir / kernel_fname
            fetch_and_verify(f"{target_url}/{kernel_fname}", kernel_archive, kernel_sha, force=force)
            log(f"Installing kernel image into {release_kernel_image}...")
            _copy_atomic(kernel_archive, release_kernel_image)

        if need_initramfs:
            if spec.rootfs_cpio_regex is not None:
                cpio_sha, cpio_fname = parse_sha256sums(sums_text, spec.rootfs_cpio_regex)
                cpio_archive = cache_dir / cpio_fname
                fetch_and_verify(f"{target_url}/{cpio_fname}", cpio_archive, cpio_sha, force=force)
                log(f"Installing base initramfs into {base_initramfs}...")
                _copy_atomic(cpio_archive, base_initramfs)
            elif spec.rootfs_tar_regex is not None:
                tar_sha, tar_fname = parse_sha256sums(sums_text, spec.rootfs_tar_regex)
                tar_archive = cache_dir / tar_fname
                fetch_and_verify(f"{target_url}/{tar_fname}", tar_archive, tar_sha, force=force)
                log(f"Converting rootfs tarball into {base_initramfs}...")
                convert_rootfs_tar_to_cpio_gz(tar_archive, base_initramfs)
            else:
                raise RuntimeError(f"Architecture '{arch}' defines neither rootfs_cpio_regex nor rootfs_tar_regex.")

    resolved = resolve_bench_kernel(
        cfg,
        base_initramfs=base_initramfs,
        release_kernel_image=release_kernel_image,
        force=force_kernel,
        kernels_dir=kernels_dir or BENCH_KERNELS_DIR,
    )

    return BenchArtifacts(
        version=version,
        arch=arch,
        disk_fstype=fstype,
        disk_image=disk_image,
        kernel_image=resolved.kernel_image,
        base_initramfs=base_initramfs,
        modules_dir=resolved.modules_dir,
        kernel_release=resolved.kernel_release,
    )
