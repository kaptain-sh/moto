"""Translate synthetic EC2 metadata into KWOK nodes for the Kind lab."""

import math
import re
from decimal import Decimal
from typing import Any

from bootstrap import kubelet_settings

LAB_TAG = "na-mock-lab"
KWOK_ANNOTATION = "kwok.x-k8s.io/node"
RESOURCE_KEYS = ("cpu", "memory", "pods", "ephemeral-storage")


def provider_id(instance: dict[str, Any]) -> str:
    zone = instance["Placement"]["AvailabilityZone"]
    return f"aws:///{zone}/{instance['InstanceId']}"


def is_owned(node: dict[str, Any], lab_name: str) -> bool:
    metadata = node.get("metadata", {})
    identity = node.get("spec", {}).get("providerID", "")
    return (
        metadata.get("labels", {}).get(LAB_TAG) == lab_name
        and metadata.get("annotations", {}).get(KWOK_ANNOTATION) == "fake"
        and re.fullmatch(r"aws:///[a-z0-9-]+/i-[0-9a-f]+", identity) is not None
    )


def has_resources(node: dict[str, Any]) -> bool:
    status = node.get("status", {})
    return all(
        status.get(field, {}).get(resource) not in (None, "", "0", 0)
        for field in ("capacity", "allocatable")
        for resource in RESOURCE_KEYS
    )


def reserved_cpu(cpus: int) -> int:
    remaining = cpus * 1000
    reserved = 0.0
    for size, fraction in ((1000, 0.06), (1000, 0.01), (2000, 0.005)):
        part = min(remaining, size)
        reserved += part * fraction
        remaining -= part
    return int(reserved + remaining * 0.0025)


def cpu_milli(value: Any) -> int:
    text = str(value)
    result = Decimal(text[:-1]) if text.endswith("m") else Decimal(text) * 1000
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid CPU reservation")
    return math.ceil(result)


def memory_mib(value: Any, capacity: int) -> int:
    text = str(value)
    if text.endswith("%"):
        result = Decimal(text[:-1]) * capacity / 100
    else:
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|K|M|G|T)?", text)
        if not match:
            raise ValueError(f"Unsupported memory quantity: {text}")
        units = {
            None: 1,
            "Ki": 1024,
            "Mi": 1024**2,
            "Gi": 1024**3,
            "Ti": 1024**4,
            "K": 1000,
            "M": 1000**2,
            "G": 1000**3,
            "T": 1000**4,
        }
        result = Decimal(match[1]) * units[match[2]] / (1024**2)
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid memory reservation")
    return math.ceil(result)


def resource_map(config, field, defaults):
    values = config.get(field, {})
    if field in getattr(config, "cli_map_overrides", ()):
        return values
    return {**defaults, **values}


def resources(
    info: dict[str, Any], config=None
) -> tuple[dict[str, str], dict[str, str]]:
    """Approximate the documented EKS reservations; disk is a fixed lab fixture."""
    if any(
        info.get(key) for key in ("GpuInfo", "FpgaInfo", "InferenceAcceleratorInfo")
    ):
        raise ValueError("Accelerator resources are not supported by this CPU-only lab")
    config = config or {}
    cpus = info["VCpuInfo"]["DefaultVCpus"]
    physical_memory = info["MemoryInfo"]["SizeInMiB"]
    network = info["NetworkInfo"]
    default_pods = min(
        110,
        network["MaximumNetworkInterfaces"] * (network["Ipv4AddressesPerInterface"] - 1)
        + 2,
    )
    pods = int(config.get("maxPods", default_pods))
    pods_per_core = int(config.get("podsPerCore", 0))
    if pods_per_core > 0:
        pods = min(pods, cpus * pods_per_core)
    memory = physical_memory * 925 // 1000
    # nodeadm generates reservations before the user's maxPods drop-in/flags.
    # Kubelet merges config maps, but command-line map flags replace them.
    kube = resource_map(
        config,
        "kubeReserved",
        {"cpu": f"{reserved_cpu(cpus)}m", "memory": f"{255 + 11 * default_pods}Mi"},
    )
    system = config.get("systemReserved", {})
    eviction = resource_map(config, "evictionHard", {"memory.available": "100Mi"})
    reserved_memory = sum(
        memory_mib(reservation.get("memory", "0"), memory)
        for reservation in (kube, system)
    )
    allocatable_memory = (
        memory
        - reserved_memory
        - memory_mib(eviction.get("memory.available", "0"), memory)
    )
    allocatable_cpu = cpus * 1000 - sum(
        cpu_milli(reservation.get("cpu", "0")) for reservation in (kube, system)
    )
    if cpus <= 0 or pods <= 0 or allocatable_memory <= 0 or allocatable_cpu <= 0:
        raise ValueError("Invalid CPU, ENI, or memory metadata for the simulated node")
    capacity = {
        "cpu": str(cpus),
        "memory": f"{memory}Mi",
        "pods": str(pods),
        "ephemeral-storage": "20Gi",
    }
    allocatable = {
        **capacity,
        "cpu": f"{allocatable_cpu}m",
        "memory": f"{allocatable_memory}Mi",
        "ephemeral-storage": "17Gi",
    }
    return capacity, allocatable


def build_node(
    instance: dict[str, Any],
    info: dict[str, Any],
    region: str,
    lab_name: str,
    bootstrap: dict[str, Any],
) -> dict[str, Any]:
    if bootstrap["cluster"]["name"] != lab_name:
        raise ValueError("NodeConfig targets a different cluster")
    labels, taints, config, hostname = kubelet_settings(bootstrap)
    architectures = info["ProcessorInfo"]["SupportedArchitectures"]
    architecture = instance.get("Architecture", architectures[0])
    if architecture not in architectures:
        architecture = architectures[0]
    architecture = {"x86_64": "amd64", "arm64": "arm64"}[architecture]
    capacity, allocatable = resources(info, config)
    instance_id = instance["InstanceId"]
    default_name = (
        instance_id
        if bootstrap.get("featureGates", {}).get("InstanceIdNodeName", False)
        else instance.get("PrivateDnsName") or instance_id
    )
    name = hostname or default_name
    return {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": name,
            "annotations": {KWOK_ANNOTATION: "fake"},
            "labels": {
                LAB_TAG: lab_name,
                "kubernetes.io/hostname": name,
                "kubernetes.io/arch": architecture,
                "kubernetes.io/os": "linux",
                "node.kubernetes.io/instance-type": instance["InstanceType"],
                "topology.kubernetes.io/zone": instance["Placement"][
                    "AvailabilityZone"
                ],
                "topology.kubernetes.io/region": region,
                **labels,
            },
        },
        "spec": {
            "providerID": provider_id(instance),
            "taints": taints,
        },
        "status": {
            "capacity": capacity,
            "allocatable": allocatable,
            "nodeInfo": {"architecture": architecture, "operatingSystem": "linux"},
        },
    }
