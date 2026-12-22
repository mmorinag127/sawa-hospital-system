"""Check isolated candidate evidence without authorizing a production mutation."""

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re

from hospital_production_preflight import cloud, migration_source_digest, revision_images, require_database_restore_rehearsal
from hospital_release_context import REGION
from local_receipt_signing import verify_signed
from prod_image_protection import SERVICES, TAG_PREFIX
from registry_image_digest import IMAGE, resolve_image_digest

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/release-evidence/database-restore-rehearsal.json"
OBSERVATIONS = (
    "worker_catalog_orders_and_http_health",
    "web_worker_agent_portal_session",
    "agent_db_backed_configuration",
)
EXPECTED_ROLES = {
    "web-prod": {"frontend"},
    "agent-prod": {"agent-runtime"},
    "worker-prod": {"backend"},
    "ocr-pipeline-prod": {"ocr-pipeline"},
}
REVISION_SERVER_ANNOTATIONS = {
    "run.googleapis.com/client-name", "run.googleapis.com/client-version",
    "run.googleapis.com/ingress", "run.googleapis.com/operation-id", "serving.knative.dev/creator",
}
REVISION_RUNTIME_ANNOTATIONS = {
    "autoscaling.knative.dev/maxScale", "autoscaling.knative.dev/minScale",
    "run.googleapis.com/cloudsql-instances", "run.googleapis.com/cpu-throttling",
    "run.googleapis.com/sessionAffinity",
}


def candidate_containers(service, revision, images):
    """Replace only container images from a verified immutable revision."""
    containers = deepcopy(revision["spec"]["containers"])
    if len(containers) != len(EXPECTED_ROLES[service]):
        raise ValueError("unexpected original container count: " + service)
    seen = set()
    for container in containers:
        original = IMAGE.fullmatch(container["image"])
        if not original or original[1] not in EXPECTED_ROLES[service] or original[1] in seen:
            raise ValueError("unexpected original container role: " + service)
        role = original[1]
        if role == "agent-runtime" and container.get("name") != role:
            raise ValueError("original agent container identity differs")
        seen.add(role)
        container["image"] = images[role]
    return containers


def candidate_service_spec(descriptor, revision, images, candidate_name):
    """Build a new revision template while leaving the serving revision at 100%."""
    service = descriptor["metadata"]["name"]
    original = revision["metadata"]["name"]
    if (not candidate_name.startswith(service + "-") or candidate_name == original
            or not re.fullmatch(r"[a-z][a-z0-9-]{1,61}[a-z0-9]", candidate_name)):
        raise ValueError("new candidate revision name required")
    if descriptor["status"]["latestReadyRevisionName"] != original:
        raise ValueError("service template does not identify the original revision")
    traffic = descriptor["status"]["traffic"]
    if traffic != [{"percent": 100, "revisionName": original}]:
        raise ValueError("exact original traffic without candidate tags required")
    spec = deepcopy(descriptor["spec"])
    template = spec["template"]
    target = deepcopy(revision["spec"])
    original_containers = template["spec"]["containers"]
    if len(original_containers) == len(target["containers"]) == 1 and "name" not in original_containers[0]:
        target["containers"][0].pop("name", None)
    if target != template["spec"] or any(
        revision["metadata"]["annotations"].get(key) != value
        for key, value in template["metadata"].get("annotations", {}).items()
    ):
        raise ValueError("service runtime template drifted from original revision")
    rebuilt = candidate_containers(service, revision, images)
    for container, transformed in zip(original_containers, rebuilt, strict=True):
        container["image"] = transformed["image"]
    template["metadata"]["name"] = candidate_name
    spec["traffic"] = deepcopy(traffic)
    return spec


def disabled_recovery_service(descriptor, revision, images, candidate_name):
    """Recreate the recorded runtime without reopening or routing to it."""
    metadata = descriptor["metadata"]
    service = metadata["name"]
    if service == "ocr-pipeline-prod":
        raise ValueError("retained original OCR image must not be rebuilt")
    settings = metadata["annotations"]
    if (settings.get("run.googleapis.com/scalingMode") != "manual"
            or str(settings.get("run.googleapis.com/manualInstanceCount")) != "0"
            or not metadata.get("resourceVersion")):
        raise ValueError("disabled, versioned service required")
    original = revision["metadata"]
    if original["labels"]["serving.knative.dev/service"] != service:
        raise ValueError("recorded runtime belongs to a different service")
    if (not candidate_name.startswith(service + "-") or candidate_name == original["name"]
            or not re.fullmatch(r"[a-z][a-z0-9-]{1,61}[a-z0-9]", candidate_name)):
        raise ValueError("new candidate revision name required")
    annotations = original["annotations"]
    if set(annotations) - REVISION_RUNTIME_ANNOTATIONS - REVISION_SERVER_ANNOTATIONS:
        raise ValueError("unreviewed original revision annotations")
    traffic = descriptor["status"]["traffic"]
    if len(traffic) != 1 or set(traffic[0]) != {"revisionName", "percent"} or traffic[0]["percent"] != 100:
        raise ValueError("one explicit existing traffic target required")
    template_spec = deepcopy(revision["spec"])
    template_spec["containers"] = candidate_containers(service, revision, images)
    return {
        "apiVersion": descriptor["apiVersion"], "kind": descriptor["kind"],
        "metadata": {key: deepcopy(metadata[key]) for key in (
            "name", "resourceVersion", "labels", "annotations",
        ) if key in metadata},
        "spec": {
            **deepcopy(descriptor["spec"]),
            "template": {
                "metadata": {
                    "name": candidate_name,
                    "annotations": {key: value for key, value in annotations.items()
                                    if key in REVISION_RUNTIME_ANNOTATIONS},
                    "labels": {"sawa-rebuilt-recovery": "true"},
                },
                "spec": template_spec,
            },
            "traffic": deepcopy(traffic),
        },
    }


def current_originals():
    result = {}
    for service in SERVICES:
        descriptor = cloud("run", "services", "describe", service, "--region=" + REGION)
        live = [row for row in descriptor["status"]["traffic"] if row.get("percent")]
        if len(live) != 1 or live[0]["percent"] != 100:
            raise ValueError("single serving revision required: " + service)
        name = live[0]["revisionName"]
        revision = cloud("run", "revisions", "describe", name, "--region=" + REGION)
        metadata = revision["metadata"]
        if (metadata["labels"]["serving.knative.dev/service"] != service or metadata.get("deletionTimestamp")
                or not any(row["type"] == "Ready" and row["status"] == "True"
                           for row in revision["status"]["conditions"])):
            raise ValueError("original revision is not ready: " + service)
        result[service] = dict(revision=name, uid=metadata["uid"], images=revision_images(revision))
    return result


def verify_candidate(envelope, *, recorded_originals=None):
    payload = verify_signed(envelope)
    require_database_restore_rehearsal()
    db = verify_signed(json.loads(EVIDENCE.read_text()))
    if (payload["kind"] != "isolated-rebuilt-candidate-evidence-v1"
            or not re.fullmatch(r"[0-9a-f]{40}", payload["source_revision"])
            or payload["migration_source_sha256"] != migration_source_digest(ROOT)
            or payload["snapshot_sha256"] != db["dump_sha256"]
            or any(not re.fullmatch(r"[0-9a-f]{64}", payload["observations"][key]) for key in OBSERVATIONS)):
        raise ValueError("candidate evidence is not bound to the verified restore")
    if recorded_originals is None:
        originals = current_originals()
    else:
        if set(recorded_originals) != set(SERVICES):
            raise ValueError("restore record does not contain the complete original service set")
        originals = {name: {key: target[key] for key in ("revision", "uid", "images")}
                     for name, target in recorded_originals.items()}
    if payload["originals"] != originals:
        raise ValueError("production originals do not match candidate evidence")
    images = payload["candidate_images"]
    if (set(images) != {"frontend", "backend", "agent-runtime", "ocr-pipeline"}
            or [images["ocr-pipeline"]] != originals["ocr-pipeline-prod"]["images"]
            or any(images[key] in originals[service]["images"] for key, service in (
                ("backend", "worker-prod"), ("frontend", "web-prod"), ("agent-runtime", "agent-prod")))):
        raise ValueError("candidate roles or original references do not match")
    repo = cloud("artifacts", "repositories", "describe", "backend", "--location=" + REGION)
    policy = repo.get("cleanupPolicies", {}).get("keep-explicit-prod-release", {})
    if policy.get("action") != "KEEP" or policy.get("condition") != {
        "tagState": "TAGGED", "tagPrefixes": [TAG_PREFIX],
    }:
        raise ValueError("candidate retention policy is missing")
    for role, image in images.items():
        match = IMAGE.fullmatch(image)
        if not match or match[1] != role or not match[3]:
            raise ValueError("candidate role requires its immutable registry digest")
        repository, digest = image.split("@sha256:", 1)
        if (resolve_image_digest(image) != image
                or resolve_image_digest(repository + ":" + TAG_PREFIX + digest) != image):
            raise ValueError("candidate registry digest or protection tag differs")
    for service, original in originals.items():
        revision = cloud("run", "revisions", "describe", original["revision"], "--region=" + REGION)
        metadata = revision["metadata"]
        if (metadata["uid"] != original["uid"] or metadata.get("deletionTimestamp")
                or metadata["labels"]["serving.knative.dev/service"] != service
                or revision_images(revision) != original["images"]):
            raise ValueError("original revision changed before candidate planning")
        if recorded_originals is None:
            descriptor = cloud("run", "services", "describe", service, "--region=" + REGION)
            candidate_service_spec(descriptor, revision, images, service + "-rebuilt-validation")
        else:
            candidate_containers(service, revision, images)
    return images


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    verify_candidate(json.loads(args.receipt.read_text()))
    print("Isolated rebuilt candidate evidence verified; no traffic or database changed")
