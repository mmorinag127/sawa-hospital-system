"""Supply BuildKit cache hints only. Never authorize skipping a deployment."""
import re
import subprocess
import sys

from stg_serving_image import PREFIX, describe

SERVICES = {"backend": "worker-stg", "ocr-pipeline": "ocr-pipeline-stg"}


def cache_image(component, service, revision):
    name = SERVICES[component]
    status = service["status"]
    ready = status["latestReadyRevisionName"]
    traffic = [(t.get("revisionName"), t.get("percent")) for t in status["traffic"] if t.get("percent")]
    containers = revision["spec"]["containers"]
    if (service["metadata"]["name"] != name or not ready.startswith(name + "-")
            or revision["metadata"]["name"] != ready or status["latestCreatedRevisionName"] != ready
            or traffic != [(ready, 100)] or len(containers) != 1):
        return None
    image = containers[0]["image"]
    if (image == revision["status"]["imageDigest"]
            and re.fullmatch(re.escape(PREFIX + component) + r"@sha256:[0-9a-f]{64}", image)):
        return image
    return None


def main(component):
    try:
        service = describe("services", SERVICES[component])
        revision = describe("revisions", service["status"]["latestReadyRevisionName"])
        image = cache_image(component, service, revision)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.CalledProcessError):
        image = None
    if image:
        print(image)
    else:
        print(f"No verified {component} cache, building without it", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1])
