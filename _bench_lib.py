"""Shared helpers and constants for openwrt-bench CLI tools."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

BENCH_ROOT = Path(__file__).resolve().parent
TARGETS_FILE = BENCH_ROOT / "targets.toml"
ENV_DIR = BENCH_ROOT / "env"
CMAKE_DIR = BENCH_ROOT / "cmake"
SDK_BASE_DIR = BENCH_ROOT / "sdk"
ROOTFS_BASE_DIR = BENCH_ROOT / "rootfs"
KERNEL_BASE_DIR = BENCH_ROOT / "kernels"
SRC_BASE_DIR = BENCH_ROOT / "src"
CACHE_DIR = BENCH_ROOT / ".cache"

REQUIRED_APT_PACKAGES = [
    "build-essential",
    "clang",
    "libclang-dev",
    "cmake",
    "ninja-build",
    "pkg-config",
    "curl",
    "xz-utils",
    "zstd",
    "file",
    "git",
    "python3",
    "unzip",
    "gawk",
    "bc",
    "bison",
    "flex",
    "ccache",
    "libelf-dev",
    "libncurses-dev",
    "zlib1g-dev",
    "libssl-dev",
    "qemu-user-static",
    "qemu-system-arm",
    "qemu-system-x86",
    "qemu-kvm",
]

REQUIRED_BINARIES = [
    "rustup",
    "cargo",
    "rustc",
    "vng",
    "qemu-aarch64-static",
    "qemu-system-aarch64",
    "qemu-system-x86_64",
    "cmake",
    "ninja",
    "ccache",
]

DEFAULT_KERNEL_FRAGMENT = """# Virtme-ng boot requirements (built-in, no initramfs/modprobe required)
CONFIG_VIRTIO=y
CONFIG_VIRTIO_PCI=y
CONFIG_VIRTIO_MMIO=y
CONFIG_VIRTIO_FS=y
CONFIG_NET_9P=y
CONFIG_NET_9P_VIRTIO=y
CONFIG_9P_FS=y
CONFIG_OVERLAY_FS=y
CONFIG_TMPFS=y
CONFIG_DEVTMPFS=y
CONFIG_DEVTMPFS_MOUNT=y

# Networking, Netfilter, NFQUEUE, Conntrack, and HTB QoS (matching OpenWrt)
CONFIG_NETFILTER=y
CONFIG_NETFILTER_ADVANCED=y
CONFIG_NF_CONNTRACK=y
CONFIG_NF_CONNTRACK_MARK=y
CONFIG_NF_CONNTRACK_EVENTS=y
CONFIG_NF_TABLES=y
CONFIG_NF_TABLES_INET=y
CONFIG_NF_TABLES_IPV4=y
CONFIG_NF_TABLES_IPV6=y
CONFIG_NFT_CT=y
CONFIG_NFT_FIB=y
CONFIG_NFT_FIB_INET=y
CONFIG_NFT_FIB_IPV4=y
CONFIG_NFT_FIB_IPV6=y
CONFIG_NFT_NAT=y
CONFIG_NFT_MASQ=y
CONFIG_NFT_REJECT=y
CONFIG_NFT_QUEUE=y
CONFIG_NFT_SET_HASH=y
CONFIG_NFT_SET_RBTREE=y
CONFIG_NFT_SET_PIPAPO=y
CONFIG_NETFILTER_NETLINK_QUEUE=y
CONFIG_NETFILTER_XT_TARGET_NFQUEUE=y

# Traffic Control & HTB
CONFIG_NET_SCHED=y
CONFIG_NET_SCH_HTB=y
CONFIG_NET_SCH_FQ_CODEL=y
CONFIG_NET_SCH_INGRESS=y
CONFIG_NET_CLS_FW=y
CONFIG_NET_CLS_U32=y
CONFIG_NET_CLS_BPF=y
CONFIG_NET_ACT_CONNMARK=y
CONFIG_NET_ACT_MIRRED=y
CONFIG_IFB=y
CONFIG_VETH=y
CONFIG_BRIDGE=y
"""


def log(msg: str) -> None:
    print(f"==> {msg}")


def fail(msg: str) -> None:
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def load_config() -> dict:
    if not TARGETS_FILE.exists():
        fail(f"Target configuration file not found: {TARGETS_FILE}")
    with TARGETS_FILE.open("rb") as f:
        return tomllib.load(f)


def remove_tree_force(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        subprocess.run(["chmod", "-R", "u+w", str(path)], check=False)
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def parse_env_exports(env_file: Path) -> dict[str, str]:
    exports: dict[str, str] = {}
    if not env_file.is_file():
        return exports
    text = env_file.read_text(encoding="utf-8", errors="ignore")
    for m in re.finditer(r'^export ([A-Z0-9_]+)="([^"]*)"', text, re.MULTILINE):
        exports[m.group(1)] = m.group(2)
    return exports


def is_target_installed(target_name: str) -> bool:
    env_file = ENV_DIR / f"{target_name}.sh"
    if not env_file.is_file():
        return False
    exports = parse_env_exports(env_file)
    sdk_p = Path(exports.get("OPENWRT_SDK", ""))
    rootfs_p = Path(exports.get("OPENWRT_ROOTFS", ""))
    kernel_p = Path(exports.get("OPENWRT_KERNEL", ""))
    return sdk_p.is_dir() and rootfs_p.is_dir() and kernel_p.is_file()


def target_slug(openwrt_target: str) -> str:
    return openwrt_target.replace("/", "-")


def fragment_digest(fragment_path: Path) -> str:
    if not fragment_path.is_file():
        return hashlib.sha256(DEFAULT_KERNEL_FRAGMENT.encode("utf-8")).hexdigest()[:8]
    return hashlib.sha256(fragment_path.read_bytes()).hexdigest()[:8]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_and_verify(
    url: str | list[str],
    dest: Path,
    expected_sha256: str,
    *,
    force: bool = False,
) -> None:
    urls = [url] if isinstance(url, str) else list(url)
    if not urls:
        fail(f"No download URLs provided for {dest.name}.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f"{dest.name}.part")

    if dest.exists():
        if force:
            dest.unlink(missing_ok=True)
        else:
            print(f"Using cached archive: {dest}")
            digest = _sha256_file(dest)
            if digest == expected_sha256:
                part.unlink(missing_ok=True)
                return
            print(
                f"Warning: Cached archive {dest.name} failed SHA256 check (got {digest}); removing.",
                file=sys.stderr,
            )
            dest.unlink(missing_ok=True)

    if force:
        part.unlink(missing_ok=True)

    if part.exists():
        if part.stat().st_size == 0:
            part.unlink(missing_ok=True)
        elif _sha256_file(part) == expected_sha256:
            part.replace(dest)
            print(f"Using cached archive: {dest}")
            return

    candidates = list(urls)
    url_idx = 0
    max_no_progress_attempts = 4
    max_total_attempts = 20
    no_progress_attempts = 0
    total_attempts = 0
    fresh_reset_done = False
    status_info = "unknown error"

    while candidates and total_attempts < max_total_attempts:
        total_attempts += 1
        cur_url = candidates[url_idx % len(candidates)]
        before_size = part.stat().st_size if part.exists() else 0
        resuming = before_size > 0
        cmd = [
            "curl",
            "-fL",
            "--progress-bar",
            "--connect-timeout",
            "30",
            "--speed-limit",
            "1024",
            "--speed-time",
            "15",
        ]
        if resuming:
            log(f"Resuming {dest.name} from {before_size} bytes ({cur_url})...")
            cmd.extend(["-C", "-"])
        else:
            suffix = f" ({cur_url})" if len(urls) > 1 or total_attempts > 1 else ""
            log(f"Downloading {dest.name}{suffix}...")
        cmd.extend(["-w", "%{http_code}", cur_url, "-o", str(part)])

        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
        except KeyboardInterrupt:
            if part.exists() and part.stat().st_size == 0:
                part.unlink(missing_ok=True)
            elif part.exists():
                print(
                    f"\nPartial download kept at {part} ({part.stat().st_size} bytes); re-run to resume.",
                    file=sys.stderr,
                )
            raise

        rc = proc.returncode
        http_code = (proc.stdout or "").strip()
        after_size = part.stat().st_size if part.exists() else 0
        made_progress = after_size > before_size

        if rc == 0:
            if not part.is_file():
                no_progress_attempts += 1
                if len(candidates) > 1:
                    url_idx = (url_idx + 1) % len(candidates)
                if no_progress_attempts < max_no_progress_attempts and total_attempts < max_total_attempts:
                    time.sleep(2 ** (no_progress_attempts - 1))
                    continue
                fail(f"Download of {dest.name} produced no output file.")

            if resuming and http_code == "416":
                if _sha256_file(part) == expected_sha256:
                    part.replace(dest)
                    return
                part.unlink(missing_ok=True)
                if not fresh_reset_done:
                    print(
                        f"Warning: Partial resume for {dest.name} returned HTTP 416 with mismatched checksum; restarting from scratch.",
                        file=sys.stderr,
                    )
                    fresh_reset_done = True
                    continue
                fail(f"Failed to download {dest.name}: HTTP 416 and SHA256 mismatch.")

            digest = _sha256_file(part)
            if digest == expected_sha256:
                part.replace(dest)
                return

            part.unlink(missing_ok=True)
            if resuming and not fresh_reset_done:
                print(
                    f"Warning: Resumed download {dest.name} failed SHA256 check (got {digest}); restarting from scratch.",
                    file=sys.stderr,
                )
                fresh_reset_done = True
                continue
            fail(f"SHA256 mismatch for {dest.name}: expected {expected_sha256}, got {digest}")

        status_info = f"HTTP {http_code}" if http_code and http_code != "000" else f"curl exit {rc}"

        if resuming and (rc in (33, 36) or http_code == "416"):
            part.unlink(missing_ok=True)
            if not fresh_reset_done:
                print(
                    f"Warning: Mirror does not support partial resume for {dest.name}; restarting from scratch.",
                    file=sys.stderr,
                )
                fresh_reset_done = True
                continue
            candidates.pop(url_idx % len(candidates))
            if candidates:
                url_idx %= len(candidates)
                continue
            fail(f"Failed to download {dest.name} ({status_info}).")

        if rc == 23:
            part.unlink(missing_ok=True)
            fail(f"Failed to download {dest.name} ({status_info}).")

        non_retryable_http = rc == 22 and http_code.startswith("4") and http_code not in ("408", "429")
        if non_retryable_http or rc in (1, 3, 26, 27, 60):
            candidates.pop(url_idx % len(candidates))
            if candidates:
                print(
                    f"Mirror {cur_url} failed ({status_info}); trying next mirror...",
                    file=sys.stderr,
                )
                url_idx %= len(candidates)
                continue
            part.unlink(missing_ok=True)
            if http_code and http_code != "000":
                fail(f"Failed to download {dest.name}: HTTP {http_code} from {cur_url}")
            fail(f"Failed to download {dest.name} (curl exit {rc}).")

        if part.exists() and part.stat().st_size == 0:
            part.unlink(missing_ok=True)

        if made_progress:
            no_progress_attempts = 0
        else:
            no_progress_attempts += 1

        if len(candidates) > 1:
            url_idx = (url_idx + 1) % len(candidates)

        if no_progress_attempts < max_no_progress_attempts and total_attempts < max_total_attempts:
            delay = 1 if (made_progress or len(candidates) > 1) else 2 ** (no_progress_attempts - 1)
            print(
                f"Download of {dest.name} stalled/interrupted ({status_info}); retrying in {delay}s...",
                file=sys.stderr,
            )
            time.sleep(delay)
            continue
        break

    if part.exists() and part.stat().st_size > 0:
        print(
            f"Partial download kept at {part} ({part.stat().st_size} bytes); re-run to resume.",
            file=sys.stderr,
        )
    else:
        part.unlink(missing_ok=True)
    fail(f"Failed to download {dest.name} after {total_attempts} attempts ({status_info}).")


def extract_archive(
    archive: Path,
    dest_dir: Path,
    tar_flags: list[str],
    extra_args: list[str] | None = None,
    post_extract: Callable[[Path], None] | None = None,
) -> None:
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = dest_dir.parent / f".{dest_dir.name}.tmp"
    remove_tree_force(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        cmd = ["tar", *tar_flags, "-f", str(archive), "-C", str(tmp_dir)]
        if extra_args:
            cmd.extend(extra_args)
        run(cmd)
        if post_extract is not None:
            post_extract(tmp_dir)
        remove_tree_force(dest_dir)
        tmp_dir.replace(dest_dir)
    except BaseException:
        remove_tree_force(tmp_dir)
        raise


def resolve_openwrt_version(branch_or_ver: str) -> str:
    if not re.fullmatch(r"\d+\.\d+", branch_or_ver):
        return branch_or_ver
    url = "https://downloads.openwrt.org/releases/"
    html = urllib.request.urlopen(url, timeout=30).read().decode("utf-8", errors="ignore")
    matches = re.findall(rf"{re.escape(branch_or_ver)}\.\d+", html)
    if not matches:
        fail(f"Could not resolve latest release for OpenWrt branch '{branch_or_ver}'.")
    resolved = sorted(set(matches), key=lambda s: [int(p) for p in s.split(".")])[-1]
    print(f"Resolved OpenWrt branch '{branch_or_ver}' -> '{resolved}'")
    return resolved


def prepare_kernel_source(
    kernel_ver: str,
    *,
    src_base_dir: Path = SRC_BASE_DIR,
    cache_dir: Path = CACHE_DIR,
) -> Path:
    """Download, verify, and atomically extract upstream Linux kernel sources."""
    src_dir = src_base_dir / f"linux-{kernel_ver}"
    if (src_dir / "Makefile").is_file():
        print(f"Using existing kernel source: {src_dir}")
        return src_dir

    major = kernel_ver.split(".")[0]
    tarball = f"linux-{kernel_ver}.tar.xz"
    cdn_base = f"https://cdn.kernel.org/pub/linux/kernel/v{major}.x"
    sums_text = urllib.request.urlopen(f"{cdn_base}/sha256sums.asc", timeout=30).read().decode("utf-8")
    expected_sha, _ = parse_sha256sums(sums_text, rf"^{re.escape(tarball)}$")

    archive_path = cache_dir / tarball
    kernel_urls = [
        f"{cdn_base}/{tarball}",
        f"https://sources.openwrt.org/{tarball}",
    ]
    fetch_and_verify(kernel_urls, archive_path, expected_sha)

    log(f"Extracting Linux {kernel_ver} source into {src_dir}...")
    extract_archive(archive_path, src_dir, ["-xJ"], ["--strip-components=1"])
    return src_dir


def parse_sha256sums(content: str, pattern: str) -> tuple[str, str]:
    rx = re.compile(pattern)
    available: list[str] = []
    for line in content.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) != 2:
            continue
        sha, fname = parts[0], parts[1].lstrip("*")
        if "rootfs" in fname or "openwrt-sdk" in fname:
            available.append(fname)
        if rx.search(fname):
            return sha, fname
    avail_str = "\n  ".join(available) if available else "<none>"
    fail(f"No entry matching '{pattern}' found in sha256sums.\nAvailable archives:\n  {avail_str}")
    raise AssertionError

