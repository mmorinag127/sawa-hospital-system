"""Read-only staging checks for the central hospital deployment catalog."""
import argparse
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

WORKER = "https://worker-stg-avlnzjjrca-dt.a.run.app"
WEB = "https://web-stg-avlnzjjrca-dt.a.run.app"
TARGETS = {"order-web": ("web-stg", WEB), "order-worker": ("worker-stg", WORKER)}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(base, path, authorization, expected=200):
    headers = {"Authorization": authorization} if authorization else {}
    if base == WORKER and os.getenv("SAWA_WORKER_ID_TOKEN"):
        headers["X-Serverless-Authorization"] = "Bearer " + os.environ["SAWA_WORKER_ID_TOKEN"]
    try:
        response = build_opener(NoRedirect).open(Request(base + path, headers=headers), timeout=60)
    except HTTPError as error:
        response = error
    with response:
        if response.code != expected:
            raise RuntimeError(f"{path} expected {expected}, got {response.code}")
        if expected == 200:
            return json.load(response)


def comparable(value):
    # Match the signed URL and generation time exceptions in deploy_web_with_checks.sh.
    if isinstance(value, list):
        return [comparable(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: comparable(item) for key, item in value.items()}
    for key in ("overlay_url", "preview_url", "pdf_url", "sheet_review_base_url"):
        if result.get(key):
            result[key] = "<signed-url>"
    context = result.get("context_suggestion")
    if isinstance(context, dict) and "created_at" in context:
        context["created_at"] = "<timestamp>"
    return result


def verify(mode, env, authorization):
    unit = env["SAWA_DEPLOY_UNIT"]
    service, url = TARGETS[unit]
    if (env["SAWA_ENVIRONMENT"], env["SAWA_PROJECT"], env["SAWA_REGION"],
        env["SAWA_SERVICE"], env["SAWA_DEPLOYED_URL"]) != (
            "stg", "sawahospitalsystem", "asia-northeast2", service, url):
        raise ValueError("hospital staging target mismatch")
    if not authorization:
        raise ValueError("operator authentication required")
    if mode == "smoke":
        prefix = "/api/hospital" if url == WEB else ""
        read(url, prefix + "/orders?include_ocr=false&limit=1", "", 401)
        read(url, prefix + "/orders?include_ocr=false&limit=1", authorization)
        read(url, prefix + "/health/backlog", authorization)
    elif mode == "parity":
        order = env["SAWA_VERIFY_ORDER_ID"]
        if not re.fullmatch(r"ORD[a-zA-Z0-9]+", order):
            raise ValueError("exact staging order required")
        for suffix in ("workflow-v2", "workflow-v2/inspection"):
            path = f"/orders/{order}/{suffix}"
            reference = read(WORKER, path, authorization)
            if not isinstance(reference, dict) or not reference:
                raise RuntimeError(f"empty {suffix} response")
            for prefix in ("/api", "/api/hospital"):
                if comparable(reference) != comparable(read(WEB, prefix + path, authorization)):
                    raise RuntimeError(f"{prefix} {suffix} mismatch")
    else:
        raise ValueError("unsupported verification mode")
    print(f"{unit} {mode} OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["smoke", "parity"])
    if not os.environ.get("SAWA_WORKER_ID_TOKEN"):
        raise ValueError("worker service identity required")
    token = os.environ["SAWA_HOSPITAL_OPERATOR_TOKEN"]
    verify(parser.parse_args().mode, os.environ, "Bearer " + token if token else "")
