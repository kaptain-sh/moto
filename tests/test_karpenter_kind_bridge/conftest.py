import base64
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture(scope="module")
def lab():
    directory = (
        Path(__file__).resolve().parents[2] / "examples" / "karpenter-kind" / "bridge"
    )
    previous = {
        name: sys.modules.pop(name, None) for name in ("bridge", "node", "bootstrap")
    }
    sys.path.insert(0, str(directory))
    try:
        yield SimpleNamespace(
            bridge=importlib.import_module("bridge"),
            node=importlib.import_module("node"),
        )
    finally:
        sys.path.remove(str(directory))
        for name, module in previous.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


@pytest.fixture
def instance():
    return {
        "InstanceId": "i-0123456789abcdef0",
        "InstanceType": "m5.large",
        "Architecture": "x86_64",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "State": {"Name": "running"},
        "PrivateDnsName": "ip-10-77-1-4.ec2.internal",
        "Tags": [],
    }


@pytest.fixture
def info():
    return {
        "VCpuInfo": {"DefaultVCpus": 2},
        "MemoryInfo": {"SizeInMiB": 8192},
        "NetworkInfo": {
            "MaximumNetworkInterfaces": 3,
            "Ipv4AddressesPerInterface": 10,
        },
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
    }


@pytest.fixture
def node_config():
    return {
        "cluster": {
            "name": "moto-karpenter",
            "apiServerEndpoint": "https://kubernetes.default.svc",
            "certificateAuthority": base64.b64encode(b"test-ca").decode(),
            "cidr": "10.96.0.0/12",
        },
        "kubelet": {
            "flags": ["--node-labels=example.com/pool=workers"],
            "config": {
                "registerWithTaints": [
                    {"key": "example.com/starting", "effect": "NoSchedule"}
                ]
            },
        },
    }


@pytest.fixture
def node(lab, instance, info, node_config):
    return lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )


@pytest.fixture
def bridge(lab, info, node_config):
    ec2 = Mock()
    ec2.describe_instance_types.return_value = {"InstanceTypes": [info]}
    encoded = base64.b64encode(
        json.dumps(
            {
                "apiVersion": "node.eks.aws/v1alpha1",
                "kind": "NodeConfig",
                "spec": node_config,
            }
        ).encode()
    ).decode()
    ec2.describe_instance_attribute.return_value = {"UserData": {"Value": encoded}}
    kube = Mock()
    kube.nodes.return_value = []
    return lab.bridge.Bridge(ec2, kube, "us-east-1", "moto-karpenter")
