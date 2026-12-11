"""Render the optional Karpenter example from generic AWS lab metadata."""

import json
import sys

import yaml


def nodeclass(fixtures):
    return {
        "apiVersion": "karpenter.k8s.aws/v1",
        "kind": "EC2NodeClass",
        "metadata": {"name": "mock"},
        "spec": {
            "amiFamily": "AL2023",
            "amiSelectorTerms": [{"id": fixtures["amiId"]}],
            "subnetSelectorTerms": [{"id": fixtures["subnetId"]}],
            "securityGroupSelectorTerms": [{"id": fixtures["securityGroupId"]}],
            "instanceProfile": fixtures["instanceProfile"],
        },
    }


def main():
    sys.stdout.write(yaml.safe_dump(nodeclass(json.load(sys.stdin)), sort_keys=False))


if __name__ == "__main__":
    main()
