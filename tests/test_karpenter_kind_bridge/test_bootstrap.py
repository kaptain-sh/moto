import base64
import copy
import importlib.util
import json
from pathlib import Path

import pytest
import yaml


@pytest.fixture(scope="module")
def bootstrap():
    path = (
        Path(__file__).resolve().parents[2]
        / "examples/karpenter-kind/bridge/bootstrap.py"
    )
    spec = importlib.util.spec_from_file_location("moto_lab_bootstrap", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def config():
    return {
        "apiVersion": "node.eks.aws/v1alpha1",
        "kind": "NodeConfig",
        "spec": {
            "cluster": {
                "name": "example-cluster",
                "apiServerEndpoint": "https://kubernetes.default.svc",
                "certificateAuthority": base64.b64encode(b"test-ca").decode(),
                "cidr": "10.96.0.0/12",
            },
            "kubelet": {
                "config": {
                    "maxPods": 29,
                    "kubeReserved": {"cpu": "70m", "memory": "574Mi"},
                },
                "flags": ["--node-labels=example.com/pool=default"],
            },
        },
    }


def encode(value):
    raw = value if isinstance(value, str) else yaml.safe_dump(value)
    return base64.b64encode(raw.encode()).decode()


def mime(*parts):
    body = "MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=example\n\n"
    for content_type, content in parts:
        body += f"--example\nContent-Type: {content_type}\n\n{content}\n"
    return body + "--example--\n"


@pytest.mark.parametrize("serializer", [yaml.safe_dump, json.dumps])
def test_raw_nodeconfig_roundtrip(bootstrap, config, serializer):
    result = bootstrap.parse_user_data(encode(serializer(config)))
    assert result == config["spec"]
    assert bootstrap.kubelet_settings(result) == (
        {"example.com/pool": "default"},
        [],
        result["kubelet"]["config"],
        None,
    )


def test_mime_merges_config_and_appends_flags_in_order(bootstrap, config):
    config["spec"]["kubelet"]["config"]["clusterDNS"] = ["10.96.0.10"]
    override = {
        "apiVersion": "node.eks.aws/v1alpha1",
        "kind": "NodeConfig",
        "spec": {
            "kubelet": {
                "config": {
                    "maxPods": 42,
                    "clusterDNS": ["10.96.0.11"],
                    "kubeReserved": {"memory": "800Mi"},
                },
                "flags": [
                    "--node-labels=example.com/pool=override,example.com/team=test"
                ],
            }
        },
    }
    raw = mime(
        ("application/node.eks.aws", yaml.safe_dump(config)),
        ("text/x-shellscript", "#!/bin/sh\nexit 1"),
        ("application/node.eks.aws; charset=utf-8", yaml.safe_dump(override)),
    )
    result = bootstrap.parse_user_data(encode(raw))
    labels, _, values, _ = bootstrap.kubelet_settings(result)
    assert labels == {"example.com/pool": "override", "example.com/team": "test"}
    assert values["maxPods"] == 42
    assert values["clusterDNS"] == ["10.96.0.11"]
    assert values["kubeReserved"] == {"cpu": "70m", "memory": "800Mi"}
    assert len(result["kubelet"]["flags"]) == 2


def test_karpenter_shaped_registration_is_just_standard_nodeconfig(bootstrap, config):
    config["spec"]["kubelet"] = {
        "config": {
            "maxPods": 110,
            "registerWithTaints": [
                {"key": "karpenter.sh/unregistered", "effect": "NoExecute"}
            ],
        },
        "flags": [
            '--node-labels="karpenter.sh/nodepool=example,karpenter.sh/capacity-type=on-demand"'
        ],
    }
    labels, taints, values, _ = bootstrap.kubelet_settings(
        bootstrap.parse_user_data(encode(config))
    )
    assert labels["karpenter.sh/nodepool"] == "example"
    assert taints == [
        {"key": "karpenter.sh/unregistered", "value": "", "effect": "NoExecute"}
    ]
    assert values["maxPods"] == 110


def test_cli_precedence_and_separate_values(bootstrap, config):
    config["spec"]["kubelet"]["config"]["registerWithTaints"] = [
        {"key": "old", "effect": "NoSchedule"}
    ]
    config["spec"]["kubelet"]["flags"] = [
        "--node-labels example.com/pool=first,example.com/empty=",
        "--node-labels=example.com/pool=last",
        "--register-with-taints=intermediate:NoExecute",
        "--register-with-taints example.com/start=wait:NoSchedule",
        "--max-pods 17",
        "--pods-per-core=8",
        "--hostname-override ip-10-77-1-2.ec2.internal",
        "--kube-reserved cpu=90m",
        "--kube-reserved=memory=900Mi",
        "--system-reserved=cpu=100m",
        "--eviction-hard=memory.available<200Mi,nodefs.available<10%",
    ]
    labels, taints, values, hostname = bootstrap.kubelet_settings(config["spec"])
    assert labels == {"example.com/pool": "last", "example.com/empty": ""}
    assert taints == [
        {"key": "example.com/start", "value": "wait", "effect": "NoSchedule"}
    ]
    assert values["maxPods"] == 17 and values["podsPerCore"] == 8
    assert values["kubeReserved"] == {"cpu": "90m", "memory": "900Mi"}
    assert values["evictionHard"] == {
        "memory.available": "200Mi",
        "nodefs.available": "10%",
    }
    assert hostname == "ip-10-77-1-2.ec2.internal"
    assert values.cli_map_overrides == {
        "kubeReserved",
        "systemReserved",
        "evictionHard",
    }
    assert "cli_map_overrides" not in values


def test_config_maps_do_not_have_cli_replacement_provenance(bootstrap, config):
    _, _, values, _ = bootstrap.kubelet_settings(config["spec"])
    assert values.cli_map_overrides == set()


def test_max_pods_expression_is_explicitly_unsupported(bootstrap, config):
    config["spec"]["kubelet"]["maxPodsExpression"] = "20"
    with pytest.raises(ValueError, match="maxPodsExpression is not supported"):
        bootstrap.parse_user_data(encode(config))


@pytest.mark.parametrize("feature", ["UnknownRegistrationFeature", "FastImagePull"])
def test_unsupported_enabled_nodeadm_features_fail(bootstrap, config, feature):
    config["spec"]["featureGates"] = {feature: True}
    with pytest.raises(ValueError, match="Unsupported enabled nodeadm feature gate"):
        bootstrap.parse_user_data(encode(config))


def test_instance_id_naming_is_the_supported_feature(bootstrap, config):
    config["spec"]["featureGates"] = {"InstanceIdNodeName": True}
    result = bootstrap.parse_user_data(encode(config))
    assert result["featureGates"] == {"InstanceIdNodeName": True}


def test_feature_gates_require_boolean_values(bootstrap, config):
    config["spec"]["featureGates"] = {"InstanceIdNodeName": "true"}
    with pytest.raises(ValueError, match="values must be booleans"):
        bootstrap.parse_user_data(encode(config))


def test_empty_cli_taints_clear_config_and_parser_does_not_mutate_input(
    bootstrap, config
):
    config["spec"]["kubelet"]["config"]["registerWithTaints"] = [
        {"key": "start", "effect": "NoExecute"}
    ]
    config["spec"]["kubelet"]["flags"] = ["--register-with-taints="]
    original = copy.deepcopy(config)
    _, taints, values, _ = bootstrap.kubelet_settings(config["spec"])
    assert taints == values["registerWithTaints"] == []
    assert config == original


@pytest.mark.parametrize(
    "raw", ["", "not-base64", "!", base64.b64encode(b"#!/bin/sh\necho hi").decode()]
)
def test_invalid_or_unsupported_userdata_fails(bootstrap, raw):
    with pytest.raises(ValueError):
        bootstrap.parse_user_data(raw)


@pytest.mark.parametrize(
    "path,value",
    [
        (("apiVersion",), "example/v1"),
        (("kind",), "Other"),
        (("spec", "cluster", "name"), ""),
        (("spec", "cluster", "apiServerEndpoint"), "http://plain.invalid"),
        (("spec", "cluster", "apiServerEndpoint"), "https://x:invalid"),
        (("spec", "cluster", "apiServerEndpoint"), "https://bad host"),
        (("spec", "cluster", "certificateAuthority"), "bad!"),
        (("spec", "cluster", "cidr"), "not-a-cidr"),
        (("spec", "cluster", "cidr"), 1),
        (("spec", "kubelet", "config", "maxPods"), True),
        (("spec", "kubelet", "config", "maxPods"), "29"),
        (("spec", "kubelet", "config", "kubeReserved"), {"memory": 500}),
        (("spec", "kubelet", "flags"), "--node-labels=x=y"),
    ],
)
def test_invalid_nodeconfig_fields_fail(bootstrap, config, path, value):
    target = config
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        bootstrap.parse_user_data(encode(config))


@pytest.mark.parametrize(
    "raw",
    [
        mime(("text/x-shellscript", "#!/bin/sh\necho hi")),
        "MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=missing\n\nnot multipart",
        mime(("application/node.eks.aws", "spec: [broken")),
    ],
)
def test_invalid_mime_fails(bootstrap, raw):
    with pytest.raises(ValueError):
        bootstrap.parse_user_data(encode(raw))


def test_base64_with_line_breaks_and_cli_integer_syntax(bootstrap, config):
    config["spec"]["cluster"]["certificateAuthority"] = "dGVz\ndC1jYQ==\n"
    config["spec"]["kubelet"]["flags"] = ["--max-pods=029", "--pods-per-core=+4"]
    encoded = encode(config)
    result = bootstrap.parse_user_data(encoded[:40] + "\n" + encoded[40:])
    _, _, values, _ = bootstrap.kubelet_settings(result)
    assert values["maxPods"] == 29 and values["podsPerCore"] == 4


def test_invalid_taint_types_fail_as_validation_errors(bootstrap, config):
    config["spec"]["kubelet"]["config"]["registerWithTaints"] = [
        {"key": "start", "effect": {}}
    ]
    with pytest.raises(ValueError):
        bootstrap.parse_user_data(encode(config))


@pytest.mark.parametrize(
    "flag",
    [
        "--unsupported=1",
        "--config=/etc/kubelet.yaml",
        "--max-pods",
        "--max-pods=-1",
        "--node-labels=missing-value",
        "--node-labels=bad/key/again=value",
        "--node-labels=valid=bad$value",
        "--register-with-taints=key",
        "--register-with-taints=key:Unknown",
        "--register-with-taints=key:NoExecute,key:NoExecute",
        "--hostname-override=not_a_dns_name",
        "--node-labels='bad-quote",
        "not-a-flag",
    ],
)
def test_unsupported_and_invalid_flags_fail(bootstrap, config, flag):
    config["spec"]["kubelet"]["flags"] = [flag]
    with pytest.raises(ValueError):
        bootstrap.parse_user_data(encode(config))
