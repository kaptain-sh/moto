"""Export instance and fleet metadata from a dedicated Moto endpoint and region."""

import json
import os
import sys

import boto3

INSTANCE_FIELDS = (
    "InstanceId",
    "InstanceType",
    "State",
    "Placement",
    "SubnetId",
    "SecurityGroups",
    "Tags",
)
FLEET_FIELDS = ("FleetId", "FleetState", "Type", "TargetCapacitySpecification")


def inventory(ec2, lab_name=None):
    pages = ec2.get_paginator("describe_instances").paginate()
    instances = [
        instance
        for page in pages
        for reservation in page["Reservations"]
        for instance in reservation["Instances"]
    ]
    fleets = [
        {field: fleet.get(field) for field in FLEET_FIELDS}
        for page in ec2.get_paginator("describe_fleets").paginate()
        for fleet in page.get("Fleets", [])
    ]
    return {
        "instances": [
            {field: instance.get(field) for field in INSTANCE_FIELDS}
            for instance in instances
        ],
        "fleets": fleets,
    }


def main():
    ec2 = boto3.client(
        "ec2",
        endpoint_url=os.environ["MOTO_ENDPOINT"],
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    result = inventory(ec2, os.environ.get("LAB_NAME", "moto-karpenter"))
    sys.stdout.write(json.dumps(result, indent=2, default=str) + "\n")


if __name__ == "__main__":
    main()
