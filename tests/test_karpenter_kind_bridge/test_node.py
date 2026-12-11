import pytest


def test_maps_instance_identity_and_eks_resources(node):
    assert node["spec"]["providerID"] == "aws:///us-east-1a/i-0123456789abcdef0"
    assert node["metadata"]["labels"]["kubernetes.io/arch"] == "amd64"
    assert node["metadata"]["labels"]["example.com/pool"] == "workers"
    assert not any(key.startswith("karpenter.") for key in node["metadata"]["labels"])
    assert node["metadata"]["name"] == "ip-10-77-1-4.ec2.internal"
    assert node["status"]["capacity"]["cpu"] == "2"
    assert node["status"]["allocatable"] == {
        "cpu": "1930m",
        "memory": "6903Mi",
        "pods": "29",
        "ephemeral-storage": "17Gi",
    }
    assert node["spec"]["taints"] == [
        {"key": "example.com/starting", "value": "", "effect": "NoSchedule"}
    ]


def test_maps_arm64_without_inventing_autoscaler_labels(
    lab, instance, info, node_config
):
    instance["Architecture"] = "arm64"
    instance["InstanceType"] = "m6g.large"
    instance["InstanceLifecycle"] = "spot"
    info["ProcessorInfo"]["SupportedArchitectures"] = ["arm64"]
    node = lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )
    assert node["metadata"]["labels"]["kubernetes.io/arch"] == "arm64"
    assert node["status"]["nodeInfo"]["architecture"] == "arm64"
    assert "karpenter.sh/capacity-type" not in node["metadata"]["labels"]


def test_refuses_nodeconfig_for_another_cluster(lab, instance, info, node_config):
    node_config["cluster"]["name"] = "another-cluster"
    with pytest.raises(ValueError, match="different cluster"):
        lab.node.build_node(instance, info, "us-east-1", "moto-karpenter", node_config)


def test_registers_untagged_instances_with_native_bootstrap(
    lab, instance, info, node_config
):
    assert instance["Tags"] == []
    node = lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )
    assert node["metadata"]["labels"]["example.com/pool"] == "workers"


def test_applies_kubelet_reservations_and_pod_limits(lab, instance, info, node_config):
    node_config["kubelet"]["config"].update(
        {
            "maxPods": 20,
            "kubeReserved": {"cpu": "100m", "memory": "512Mi"},
            "systemReserved": {"cpu": "50m", "memory": "128Mi"},
            "evictionHard": {"memory.available": "100Mi"},
        }
    )
    node = lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )
    assert node["status"]["allocatable"]["cpu"] == "1850m"
    assert node["status"]["allocatable"]["memory"] == "6837Mi"
    assert node["status"]["allocatable"]["pods"] == "20"


def test_max_pods_dropin_preserves_nodeadm_default_reservations(lab, info):
    _, allocatable = lab.node.resources(info, {"maxPods": 20})
    assert allocatable["pods"] == "20"
    assert allocatable["memory"] == "6903Mi"


def test_partial_config_maps_merge_nodeadm_defaults(lab, info):
    _, allocatable = lab.node.resources(
        info,
        {
            "kubeReserved": {"cpu": "100m"},
            "evictionHard": {"nodefs.available": "10%"},
        },
    )
    assert allocatable["cpu"] == "1900m"
    assert allocatable["memory"] == "6903Mi"


@pytest.mark.parametrize(
    "flags,cpu,memory",
    [
        (["--kube-reserved=cpu=100m"], "1900m", "7477Mi"),
        (["--kube-reserved="], "2000m", "7477Mi"),
        (["--eviction-hard=nodefs.available<10%"], "1930m", "7003Mi"),
    ],
)
def test_cli_map_flags_replace_config_defaults(lab, info, flags, cpu, memory):
    _, _, config, _ = lab.node.kubelet_settings({"kubelet": {"flags": flags}})
    _, allocatable = lab.node.resources(info, config)
    assert allocatable["cpu"] == cpu
    assert allocatable["memory"] == memory


def test_instance_id_node_name_feature(lab, instance, info, node_config):
    node_config["featureGates"] = {"InstanceIdNodeName": True}
    node = lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )
    assert node["metadata"]["name"] == instance["InstanceId"]
    assert (
        node["metadata"]["labels"]["kubernetes.io/hostname"] == instance["InstanceId"]
    )


def test_explicit_hostname_flag_overrides_instance_id_default(
    lab, instance, info, node_config
):
    node_config["featureGates"] = {"InstanceIdNodeName": True}
    node_config["kubelet"]["flags"].append("--hostname-override=explicit.example")
    node = lab.node.build_node(
        instance, info, "us-east-1", "moto-karpenter", node_config
    )
    assert node["metadata"]["name"] == "explicit.example"


def test_refuses_accelerator_types(lab, info):
    info["GpuInfo"] = {"Gpus": [{"Count": 1}]}
    with pytest.raises(ValueError, match="CPU-only"):
        lab.node.resources(info)


def test_does_not_treat_missing_allocatable_as_initialized(lab, node):
    assert lab.node.has_resources(node)
    node["status"]["allocatable"].pop("memory")
    assert not lab.node.has_resources(node)


def test_ownership_requires_lab_kwok_annotation_and_identity(lab, node):
    assert lab.node.is_owned(node, "moto-karpenter")
    node["spec"]["providerID"] = "aws:///us-east-1a/i-someone-else"
    assert not lab.node.is_owned(node, "moto-karpenter")
