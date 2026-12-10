# AWS autoscaler development on Kind with AL2023 bootstrap

Run the same autoscaler image and AWS code path locally and in EKS. The environment supplies mock AWS APIs and simulates the node-side AL2023/nodeadm registration contract. The autoscaler uses normal EC2 APIs and normal NodeConfig user-data; it does not need a test-only provisioner, bridge-specific tags, or a Karpenter compatibility mode.

The base is controller-neutral. Karpenter AWS is an optional, unmodified reference controller.

## Start the base

Prerequisites: Docker, Kind, kubectl, curl, and Python 3.10+. Helm 3+ is needed only for the optional Karpenter reference.

```bash
./examples/karpenter-kind/scripts/up.sh
./examples/karpenter-kind/scripts/smoke-bootstrap.sh
```

`up.sh` builds this checkout's Moto image, creates one isolated Kind control-plane node, deploys Moto/bridge/KWOK, and seeds synthetic EKS/EC2/IAM resources. It does **not** install an autoscaler or Karpenter CRDs.

State is under `examples/karpenter-kind/.state/<lab-name>/` (ignored by Git):

- `kubeconfig`: dedicated Kind access; the host's default kubeconfig is unchanged.
- `aws.json`: cluster name, region, endpoint/CA, service CIDR, AMI/subnet/security-group/profile/role IDs.
- `evidence/`: build, bootstrap, controller, and lifecycle snapshots.

The default name is `moto-karpenter`; set `MOTO_LAB_NAME` consistently to choose another DNS-label name. Startup refuses an existing named cluster. For failed partial startup, inspect evidence, run `down.sh`, then retry.

## Deploy the new autoscaler

Deploy its production image, CRDs, and normal node-pool configuration using the dedicated kubeconfig. Supply resource IDs from `aws.json` and normal SDK configuration appropriate to the test environment:

| Configuration | Kind lab | Real EKS |
| --- | --- | --- |
| AWS endpoint | `http://moto.moto-lab.svc:5000` | SDK default AWS endpoints |
| Credentials | Dummy `AWS_ACCESS_KEY_ID=testing`, `AWS_SECRET_ACCESS_KEY=testing` | Normal workload identity / IAM credential chain |
| Region / cluster / resources | Values from `aws.json` | Actual deployment values |
| EC2 bootstrap output | Standard AL2023 NodeConfig | The same standard AL2023 NodeConfig |
| Node registration | Bridge + KWOK | Actual nodeadm + kubelet |

`AWS_ENDPOINT_URL` works for the reference controller's SDK v2; use your SDK's equivalent endpoint configuration if different. Disable IMDS discovery in this local environment. These are deployment settings, not branches in provisioning logic.

```bash
export KUBECONFIG="$PWD/examples/karpenter-kind/.state/moto-karpenter/kubeconfig"
# Install the new controller's production manifests/chart and normal CRs.
kubectl get pods -A
```

A standard launch must include `node.eks.aws/v1alpha1` `NodeConfig`, either directly or in MIME `application/node.eks.aws` parts. Its cluster name, API endpoint and CA must match the simulated EKS metadata, and its service CIDR must be valid. The bridge reads user-data through `DescribeInstanceAttribute(userData)`, so both RunInstances and LaunchTemplate/CreateFleet work.

Node labels, registration taints, hostname overrides, maxPods/podsPerCore, kube/system reservations and memory eviction thresholds come from normal kubelet configuration. No Karpenter labels or taints are invented. The bridge's own ownership label and KWOK annotation are added internally and are not required in autoscaler requests. EC2 tags are not required: each lab has a dedicated Moto server/region.

## Optional Karpenter reference

To verify the provider path with an existing controller:

```bash
./examples/karpenter-kind/scripts/karpenter.sh
./examples/karpenter-kind/scripts/smoke.sh
```

The helper installs unmodified Karpenter AWS v1.15.4, its CRDs, and a normal AL2023 EC2NodeClass/NodePool using synthetic resource IDs. Karpenter generates its own NodeConfig; the bridge consumes that output without reading NodeClaims. Drift handling remains enabled.

Before deploying a different autoscaler in this same lab, remove the reference release or scale it to zero:

```bash
kubectl -n karpenter scale deployment karpenter --replicas=0
```

Do not run two autoscalers managing the same supply simultaneously.

## What is validated

`smoke-bootstrap.sh` exercises the controller-neutral base:

1. Launch two **untagged** instances using normal RunInstances and CreateFleet requests.
2. Supply standard NodeConfig with ordinary example labels/taints and explicit kubelet reservations.
3. Verify two Ready nodes with matching providerIDs, native registration metadata, expected resources, and scheduled Pods.
4. Terminate instances through EC2 and verify the bridge removes the nodes.

This test proves AWS API-to-Node bootstrap compatibility without any autoscaler installed; it does not claim to test a new autoscaler's decision logic.

The optional `smoke.sh` exercises Karpenter's full lifecycle: Pending Pods → CreateFleet → Ready NodeClaims/Nodes → scheduling → workload scaled to zero → consolidation/TerminateInstances → no remaining Nodes/NodeClaims. It also checks preserved security groups and absence of unexpected drift. Its NodeClaim assertions belong only to that reference test, not to the base or bridge.

## Runtime architecture

All infrastructure controllers are pinned to the real Kind control-plane node:

| Component | Location / role |
| --- | --- |
| Moto | `moto-lab` Deployment; synthetic AWS state in memory |
| Bridge | `moto-lab` Deployment; polls EC2 and interprets supported NodeConfig |
| KWOK | `kube-system` Deployment; simulates Node/Pod status |
| API server / etcd / scheduler | Real Kind control plane |
| Optional Karpenter | `karpenter` Deployment |
| Simulated nodes | API objects; no machines or kubelets |
| Workload Pods on simulated nodes | Scheduled by Kubernetes; status maintained by KWOK, containers do not execute |

Pinned components: Kubernetes `kindest/node:v1.34.0`, KWOK `v0.8.0`, optional Karpenter `v1.15.4`. Moto is built from this checkout. The public Karpenter image is imported as a digest-verified, single-platform OCI archive without touching credential stores.

Moto EKS normally returns synthetic cluster endpoint/CA values. The opt-in server settings `MOTO_EKS_CLUSTER_ENDPOINT` and `MOTO_EKS_CLUSTER_CA` let this lab return the real Kind in-cluster endpoint and base64 CA. With those settings absent, normal Moto behavior is unchanged.

## Scope and limits

- The supported node-side contract is **AL2023/nodeadm**, not arbitrary AMI or shell execution. Ordered NodeConfigs merge using nodeadm's field rules; recognized kubelet flags are interpreted, unsupported flags/formats fail explicitly. MIME shell parts are not executed.
- `InstanceIdNodeName` is the supported nodeadm feature gate; other enabled gates and nonempty `maxPodsExpression` fail explicitly. Add the corresponding environment behavior when needed instead of changing the autoscaler to avoid normal production settings.
- Cluster endpoint/CA consistency is checked, but real IAM authentication, TLS bootstrap and authorization are not exercised.
- CPU/ENI and memory mapping approximate EKS defaults and honor the supported kubelet reservations. Disk remains a fixed 20 GiB/17 GiB fixture; GPU/device resources are not implemented.
- This example uses one CPU type, on-demand, one region/AZ, and explicit mock AMI IDs. Additional discovery/SSM/Spot APIs must be covered when used by the new autoscaler.
- The reference controller uses bundled prices and disables NodeClass permission DryRun; these exclusions do not require changing its binary.
- There is no real AMI boot, CNI/CSI, container runtime or workload execution. A successful mock suite is not proof that a release boots or authenticates on real EKS; retain a small real-environment integration suite for those boundaries.
- Moto state is in memory. After a Moto reset/restart, reseed and reconcile or recreate the lab.
- TODO: add required capacity/throttling/retry/idempotency and failed-registration scenarios as the autoscaler implements them.

## Stop and inspect

```bash
./examples/karpenter-kind/scripts/down.sh
```

Only the locally owned named Kind cluster is removed; evidence and cached downloads remain. Existing clusters are preserved. Controller failures and unsupported bootstrap are visible in the bridge log.

## Development checks

After installing `requirements-dev.txt` into a virtual environment:

```bash
pytest -q tests/test_ec2/test_fleet_security_groups.py tests/test_ec2/test_fleets.py
pytest -q tests/test_karpenter_kind_bridge examples/karpenter-kind/fixtures/tests tests/test_eks
ruff check examples/karpenter-kind tests/test_karpenter_kind_bridge
ruff format --check examples/karpenter-kind tests/test_karpenter_kind_bridge
bash -n examples/karpenter-kind/scripts/*.sh
```

Repository-wide build/test entry points remain `python -m build` and `make test`.

## Architecture and product review

The concrete gap in a label-driven bridge is that it can fabricate healthy nodes even when the real node bootstrap output is wrong. Consuming normal NodeConfig and checking its cluster identity catches that class of error and keeps simulation-specific behavior out of the autoscaler.

One dedicated Moto endpoint, one polling bridge, KWOK, and a single Kind node are sufficient. No per-autoscaler adapter, new production API, custom bootstrap schema, message bus, persistence platform, or general shell interpreter is needed.

The base now starts without Karpenter; reference users run the explicit helper. Existing production autoscaler binaries and configuration schemas need no test-only changes. Normal environment credentials/endpoints/resource IDs differ as expected. Moto's public APIs retain their defaults, apart from the fleet security-group correctness fix.
