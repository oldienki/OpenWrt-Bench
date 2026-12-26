"""Self-contained TOML configuration loader and validator for bench/config/*.toml."""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from bench.lib import BENCH_CONFIG_DIR, REPO_ROOT

DriverType = Literal["qemu-docker", "physical"]
ArchType = Literal["x86_64", "aarch64"]
BootMode = Literal["tftp", "disk"]
DiskFsType = Literal["squashfs", "ext4"]
KvmMode = Literal["auto", "on", "off"]
TunnelDirection = Literal["local", "remote"]
KernelSource = Literal["release", "build", "path"]

_VALID_DRIVERS = ("qemu-docker", "physical")
_VALID_ARCHES = ("x86_64", "aarch64")
_VALID_BOOT_MODES = ("tftp", "disk")
_VALID_DISK_FSTYPES = ("squashfs", "ext4")
_VALID_KVM_MODES = ("auto", "on", "off")
_VALID_TUNNEL_DIRECTIONS = ("local", "remote")
_VALID_KERNEL_SOURCES = ("release", "build", "path")

DEFAULT_BENCH_KCONFIG_FRAGMENT = REPO_ROOT / "kconfig/openwrt-bench.fragment"
_KCONFIG_OPT_RE = re.compile(
    r'^(?:CONFIG_[A-Z0-9_]+=(?:y|m|n|"[^"\n]*"|[0-9]+|0x[0-9a-fA-F]+)|# CONFIG_[A-Z0-9_]+ is not set)$'
)
_KMOD_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LOCALVERSION_RE = re.compile(r"^[A-Za-z0-9._-]*$")


class ConfigError(ValueError):
    """Raised when a bench configuration file is missing or invalid."""


@dataclass(frozen=True)
class RouterConfig:
    driver: DriverType
    arch: ArchType
    openwrt_version: str
    boot_mode: BootMode
    disk_fstype: DiskFsType
    ram_mb: int
    cpus: int
    kvm: KvmMode
    control_lan: bool
    ctrl_ip: str = "10.99.0.2"
    ctrl_netmask: str = "255.255.255.0"
    target: str | None = None


@dataclass(frozen=True)
class OverlayConfig:
    ssh_pubkey: Path | None
    ssh_privkey: Path | None
    extra_dirs: tuple[Path, ...]
    extra_kmods: tuple[Path, ...]
    autoload_kmods: tuple[str, ...] = ()


@dataclass(frozen=True)
class KernelConfig:
    source: KernelSource = "release"
    version: str = "auto"
    localversion: str = ""
    kconfig_fragments: tuple[Path, ...] = (DEFAULT_BENCH_KCONFIG_FRAGMENT,)
    kconfig_options: tuple[str, ...] = ()
    image: Path | None = None
    modules_dir: Path | None = None


@dataclass(frozen=True)
class TopologyConfig:
    wan_internet: bool
    wan_netem: str
    lan_hosts: tuple[str, ...]
    wan_hosts: tuple[str, ...]
    subnet_index: int = 0


@dataclass(frozen=True)
class TunnelConfig:
    name: str
    direction: TunnelDirection
    local_port: int
    remote_port: int


@dataclass(frozen=True)
class BenchConfig:
    name: str
    source_path: Path
    router: RouterConfig
    overlay: OverlayConfig
    topology: TopologyConfig
    tunnels: tuple[TunnelConfig, ...]
    kernel: KernelConfig = field(default_factory=KernelConfig)


def resolve_config_path(
    selector: str | None = None,
    *,
    config_dir: Path = BENCH_CONFIG_DIR,
) -> Path:
    """Resolve a profile name, explicit path, or default.toml symlink."""
    if selector is None:
        candidate = config_dir / "default.toml"
    elif "/" in selector or selector.endswith(".toml"):
        candidate = Path(selector).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve()
    else:
        candidate = config_dir / f"{selector}.toml"

    if not candidate.is_file():
        raise ConfigError(f"Bench configuration file not found: {candidate}")
    return candidate


def _require_table(data: dict[str, Any], key: str) -> dict[str, Any]:
    val = data.get(key)
    if not isinstance(val, dict):
        raise ConfigError(f"Missing or invalid table [{key}].")
    return val


def _require_str(tbl: dict[str, Any], key: str, section: str, *, allow_empty: bool = False) -> str:
    val = tbl.get(key)
    if not isinstance(val, str):
        raise ConfigError(f"[{section}].{key} must be a string.")
    if not allow_empty and not val.strip():
        raise ConfigError(f"[{section}].{key} must not be empty.")
    return val


def _require_enum(tbl: dict[str, Any], key: str, section: str, allowed: tuple[str, ...]) -> Any:
    val = _require_str(tbl, key, section)
    if val not in allowed:
        raise ConfigError(f"[{section}].{key}='{val}' must be one of: {', '.join(allowed)}.")
    return val


def _require_bool(tbl: dict[str, Any], key: str, section: str) -> bool:
    val = tbl.get(key)
    if not isinstance(val, bool):
        raise ConfigError(f"[{section}].{key} must be a boolean.")
    return val


def _require_int(tbl: dict[str, Any], key: str, section: str, *, min_val: int = 1, max_val: int | None = None) -> int:
    val = tbl.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"[{section}].{key} must be an integer.")
    if val < min_val or (max_val is not None and val > max_val):
        bound = f"{min_val}..{max_val}" if max_val is not None else f">= {min_val}"
        raise ConfigError(f"[{section}].{key}={val} out of range ({bound}).")
    return val


def _require_ipv4(val: str, field: str) -> str:
    try:
        ipaddress.IPv4Address(val)
    except ValueError as exc:
        raise ConfigError(f"{field}='{val}' is not a valid IPv4 address.") from exc
    return val


def _resolve_repo_path(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (REPO_ROOT / p).resolve()
    return p


def _optional_path(tbl: dict[str, Any], key: str, section: str) -> Path | None:
    raw = tbl.get(key, "")
    if not isinstance(raw, str):
        raise ConfigError(f"[{section}].{key} must be a string.")
    if not raw.strip():
        return None
    return _resolve_repo_path(raw)


def _path_list(tbl: dict[str, Any], key: str, section: str) -> tuple[Path, ...]:
    raw = tbl.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ConfigError(f"[{section}].{key} must be a list of non-empty path strings.")
    return tuple(_resolve_repo_path(x) for x in raw)


def _str_list(tbl: dict[str, Any], key: str, section: str) -> tuple[str, ...]:
    raw = tbl.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ConfigError(f"[{section}].{key} must be a list of non-empty strings.")
    if len(set(raw)) != len(raw):
        raise ConfigError(f"[{section}].{key} must not contain duplicate names.")
    return tuple(raw)


def load_bench_config(
    selector: str | None = None,
    *,
    config_dir: Path = BENCH_CONFIG_DIR,
) -> BenchConfig:
    """Load and validate a self-contained bench TOML configuration."""
    path = resolve_config_path(selector, config_dir=config_dir)
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Failed to parse TOML file {path}: {exc}") from exc

    bench_tbl = _require_table(data, "bench")
    router_tbl = _require_table(data, "router")
    overlay_tbl = _require_table(data, "overlay")
    topology_tbl = _require_table(data, "topology")

    name = _require_str(bench_tbl, "name", "bench")

    ctrl_ip_raw = router_tbl.get("ctrl_ip", "10.99.0.2")
    ctrl_mask_raw = router_tbl.get("ctrl_netmask", "255.255.255.0")
    if not isinstance(ctrl_ip_raw, str) or not isinstance(ctrl_mask_raw, str):
        raise ConfigError("[router].ctrl_ip and [router].ctrl_netmask must be strings.")

    target_raw = router_tbl.get("target", "")
    if not isinstance(target_raw, str):
        raise ConfigError("[router].target must be a string.")
    target_name = target_raw.strip() or None

    router = RouterConfig(
        driver=_require_enum(router_tbl, "driver", "router", _VALID_DRIVERS),
        arch=_require_enum(router_tbl, "arch", "router", _VALID_ARCHES),
        openwrt_version=_require_str(router_tbl, "openwrt_version", "router"),
        boot_mode=_require_enum(router_tbl, "boot_mode", "router", _VALID_BOOT_MODES),
        disk_fstype=_require_enum(router_tbl, "disk_fstype", "router", _VALID_DISK_FSTYPES),
        ram_mb=_require_int(router_tbl, "ram_mb", "router", min_val=64),
        cpus=_require_int(router_tbl, "cpus", "router", min_val=1),
        kvm=_require_enum(router_tbl, "kvm", "router", _VALID_KVM_MODES),
        control_lan=_require_bool(router_tbl, "control_lan", "router"),
        ctrl_ip=_require_ipv4(ctrl_ip_raw, "[router].ctrl_ip"),
        ctrl_netmask=_require_ipv4(ctrl_mask_raw, "[router].ctrl_netmask"),
        target=target_name,
    )

    autoload_kmods = _str_list(overlay_tbl, "autoload_kmods", "overlay")
    for mod_name in autoload_kmods:
        if not _KMOD_NAME_RE.match(mod_name):
            raise ConfigError(f"[overlay].autoload_kmods entry '{mod_name}' contains invalid characters.")

    overlay = OverlayConfig(
        ssh_pubkey=_optional_path(overlay_tbl, "ssh_pubkey", "overlay"),
        ssh_privkey=_optional_path(overlay_tbl, "ssh_privkey", "overlay"),
        extra_dirs=_path_list(overlay_tbl, "extra_dirs", "overlay"),
        extra_kmods=_path_list(overlay_tbl, "extra_kmods", "overlay"),
        autoload_kmods=autoload_kmods,
    )

    raw_kernel = data.get("kernel")
    if raw_kernel is None:
        kernel = KernelConfig()
    else:
        if not isinstance(raw_kernel, dict):
            raise ConfigError("Invalid table [kernel].")
        k_source: KernelSource = _require_enum(
            {"source": raw_kernel.get("source", "release")},
            "source",
            "kernel",
            _VALID_KERNEL_SOURCES,
        )
        k_version = _require_str({"version": raw_kernel.get("version", "auto")}, "version", "kernel")
        k_localver = _require_str(
            {"localversion": raw_kernel.get("localversion", "")},
            "localversion",
            "kernel",
            allow_empty=True,
        )
        if not _LOCALVERSION_RE.match(k_localver):
            raise ConfigError(f"[kernel].localversion='{k_localver}' contains invalid characters.")
        if "kconfig_fragments" in raw_kernel:
            k_fragments = _path_list(raw_kernel, "kconfig_fragments", "kernel")
        else:
            k_fragments = (DEFAULT_BENCH_KCONFIG_FRAGMENT,)
        k_options = _str_list(raw_kernel, "kconfig_options", "kernel")
        for opt in k_options:
            if not _KCONFIG_OPT_RE.match(opt):
                raise ConfigError(f"[kernel].kconfig_options entry '{opt}' is not a valid Kconfig assignment.")
        k_image = _optional_path(raw_kernel, "image", "kernel")
        k_modules_dir = _optional_path(raw_kernel, "modules_dir", "kernel")
        if k_source == "path" and k_image is None:
            raise ConfigError("[kernel].image is required when [kernel].source = 'path'.")
        kernel = KernelConfig(
            source=k_source,
            version=k_version,
            localversion=k_localver,
            kconfig_fragments=k_fragments,
            kconfig_options=k_options,
            image=k_image,
            modules_dir=k_modules_dir,
        )

    subnet_index = _require_int(
        {"subnet_index": topology_tbl.get("subnet_index", 0)},
        "subnet_index",
        "topology",
        min_val=0,
        max_val=20,
    )

    topology = TopologyConfig(
        wan_internet=_require_bool(topology_tbl, "wan_internet", "topology"),
        wan_netem=_require_str(topology_tbl, "wan_netem", "topology", allow_empty=True),
        lan_hosts=_str_list(topology_tbl, "lan_hosts", "topology"),
        wan_hosts=_str_list(topology_tbl, "wan_hosts", "topology"),
        subnet_index=subnet_index,
    )

    raw_tunnels = data.get("tunnels", [])
    if not isinstance(raw_tunnels, list):
        raise ConfigError("[[tunnels]] must be a list of tables.")

    tunnels: list[TunnelConfig] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_tunnels):
        if not isinstance(entry, dict):
            raise ConfigError(f"tunnels[{idx}] must be a table.")
        section = f"tunnels[{idx}]"
        t_name = _require_str(entry, "name", section)
        if t_name in seen_names:
            raise ConfigError(f"Duplicate tunnel name '{t_name}'.")
        seen_names.add(t_name)
        tunnels.append(
            TunnelConfig(
                name=t_name,
                direction=_require_enum(entry, "direction", section, _VALID_TUNNEL_DIRECTIONS),
                local_port=_require_int(entry, "local_port", section, min_val=1, max_val=65535),
                remote_port=_require_int(entry, "remote_port", section, min_val=1, max_val=65535),
            )
        )

    return BenchConfig(
        name=name,
        source_path=path,
        router=router,
        overlay=overlay,
        topology=topology,
        tunnels=tuple(tunnels),
        kernel=kernel,
    )
