"""Export one public ECR image platform as a verified OCI archive for Kind."""

import hashlib
import json
import sys
import tarfile
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = "https://public.ecr.aws"
REPOSITORY = "karpenter/controller"
ACCEPT = ",".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, *args, **kwargs):
        redirected = super().redirect_request(request, *args, **kwargs)
        if (
            redirected
            and urlsplit(redirected.full_url).netloc
            != urlsplit(request.full_url).netloc
        ):
            redirected.remove_header("Authorization")
        return redirected


def fetch(url, token=None):
    # Fresh anonymous tokens avoid stale cached ECR authentication responses.
    separator = "&" if "?" in url else "?"
    request = Request(url + separator + urlencode({"cache": time.time_ns()}))
    request.add_header("Accept", ACCEPT)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    with build_opener(PublicRedirect()).open(request, timeout=120) as response:
        return response.read()


def save_blob(root, descriptor, payload):
    algorithm, digest = descriptor["digest"].split(":", 1)
    if algorithm != "sha256" or hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Public image content did not match its SHA256 digest")
    if len(payload) != descriptor["size"]:
        raise ValueError("Public image content did not match its declared size")
    (root / "blobs" / "sha256" / digest).write_bytes(payload)


def export_image(destination, architecture, version):
    query = urlencode(
        {"service": "public.ecr.aws", "scope": f"repository:{REPOSITORY}:pull"}
    )
    token = json.loads(fetch(f"{BASE}/token/?{query}"))["token"]
    endpoint = f"{BASE}/v2/{REPOSITORY}"
    index = json.loads(fetch(f"{endpoint}/manifests/{version}", token))
    descriptor = next(
        item
        for item in index["manifests"]
        if item.get("platform", {}).get("architecture") == architecture
        and item["platform"]["os"] == "linux"
    )
    manifest_bytes = fetch(f"{endpoint}/manifests/{descriptor['digest']}", token)
    manifest = json.loads(manifest_bytes)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        root = Path(temporary)
        (root / "blobs" / "sha256").mkdir(parents=True)
        save_blob(root, descriptor, manifest_bytes)
        for blob in [manifest["config"], *manifest["layers"]]:
            save_blob(root, blob, fetch(f"{endpoint}/blobs/{blob['digest']}", token))
        image_name = f"public.ecr.aws/{REPOSITORY}:{version}"
        descriptor["annotations"] = {
            "org.opencontainers.image.ref.name": image_name,
            "io.containerd.image.name": image_name,
        }
        (root / "index.json").write_text(
            json.dumps({"schemaVersion": 2, "manifests": [descriptor]})
        )
        (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        with tarfile.open(destination, "w") as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.add(path, arcname=str(path.relative_to(root)))
    sys.stdout.write(f"Prepared {image_name} ({architecture}) for Kind\n")


if __name__ == "__main__":
    export_image(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
