"""Record verified serving image digests for a completed production rollout."""

import json
import os
from pathlib import Path

from hospital_release_context import require_context
from prod_image_protection import serving_images
from registry_image_digest import resolve_image_digest


def capture(expected, observed, *, run, attempt, sha):
    images = sorted({resolve_image_digest(image) for image in observed})
    if len(images) != 4 or images != sorted({resolve_image_digest(image) for image in expected}):
        raise ValueError("serving image digests differ from this release")
    return {"schema": 1, "run": str(run), "attempt": int(attempt), "sha": sha, "images": images}


def main():
    env = os.environ
    if require_context(env) != "prod":
        raise RuntimeError("production release context required")
    root = Path(env["RUNNER_TEMP"])
    producer = env.get("ARCHIVE_PRODUCER_IMAGE")
    if not producer:
        online = json.loads((root / "online-release.json").read_text())
        if (online["complete"] is not True or online["run"] != env["GITHUB_RUN_ID"]
                or online["source_sha"] != env["GITHUB_SHA"]):
            raise ValueError("completed matching online release receipt required")
        producer, = online["services"]["ocr-pipeline-prod"]["images"]
    expected = [producer, *(env[key] for key in (
        "ARCHIVE_WEB_IMAGE", "ARCHIVE_WORKER_IMAGE", "ARCHIVE_AGENT_IMAGE",
    ))]
    payload = capture(expected, serving_images(), run=env["GITHUB_RUN_ID"],
                      attempt=env["GITHUB_RUN_ATTEMPT"], sha=env["GITHUB_SHA"])
    with (root / "production-image-archive.json").open("x") as stream:
        json.dump(payload, stream, sort_keys=True)
        stream.write("\n")


if __name__ == "__main__":
    main()
