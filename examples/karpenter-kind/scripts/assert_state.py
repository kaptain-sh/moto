"""Assert the live lab's Kubernetes and AWS snapshots without SDK credentials."""

import json
import sys
from pathlib import Path


def read(directory, name):
    return json.loads((directory / name).read_text())


def condition(resource, name, status="True"):
    return any(
        item["type"] == name and item["status"] == status
        for item in resource.get("status", {}).get("conditions", [])
    )


def assert_up(directory, lab_name):
    claims = read(directory, "claims.json")["items"]
    nodes = read(directory, "nodes.json")["items"]
    pods = read(directory, "pods.json")["items"]
    instances = read(directory, "aws-up.json")["instances"]
    running = {i["InstanceId"]: i for i in instances if i["State"]["Name"] == "running"}
    assert len(claims) == len(running) == len(pods) == 2, (
        "Expected two claims, EC2 instances, and workload pods"
    )
    for claim in claims:
        assert condition(claim, "Ready"), "NodeClaim is not Ready"
        assert not condition(claim, "Drifted"), (
            "Unexpected drift; do not hide this with disruption budgets"
        )
        provider_id = claim["status"]["providerID"]
        instance = running[provider_id.rsplit("/", 1)[1]]
        node = next(n for n in nodes if n["spec"].get("providerID") == provider_id)
        assert node["metadata"]["labels"]["na-mock-lab"] == lab_name
        assert node["metadata"]["annotations"]["kwok.x-k8s.io/node"] == "fake"
        assert condition(node, "Ready"), "KWOK node is not Ready"
        assert any(
            o["uid"] == claim["metadata"]["uid"]
            for o in node["metadata"]["ownerReferences"]
        )
        assert instance["SecurityGroups"], (
            "Fleet lost its launch-template security groups"
        )
        assert any(p["spec"].get("nodeName") == node["metadata"]["name"] for p in pods)
    assert all(
        p["status"]["phase"] == "Running" and condition(p, "Ready") for p in pods
    )
    sys.stdout.write(
        "PASS: two running instances, Ready nodes/pods, matching providerIDs, and no drift\n"
    )


def assert_down(directory):
    inventory = read(directory, "aws-down.json")
    assert inventory["instances"], "Expected retained synthetic instance history"
    assert all(i["State"]["Name"] == "terminated" for i in inventory["instances"])
    assert inventory["fleets"], "Expected CreateFleet history"
    sys.stdout.write("PASS: all lab EC2 instances are terminated\n")


def assert_bootstrap(directory, lab_name):
    nodes = read(directory, "bootstrap-nodes.json")["items"]
    pods = read(directory, "bootstrap-pods.json")["items"]
    expected = set(read(directory, "bootstrap-instances.json")["instanceIds"])
    assert len(nodes) == len(pods) == len(expected) == 2
    assert {n["spec"]["providerID"].rsplit("/", 1)[1] for n in nodes} == expected
    for node in nodes:
        assert condition(node, "Ready")
        labels = node["metadata"]["labels"]
        assert labels["na-mock-lab"] == lab_name
        assert labels["example.com/pool"] == "bootstrap-smoke"
        assert not any(key.startswith("karpenter.") for key in labels)
        assert {
            "key": "example.com/fixture",
            "value": "bootstrap",
            "effect": "NoSchedule",
        } in node["spec"]["taints"]
        assert node["status"]["allocatable"]["cpu"] == "1850m"
        assert node["status"]["allocatable"]["memory"] == "6837Mi"
        assert node["status"]["allocatable"]["pods"] == "20"
        assert any(p["spec"].get("nodeName") == node["metadata"]["name"] for p in pods)
    assert all(
        p["status"]["phase"] == "Running" and condition(p, "Ready") for p in pods
    )
    sys.stdout.write(
        "PASS: standard AL2023 user-data registers untagged instances with its labels, taints, and reservations\n"
    )


if __name__ == "__main__":
    if sys.argv[1] == "up":
        assert_up(Path(sys.argv[2]), sys.argv[3])
    elif sys.argv[1] == "down":
        assert_down(Path(sys.argv[2]))
    elif sys.argv[1] == "bootstrap":
        assert_bootstrap(Path(sys.argv[2]), sys.argv[3])
    else:
        raise ValueError("Expected up or down")
