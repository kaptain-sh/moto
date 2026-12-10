import boto3
import pytest

from moto import mock_aws
from tests import EXAMPLE_AMI_ID


@pytest.mark.parametrize("capacity_type", ["on-demand", "spot"])
@pytest.mark.parametrize(
    "group_source", ["ids", "names", "network-interface", "primary-interface"]
)
@mock_aws
def test_create_fleet_preserves_launch_template_security_groups(
    capacity_type, group_source
):
    ec2 = boto3.client("ec2", region_name="us-east-1")
    vpc_id = ec2.describe_vpcs(Filters=[{"Name": "is-default", "Values": ["true"]}])[
        "Vpcs"
    ][0]["VpcId"]
    subnet_id = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])[
        "Subnets"
    ][0]["SubnetId"]
    names = ["fleet-node", "fleet-workload"]
    group_ids = [
        ec2.create_security_group(
            GroupName=name, Description="Synthetic fleet test", VpcId=vpc_id
        )["GroupId"]
        for name in names
    ]
    template_data = {
        "ImageId": EXAMPLE_AMI_ID,
        "InstanceType": "m5.large",
    }
    if group_source == "ids":
        template_data["SecurityGroupIds"] = group_ids
    elif group_source == "names":
        template_data["SecurityGroups"] = names
    else:
        template_data["NetworkInterfaces"] = [{"DeviceIndex": 0, "Groups": group_ids}]
        if group_source == "primary-interface":
            secondary_group = ec2.create_security_group(
                GroupName="fleet-secondary",
                Description="Secondary interface",
                VpcId=vpc_id,
            )["GroupId"]
            template_data["NetworkInterfaces"].insert(
                0, {"DeviceIndex": 1, "Groups": [secondary_group]}
            )
    template_id = ec2.create_launch_template(
        LaunchTemplateName="fleet-security-groups", LaunchTemplateData=template_data
    )["LaunchTemplate"]["LaunchTemplateId"]

    fleet = ec2.create_fleet(
        Type="instant",
        LaunchTemplateConfigs=[
            {
                "LaunchTemplateSpecification": {
                    "LaunchTemplateId": template_id,
                    "Version": "1",
                },
                "Overrides": [{"SubnetId": subnet_id}],
            }
        ],
        TargetCapacitySpecification={
            "TotalTargetCapacity": 1,
            "DefaultTargetCapacityType": capacity_type,
        },
    )
    instance_id = fleet["Instances"][0]["InstanceIds"][0]
    instance = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0][
        "Instances"
    ][0]

    assert {group["GroupId"] for group in instance["SecurityGroups"]} == set(group_ids)
    assert {
        group["GroupId"] for group in instance["NetworkInterfaces"][0]["Groups"]
    } == set(group_ids)
