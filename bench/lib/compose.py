"""Topology layout and readable YAML docker-compose.yml generator (stdlib only)."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench.lib.config import BenchConfig
from bench.lib.images import BenchArtifacts

ROUTER_QEMU_IMAGE = "openwrt-bench/router-qemu"
WAN_GW_IMAGE = "openwrt-bench/wan-gw"
TEST_HOST_IMAGE = "openwrt-bench/test-host"

_SAFE_YAML_PLAIN_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_YAML_RESERVED = frozenset({"true", "false", "null", "yes", "no", "on", "off", "~"})


@dataclass(frozen=True)
class ComposeLayout:
    project_name: str
    wan_prefix: str
    lan_prefix: str
    ctrl_prefix: str
    wan_subnet: str
    lan_subnet: str
    ctrl_subnet: str
    router_wan_docker_ip: str
    router_lan_docker_ip: str
    router_ctrl_docker_ip: str
    wan_gw_docker_ip: str
    tftp_docker_ip: str
    tftp_container_name: str
    router_container_name: str
    wan_gw_container_name: str
    router_mgmt_ip: str
    router_mgmt_netmask: str
    tftp_server_ip: str
    tftp_server_cidr: str


def _derive_peer_ip(router_ip: str, netmask: str) -> tuple[str, int]:
    iface = ipaddress.IPv4Interface(f"{router_ip}/{netmask}")
    network = iface.network
    for host in network.hosts():
        if host != iface.ip:
            return str(host), network.prefixlen
    raise ValueError(f"Cannot derive TFTP server IP from {router_ip}/{netmask}")


def compute_layout(cfg: BenchConfig) -> ComposeLayout:
    """Compute non-overlapping Docker IPAM subnets and logical bench addresses."""
    second_octet = 30 + cfg.topology.subnet_index
    wan_prefix = f"172.{second_octet}.10."
    lan_prefix = f"172.{second_octet}.20."
    ctrl_prefix = f"172.{second_octet}.99."

    project_name = f"openwrt-bench-{cfg.name}"
    if cfg.router.control_lan:
        tftp_ip, prefixlen = _derive_peer_ip(cfg.router.ctrl_ip, cfg.router.ctrl_netmask)
        router_mgmt_ip = cfg.router.ctrl_ip
        router_mgmt_netmask = cfg.router.ctrl_netmask
        tftp_docker_ip = f"{ctrl_prefix}253"
    else:
        router_mgmt_ip = "192.168.1.1"
        router_mgmt_netmask = "255.255.255.0"
        tftp_ip = "192.168.1.2"
        prefixlen = 24
        tftp_docker_ip = f"{lan_prefix}253"

    return ComposeLayout(
        project_name=project_name,
        wan_prefix=wan_prefix,
        lan_prefix=lan_prefix,
        ctrl_prefix=ctrl_prefix,
        wan_subnet=f"{wan_prefix}0/24",
        lan_subnet=f"{lan_prefix}0/24",
        ctrl_subnet=f"{ctrl_prefix}0/24",
        router_wan_docker_ip=f"{wan_prefix}250",
        router_lan_docker_ip=f"{lan_prefix}250",
        router_ctrl_docker_ip=f"{ctrl_prefix}250",
        wan_gw_docker_ip=f"{wan_prefix}254",
        tftp_docker_ip=tftp_docker_ip,
        tftp_container_name=f"{project_name}-tftp-ctrl",
        router_container_name=f"{project_name}-router",
        wan_gw_container_name=f"{project_name}-wan-gw",
        router_mgmt_ip=router_mgmt_ip,
        router_mgmt_netmask=router_mgmt_netmask,
        tftp_server_ip=tftp_ip,
        tftp_server_cidr=f"{tftp_ip}/{prefixlen}",
    )


def _format_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        if (
            not value
            or value.lower() in _YAML_RESERVED
            or value[0] in "-0123456789"
            or not _SAFE_YAML_PLAIN_RE.match(value)
        ):
            escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            return f'"{escaped}"'
        return value
    raise TypeError(f"Unsupported YAML scalar type: {type(value).__name__}")


def _dump_yaml_lines(value: Any, indent: int = 0) -> list[str]:
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            return [f"{prefix}{{}}"]
        lines: list[str] = []
        for k, v in value.items():
            key_str = _format_yaml_scalar(str(k))
            if isinstance(v, dict) and v:
                lines.append(f"{prefix}{key_str}:")
                lines.extend(_dump_yaml_lines(v, indent + 2))
            elif isinstance(v, list) and v:
                lines.append(f"{prefix}{key_str}:")
                lines.extend(_dump_yaml_lines(v, indent + 2))
            elif isinstance(v, dict):
                lines.append(f"{prefix}{key_str}: {{}}")
            elif isinstance(v, list):
                lines.append(f"{prefix}{key_str}: []")
            else:
                lines.append(f"{prefix}{key_str}: {_format_yaml_scalar(v)}")
        return lines

    if isinstance(value, list):
        if not value:
            return [f"{prefix}[]"]
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                sub = _dump_yaml_lines(item, indent + 2)
                lines.append(f"{prefix}- {sub[0].lstrip()}")
                lines.extend(sub[1:])
            elif isinstance(item, list) and item:
                lines.append(f"{prefix}-")
                lines.extend(_dump_yaml_lines(item, indent + 2))
            else:
                lines.append(f"{prefix}- {_format_yaml_scalar(item)}")
        return lines

    return [f"{prefix}{_format_yaml_scalar(value)}"]


def dump_yaml(data: dict[str, Any]) -> str:
    """Serialize a nested Python dict/list structure into readable YAML."""
    return "\n".join(_dump_yaml_lines(data, 0)) + "\n"


def build_compose_spec(
    cfg: BenchConfig,
    run_dir: Path,
    artifacts: BenchArtifacts,
) -> dict[str, Any]:
    """Build the Docker Compose specification dictionary for a bench profile."""
    layout = compute_layout(cfg)
    run_abs = run_dir.resolve()
    sock_dir = run_abs / "sock"
    tftp_dir = run_abs / "tftp"
    qcow2_path = run_abs / "disk.qcow2"
    base_disk_abs = artifacts.disk_image.resolve()

    networks: dict[str, Any] = {
        "net-uplink": {
            "driver": "bridge",
        },
        "net-wan": {
            "driver": "bridge",
            "internal": True,
            "ipam": {
                "config": [{"subnet": layout.wan_subnet}],
            },
        },
        "net-lan": {
            "driver": "bridge",
            "internal": True,
            "ipam": {
                "config": [{"subnet": layout.lan_subnet}],
            },
        },
    }
    if cfg.router.control_lan:
        networks["net-ctrl"] = {
            "driver": "bridge",
            "internal": True,
            "ipam": {
                "config": [{"subnet": layout.ctrl_subnet}],
            },
        }

    router_env: dict[str, str] = {
        "BENCH_ARCH": cfg.router.arch,
        "BENCH_RAM_MB": str(cfg.router.ram_mb),
        "BENCH_CPUS": str(cfg.router.cpus),
        "BENCH_USE_KVM": cfg.router.kvm,
        "BENCH_SUBNET_INDEX": str(cfg.topology.subnet_index),
        "BENCH_SOCK_DIR": "/run/bench/sock",
        "BENCH_DISK_IMAGE": "/images/disk.qcow2",
        "LAN_MATCH_PREFIX": layout.lan_prefix,
        "WAN_MATCH_PREFIX": layout.wan_prefix,
    }
    router_networks: dict[str, Any] = {
        "net-lan": {"ipv4_address": layout.router_lan_docker_ip},
        "net-wan": {"ipv4_address": layout.router_wan_docker_ip},
    }
    if cfg.router.control_lan:
        router_env["CTRL_MATCH_PREFIX"] = layout.ctrl_prefix
        router_networks["net-ctrl"] = {"ipv4_address": layout.router_ctrl_docker_ip}

    router_devices = ["/dev/net/tun:/dev/net/tun"]
    if cfg.router.arch == "x86_64" and cfg.router.kvm != "off" and Path("/dev/kvm").exists():
        router_devices.append("/dev/kvm:/dev/kvm")

    tftp_net_name = "net-ctrl" if cfg.router.control_lan else "net-lan"
    tftp_prefix = layout.ctrl_prefix if cfg.router.control_lan else layout.lan_prefix

    services: dict[str, Any] = {
        "wan-gw": {
            "image": WAN_GW_IMAGE,
            "container_name": layout.wan_gw_container_name,
            "cap_add": ["NET_ADMIN"],
            "sysctls": {
                "net.ipv4.ip_forward": 1,
            },
            "environment": {
                "WAN_MATCH_PREFIX": layout.wan_prefix,
                "WAN_GW_IP": "10.20.0.1/24",
                "WAN_DHCP_RANGE": "10.20.0.100,10.20.0.200,12h",
                "WAN_INTERNET": "1" if cfg.topology.wan_internet else "0",
                "WAN_NETEM": cfg.topology.wan_netem,
            },
            "networks": {
                "net-uplink": {},
                "net-wan": {"ipv4_address": layout.wan_gw_docker_ip},
            },
        },
        "tftp-ctrl": {
            "image": TEST_HOST_IMAGE,
            "container_name": layout.tftp_container_name,
            "cap_add": ["NET_ADMIN"],
            "environment": {
                "HOST_MODE": "tftp-ctrl",
                "HOST_MATCH_PREFIX": tftp_prefix,
                "HOST_STATIC_IP": layout.tftp_server_cidr,
                "TFTP_DIR": "/tftp",
            },
            "volumes": [
                f"{tftp_dir}:/tftp:ro",
            ],
            "networks": {
                tftp_net_name: {"ipv4_address": layout.tftp_docker_ip},
            },
        },
        "router": {
            "image": ROUTER_QEMU_IMAGE,
            "container_name": layout.router_container_name,
            "cap_add": ["NET_ADMIN"],
            "devices": router_devices,
            "depends_on": ["wan-gw", "tftp-ctrl"],
            "environment": router_env,
            "volumes": [
                f"{sock_dir}:/run/bench/sock",
                f"{base_disk_abs}:/images/base.img:ro",
                f"{qcow2_path}:/images/disk.qcow2",
            ],
            "networks": router_networks,
        },
    }

    for host_name in cfg.topology.lan_hosts:
        services[f"lan-{host_name}"] = {
            "image": TEST_HOST_IMAGE,
            "container_name": f"{layout.project_name}-lan-{host_name}",
            "cap_add": ["NET_ADMIN"],
            "environment": {
                "HOST_MODE": "dhcp",
                "HOST_MATCH_PREFIX": layout.lan_prefix,
            },
            "networks": {
                "net-lan": {},
            },
        }

    for host_name in cfg.topology.wan_hosts:
        services[f"wan-{host_name}"] = {
            "image": TEST_HOST_IMAGE,
            "container_name": f"{layout.project_name}-wan-{host_name}",
            "cap_add": ["NET_ADMIN"],
            "environment": {
                "HOST_MODE": "dhcp",
                "HOST_MATCH_PREFIX": layout.wan_prefix,
            },
            "networks": {
                "net-wan": {},
            },
        }

    return {
        "name": layout.project_name,
        "services": services,
        "networks": networks,
    }


def write_compose_file(
    cfg: BenchConfig,
    run_dir: Path,
    artifacts: BenchArtifacts,
) -> Path:
    """Render and atomically write run_dir/docker-compose.yml."""
    run_dir.mkdir(parents=True, exist_ok=True)
    dest = run_dir / "docker-compose.yml"
    tmp_path = run_dir / f".{dest.name}.tmp"
    tmp_path.unlink(missing_ok=True)

    try:
        spec = build_compose_spec(cfg, run_dir, artifacts)
        tmp_path.write_text(dump_yaml(spec), encoding="utf-8")
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return dest
