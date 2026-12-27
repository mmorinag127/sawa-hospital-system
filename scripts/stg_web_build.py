"""Select a verified, unchanged web or agent image for manual staging builds."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from detect_stg_surfaces import affected_units


def build_inputs(component, env):
    keys = {
        "web": ("PORTAL_AUTH_PROXY_TARGET", "WORKER_URL", "GOOGLE_OAUTH_CLIENT_ID"),
        "agent": ("VERIFIED_BASE",),
    }[component]
    if not all(env.get(key) for key in keys):
        raise ValueError("missing staging build inputs")
    return hashlib.sha256(json.dumps([component, *(env[k] for k in keys)]).encode()).hexdigest()


def candidate(component, source, paths, status, descriptor, labels, fingerprint):
    if not re.fullmatch("[a-f0-9]{40}", source) or any(component in affected_units(p) for p in paths):
        return False
    revision = status.get("latestReadyRevisionName")
    if (not revision or not revision.startswith(("agent" if component == "agent" else "order-web") + "-stg-") or status.get("latestCreatedRevisionName") != revision
            or descriptor.get("metadata", {}).get("name") != revision):
        return False
    serving = [(t.get("revisionName"), t.get("percent")) for t in status.get("traffic", []) if t.get("percent")]
    return (serving == [(revision, 100)] and labels.get("sawa.git_sha") == source
            and labels.get("sawa.build_inputs") == fingerprint)


def main(component):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from stg_image_protection import require_context, cloud, command, REGION
    from registry_image_digest import resolve_image_digest
    from staging_db_target import image_config, _access_token, revision_image_digest

    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise ValueError("manual staging dispatch required")
    require_context()
    fingerprint = build_inputs(component, os.environ)
    print(f"build_inputs={fingerprint}")
    source = os.environ.get("PREVIOUS_WEB_SOURCE", "")
    if not source:
        return
    if not re.fullmatch("[a-f0-9]{40}", source):
        raise ValueError("invalid staging source")
    command(["git", "merge-base", "--is-ancestor", source, "HEAD"])
    paths = command(["git", "diff", "--no-renames", "--name-only", "-z", source, "HEAD"]).split("\0")
    paths = [p for p in paths if p]
    if any(component in affected_units(p) for p in paths):
        return
    name = "order-web-stg" if component == "web" else "agent-stg"
    service = cloud("run", "services", "describe", name, f"--region={REGION}")
    status = service["status"]
    revision = status["latestReadyRevisionName"]
    if not re.fullmatch(name + "-[a-z0-9-]+", revision):
        raise ValueError("invalid staging revision")
    descriptor = cloud("run", "revisions", "describe", revision, f"--region={REGION}")
    if component == "web" and len(descriptor["spec"]["containers"]) != 1:
        # First split release must build a new standalone Web image.
        return
    from stg_serving_image import serving_image
    expected = serving_image(service, descriptor, source, "frontend" if component == "web" else "agent-runtime")
    image = revision_image_digest(descriptor, name)
    if image != expected:
        raise ValueError("serving and recorded container digests differ")
    digest = resolve_image_digest(image)
    config = image_config(digest, "frontend" if component == "web" else "agent-runtime", _access_token())
    labels = config.get("Labels") or {}
    # An unchanged container may have survived multiple web revisions.
    built = labels.get("sawa.git_sha", "")
    if built != source:
        if not re.fullmatch("[a-f0-9]{40}", built):
            return
        command(["git", "merge-base", "--is-ancestor", built, source])
        paths = command(["git", "diff", "--no-renames", "--name-only", "-z", built, "HEAD"]).split("\0")
        paths = [path for path in paths if path]
    if candidate(component, built, paths, status, descriptor, labels, fingerprint):
        print(f"reuse={image}")


if __name__ == "__main__":
    main(sys.argv[1])
