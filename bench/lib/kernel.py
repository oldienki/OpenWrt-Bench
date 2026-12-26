"""Custom Linux kernel resolution, host Kbuild compilation, and SDK toolchain discovery."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from _bench_lib import (
    CACHE_DIR,
    ENV_DIR,
    SDK_BASE_DIR,
    SRC_BASE_DIR,
    TARGETS_FILE,
    log,
    parse_env_exports,
    prepare_kernel_source,
    remove_tree_force,
    target_slug,
)
from bench.lib import BENCH_IMAGES_DIR
from bench.lib.config import BenchConfig
from bench.lib.overlay import read_concatenated_cpio_gz

BENCH_KERNELS_DIR = BENCH_IMAGES_DIR / "kernels"

_ARCH_TO_LINUX: dict[str, tuple[str, str]] = {
    "x86_64": ("x86_64", "bzImage"),
    "aarch64": ("arm64", "Image"),
}
_HOST_TO_LINUX: dict[str, str] = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "arm64",
    "arm64": "arm64",
}
_VER_RE = re.compile(r"^\d+\.\d+(?:\.\d+.*)?$")


@dataclass(frozen=True)
class TargetToolchain:
    target_name: str
    linux_arch: str
    kernel_image_name: str
    cross_prefix: str | None
    toolchain_bin: Path | None
    staging_dir: Path | None


@dataclass(frozen=True)
class ResolvedKernel:
    kernel_image: Path
    kernel_release: str | None
    modules_dir: Path | None
    config_path: Path | None
    source: str


def _version_sort_key(ver: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    return tuple(nums) if nums else (0,)


def detect_rootfs_kernel_version(base_cpio_gz: Path) -> str:
    """Detect the OpenWrt Linux kernel version from lib/modules/<ver>/ inside base-rootfs.cpio.gz."""
    if not base_cpio_gz.is_file():
        raise FileNotFoundError(f"Base initramfs not found: {base_cpio_gz}")

    versions: set[str] = set()
    for name, _mode, _data in read_concatenated_cpio_gz(base_cpio_gz):
        parts = name.split("/")
        if len(parts) >= 3 and parts[0] == "lib" and parts[1] == "modules":
            candidate = parts[2]
            if re.match(r"^\d+\.\d+\.\d+", candidate):
                versions.add(candidate)

    if not versions:
        raise RuntimeError(f"Could not detect kernel version under lib/modules/ in {base_cpio_gz}.")

    return sorted(versions, key=_version_sort_key)[-1]


def detect_modules_dir_release(modules_dir: Path) -> str | None:
    """Detect kernel utsrelease from a modules staging root or lib/modules/<ver> directory."""
    if not modules_dir.is_dir():
        return None

    lib_mods = modules_dir / "lib/modules"
    if lib_mods.is_dir():
        vers = [p.name for p in lib_mods.iterdir() if p.is_dir() and _VER_RE.match(p.name)]
        if vers:
            return sorted(vers, key=_version_sort_key)[-1]

    if _VER_RE.match(modules_dir.name):
        return modules_dir.name

    sub_vers = [p.name for p in modules_dir.iterdir() if p.is_dir() and _VER_RE.match(p.name)]
    if sub_vers:
        return sorted(sub_vers, key=_version_sort_key)[-1]

    return None


def _find_cross_gcc(toolchain_bin: Path) -> str | None:
    if not toolchain_bin.is_dir():
        return None
    cross_gcc = next(
        (p for p in sorted(toolchain_bin.glob("*-openwrt-linux-*-gcc")) if "-gcc-" not in p.name),
        None,
    )
    if cross_gcc is None:
        return None
    return cross_gcc.name.removesuffix("-gcc")


def _locate_sdk_toolchain(
    target_name: str,
    openwrt_target: str,
    staging_arch: str,
    openwrt_version: str,
    *,
    sdk_base_dir: Path,
    env_dir: Path,
) -> tuple[str, Path, Path] | None:
    # 1. Check installed env/<target>.sh first (works offline regardless of branch vs patch version)
    env_script = env_dir / f"{target_name}.sh"
    if env_script.is_file():
        exports = parse_env_exports(env_script)
        tc_raw = exports.get("TOOLCHAIN_DIR")
        st_raw = exports.get("STAGING_DIR")
        if tc_raw and st_raw:
            tc_bin = Path(tc_raw) / "bin"
            st_dir = Path(st_raw)
            prefix = _find_cross_gcc(tc_bin)
            if prefix is not None and st_dir.is_dir():
                return prefix, tc_bin, st_dir

    # 2. Scan local sdk/ offline: exact version -> branch prefix -> any matching slug
    if not sdk_base_dir.is_dir():
        return None

    slug = target_slug(openwrt_target)
    candidates: list[Path] = []
    exact = sdk_base_dir / f"{openwrt_version}-{slug}"
    if exact.is_dir():
        candidates.append(exact)

    branch_matches = sorted(
        (p for p in sdk_base_dir.glob(f"{openwrt_version}.*-{slug}") if p.is_dir() and p != exact),
        key=lambda p: _version_sort_key(p.name.removesuffix(f"-{slug}")),
        reverse=True,
    )
    candidates.extend(branch_matches)

    other_matches = sorted(
        (
            p
            for p in sdk_base_dir.glob(f"*-{slug}")
            if p.is_dir() and p not in candidates
        ),
        key=lambda p: _version_sort_key(p.name.removesuffix(f"-{slug}")),
        reverse=True,
    )
    candidates.extend(other_matches)

    for sdk_dir in candidates:
        st_root = sdk_dir / "staging_dir"
        if not st_root.is_dir():
            continue
        tc_dir = next(st_root.glob(f"toolchain-{staging_arch}_*"), None)
        st_dir = next(st_root.glob(f"target-{staging_arch}_*"), None)
        if tc_dir is None or st_dir is None:
            continue
        tc_bin = tc_dir / "bin"
        prefix = _find_cross_gcc(tc_bin)
        if prefix is not None:
            return prefix, tc_bin, st_dir

    return None


def resolve_target_toolchain(
    cfg: BenchConfig,
    *,
    targets_file: Path = TARGETS_FILE,
    sdk_base_dir: Path = SDK_BASE_DIR,
    env_dir: Path = ENV_DIR,
    host_machine: str | None = None,
) -> TargetToolchain:
    """Resolve Kbuild architecture, kernel image name, and OpenWrt SDK cross-toolchain."""
    expected_linux_arch, default_image_name = _ARCH_TO_LINUX[cfg.router.arch]
    host_linux_arch = _HOST_TO_LINUX.get(host_machine or os.uname().machine, "")
    is_native = expected_linux_arch == host_linux_arch

    target_name = cfg.router.target
    if target_name is None:
        if is_native:
            return TargetToolchain(
                target_name="<native>",
                linux_arch=expected_linux_arch,
                kernel_image_name=default_image_name,
                cross_prefix=None,
                toolchain_bin=None,
                staging_dir=None,
            )
        raise ValueError(
            f"Cross-compiling '{cfg.router.arch}' kernel on '{host_machine or os.uname().machine}' "
            "requires [router].target referencing targets.toml."
        )

    if not targets_file.is_file():
        raise FileNotFoundError(f"targets.toml not found: {targets_file}")
    with targets_file.open("rb") as f:
        targets_cfg = tomllib.load(f)
    targets = targets_cfg.get("targets", {})
    if target_name not in targets:
        avail = ", ".join(sorted(targets.keys()))
        raise ValueError(f"Unknown [router].target '{target_name}' in {targets_file}. Available: {avail}")

    spec = targets[target_name]
    target_linux_arch = spec["linux_arch"]
    if target_linux_arch != expected_linux_arch:
        raise ValueError(
            f"[router].target='{target_name}' has linux_arch='{target_linux_arch}', "
            f"which does not match [router].arch='{cfg.router.arch}' (expected '{expected_linux_arch}')."
        )

    kernel_image_name = spec["kernel_image"]
    located = _locate_sdk_toolchain(
        target_name,
        spec["openwrt_target"],
        spec["staging_arch"],
        cfg.router.openwrt_version,
        sdk_base_dir=sdk_base_dir,
        env_dir=env_dir,
    )
    if located is not None:
        prefix, tc_bin, st_dir = located
        return TargetToolchain(
            target_name=target_name,
            linux_arch=expected_linux_arch,
            kernel_image_name=kernel_image_name,
            cross_prefix=prefix,
            toolchain_bin=tc_bin,
            staging_dir=st_dir,
        )

    if is_native:
        return TargetToolchain(
            target_name=target_name,
            linux_arch=expected_linux_arch,
            kernel_image_name=kernel_image_name,
            cross_prefix=None,
            toolchain_bin=None,
            staging_dir=None,
        )

    raise FileNotFoundError(
        f"OpenWrt SDK toolchain for target '{target_name}' ({expected_linux_arch}) not found in {sdk_base_dir}. "
        f"Run './bench-add {target_name}' first to install the cross-compiler."
    )


def compute_kernel_config_digest(
    fragments: Sequence[Path],
    options: Sequence[str],
    localversion: str,
) -> str:
    """Compute a deterministic 8-hex-char digest over kconfig fragments, options, and localversion."""
    h = hashlib.sha256()
    for frag in fragments:
        if not frag.is_file():
            raise FileNotFoundError(f"Kconfig fragment not found: {frag}")
        h.update(b"FRAG\0")
        h.update(frag.read_bytes())
        h.update(b"\0")
    h.update(b"OPTS\0")
    for opt in options:
        h.update(opt.encode("utf-8"))
        h.update(b"\n")
    h.update(b"LOCALVER\0")
    h.update(localversion.encode("utf-8"))
    return h.hexdigest()[:8]


def _run_checked(cmd: Sequence[str], *, env: dict[str, str], capture: bool = False) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(cmd),
            env=env,
            capture_output=capture,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = ""
        if capture:
            detail = f": {(exc.stderr or exc.stdout or '').strip()}"
        raise RuntimeError(f"Kernel build command failed (exit {exc.returncode}): {' '.join(cmd)}{detail}") from exc


def build_bench_kernel(
    cfg: BenchConfig,
    *,
    base_initramfs: Path | None = None,
    force: bool = False,
    kernels_dir: Path = BENCH_KERNELS_DIR,
    src_base_dir: Path = SRC_BASE_DIR,
    cache_dir: Path = CACHE_DIR,
    targets_file: Path = TARGETS_FILE,
    sdk_base_dir: Path = SDK_BASE_DIR,
    env_dir: Path = ENV_DIR,
    host_machine: str | None = None,
) -> ResolvedKernel:
    """Build (or reuse cached) Linux kernel image and stripped modules for a bench profile."""
    if cfg.kernel.version == "auto":
        if base_initramfs is None:
            raise ValueError("base_initramfs is required when [kernel].version = 'auto'.")
        kernel_ver = detect_rootfs_kernel_version(base_initramfs)
    else:
        kernel_ver = cfg.kernel.version

    toolchain = resolve_target_toolchain(
        cfg,
        targets_file=targets_file,
        sdk_base_dir=sdk_base_dir,
        env_dir=env_dir,
        host_machine=host_machine,
    )
    cfg_sha8 = compute_kernel_config_digest(
        cfg.kernel.kconfig_fragments,
        cfg.kernel.kconfig_options,
        cfg.kernel.localversion,
    )

    out_dir = kernels_dir / f"{kernel_ver}-{toolchain.linux_arch}-{cfg_sha8}"
    build_dir = out_dir / "build"
    out_image = out_dir / "kernel.bin"
    uts_file = out_dir / "utsrelease"
    config_out = out_dir / ".config"
    modules_out = out_dir / "modules"

    if not force and out_image.is_file() and uts_file.is_file():
        utsrelease = uts_file.read_text(encoding="utf-8").strip()
        mod_dir = modules_out if (modules_out / "lib/modules").is_dir() else None
        print(f"Reusing cached custom kernel: {out_image} ({utsrelease})")
        return ResolvedKernel(
            kernel_image=out_image,
            kernel_release=utsrelease,
            modules_dir=mod_dir,
            config_path=config_out if config_out.is_file() else None,
            source="build",
        )

    src_dir = prepare_kernel_source(kernel_ver, src_base_dir=src_base_dir, cache_dir=cache_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    for sys_sbin in ("/usr/sbin", "/sbin"):
        if sys_sbin not in path_parts:
            path_parts.append(sys_sbin)
    if toolchain.toolchain_bin is not None and toolchain.staging_dir is not None:
        path_parts.insert(0, str(toolchain.toolchain_bin))
        env["STAGING_DIR"] = str(toolchain.staging_dir)
    env["PATH"] = ":".join(path_parts)

    host_linux_arch = _HOST_TO_LINUX.get(host_machine or os.uname().machine, "")
    ccache_prefix = "ccache " if shutil.which("ccache") else ""
    make_base = ["make", "-C", str(src_dir), f"O={build_dir}", f"ARCH={toolchain.linux_arch}"]
    if toolchain.linux_arch != host_linux_arch:
        assert toolchain.cross_prefix is not None
        make_base.append(f"CROSS_COMPILE={ccache_prefix}{toolchain.cross_prefix}-")
    else:
        make_base.append(f"CC={ccache_prefix}gcc")

    tmp_image = out_dir / ".kernel.bin.tmp"
    tmp_uts = out_dir / ".utsrelease.tmp"
    tmp_cfg = out_dir / "..config.tmp"
    tmp_mods = out_dir / ".modules.tmp"
    for p in (tmp_image, tmp_uts, tmp_cfg):
        p.unlink(missing_ok=True)
    remove_tree_force(tmp_mods)

    try:
        log(f"Configuring and building custom Linux {kernel_ver} ({toolchain.linux_arch}, cfg={cfg_sha8})...")
        _run_checked([*make_base, "defconfig"], env=env)

        fragments_to_merge: list[Path] = list(cfg.kernel.kconfig_fragments)
        inline_lines: list[str] = []
        if cfg.kernel.localversion:
            inline_lines.append(f'CONFIG_LOCALVERSION="{cfg.kernel.localversion}"')
        inline_lines.extend(cfg.kernel.kconfig_options)
        if inline_lines:
            inline_frag = build_dir / ".bench-inline.fragment"
            inline_frag.write_text("\n".join(inline_lines) + "\n", encoding="utf-8")
            fragments_to_merge.append(inline_frag)

        if fragments_to_merge:
            _run_checked(
                [
                    str(src_dir / "scripts/kconfig/merge_config.sh"),
                    "-m",
                    "-O",
                    str(build_dir),
                    str(build_dir / ".config"),
                    *(str(p) for p in fragments_to_merge),
                ],
                env=env,
            )

        _run_checked([*make_base, "olddefconfig"], env=env)

        uts_proc = _run_checked([*make_base, "-s", "kernelrelease"], env=env, capture=True)
        utsrelease = uts_proc.stdout.strip()
        if not utsrelease:
            raise RuntimeError("Failed to determine kernelrelease from Kbuild.")

        jobs = f"-j{os.cpu_count() or 4}"
        _run_checked([*make_base, jobs, toolchain.kernel_image_name], env=env)

        built_img = next((p for p in (build_dir / "arch").rglob(toolchain.kernel_image_name) if p.is_file()), None)
        if built_img is None and (build_dir / toolchain.kernel_image_name).is_file():
            built_img = build_dir / toolchain.kernel_image_name
        if built_img is None:
            raise RuntimeError(f"Kernel image '{toolchain.kernel_image_name}' was not produced in {build_dir}.")

        dot_config = build_dir / ".config"
        config_text = dot_config.read_text(encoding="utf-8", errors="ignore") if dot_config.is_file() else ""
        has_modules = "\nCONFIG_MODULES=y\n" in f"\n{config_text}\n"

        final_modules_dir: Path | None = None
        if has_modules:
            log(f"Building and staging stripped kernel modules for {utsrelease}...")
            _run_checked([*make_base, jobs, "modules"], env=env)
            tmp_mods.mkdir(parents=True, exist_ok=True)
            _run_checked(
                [
                    *make_base,
                    f"INSTALL_MOD_PATH={tmp_mods}",
                    "INSTALL_MOD_STRIP=1",
                    "modules_install",
                ],
                env=env,
            )
            remove_tree_force(modules_out)
            tmp_mods.replace(modules_out)
            if (modules_out / "lib/modules").is_dir():
                final_modules_dir = modules_out
        else:
            remove_tree_force(modules_out)

        if dot_config.is_file():
            shutil.copy2(dot_config, tmp_cfg)
            tmp_cfg.replace(config_out)
        shutil.copy2(built_img, tmp_image)
        tmp_image.replace(out_image)
        tmp_uts.write_text(utsrelease + "\n", encoding="utf-8")
        tmp_uts.replace(uts_file)

        log(f"Installed custom kernel: {out_image} ({utsrelease})")
        return ResolvedKernel(
            kernel_image=out_image,
            kernel_release=utsrelease,
            modules_dir=final_modules_dir,
            config_path=config_out if config_out.is_file() else None,
            source="build",
        )
    except BaseException:
        for p in (tmp_image, tmp_uts, tmp_cfg):
            p.unlink(missing_ok=True)
        remove_tree_force(tmp_mods)
        raise


def resolve_bench_kernel(
    cfg: BenchConfig,
    *,
    base_initramfs: Path | None,
    release_kernel_image: Path,
    force: bool = False,
    kernels_dir: Path = BENCH_KERNELS_DIR,
    src_base_dir: Path = SRC_BASE_DIR,
    cache_dir: Path = CACHE_DIR,
    targets_file: Path = TARGETS_FILE,
    sdk_base_dir: Path = SDK_BASE_DIR,
    env_dir: Path = ENV_DIR,
    host_machine: str | None = None,
) -> ResolvedKernel:
    """Resolve the kernel image and optional module tree according to cfg.kernel.source."""
    source = cfg.kernel.source
    if source == "release":
        return ResolvedKernel(
            kernel_image=release_kernel_image,
            kernel_release=None,
            modules_dir=None,
            config_path=None,
            source="release",
        )

    if source == "path":
        img = cfg.kernel.image
        if img is None or not img.is_file():
            raise FileNotFoundError(f"Custom kernel image not found: {img}")
        mods = cfg.kernel.modules_dir
        release: str | None = None
        if mods is not None:
            if not mods.is_dir():
                raise FileNotFoundError(f"Custom kernel modules_dir not found: {mods}")
            release = detect_modules_dir_release(mods)
        return ResolvedKernel(
            kernel_image=img,
            kernel_release=release,
            modules_dir=mods,
            config_path=None,
            source="path",
        )

    if source == "build":
        return build_bench_kernel(
            cfg,
            base_initramfs=base_initramfs,
            force=force,
            kernels_dir=kernels_dir,
            src_base_dir=src_base_dir,
            cache_dir=cache_dir,
            targets_file=targets_file,
            sdk_base_dir=sdk_base_dir,
            env_dir=env_dir,
            host_machine=host_machine,
        )

    raise ValueError(f"Unsupported [kernel].source: '{source}'")
