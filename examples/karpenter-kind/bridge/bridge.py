"""Reconcile Moto EC2 instances into KWOK nodes; never access NodeClaim APIs."""

import base64
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import boto3
import requests
from bootstrap import parse_user_data
from node import LAB_TAG, build_node, has_resources, is_owned, provider_id


def emit(event: str, **fields: Any) -> None:
    sys.stdout.write(json.dumps({"event": event, **fields}) + "\n")
    sys.stdout.flush()


class KubernetesAPI:
    def __init__(self, service_account: Path):
        self.service_account = service_account
        self.session = requests.Session()
        self.session.verify = str(service_account / "ca.crt")

    def request(
        self, method: str, path: str, expected: tuple[int, ...] = (200,), **kwargs: Any
    ) -> requests.Response:
        # Projected service-account tokens rotate while the bridge is running.
        token = (self.service_account / "token").read_text().strip()
        response = self.session.request(
            method,
            "https://kubernetes.default.svc" + path,
            headers={"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})},
            timeout=15,
            **kwargs,
        )
        if response.status_code not in expected:
            response.raise_for_status()
            raise RuntimeError(
                f"Unexpected Kubernetes response: {response.status_code}"
            )
        return response

    def nodes(self, lab_name: str) -> list[dict[str, Any]]:
        nodes = []
        continuation = ""
        while True:
            result = self.request(
                "GET",
                "/api/v1/nodes",
                params={
                    "labelSelector": f"{LAB_TAG}={lab_name}",
                    "limit": 500,
                    "continue": continuation,
                },
            ).json()
            nodes.extend(result["items"])
            continuation = result.get("metadata", {}).get("continue", "")
            if not continuation:
                return nodes


class Bridge:
    def __init__(
        self,
        ec2: Any,
        kube: KubernetesAPI,
        region: str,
        lab_name: str,
        cluster_endpoint: str | None = None,
        cluster_ca: bytes | None = None,
    ):
        self.ec2 = ec2
        self.kube = kube
        self.region = region
        self.lab_name = lab_name
        self.instance_types: dict[str, dict[str, Any]] = {}
        self.cluster_endpoint = cluster_endpoint
        self.cluster_ca = cluster_ca

    def instances(self) -> dict[str, dict[str, Any]]:
        active = {}
        # This server is dedicated to one lab. No test-only tags are required
        # from the autoscaler; the standard NodeConfig identifies its cluster.
        pages = self.ec2.get_paginator("describe_instances").paginate()
        for page in pages:
            for reservation in page["Reservations"]:
                for instance in reservation["Instances"]:
                    if instance["State"]["Name"] in ("pending", "running"):
                        active[instance["InstanceId"]] = instance
        return active

    def node_for(self, instance: dict[str, Any]) -> dict[str, Any]:
        instance_type = instance["InstanceType"]
        if instance_type not in self.instance_types:
            self.instance_types[instance_type] = self.ec2.describe_instance_types(
                InstanceTypes=[instance_type]
            )["InstanceTypes"][0]
        encoded = (
            self.ec2.describe_instance_attribute(
                InstanceId=instance["InstanceId"], Attribute="userData"
            )
            .get("UserData", {})
            .get("Value", "")
        )
        bootstrap = parse_user_data(encoded)
        cluster = bootstrap["cluster"]
        if self.cluster_endpoint and cluster["apiServerEndpoint"].rstrip(
            "/"
        ) != self.cluster_endpoint.rstrip("/"):
            raise ValueError("NodeConfig API endpoint does not match this Kind cluster")
        if (
            self.cluster_ca
            and base64.b64decode(cluster["certificateAuthority"]).strip()
            != self.cluster_ca.strip()
        ):
            raise ValueError(
                "NodeConfig certificate authority does not match this Kind cluster"
            )
        return build_node(
            instance,
            self.instance_types[instance_type],
            self.region,
            self.lab_name,
            bootstrap,
        )

    def ensure_node(self, instance: dict[str, Any], existing: dict[str, Any] | None):
        if existing:
            self.check_ownership(existing, instance)
            if existing["metadata"].get("deletionTimestamp") or has_resources(existing):
                return
        node = self.node_for(instance)
        name = node["metadata"]["name"]
        path = f"/api/v1/nodes/{name}"
        if existing is None:
            result = self.kube.request(
                "POST", "/api/v1/nodes", expected=(201, 409), json=node
            )
            if result.status_code == 409:
                found = self.kube.request("GET", path, expected=(200, 404))
                if found.status_code == 404:
                    return
                existing = found.json()
                self.check_ownership(existing, instance)
                if existing["metadata"].get("deletionTimestamp") or has_resources(
                    existing
                ):
                    return
        self.kube.request(
            "PATCH",
            path + "/status",
            headers={"Content-Type": "application/merge-patch+json"},
            json={"status": missing_status(node["status"], existing)},
        )
        emit(
            "node-created" if existing is None else "node-resources-restored", node=name
        )

    def check_ownership(self, node: dict[str, Any], instance: dict[str, Any]) -> None:
        if not is_owned(node, self.lab_name) or node["spec"][
            "providerID"
        ] != provider_id(instance):
            raise ValueError(
                f"Refusing to modify an unrelated Node: {instance['InstanceId']}"
            )

    def reconcile(self) -> None:
        active = self.instances()
        nodes = {
            n["spec"]["providerID"]: n
            for n in self.kube.nodes(self.lab_name)
            if is_owned(n, self.lab_name)
        }
        for name, instance in active.items():
            if instance["State"]["Name"] == "running":
                try:
                    self.ensure_node(instance, nodes.get(provider_id(instance)))
                except Exception as error:
                    emit("node-reconcile-error", node=name, error=str(error))
        active_ids = {provider_id(instance) for instance in active.values()}
        for identity, node in nodes.items():
            if (
                identity not in active_ids
                and is_owned(node, self.lab_name)
                and not node["metadata"].get("deletionTimestamp")
            ):
                name = node["metadata"]["name"]
                self.kube.request(
                    "DELETE", f"/api/v1/nodes/{name}", expected=(200, 202, 404)
                )
                emit("node-delete-requested", node=name)


def missing_status(
    desired: dict[str, Any], existing: dict[str, Any] | None
) -> dict[str, Any]:
    if existing is None:
        return desired
    current = existing.get("status", {})
    return {
        field: {
            key: value
            for key, value in values.items()
            if current.get(field, {}).get(key) in (None, "", "0", 0)
        }
        for field, values in desired.items()
    }


def main() -> None:
    endpoint = os.environ["MOTO_ENDPOINT"]
    region = os.environ.get("AWS_REGION", "us-east-1")
    lab_name = os.environ.get("LAB_NAME", "moto-karpenter")
    interval = float(os.environ.get("POLL_INTERVAL_SECONDS", "2"))
    if not endpoint or interval <= 0:
        raise ValueError(
            "MOTO_ENDPOINT is required and POLL_INTERVAL_SECONDS must be positive"
        )
    ec2 = boto3.client(
        "ec2",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    kube = KubernetesAPI(Path("/var/run/secrets/kubernetes.io/serviceaccount"))
    bridge = Bridge(
        ec2,
        kube,
        region,
        lab_name,
        os.environ.get("CLUSTER_ENDPOINT", "https://kubernetes.default.svc"),
        (kube.service_account / "ca.crt").read_bytes(),
    )
    while True:
        try:
            bridge.reconcile()
        except Exception as error:
            emit("reconcile-error", error=str(error))
        time.sleep(interval)


if __name__ == "__main__":
    main()
