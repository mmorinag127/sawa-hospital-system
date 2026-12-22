"""Exact release context shared by hospital Actions-only deployment helpers."""

import re

PROJECT = "sawahospitalsystem"
REGION = "asia-northeast2"


def require_context(env):
    expected = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
                "PROJECT_ID": PROJECT, "REGION": REGION}
    if any(env.get(key) != value for key, value in expected.items()):
        raise RuntimeError("owner-dispatched hospital Actions context required")
    owner = env.get("GITHUB_REPOSITORY_OWNER")
    if owner != "mmorinag127" or any(env.get(key) != owner for key in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR")):
        raise RuntimeError("repository owner execution required")
    if not re.fullmatch(r"[1-9][0-9]*", env.get("GITHUB_RUN_ID", "")):
        raise RuntimeError("Actions run id required")
    ref = env.get("GITHUB_REF_NAME", "")
    if env.get("GITHUB_REF") != "refs/heads/" + ref:
        raise RuntimeError("release ref mismatch")
    if ref == "main":
        if (env.get("GITHUB_REPOSITORY") != "mmorinag127/sawa-platform"
                or env.get("GITHUB_WORKFLOW_REF") != "mmorinag127/sawa-platform/.github/workflows/deploy-order-stg.yml@refs/heads/main"
                or not re.fullmatch("[0-9a-f]{40}", env.get("ORDER_SOURCE_SHA", ""))):
            raise RuntimeError("central hospital staging workflow required")
        target = "stg"
    elif re.fullmatch(r"release/prod-[A-Za-z0-9._/-]+", ref):
        if env.get("GITHUB_REPOSITORY") != "mmorinag127/sawa-hospital-system":
            raise RuntimeError("hospital production repository required")
        if env.get("PRODUCTION_CONFIRMATION") != "DEPLOY_PRODUCTION":
            raise RuntimeError("explicit production confirmation required")
        target = "prod"
    else:
        raise RuntimeError("platform main or release/prod-* required")
    if env.get("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"):
        raise RuntimeError("credential override forbidden")
    return target
