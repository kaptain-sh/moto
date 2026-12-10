from copy import deepcopy
from unittest.mock import Mock

import pytest
import requests


def response(status, body=None):
    result = Mock(status_code=status)
    result.json.return_value = body
    return result


def pages(bridge, *instances):
    bridge.ec2.get_paginator.return_value.paginate.return_value = [
        {"Reservations": [{"Instances": [instance]}]} for instance in instances
    ]


def test_paginates_and_filters_ec2_instances(bridge, instance):
    pending = deepcopy(instance)
    pending["InstanceId"] = "i-pending"
    pending["State"]["Name"] = "pending"
    unrelated = deepcopy(instance)
    unrelated["InstanceId"] = "i-unrelated"
    terminated = deepcopy(instance)
    terminated["InstanceId"] = "i-terminated"
    terminated["State"]["Name"] = "terminated"
    pages(bridge, instance, pending, unrelated, terminated)
    assert set(bridge.instances()) == {
        instance["InstanceId"],
        "i-pending",
        "i-unrelated",
    }
    bridge.ec2.get_paginator.return_value.paginate.assert_called_once_with()


def test_creates_node_after_running_instance(bridge, instance, node):
    pages(bridge, instance)
    bridge.kube.request.return_value = response(201)
    bridge.reconcile()
    calls = bridge.kube.request.call_args_list
    assert [(call.args[0], call.args[1]) for call in calls] == [
        ("POST", "/api/v1/nodes"),
        ("PATCH", f"/api/v1/nodes/{node['metadata']['name']}/status"),
    ]
    assert (
        calls[0]
        .kwargs["json"]["spec"]["providerID"]
        .endswith("/" + instance["InstanceId"])
    )
    bridge.ec2.describe_instance_attribute.assert_called_once_with(
        InstanceId=instance["InstanceId"], Attribute="userData"
    )


def test_invalid_bootstrap_does_not_register_a_ready_node(bridge, instance):
    pages(bridge, instance)
    bridge.ec2.describe_instance_attribute.return_value = {"UserData": {"Value": ""}}
    bridge.reconcile()
    bridge.kube.request.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("cluster_endpoint", "https://another-cluster"), ("cluster_ca", b"wrong-ca")],
)
def test_inconsistent_bootstrap_does_not_register_a_node(
    bridge, instance, field, value
):
    setattr(bridge, field, value)
    pages(bridge, instance)
    bridge.reconcile()
    bridge.kube.request.assert_not_called()


def test_restores_resources_after_interrupted_creation(bridge, instance, node):
    node["status"] = {}
    bridge.ensure_node(instance, node)
    bridge.kube.request.assert_called_once()
    call = bridge.kube.request.call_args
    assert call.args[0] == "PATCH"
    assert call.kwargs["json"]["status"]["allocatable"]["cpu"] == "1930m"


def test_does_not_overwrite_live_node_resources(bridge, instance, node):
    node["status"]["allocatable"]["cpu"] = "1500m"
    bridge.ensure_node(instance, node)
    bridge.kube.request.assert_not_called()
    bridge.ec2.describe_instance_types.assert_not_called()


def test_restoring_partial_resources_preserves_existing_values(bridge, instance, node):
    node["status"]["allocatable"]["cpu"] = "1500m"
    node["status"]["allocatable"].pop("memory")
    bridge.ensure_node(instance, node)
    status = bridge.kube.request.call_args.kwargs["json"]["status"]
    assert status["allocatable"] == {"memory": "6903Mi"}
    assert status["capacity"] == {}


def test_conflict_does_not_patch_unrelated_node(bridge, instance, node):
    node["metadata"]["labels"]["na-mock-lab"] = "another-lab"
    bridge.kube.request.side_effect = [response(409), response(200, node)]
    with pytest.raises(ValueError, match="unrelated Node"):
        bridge.ensure_node(instance, None)
    assert [call.args[0] for call in bridge.kube.request.call_args_list] == [
        "POST",
        "GET",
    ]


def test_conflict_recovers_owned_node_with_missing_resources(bridge, instance, node):
    node["status"] = {}
    bridge.kube.request.side_effect = [
        response(409),
        response(200, node),
        response(200),
    ]
    bridge.ensure_node(instance, None)
    assert [call.args[0] for call in bridge.kube.request.call_args_list] == [
        "POST",
        "GET",
        "PATCH",
    ]


def test_external_termination_deletes_only_owned_nodes(bridge, node):
    pages(bridge)
    unrelated = deepcopy(node)
    unrelated["metadata"]["name"] = "i-unrelated"
    unrelated["metadata"]["annotations"] = {}
    bridge.kube.nodes.return_value = [node, unrelated]
    bridge.reconcile()
    bridge.kube.request.assert_called_once_with(
        "DELETE", f"/api/v1/nodes/{node['metadata']['name']}", expected=(200, 202, 404)
    )


def test_cloud_listing_failure_never_deletes_nodes(bridge, node):
    bridge.ec2.get_paginator.return_value.paginate.side_effect = RuntimeError(
        "EC2 unavailable"
    )
    bridge.kube.nodes.return_value = [node]
    with pytest.raises(RuntimeError, match="EC2 unavailable"):
        bridge.reconcile()
    bridge.kube.request.assert_not_called()


def test_pending_instance_never_creates_or_deletes_its_node(bridge, instance, node):
    instance["State"]["Name"] = "pending"
    pages(bridge, instance)
    bridge.kube.nodes.return_value = [node]
    bridge.reconcile()
    bridge.kube.request.assert_not_called()


def test_kubernetes_errors_are_not_swallowed(lab, tmp_path):
    (tmp_path / "token").write_text("first-token")
    api = lab.bridge.KubernetesAPI(tmp_path)
    denied = response(403)
    denied.raise_for_status.side_effect = requests.HTTPError("Forbidden")
    api.session = Mock()
    api.session.request.return_value = denied
    with pytest.raises(requests.HTTPError, match="Forbidden"):
        api.request("GET", "/api/v1/nodes")


def test_kubernetes_token_rotation_and_node_pagination(lab, tmp_path):
    token = tmp_path / "token"
    token.write_text("first-token")
    api = lab.bridge.KubernetesAPI(tmp_path)
    api.session = Mock()
    api.session.request.side_effect = [
        response(
            200,
            {"items": [{"metadata": {"name": "a"}}], "metadata": {"continue": "next"}},
        ),
        response(200, {"items": [{"metadata": {"name": "b"}}]}),
        response(200),
    ]
    assert len(api.nodes("moto-karpenter")) == 2
    first, second = api.session.request.call_args_list
    assert first.kwargs["params"]["labelSelector"] == "na-mock-lab=moto-karpenter"
    assert second.kwargs["params"]["continue"] == "next"
    assert first.kwargs["headers"]["Authorization"] == "Bearer first-token"
    token.write_text("rotated-token")
    api.request("GET", "/api/v1/nodes")
    assert (
        api.session.request.call_args.kwargs["headers"]["Authorization"]
        == "Bearer rotated-token"
    )
