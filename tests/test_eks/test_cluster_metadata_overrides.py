import boto3
import pytest

from moto import mock_aws

ENDPOINT = "https://kubernetes.default.svc"
CERTIFICATE = "c3ludGhldGljLWtpbmQtY2E="


def create_cluster(client):
    return client.create_cluster(
        name="synthetic-kind",
        version="1.34",
        roleArn="arn:aws:iam::123456789012:role/synthetic-eks-role",
        resourcesVpcConfig={"subnetIds": ["subnet-synthetic"]},
    )["cluster"]


@mock_aws
def test_cluster_metadata_keeps_default_behavior(monkeypatch):
    monkeypatch.delenv("MOTO_EKS_CLUSTER_ENDPOINT", raising=False)
    monkeypatch.delenv("MOTO_EKS_CLUSTER_CA", raising=False)
    client = boto3.client("eks", region_name="us-east-1")

    cluster = create_cluster(client)

    assert cluster["endpoint"].startswith("https://")
    assert cluster["endpoint"].endswith(".us-east-1.eks.amazonaws.com/")
    assert len(cluster["certificateAuthority"]["data"]) == 1400
    assert client.describe_cluster(name="synthetic-kind")["cluster"] == cluster


@pytest.mark.parametrize(
    "endpoint,certificate",
    [(ENDPOINT, None), (None, CERTIFICATE), (ENDPOINT, CERTIFICATE)],
)
@mock_aws
def test_cluster_metadata_supports_opt_in_overrides(monkeypatch, endpoint, certificate):
    for key, value in (
        ("MOTO_EKS_CLUSTER_ENDPOINT", endpoint),
        ("MOTO_EKS_CLUSTER_CA", certificate),
    ):
        monkeypatch.delenv(key, raising=False)
        if value is not None:
            monkeypatch.setenv(key, value)
    client = boto3.client("eks", region_name="us-east-1")

    cluster = create_cluster(client)
    described = client.describe_cluster(name="synthetic-kind")["cluster"]

    assert described == cluster
    if endpoint is not None:
        assert described["endpoint"] == endpoint
    else:
        assert described["endpoint"].endswith(".us-east-1.eks.amazonaws.com/")
    if certificate is not None:
        assert described["certificateAuthority"]["data"] == certificate
    else:
        assert len(described["certificateAuthority"]["data"]) == 1400
