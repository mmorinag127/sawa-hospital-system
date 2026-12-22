"""Resolve a pinned image from the last successful web deployment, never a tag."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PREFIX = "asia-northeast2-docker.pkg.dev/sawahospitalsystem/backend/"


def serving_image(service, revision, source, component):
    if not re.fullmatch("[0-9a-f]{40}", source) or component not in ("frontend", "agent-runtime"):
        raise ValueError("invalid deployment source or component")
    expected = "agent-stg" if component == "agent-runtime" else "order-web-stg"
    status = service["status"]
    name = revision["metadata"]["name"]
    traffic = [(t.get("revisionName"), t.get("percent")) for t in status["traffic"] if t.get("percent")]
    if (service["metadata"]["name"] != expected or not name.startswith(expected + "-")
            or traffic != [(name, 100)] or status["latestReadyRevisionName"] != name
            or status["latestCreatedRevisionName"] != name):
        raise ValueError("staging traffic or revision mismatch")
    labels = revision["metadata"]["annotations"]
    if labels["sawa.dev/source"] != source:
        raise ValueError("staging source mismatch")
    images = [c["image"] for c in revision["spec"]["containers"]
              if (c.get("name") == "agent-runtime" if component == "agent-runtime" else c.get("ports"))]
    if (len(revision["spec"]["containers"]) != 1 or len(images) != 1 or not re.fullmatch(re.escape(PREFIX + component) + r"@sha256:[a-f0-9]{64}", images[0])
            or labels["sawa.dev/" + component] != images[0]):
        raise ValueError("staging digest mismatch")
    return images[0]


def describe(kind, name):
    return json.loads(subprocess.check_output(["gcloud", "run", kind, "describe", name,
        "--project=sawahospitalsystem", "--region=asia-northeast2", "--format=json"]))


if __name__ == "__main__":
    service = describe("services", "agent-stg" if sys.argv[1] == "agent-runtime" else "order-web-stg")
    revision = describe("revisions", service["status"]["latestReadyRevisionName"])
    image = serving_image(service, revision, os.environ["PREVIOUS_WEB_SOURCE"], sys.argv[1])
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"image={image}\n")
