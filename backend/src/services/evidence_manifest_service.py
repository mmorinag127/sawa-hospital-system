from __future__ import annotations

import hashlib
import json
from typing import Any

from src.services import template_resolution_service


REQUIRED_ARTIFACT_KEYS = (
    "corrected_pdf",
    "overlay_pages",
    "table_raw",
    "quantity_subgrid",
    "template_resolution",
    "grid_metadata",
)

EVIDENCE_CONTEXT_KEYS = (
    "page_correction_artifacts",
    "page_correction",
    "combined",
    "quantity_subgrid_passes",
    "template_resolution",
)


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _has_overlay_pages(pages: object) -> bool:
    if not isinstance(pages, list) or not pages:
        return False
    for page in pages:
        if not isinstance(page, dict):
            return False
        if not any(
            isinstance(page.get(key), str) and str(page.get(key)).strip()
            for key in ("ocr_overlay_uri", "layout_overlay_uri")
        ):
            return False
    return True


def _has_grid_metadata(payload: dict[str, Any]) -> bool:
    resolved = template_resolution_service.resolve_effective_grid_metadata(
        template_resolution=payload.get("template_resolution") if isinstance(payload, dict) else None,
        payload=payload,
    )
    return isinstance(resolved, dict)


def _has_evidence_context(payload: dict[str, Any]) -> bool:
    if _uses_canonical_contract(payload):
        return True
    if isinstance(payload.get("evidence_manifest"), dict):
        return True
    return any(key in payload for key in EVIDENCE_CONTEXT_KEYS)


def _uses_canonical_contract(payload: dict[str, Any]) -> bool:
    from src.services.canonical_ocr_artifact_service import CONTRACT

    manifest = payload.get("evidence_manifest")
    overlay = payload.get("hakodate_overlay")
    preprocessing = payload.get("hakodate_preprocessing")
    return "hakodate_canonical_pipeline" in payload or (
        isinstance(manifest, dict) and manifest.get("contract") == CONTRACT
    ) or (
        isinstance(overlay, dict) and overlay.get("producer") == "hakodate_best_method_pipeline"
    ) or (
        isinstance(preprocessing, dict) and preprocessing.get("source") == "hakodate_best_method_pipeline"
    )


def build_evidence_manifest(payload: dict[str, Any] | None, *, _analysis=None) -> dict[str, Any]:
    normalized = payload if isinstance(payload, dict) else {}
    if _uses_canonical_contract(normalized):
        return _canonical_output_manifest(normalized, _analysis=_analysis)
    artifacts = {
        "corrected_pdf": bool(
            str(
                ((normalized.get("page_correction_artifacts") or {}).get("corrected_pdf_uri"))
                or ((normalized.get("page_correction") or {}).get("corrected_pdf_uri"))
                or ((normalized.get("combined") or {}).get("corrected_pdf"))
                or ""
            ).strip()
        ),
        "overlay_pages": _has_overlay_pages(normalized.get("pages")),
        "table_raw": bool(str(normalized.get("table_raw") or "").strip()),
        "quantity_subgrid": isinstance(normalized.get("quantity_subgrid_passes"), list),
        "template_resolution": isinstance(normalized.get("template_resolution"), dict),
        "grid_metadata": _has_grid_metadata(normalized),
    }
    missing = [key for key, present in artifacts.items() if not present]
    manifest = {
        "version": 1,
        "required_artifacts": list(REQUIRED_ARTIFACT_KEYS),
        "artifacts": artifacts,
        "missing_artifacts": missing,
        "artifacts_complete": not missing,
    }
    manifest["digest"] = _digest(manifest)
    return manifest


def _canonical_output_manifest(payload: dict[str, Any], *, _analysis=None) -> dict[str, Any]:
    from src.services import canonical_ocr_artifact_service as artifacts_service

    pipeline = payload.get("hakodate_canonical_pipeline")
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    packet = pipeline.get("artifact_packet")
    contract = packet.get("contract") if isinstance(packet, dict) else None
    contract = artifacts_service.FAX_CONTRACT if contract == artifacts_service.FAX_CONTRACT else artifacts_service.CONTRACT
    required = artifacts_service.required_outputs(contract)
    artifacts = {key: False for key in required}
    errors = []
    try:
        artifacts_service.validate_payload(payload, _analysis=_analysis)
        artifacts = {key: True for key in packet["outputs"]}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        errors.append(str(exc))
    missing = [key for key, present in artifacts.items() if not present]
    manifest = {"version": 2, "contract": contract,
                "required_artifacts": list(required), "artifacts": artifacts,
                "missing_artifacts": missing, "artifacts_complete": not missing and not errors,
                "validation_errors": errors, "artifact_packet": packet}
    manifest["digest"] = _digest(manifest)
    return manifest


def ensure_evidence_manifest(payload: dict[str, Any] | None, *, _analysis=None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return payload
    if not _has_evidence_context(payload):
        return payload
    manifest = payload.get("evidence_manifest")
    if _uses_canonical_contract(payload) or not isinstance(manifest, dict):
        manifest = build_evidence_manifest(payload, _analysis=_analysis)
    elif "digest" not in manifest:
        manifest = dict(manifest)
        manifest["digest"] = _digest({k: v for k, v in manifest.items() if k != "digest"})
    enriched = dict(payload)
    enriched["evidence_manifest"] = manifest
    enriched["evidence_digest"] = str(manifest.get("digest") or "").strip() or _digest(manifest)
    return enriched


def evidence_missing_artifacts(payload: dict[str, Any] | None, *, _analysis=None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    if not _has_evidence_context(payload):
        return []
    manifest = ensure_evidence_manifest(payload, _analysis=_analysis).get("evidence_manifest")  # type: ignore[union-attr]
    if not isinstance(manifest, dict):
        return []
    missing = manifest.get("missing_artifacts")
    if not isinstance(missing, list):
        return []
    return [str(item).strip() for item in missing if str(item).strip()]


def evidence_is_complete(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return True
    if not _has_evidence_context(payload):
        return True
    manifest = ensure_evidence_manifest(payload).get("evidence_manifest")  # type: ignore[union-attr]
    if not isinstance(manifest, dict):
        return True
    return bool(manifest.get("artifacts_complete"))
