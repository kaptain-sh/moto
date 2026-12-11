"""Read AL2023 nodeadm registration settings without running bootstrap scripts.

MIME shell parts are not executed. Only NodeConfig registration/resource settings
are modeled; successful parsing does not validate real TLS, IAM, CNI, or startup.
MaxPodsExpression and enabled feature gates other than InstanceIdNodeName fail
explicitly rather than silently producing nodes with different registration data.
"""

import base64
import binascii
import copy
import ipaddress
import re
import shlex
from email import policy
from email.parser import BytesParser
from typing import Any
from urllib.parse import urlsplit

NODECONFIG_TYPE = "application/node.eks.aws"
EFFECTS = {"NoSchedule", "PreferNoSchedule", "NoExecute"}
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESOURCE_FLAGS = {
    "max-pods": "maxPods",
    "pods-per-core": "podsPerCore",
    "kube-reserved": "kubeReserved",
    "system-reserved": "systemReserved",
    "eviction-hard": "evictionHard",
}


class KubeletConfig(dict[str, Any]):
    """Internal CLI provenance; no simulator fields are added to NodeConfig."""

    def __init__(self, values: dict[str, Any]):
        super().__init__(values)
        self.cli_map_overrides: set[str] = set()


def _decode(value: str, description: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{description} must be a nonempty base64 string")
    try:
        return base64.b64decode(
            value.replace("\r", "").replace("\n", ""), validate=True
        )
    except (ValueError, binascii.Error) as error:
        raise ValueError(f"{description} is not valid base64") from error


def _mapping(value: Any, description: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ValueError(f"{description} must be a mapping with string keys")
    return value


def _merge(left: dict[str, Any], right: dict[str, Any], path=()) -> dict[str, Any]:
    merged = copy.deepcopy(left)
    for key, value in right.items():
        location = (*path, key)
        previous = merged.get(key)
        if location == ("kubelet", "flags"):
            if not isinstance(value, list) or not isinstance(previous or [], list):
                raise ValueError("NodeConfig kubelet.flags must be a list")
            merged[key] = copy.deepcopy((previous or []) + value)
        elif isinstance(previous, dict) and isinstance(value, dict):
            merged[key] = _merge(previous, value, location)
        else:
            # nodeadm appends Flags only; other arrays use the later value.
            merged[key] = copy.deepcopy(value)
    return merged


def _read_nodeconfig(payload: bytes) -> dict[str, Any]:
    import yaml

    try:
        document = yaml.safe_load(payload.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError("UserData contains malformed NodeConfig YAML") from error
    document = _mapping(document, "NodeConfig")
    if (
        document.get("apiVersion") != "node.eks.aws/v1alpha1"
        or document.get("kind") != "NodeConfig"
    ):
        raise ValueError("Only node.eks.aws/v1alpha1 NodeConfig bootstrap is supported")
    return _mapping(document.get("spec"), "NodeConfig spec")


def _validate_cluster(spec: dict[str, Any]) -> None:
    cluster = _mapping(spec.get("cluster"), "NodeConfig cluster")
    name = cluster.get("name")
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", name
    ):
        raise ValueError("NodeConfig cluster.name must be a valid EKS cluster name")
    endpoint = cluster.get("apiServerEndpoint")
    if not isinstance(endpoint, str):
        raise ValueError("NodeConfig cluster.apiServerEndpoint is required")
    try:
        parsed = urlsplit(endpoint)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        )
        valid = valid and parsed.port != 0 and not parsed.query and not parsed.fragment
        if valid:
            try:
                ipaddress.ip_address(parsed.hostname)
            except ValueError:
                valid = len(parsed.hostname) <= 253 and all(
                    DNS_LABEL.fullmatch(p) for p in parsed.hostname.split(".")
                )
    except ValueError as error:
        raise ValueError("NodeConfig cluster.apiServerEndpoint is invalid") from error
    if not valid:
        raise ValueError(
            "NodeConfig cluster.apiServerEndpoint must be an HTTPS endpoint"
        )
    if not _decode(
        cluster.get("certificateAuthority"), "NodeConfig certificateAuthority"
    ):
        raise ValueError(
            "NodeConfig certificateAuthority must not decode to empty content"
        )
    try:
        cidr = cluster["cidr"]
        if not isinstance(cidr, str) or "/" not in cidr:
            raise ValueError("CIDR is required")
        ipaddress.ip_network(cidr, strict=False)
    except (KeyError, ValueError) as error:
        raise ValueError("NodeConfig cluster.cidr must be a valid CIDR") from error


def parse_user_data(encoded: str) -> dict[str, Any]:
    """Return merged NodeConfig spec from EC2's base64 DescribeInstanceAttribute."""
    payload = _decode(encoded, "EC2 UserData")
    if not payload:
        raise ValueError("EC2 UserData must not be empty")
    message = BytesParser(policy=policy.default).parsebytes(payload)
    mime = payload.lstrip().lower().startswith((b"mime-version:", b"content-type:"))
    if mime:
        if not message.is_multipart() or message.defects:
            raise ValueError("UserData is not a valid MIME multipart archive")
        parts = [
            part.get_payload(decode=True)
            for part in message.iter_parts()
            if part.get_content_type() == NODECONFIG_TYPE
        ]
        if not parts or any(part is None for part in parts):
            raise ValueError(
                "MIME UserData must contain an application/node.eks.aws part"
            )
    else:
        parts = [payload]
    spec: dict[str, Any] = {}
    for part in parts:
        spec = _merge(spec, _read_nodeconfig(part))
    _validate_cluster(spec)
    kubelet_settings(spec)
    return spec


def _qualified_name(value: str) -> bool:
    if not isinstance(value, str):
        return False
    prefix, separator, name = value.rpartition("/")
    if not separator:
        name = value
    elif (
        len(prefix) > 253
        or not prefix
        or not all(DNS_LABEL.fullmatch(p) for p in prefix.split("."))
    ):
        return False
    return bool(NAME.fullmatch(name))


def _pairs(value: str, delimiter: str = "=") -> dict[str, str]:
    if not value:
        return {}
    pairs = {}
    for entry in value.split(","):
        key, found, item = entry.partition(delimiter)
        if not found or not key:
            raise ValueError(f"Invalid kubelet map entry: {entry}")
        pairs[key] = item
    return pairs


def _validate_labels(labels: dict[str, str]) -> None:
    for key, value in labels.items():
        if not _qualified_name(key) or (value and not NAME.fullmatch(value)):
            raise ValueError(f"Invalid node label: {key}={value}")


def _validate_taints(taints: Any) -> list[dict[str, str]]:
    if not isinstance(taints, list):
        raise ValueError("registerWithTaints must be a list")
    seen = set()
    result = []
    for taint in taints:
        item = _mapping(taint, "Taint")
        key, value, effect = item.get("key"), item.get("value", ""), item.get("effect")
        if (
            not _qualified_name(key)
            or not isinstance(value, str)
            or (value and not NAME.fullmatch(value))
        ):
            raise ValueError("Taint key or value is invalid")
        if (
            not isinstance(effect, str)
            or effect not in EFFECTS
            or (key, effect) in seen
        ):
            raise ValueError("Taint effect is invalid or duplicated")
        seen.add((key, effect))
        result.append({"key": key, "value": value, "effect": effect})
    return result


def _taint_flag(value: str) -> list[dict[str, str]]:
    parsed = []
    for raw in value.split(",") if value else []:
        text, colon, effect = raw.rpartition(":")
        if not colon:
            raise ValueError("Registration taints require an effect")
        key, _, item = text.partition("=")
        parsed.append({"key": key, "value": item, "effect": effect})
    return _validate_taints(parsed)


def _flags(kubelet: dict[str, Any]):
    flags = kubelet.get("flags", [])
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError("NodeConfig kubelet.flags must be a list of strings")
    try:
        tokens = [token for flag in flags for token in shlex.split(flag)]
    except ValueError as error:
        raise ValueError("Malformed quoting in kubelet flags") from error
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("--"):
            raise ValueError("Kubelet flags must start with --")
        name, equals, value = token[2:].partition("=")
        if not equals:
            if index >= len(tokens) or tokens[index].startswith("--"):
                raise ValueError(f"Kubelet flag --{name} requires a value")
            value = tokens[index]
            index += 1
        yield name, value


def _integer(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{field} must be a nonnegative integer")
    try:
        number = int(value)
    except ValueError as error:
        raise ValueError(f"{field} must be a nonnegative integer") from error
    if number < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return number


def _validate_resource_config(config: dict[str, Any]) -> None:
    for field in ("maxPods", "podsPerCore"):
        if field in config and (type(config[field]) is not int or config[field] < 0):
            raise ValueError(f"{field} must be a nonnegative integer")
    for field in ("kubeReserved", "systemReserved", "evictionHard"):
        if field in config:
            values = _mapping(config[field], field)
            if not all(isinstance(value, str) and value for value in values.values()):
                raise ValueError(f"{field} values must be nonempty strings")


def _validate_nodeadm_options(spec: dict[str, Any], kubelet: dict[str, Any]) -> None:
    if kubelet.get("maxPodsExpression") not in (None, ""):
        raise ValueError("NodeConfig kubelet.maxPodsExpression is not supported")
    features = _mapping(spec.get("featureGates", {}), "NodeConfig featureGates")
    for name, enabled in features.items():
        if type(enabled) is not bool:
            raise ValueError("NodeConfig featureGates values must be booleans")
        if enabled and name != "InstanceIdNodeName":
            raise ValueError(f"Unsupported enabled nodeadm feature gate: {name}")


def kubelet_settings(
    spec: dict[str, Any],
) -> tuple[dict[str, str], list[dict[str, str]], KubeletConfig, str | None]:
    """Resolve supported kubelet flags after NodeConfig merging, without NA knowledge."""
    kubelet = _mapping(spec.get("kubelet", {}), "NodeConfig kubelet")
    _validate_nodeadm_options(spec, kubelet)
    config = KubeletConfig(
        copy.deepcopy(_mapping(kubelet.get("config", {}), "NodeConfig kubelet.config"))
    )
    _validate_resource_config(config)
    taints = _validate_taints(config.get("registerWithTaints", []))
    labels: dict[str, str] = {}
    hostname = None
    for name, value in _flags(kubelet):
        if name == "node-labels":
            labels.update(_pairs(value))
        elif name == "register-with-taints":
            taints = _taint_flag(value)
            config["registerWithTaints"] = taints
        elif name == "hostname-override":
            if (
                not value
                or len(value) > 253
                or not all(DNS_LABEL.fullmatch(p) for p in value.split("."))
            ):
                raise ValueError("hostname-override must be a DNS subdomain")
            hostname = value
        elif name in RESOURCE_FLAGS:
            field = RESOURCE_FLAGS[name]
            if name in ("max-pods", "pods-per-core"):
                config[field] = _integer(value, field)
            else:
                if field not in config.cli_map_overrides:
                    config[field] = {}
                    config.cli_map_overrides.add(field)
                config[field].update(
                    _pairs(value, "<" if name == "eviction-hard" else "=")
                )
        else:
            raise ValueError(f"Unsupported kubelet flag: --{name}")
    _validate_labels(labels)
    _validate_resource_config(config)
    return labels, taints, config, hostname
