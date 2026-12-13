"""Workflow identity accepted only by the two staging copy refresh routes."""

import os

from fastapi import HTTPException, Request

from src import staging_data
from src.api.auth import _get_bearer_token, require_role

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://web-stg-avlnzjjrca-dt.a.run.app/api/staging-datasets/refresh"
WORKFLOW = "mmorinag127/sawa-hospital-system/.github/workflows/staging-copy.yml@refs/heads/develop"
_operator = require_role("operator")


def _claims(token):
    import requests
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from google.auth import jwt
    from google.auth._helpers import padded_urlsafe_b64decode

    response = requests.get(f"{ISSUER}/.well-known/jwks", timeout=5)
    response.raise_for_status()
    keys = {
        key["kid"]: rsa.RSAPublicNumbers(
            int.from_bytes(padded_urlsafe_b64decode(key["e"].encode()), "big"),
            int.from_bytes(padded_urlsafe_b64decode(key["n"].encode()), "big"),
        ).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        for key in response.json()["keys"] if key["kty"] == "RSA" and key.get("use") == "sig"
    }
    return jwt.decode(token, certs=keys, audience=AUDIENCE)


def authorize_refresh(request: Request):
    from src.api.auth import get_current_operator
    from google.auth import jwt

    token = _get_bearer_token(request)
    issuer = None
    if token and os.getenv("K_SERVICE") == "worker-stg" and staging_data.staging_runtime() and not token.startswith("ps_"):
        try:
            issuer = jwt.decode(token, verify=False).get("iss")
        except (ValueError, TypeError):
            pass
    if issuer != ISSUER:
        return _operator(get_current_operator(request))
    try:
        claims = _claims(token)
    except Exception:
        raise HTTPException(401, "Invalid staging copy workflow token") from None
    if claims.get("event_name") not in ("workflow_dispatch", "schedule"):
        raise HTTPException(403, "Staging copy workflow identity required")
    if not all(claims.get(key) == value for key, value in {
        "iss": ISSUER,
        "repository_id": "1133557449",
        "repository_owner_id": "78415202",
        "actor_id": "78415202",
        "workflow_ref": WORKFLOW,
        "ref": "refs/heads/develop",
    }.items()) or claims.get("job_workflow_ref", WORKFLOW) != WORKFLOW:
        raise HTTPException(403, "Staging copy workflow identity required")
    request.state.scheduled_copy = claims["event_name"] == "schedule"
