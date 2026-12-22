"""Protect the exact production rollback and candidate images before rollout."""

import argparse
import json
import os
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from hospital_production_preflight import cloud, revision_images
from hospital_release_context import PROJECT, REGION, require_context
from registry_image_digest import IMAGE, resolve_image_digest
from staging_db_target import NoRedirect, _access_token, read_http

SERVICES = ("worker-prod", "web-prod", "ocr-pipeline-prod", "agent-prod")
TAG_PREFIX = "prod-release-protected-"
TAG_API = "https://artifactregistry.googleapis.com/v1/"


def protected_tag_matches(name, version, token):
    status, raw = read_http(TAG_API + name, token)
    if status == 404:
        return False
    if status != 200:
        raise RuntimeError(f"production image protection tag read failed: HTTP {status}")
    tag = json.loads(raw)
    if not isinstance(tag, dict) or tag.get("name") != name or tag.get("version") != version:
        raise RuntimeError("production image protection tag mismatch")
    return True


def create_protected_tag(package, tag_id, version, token):
    request = Request(
        TAG_API + package + "/tags?tagId=" + tag_id,
        data=json.dumps({"version": version}).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            if response.status not in (200, 201):
                raise RuntimeError(f"production image protection tag create failed: HTTP {response.status}")
    except HTTPError as error:
        if error.code != 409:
            raise RuntimeError(f"production image protection tag create failed: HTTP {error.code}") from None
        # A concurrent create is allowed only if the readback proves the exact target.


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
    token = _access_token()
    tags = []
    for image in resolved:
        match = IMAGE.fullmatch(image)
        if not match or not match[3]:
            raise RuntimeError("production image protection requires a resolved digest")
        package = f"projects/{PROJECT}/locations/{REGION}/repositories/backend/packages/{match[1]}"
        tag_id = TAG_PREFIX + match[3].removeprefix("sha256:")
        version = package + "/versions/" + match[3]
        name = package + "/tags/" + tag_id
        exists = protected_tag_matches(name, version, token)
        tags.append((package, tag_id, version, name, exists, image))
    for package, tag_id, version, name, exists, image in tags:
        if not exists:
            create_protected_tag(package, tag_id, version, token)
        if (not protected_tag_matches(name, version, token)
                or resolve_image_digest(image.split("@", 1)[0] + ":" + tag_id) != image):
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
