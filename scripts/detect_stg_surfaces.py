"""Select staging deploy groups from a verified successful workflow ancestor."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.request


REPOSITORY = "mmorinag127/sawa-platform"


ISOLATED_CONTRACTS = frozenset({
    "scripts/test_resolve_backend_base_image.py", "scripts/test_tls_trust.py",
    "scripts/test_tls_workflows.py", "scripts/test_local_runtime_audits.py",
})


# These two copies share a source in the platform catalog, but are separate
# build inputs. The agent inherits the worker base and copies ocr_pipeline.
OCR_BUILD_FILES = frozenset({
    "onnx_ocr/" + name for name in (
        "build-requirements.txt", "build.py", "core.py", "export_models.py",
        "fuse.py", "generate.py", "pins.json", "split.py", "verify.py",
    )
} | {"prewarm_yomitoku_models.py"})
WORKER_BUILD = {"backend/scripts/" + name for name in OCR_BUILD_FILES}
OCR_BUILD = {"ocr_pipeline/scripts/" + name for name in OCR_BUILD_FILES} | {"ocr_pipeline/app/pdf_render.py"}


def affected_units(path):
    """Report build inputs only. Deployment still requires verified compatible revisions."""
    if path == "scripts/detect_stg_surfaces.py":
        # Revalidate the Web delivery path without selecting unrelated runtimes.
        return ("web",)
    if path in WORKER_BUILD:
        return ("worker", "agent")
    if path in OCR_BUILD:
        return ("producer", "worker", "agent")
    if path.startswith(("docs/", "tests/", "backend/tests/", "frontend/tests/", "frontend/e2e/",
                            "infra/ci/tests/", "experiments/agent_assistant/tests/", "scripts/run_local_", "scripts/test_local_")) or path in {
        *ISOLATED_CONTRACTS,
        "AGENTS.md", "infra/ci/staging_backend_scope.json", "scripts/local_hospital_test_runner.py", "scripts/local_hospital_test_manifest.json",
        }:
        return ()
    if re.fullmatch(r"experiments/agent_assistant/[^/]+[.]md", path):
        return ()
    if path in {"agent_runtime/standalone.sh", "agent_runtime/README.md"}:
        return ()
    if path.startswith(("backend/migrations/", "backend/alembic/")) or path in {
        "backend/alembic.ini", "backend/pyproject.toml",
    }:
        return ("worker", "agent", "producer")
    if path == "frontend/public/assistant-workflow.css":
        return ("web", "agent")
    if path.startswith("frontend/"):
        return ("web",)
    if path.startswith(("agent_runtime/", "experiments/")):
        return ("agent",)
    if path.startswith("backend/src/"):
        return ("worker", "agent")
    return ("web", "worker", "agent", "producer")


def units(paths):
    selected = set()
    for path in paths:
        targets = affected_units(path)
        selected.update(set(targets) & {"web", "agent"})
        if "worker" in targets or "producer" in targets:
            selected.add("backend")
            if path not in WORKER_BUILD and not path.startswith(("backend/src/api/orders/", "backend/src/services/orders/", "ocr_pipeline/")):
                selected.add("portal")
    return selected


def reuse_candidate(paths):
    # Only paths with no shared message, schema or runtime dependencies.
    relevant = {p for p in paths if not p.startswith(('docs/', 'frontend/tests/', 'backend/tests/'))}
    if relevant == {'ocr_pipeline/Dockerfile'}:
        return 'backend'
    if relevant and relevant <= {
        'backend/src/services/orders/daily_outputs.py',
        'backend/src/services/orders/previews.py',
        'backend/src/services/orders/sheet_review.py',
        'backend/src/services/orders/confirmation.py',
    }:
        return 'ocr-pipeline'
    return ''


def surfaces(paths):
    selected = units(paths)
    return "backend" in selected, bool(selected & {"web", "agent"})


def github(path):
    request = urllib.request.Request("https://api.github.com/repos/" + REPOSITORY + path,
        headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                 "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


# The approved staging-only workflows have no recovery or rehearsal jobs.
# Match the complete reviewed YAML from the run commit, substituting only
# the single source pin that must match the successful run title.
_WEB_JOBS = frozenset({"source-gate", "deploy-portal-auth", "build-frontend", "deploy-frontend"})
_FULL_JOBS = _WEB_JOBS | {"automation-bootstrap", "menu-master-migration", "build-backend", "deploy-backend"}
_REVIEWED_NORMAL_WORKFLOWS = {
    # Platform ad6e8d6 with retained agent-stg-00012-pc7.
    "c81e7c79dd97c00fc23b37aa526b413e636ab0d137d94f9675d4710161ae4daa": _WEB_JOBS,
    # Platform eda88bb with retained agent-stg-00012-pc7.
    "697fc98bbd25ff309aed39971e061138d0788e80c989f7b8c9578bacd8de2f92": _FULL_JOBS,
    # Platform 4615ca1, bdc192e and f51bde5.
    "1479a4b9e5834fa480b4e25adf14f5a40dcbcf56fef7ba2a2b18fc377b539d76": _WEB_JOBS,
    # Platform 9067f45.
    "3baa1993d38f820ec908e0d2323dcd7b4784ec5ca225329bac246af4d1d316db": _FULL_JOBS,
    # Web-only dispatch with explicit surface verification.
    "3cbb7153b5380368116d5e18376f1339cca51f2177d8d4ae1df5de65cbec74ee": _WEB_JOBS,
}


def verified_normal_jobs(run, jobs, source):
    if set(jobs) not in (_WEB_JOBS, _FULL_JOBS) or any(v != "success" for v in jobs.values()):
        raise ValueError("Incomplete staging deployment history")
    file = github(f"/contents/{run['path']}?ref={run['head_sha']}")
    if file.get("encoding") != "base64" or file.get("type") != "file":
        raise ValueError("Missing historical staging workflow")
    raw = base64.b64decode("".join(file["content"].split()), validate=True)
    pin = source.encode("ascii")
    if raw.count(pin) != 1 or b"inputs.expected_source_sha == '" + pin + b"'" not in raw:
        raise ValueError("Staging workflow source pin mismatch")
    digest = hashlib.sha256(raw.replace(pin, b"SOURCE")).hexdigest()
    if _REVIEWED_NORMAL_WORKFLOWS.get(digest) != set(jobs):
        raise ValueError("Unverified staging workflow or job set")


def previous_source(runs, jobs, component=None):
    if component not in (None, "backend", "frontend"):
        raise ValueError("Unknown staging component")
    if not runs:
        return None
    run = runs[0]
    title = re.fullmatch(r"Hospital stg ([0-9a-f]{40})", run.get("display_title", ""))
    required = {"event": "workflow_dispatch", "head_branch": "main", "status": "completed",
                "conclusion": "success", "path": ".github/workflows/deploy-order-stg.yml"}
    if (any(run.get(key) != value for key, value in required.items())
            or not title or not re.fullmatch("[0-9a-f]{40}", run.get("head_sha", ""))
            or run.get("head_repository", {}).get("full_name") != REPOSITORY
            or jobs.get("source-gate") != "success"):
        raise ValueError("Verified normal staging deployment source is required")
    if "recover-web" not in jobs:
        verified_normal_jobs(run, jobs, title[1])
        if component != "frontend" and "deploy-backend" not in jobs:
            return None
        return title[1]
    if jobs.get("recover-web") == "success":
        return None
    if jobs.get("recover-web") != "skipped":
        raise ValueError("Verified staging recovery status is required")
    if jobs.get("rehearse-retained-worker") == "success":
        return None
    deployments = [jobs.get(name) for name in ("deploy-backend", "deploy-frontend")]
    if any(state not in {"success", "skipped"} for state in deployments):
        raise ValueError("Verified staging deployment job results are required")
    if (component is None and deployments != ["success", "success"]
            or component is not None and jobs["deploy-" + component] != "success"):
        return None
    return title[1]


def main():
    if (os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_REF") != "refs/heads/main"):
        raise ValueError("Staging dispatch context is required")
    result = github("/actions/workflows/deploy-order-stg.yml/runs?branch=main&event=workflow_dispatch&status=success&per_page=100")
    runs = result["workflow_runs"]
    sources = {"backend": None, "frontend": None}
    for run in runs:
        response = github(f"/actions/runs/{int(run['id'])}/jobs?per_page=100")
        records = response["jobs"]
        if response.get("total_count", len(records)) != len(records):
            raise ValueError("Incomplete staging job list")
        jobs = {job["name"].removeprefix("deliver / "): job["conclusion"] for job in records}
        if len(jobs) != len(records):
            raise ValueError("Ambiguous staging job results")
        for component in sources:
            if sources[component] is None:
                sources[component] = previous_source([run], jobs, component)
        # Rehearsals and no-op dispatches did not deploy their source. Recovery
        # changed the serving image outside normal promotion, so rebaseline it.
        if all(sources.values()) or jobs.get("recover-web") == "success":
            break
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if head != os.environ.get("ORDER_SOURCE_SHA"):
        raise ValueError("Staging checkout source mismatch")
    selected, compared, changes = [], {}, {}
    for index, source in enumerate(sources.values()):
        if source is None:
            selected.append(True)
            continue
        if source not in compared:
            subprocess.run(["git", "fetch", "origin", source], check=True, capture_output=True)
            subprocess.run(["git", "merge-base", "--is-ancestor", source, head], check=True)
            paths = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", source, head], text=True)
            changes[source] = [path for path in paths.split("\0") if path]
            compared[source] = units(changes[source])
        selected.append(bool(compared[source] & ({"backend"} if index == 0 else {"web", "agent"})))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        if os.environ.get("STG_BUILD_INPUTS") == "1" and os.environ.get("STG_UNIT_OUTPUTS") != "1":
            output.write(f"previous_web_source={sources['frontend'] or ''}\n")
        for name, value in zip(("backend_changed", "frontend_changed"), selected):
            output.write(f"{name}={str(value).lower()}\n")
        if os.environ.get("STG_UNIT_OUTPUTS") == "1":
            previous = sources["backend"] or ""
            output.write("previous_backend_source=" + previous + "\n")
            output.write("reuse_candidate=" + reuse_candidate(changes.get(previous, [])) + "\n")
            for unit in ("web", "agent", "portal"):
                source = sources["backend" if unit == "portal" else "frontend"]
                changed = source is None or unit in compared[source]
                output.write(f"{unit}_changed={str(changed).lower()}\n")
            output.write("previous_web_source=" + (sources["frontend"] or "") + "\n")
    print(json.dumps({"base_shas": sources, "source_sha": head,
                      "backend_changed": selected[0], "frontend_changed": selected[1]}))


if __name__ == "__main__":
    main()
