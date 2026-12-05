"""Protect the exact production rollback and candidate images before rollout."""

import argparse
import json
import os
import subprocess

from hospital_production_preflight import cloud, revision_images
from hospital_release_context import PROJECT, REGION, require_context
from registry_image_digest import resolve_image_digest

SERVICES = ("worker-prod", "web-prod", "ocr-pipeline-prod")
TAG_PREFIX = "prod-release-protected-"


def protect_images(images):
    repository = cloud("artifacts", "repositories", "describe", "backend", "--location=" + REGION)
    policy = repository.get("cleanupPolicies", {}).get("keep-explicit-prod-release", {})
    if (policy.get("action") != "KEEP"
            or policy.get("condition") != {"tagState": "TAGGED", "tagPrefixes": [TAG_PREFIX]}):
        raise RuntimeError("production image retention policy does not match")
    # Resolve every image first, so one missing original cannot leave a partial set.
    resolved = sorted({resolve_image_digest(image) for image in images})
    if not resolved:
        raise RuntimeError("no production images selected")
    for image in resolved:
        repository_image, digest = image.split("@sha256:", 1)
        tag = repository_image + ":" + TAG_PREFIX + digest
        subprocess.run(["gcloud", "artifacts", "docker", "tags", "add", image, tag,
                        "--project=" + PROJECT, "--quiet"], check=True)
        if resolve_image_digest(tag) != image:
            raise RuntimeError("production image protection tag mismatch")


def serving_images():
    for service in SERVICES:
        descriptor = cloud("run", "services", "describe", service, "--region=" + REGION)
        live = [row for row in descriptor["status"]["traffic"] if row.get("percent")]
        if len(live) != 1 or live[0]["percent"] != 100:
            raise RuntimeError("a single serving production revision is required: " + service)
        revision = cloud("run", "revisions", "describe", live[0]["revisionName"], "--region=" + REGION)
        if revision["metadata"].get("labels", {}).get("serving.knative.dev/service") != service:
            raise RuntimeError("production image service mismatch: " + service)
        images = revision_images(revision)
        if not images or not all(images):
            raise RuntimeError("production revision image missing: " + service)
        yield from images


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serving", action="store_true")
    parser.add_argument("images", nargs="+")
    args = parser.parse_args()
    if (require_context(os.environ) != "prod"
            or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != os.environ["GITHUB_SHA"]
            or [entry["account"] for entry in cloud("auth", "list", "--filter=status:ACTIVE")]
            != [f"sawa-github-deploy-prod@{PROJECT}.iam.gserviceaccount.com"]):
        raise RuntimeError("exact production release identity required")
    evidence = os.environ.get("REBUILT_RETENTION_EVIDENCE", "")
    if evidence:
        if not args.serving or os.environ.get("ROLLBACK_STRATEGY") != "restore_database":
            raise RuntimeError("rebuilt retention requires an explicit database restore release")
        from verify_rebuilt_rollback_candidate import verify_candidate

        originals = list(verify_candidate(json.loads(evidence)).values())
    else:
        originals = list(serving_images()) if args.serving else []
    protect_images([*originals, *args.images])
    print("Production image manifests and retention tags verified")


if __name__ == "__main__":
    main()
