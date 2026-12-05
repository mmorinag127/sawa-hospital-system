"""Archive a complete production image set without using the Docker daemon."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from registry_image_digest import IMAGE, resolve_image_digest
from staging_db_target import _access_token

COMPONENTS = {"frontend", "backend", "ocr-pipeline", "agent-runtime"}
REPO = "mmorinag127/sawa-hospital-system"


def verify_file(path, digest, size=None):
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest or (size is not None and path.stat().st_size != size):
        raise ValueError("archive digest or size mismatch: " + path.name)


def verify_image(directory, digest):
    manifest = directory / "manifest.json"
    verify_file(manifest, digest)
    contents = json.loads(manifest.read_bytes())
    for descriptor in [contents["config"], *contents["layers"]]:
        algorithm, _, blob = descriptor["digest"].partition(":")
        if algorithm != "sha256" or len(blob) != 64 or any(c not in "0123456789abcdef" for c in blob):
            raise ValueError("invalid image blob digest")
        verify_file(directory / blob, blob, descriptor["size"])


def archive(images, destination):
    refs = {}
    for image in images:
        match = IMAGE.fullmatch(image)
        if not match or not match[3] or match[1] in refs:
            raise ValueError("one exact registry digest per component is required")
        refs[match[1]] = image
    if refs.keys() != COMPONENTS:
        raise ValueError("frontend, backend, OCR and agent images are all required")
    if destination.exists():
        raise FileExistsError(destination)
    for ref in refs.values():
        if resolve_image_digest(ref) != ref:
            raise ValueError("a deployed platform manifest is required, not an image index")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        work = Path(temporary)
        bundle = work / "images"
        bundle.mkdir(mode=0o700)
        auth = work / "auth.json"
        token = _access_token()
        subprocess.run(
            ["skopeo", "login", "--authfile", str(auth), "--username", "oauth2accesstoken",
             "--password-stdin", next(iter(refs.values())).split("/")[0]],
            input=token, text=True, check=True, stdout=subprocess.DEVNULL,
        )
        for role, ref in sorted(refs.items()):
            target = bundle / role
            subprocess.run(
                ["skopeo", "copy", "--authfile", str(auth), "--preserve-digests",
                 "docker://" + ref, "dir:" + str(target)], check=True,
            )
            verify_image(target, ref.rsplit(":", 1)[1])
        (bundle / "images.json").write_text(json.dumps(refs, sort_keys=True, indent=2) + "\n")
        bundle.rename(destination)


def deployed_image_receipt(run, attempt, sha):
    with tempfile.TemporaryDirectory() as temporary:
        receipt = Path(temporary) / "production-image-archive.json"
        subprocess.run([
            "gh", "run", "download", run, "--repo", REPO,
            "--name", f"production-image-archive-{run}-{attempt}", "--dir", temporary,
        ], check=True)
        payload = json.loads(receipt.read_text())
    expected = {"schema": 1, "run": run, "attempt": attempt, "sha": sha}
    if any(payload.get(key) != value for key, value in expected.items()):
        raise ValueError("archive receipt does not match the successful production run")
    return payload["images"]


def archive_release(run_id, destination, *, expected_sha=None):
    repo = REPO
    run = str(run_id)
    def info():
        return json.loads(subprocess.check_output(
            ["gh", "api", f"repos/{repo}/actions/runs/{run}"], text=True,
        ))

    before = info()
    if (before["event"] != "workflow_dispatch" or before["path"] != ".github/workflows/deploy-prod.yml"
            or before["actor"]["login"] != "mmorinag127"
            or before["triggering_actor"]["login"] != "mmorinag127"
            or not before["head_branch"].startswith("release/prod-")):
        raise ValueError("an owner-dispatched production release run is required")
    if expected_sha is not None and before["head_sha"] != expected_sha:
        raise ValueError("production run does not match the approved source SHA")
    if before["status"] != "completed":
        subprocess.run(["gh", "run", "watch", run, "--repo", repo, "--exit-status"], check=True)
    after = info()
    if (after["run_attempt"] != before["run_attempt"] or after["head_sha"] != before["head_sha"]
            or after["conclusion"] != "success"):
        raise ValueError("production release attempt changed or did not succeed")
    archive(deployed_image_receipt(run, after["run_attempt"], after["head_sha"]), destination)


def dispatch_and_archive(branch, inputs, destination):
    if not re.fullmatch(r"release/prod-[a-zA-Z0-9._-]+", branch):
        raise ValueError("an explicit release/prod-* branch is required")
    if (inputs.get("production_confirmation") != "DEPLOY_PRODUCTION"
            or not re.fullmatch(r"[0-9a-f]{40}", inputs.get("expected_source_sha", ""))
            or not inputs.get("local_test_receipt")
            or any(inputs.get(key) for key in (
                "rollback_run", "recovery_run", "database_recovery_confirmation", "verify_rebuilt_candidate",
            ))):
        raise ValueError("normal production release confirmation and signed receipt are required")
    if destination.exists() or not destination.parent.is_dir():
        raise ValueError("backup destination must be new and its parent must exist")
    if not shutil.which("skopeo"):
        raise ValueError("skopeo is required before dispatching a release")
    with tempfile.TemporaryDirectory(dir=destination.parent):
        pass
    if subprocess.check_output(["gh", "api", "user", "--jq", ".login"], text=True).strip() != "mmorinag127":
        raise ValueError("repository owner must dispatch the production release")
    expected_sha = inputs["expected_source_sha"]
    remote_sha = subprocess.check_output(
        ["gh", "api", f"repos/{REPO}/git/ref/heads/{branch}", "--jq", ".object.sha"], text=True,
    ).strip()
    if remote_sha != expected_sha:
        raise ValueError("remote release branch does not match the approved source SHA")
    output = subprocess.check_output(
        ["gh", "workflow", "run", "deploy-prod.yml", "--repo", REPO, "--ref", branch, "--json"],
        input=json.dumps(inputs), text=True,
    )
    match = re.search(r"https://github\.com/" + re.escape(REPO) + r"/actions/runs/(\d+)\b", output)
    if not match:
        raise RuntimeError("dispatch did not return a run URL; locate the run and use --release-run; do not redispatch")
    print(match[0], flush=True)
    archive_release(int(match[1]), destination, expected_sha=expected_sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("images", nargs="*")
    parser.add_argument("--release-run", type=int)
    parser.add_argument("--dispatch", metavar="RELEASE_BRANCH")
    parser.add_argument("--inputs", type=Path)
    args = parser.parse_args()
    if args.dispatch:
        if args.images or args.release_run is not None or args.inputs is None:
            parser.error("--dispatch requires --inputs and no explicit image or run ID")
        dispatch_and_archive(args.dispatch, json.loads(args.inputs.read_text()), args.destination)
    elif args.inputs is not None:
        parser.error("--inputs is only valid with --dispatch")
    elif args.release_run is not None:
        if args.images or args.release_run <= 0:
            parser.error("--release-run requires a positive ID and no explicit images")
        archive_release(args.release_run, args.destination)
    else:
        archive(args.images, args.destination)


if __name__ == "__main__":
    main()
