"""Seed isolated synthetic AWS fixtures and emit generic environment metadata."""

import json
import os
import re
import sys

import boto3
from botocore.exceptions import ClientError

LAB_TAG = "na-mock-lab"


def tagged_resource(ec2, operation, result_key, lab_name, extra_filters=None):
    filters = [{"Name": f"tag:{LAB_TAG}", "Values": [lab_name]}]
    matches = getattr(ec2, operation)(Filters=filters + (extra_filters or []))[
        result_key
    ]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple {result_key} fixtures belong to {lab_name}")
    return matches[0] if matches else None


def seed_network(ec2, lab_name, region):
    tags = [{"Key": LAB_TAG, "Value": lab_name}]
    vpc = tagged_resource(ec2, "describe_vpcs", "Vpcs", lab_name)
    if not vpc:
        vpc = ec2.create_vpc(
            CidrBlock="10.77.0.0/16",
            TagSpecifications=[{"ResourceType": "vpc", "Tags": tags}],
        )["Vpc"]
    vpc_filter = [{"Name": "vpc-id", "Values": [vpc["VpcId"]]}]
    subnet = tagged_resource(ec2, "describe_subnets", "Subnets", lab_name, vpc_filter)
    if not subnet:
        subnet = ec2.create_subnet(
            VpcId=vpc["VpcId"],
            CidrBlock="10.77.1.0/24",
            AvailabilityZone=f"{region}a",
            TagSpecifications=[{"ResourceType": "subnet", "Tags": tags}],
        )["Subnet"]
    group = tagged_resource(
        ec2, "describe_security_groups", "SecurityGroups", lab_name, vpc_filter
    )
    if not group:
        group = ec2.create_security_group(
            GroupName=f"{lab_name}-nodes",
            Description="Synthetic Kind lab nodes",
            VpcId=vpc["VpcId"],
            TagSpecifications=[{"ResourceType": "security-group", "Tags": tags}],
        )
    return subnet["SubnetId"], group["GroupId"]


def owned_iam_resource(iam, resource_type, name, lab_name, **create_arguments):
    key = "Role" if resource_type == "role" else "InstanceProfile"
    name_key = f"{key}Name"
    try:
        resource = getattr(iam, f"get_{resource_type}")(**{name_key: name})[key]
    except ClientError as error:
        if error.response["Error"]["Code"] != "NoSuchEntity":
            raise
        resource = getattr(iam, f"create_{resource_type}")(
            **{name_key: name},
            Tags=[{"Key": LAB_TAG, "Value": lab_name}],
            **create_arguments,
        )[key]
    tags = resource.get("Tags", [])
    if {tag["Key"]: tag["Value"] for tag in tags}.get(LAB_TAG) != lab_name:
        raise RuntimeError(f"Existing IAM {resource_type} {name} is not lab-owned")
    return resource


def assume_role_policy(service):
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service},
                "Action": "sts:AssumeRole",
            }
        ],
    }


def seed_instance_profile(iam, lab_name):
    name = f"{lab_name}-node"
    owned_iam_resource(
        iam,
        "role",
        name,
        lab_name,
        AssumeRolePolicyDocument=json.dumps(assume_role_policy("ec2.amazonaws.com")),
    )
    profile = owned_iam_resource(iam, "instance_profile", name, lab_name)
    roles = profile.get("Roles", [])
    if any(role["RoleName"] != name for role in roles):
        raise RuntimeError(f"Lab instance profile {name} has an unexpected role")
    if not roles:
        iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)
    return name


def select_image(ec2):
    # RegisterImage ignores Architecture in Moto. Built-in AMI fixtures include it.
    pages = ec2.get_paginator("describe_images").paginate(
        Filters=[{"Name": "architecture", "Values": ["x86_64"]}]
    )
    images = [image for page in pages for image in page["Images"]]
    candidates = [
        image["ImageId"]
        for image in images
        if image.get("Platform") != "windows"
        and image.get("VirtualizationType") == "hvm"
        and image.get("RootDeviceType") == "ebs"
        and image.get("State") == "available"
    ]
    if not candidates:
        raise RuntimeError("Moto must load built-in x86_64 Linux AMI fixtures")
    return min(candidates)


def seed_cluster(eks, iam, lab_name, subnet_id, group_id):
    role = owned_iam_resource(
        iam,
        "role",
        f"{lab_name}-cluster",
        lab_name,
        AssumeRolePolicyDocument=json.dumps(assume_role_policy("eks.amazonaws.com")),
    )
    try:
        cluster = eks.describe_cluster(name=lab_name)["cluster"]
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        cluster = eks.create_cluster(
            name=lab_name,
            version="1.34",
            roleArn=role["Arn"],
            resourcesVpcConfig={
                "subnetIds": [subnet_id],
                "securityGroupIds": [group_id],
            },
            kubernetesNetworkConfig={
                "serviceIpv4Cidr": "10.96.0.0/12",
                "ipFamily": "ipv4",
            },
            tags={LAB_TAG: lab_name},
        )["cluster"]
    if cluster.get("tags", {}).get(LAB_TAG) != lab_name:
        raise RuntimeError(f"Existing EKS cluster {lab_name} is not lab-owned")
    return cluster


def seed(ec2, iam, lab_name, region, eks=None):
    if eks is None:
        eks = boto3.client(
            "eks",
            endpoint_url=os.environ["MOTO_ENDPOINT"],
            region_name=region,
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
    subnet_id, group_id = seed_network(ec2, lab_name, region)
    profile_name = seed_instance_profile(iam, lab_name)
    cluster = seed_cluster(eks, iam, lab_name, subnet_id, group_id)
    return {
        "clusterName": lab_name,
        "region": region,
        "amiId": select_image(ec2),
        "subnetId": subnet_id,
        "securityGroupId": group_id,
        "instanceProfile": profile_name,
        "roleArn": iam.get_role(RoleName=profile_name)["Role"]["Arn"],
        "clusterEndpoint": cluster["endpoint"],
        "clusterCA": cluster["certificateAuthority"]["data"],
        "serviceCIDR": cluster["kubernetesNetworkConfig"]["serviceIpv4Cidr"],
    }


def main():
    endpoint = os.environ["MOTO_ENDPOINT"]
    region = os.environ.get("AWS_REGION", "us-east-1")
    lab_name = os.environ.get("LAB_NAME", "moto-karpenter")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?", lab_name):
        raise ValueError("LAB_NAME must be a lowercase DNS label of at most 40 chars")
    session = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name=region,
    )
    ec2 = session.client("ec2", endpoint_url=endpoint)
    iam = session.client("iam", endpoint_url=endpoint)
    eks = session.client("eks", endpoint_url=endpoint)
    sys.stdout.write(json.dumps(seed(ec2, iam, lab_name, region, eks), indent=2) + "\n")


if __name__ == "__main__":
    main()
