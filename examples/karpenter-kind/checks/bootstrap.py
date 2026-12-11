"""Exercise normal AL2023 EC2 launches without any autoscaler or test-only tags."""

import base64
import json
import os
import sys
import uuid

import boto3
import yaml


def user_data(fixtures):
    return yaml.safe_dump(
        {
            "apiVersion": "node.eks.aws/v1alpha1",
            "kind": "NodeConfig",
            "spec": {
                "cluster": {
                    "name": fixtures["clusterName"],
                    "apiServerEndpoint": fixtures["clusterEndpoint"],
                    "certificateAuthority": fixtures["clusterCA"],
                    "cidr": fixtures["serviceCIDR"],
                },
                "kubelet": {
                    "flags": ["--node-labels=example.com/pool=bootstrap-smoke"],
                    "config": {
                        "maxPods": 20,
                        "kubeReserved": {"cpu": "100m", "memory": "512Mi"},
                        "systemReserved": {"cpu": "50m", "memory": "128Mi"},
                        "evictionHard": {"memory.available": "100Mi"},
                        "registerWithTaints": [
                            {
                                "key": "example.com/fixture",
                                "value": "bootstrap",
                                "effect": "NoSchedule",
                            }
                        ],
                    },
                },
            },
        }
    )


def create(ec2, fixtures):
    data = user_data(fixtures)
    instance = ec2.run_instances(
        ImageId=fixtures["amiId"],
        InstanceType="m5.large",
        MinCount=1,
        MaxCount=1,
        SubnetId=fixtures["subnetId"],
        SecurityGroupIds=[fixtures["securityGroupId"]],
        IamInstanceProfile={"Name": fixtures["instanceProfile"]},
        UserData=data,
    )["Instances"][0]
    template = ec2.create_launch_template(
        LaunchTemplateName="bootstrap-smoke-" + uuid.uuid4().hex,
        LaunchTemplateData={
            "ImageId": fixtures["amiId"],
            "InstanceType": "m5.large",
            "UserData": base64.b64encode(data.encode()).decode(),
            "NetworkInterfaces": [
                {"DeviceIndex": 0, "Groups": [fixtures["securityGroupId"]]}
            ],
        },
    )["LaunchTemplate"]
    fleet = ec2.create_fleet(
        Type="instant",
        LaunchTemplateConfigs=[
            {
                "LaunchTemplateSpecification": {
                    "LaunchTemplateId": template["LaunchTemplateId"],
                    "Version": "1",
                },
                "Overrides": [
                    {
                        "SubnetId": fixtures["subnetId"],
                        "AvailabilityZone": fixtures["region"] + "a",
                    }
                ],
            }
        ],
        TargetCapacitySpecification={
            "TotalTargetCapacity": 1,
            "DefaultTargetCapacityType": "on-demand",
        },
    )
    return {
        "instanceIds": [instance["InstanceId"], *fleet["Instances"][0]["InstanceIds"]]
    }


def main():
    fixtures = json.loads(os.environ["AWS_FIXTURES"])
    ec2 = boto3.client(
        "ec2",
        endpoint_url=os.environ["MOTO_ENDPOINT"],
        region_name=fixtures["region"],
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    if os.environ.get("ACTION", "create") == "create":
        sys.stdout.write(json.dumps(create(ec2, fixtures)))
    else:
        ids = json.loads(os.environ["LAB_INSTANCES"])["instanceIds"]
        ec2.terminate_instances(InstanceIds=ids)


if __name__ == "__main__":
    main()
