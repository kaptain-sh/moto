import importlib.util
from pathlib import Path

import boto3
import pytest

from moto import mock_aws


def load_helper(name):
    path = Path(__file__).resolve().parents[1] / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lab_fixture_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed_helper = load_helper("seed")
inventory_helper = load_helper("inventory")
karpenter_helper = load_helper("karpenter")


@mock_aws
def test_seed_reuses_owned_fixtures_and_preserves_unrelated_resources(monkeypatch):
    monkeypatch.setenv("MOTO_EC2_LOAD_DEFAULT_AMIS", "true")
    ec2 = boto3.client("ec2", region_name="us-east-1")
    iam = boto3.client("iam", region_name="us-east-1")
    eks = boto3.client("eks", region_name="us-east-1")
    monkeypatch.setenv("MOTO_EKS_CLUSTER_ENDPOINT", "https://kubernetes.default.svc")
    monkeypatch.setenv("MOTO_EKS_CLUSTER_CA", "c3ludGhldGljLWtpbmQtY2E=")
    unrelated = ec2.create_vpc(CidrBlock="10.88.0.0/16")["Vpc"]["VpcId"]

    first = seed_helper.seed(ec2, iam, "moto-karpenter", "us-east-1", eks)
    second = seed_helper.seed(ec2, iam, "moto-karpenter", "us-east-1", eks)

    assert first == second
    assert set(first) == {
        "clusterName",
        "region",
        "amiId",
        "subnetId",
        "securityGroupId",
        "instanceProfile",
        "roleArn",
        "clusterEndpoint",
        "clusterCA",
        "serviceCIDR",
    }
    assert first["clusterName"] == "moto-karpenter"
    assert first["clusterEndpoint"] == "https://kubernetes.default.svc"
    assert first["clusterCA"] == "c3ludGhldGljLWtpbmQtY2E="
    assert first["serviceCIDR"] == "10.96.0.0/12"
    cluster = eks.describe_cluster(name="moto-karpenter")["cluster"]
    assert cluster["version"] == "1.34"
    assert cluster["resourcesVpcConfig"]["subnetIds"] == [first["subnetId"]]
    assert cluster["resourcesVpcConfig"]["securityGroupIds"] == [
        first["securityGroupId"]
    ]
    assert len(ec2.describe_vpcs()["Vpcs"]) == 3
    assert ec2.describe_vpcs(VpcIds=[unrelated])["Vpcs"][0]["VpcId"] == unrelated
    assert (
        len(
            iam.get_instance_profile(InstanceProfileName="moto-karpenter-node")[
                "InstanceProfile"
            ]["Roles"]
        )
        == 1
    )


@mock_aws
def test_seed_rejects_preexisting_iam_name_without_ownership(monkeypatch):
    monkeypatch.setenv("MOTO_EC2_LOAD_DEFAULT_AMIS", "true")
    ec2 = boto3.client("ec2", region_name="us-east-1")
    iam = boto3.client("iam", region_name="us-east-1")
    eks = boto3.client("eks", region_name="us-east-1")
    iam.create_role(RoleName="moto-karpenter-node", AssumeRolePolicyDocument="{}")

    with pytest.raises(RuntimeError, match="not lab-owned"):
        seed_helper.seed(ec2, iam, "moto-karpenter", "us-east-1", eks)

    assert iam.list_role_tags(RoleName="moto-karpenter-node")["Tags"] == []


@mock_aws
def test_inventory_reports_untagged_instances_and_fleets_in_endpoint_region(
    monkeypatch,
):
    monkeypatch.setenv("MOTO_EC2_LOAD_DEFAULT_AMIS", "true")
    ec2 = boto3.client("ec2", region_name="us-east-1")
    iam = boto3.client("iam", region_name="us-east-1")
    eks = boto3.client("eks", region_name="us-east-1")
    fixtures = seed_helper.seed(ec2, iam, "moto-karpenter", "us-east-1", eks)
    image_id = fixtures["amiId"]
    direct_instance = ec2.run_instances(ImageId=image_id, MinCount=1, MaxCount=1)[
        "Instances"
    ][0]["InstanceId"]
    boto3.client("ec2", region_name="us-west-2").run_instances(
        ImageId=image_id, MinCount=1, MaxCount=1
    )
    template_id = ec2.create_launch_template(
        LaunchTemplateName="synthetic-lab-template",
        LaunchTemplateData={"ImageId": image_id, "InstanceType": "m5.large"},
    )["LaunchTemplate"]["LaunchTemplateId"]
    fleet = ec2.create_fleet(
        Type="instant",
        LaunchTemplateConfigs=[
            {
                "LaunchTemplateSpecification": {
                    "LaunchTemplateId": template_id,
                    "Version": "1",
                },
                "Overrides": [{"SubnetId": fixtures["subnetId"]}],
            }
        ],
        TargetCapacitySpecification={
            "TotalTargetCapacity": 1,
            "DefaultTargetCapacityType": "on-demand",
        },
    )
    instance_id = fleet["Instances"][0]["InstanceIds"][0]
    ec2.terminate_instances(InstanceIds=[instance_id, direct_instance])

    inventory = inventory_helper.inventory(ec2, "moto-karpenter")

    assert {instance["InstanceId"] for instance in inventory["instances"]} == {
        instance_id,
        direct_instance,
    }
    assert all(
        instance["State"]["Name"] == "terminated" for instance in inventory["instances"]
    )
    assert [item["FleetId"] for item in inventory["fleets"]] == [fleet["FleetId"]]
    assert "UserData" not in inventory["instances"][0]


def test_karpenter_example_uses_standard_al2023_bootstrap():
    manifest = karpenter_helper.nodeclass(
        {
            "amiId": "ami-synthetic",
            "subnetId": "subnet-synthetic",
            "securityGroupId": "sg-synthetic",
            "instanceProfile": "synthetic-node",
        }
    )

    assert manifest["metadata"]["name"] == "mock"
    assert manifest["spec"] == {
        "amiFamily": "AL2023",
        "amiSelectorTerms": [{"id": "ami-synthetic"}],
        "subnetSelectorTerms": [{"id": "subnet-synthetic"}],
        "securityGroupSelectorTerms": [{"id": "sg-synthetic"}],
        "instanceProfile": "synthetic-node",
    }
