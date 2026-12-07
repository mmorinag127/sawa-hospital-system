"""LLM table review and patch candidate persistence."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any
from copy import deepcopy
import json
import re
from loguru import logger
from src.services import ocr_llm_review_service
from src.services import ocr_patch_candidate_service as patch_candidate_service
from src.services import workflow_state_service
from src.services.fax_extractor import extract_fax_data
from src.services.workflow_attempt_guard_service import (
    processing_start_pdf_receipt,
)
from .current_sheet import _resolve_llm_review_baseline
from .drafts import get_latest_sheet_draft
from .primitives import (
    _build_markdown_table_string,
    _field_label,
    _field_value_to_str,
    _read_reparse_float_env,
    _sanitize_revision_rows,
)
from .projection import _extract_first_pass_rows_from_payload
from .reparse_prompts import _build_llm_review_prompts, _normalize_reparse_provider
from .runtime import _capture_synchronous_cache_write_input
from .sheet_cells import _CanonicalOcrProjectionError, _collect_structured_tables_from_payload
from .workflow import get_order_workflow_state


def _parse_llm_review_confidence(value: object) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = float(text)
    except Exception:
        return 0.0
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _parse_llm_review_int(value: object) -> int | None:
    text = str(value or "").strip()
    if not text or not re.fullmatch(r"-?\d+", text):
        return None
    try:
        return int(text)
    except Exception:
        return None


def _build_llm_review_payload_rows(
    *,
    fields: list[str],
    rows: list[list[str]],
) -> list[dict[str, str]]:
    return ocr_llm_review_service.build_llm_review_payload_rows(
        fields=fields,
        rows=rows,
    )


def _resolve_llm_review_row_ids(
    *,
    baseline_row_ids: list[str],
    row_count: int,
) -> list[str]:
    return ocr_llm_review_service.resolve_llm_review_row_ids(
        baseline_row_ids=baseline_row_ids,
        row_count=row_count,
    )


def _build_llm_review_response_schema(fields: list[str]) -> dict[str, Any]:
    return ocr_llm_review_service.build_llm_review_response_schema(fields)


def _extract_llm_review_json_object(raw_text: object) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None

    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(text)

    start = text.find("{")
    if start >= 0:
        depth = 0
        in_string = False
        escaped = False
        for idx in range(start, len(text)):
            char = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
                continue
            if char == "{":
                depth += 1
                continue
            if char == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start : idx + 1].strip())
                    break

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            parsed = json.loads(candidate)
        except Exception:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _normalize_llm_review_json_value(value: object, *, depth: int = 0) -> Any:
    if depth >= 3:
        return _field_value_to_str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        normalized_items: list[Any] = []
        for item in value[:20]:
            normalized_item = _normalize_llm_review_json_value(item, depth=depth + 1)
            if normalized_item is not None:
                normalized_items.append(normalized_item)
        return normalized_items
    if isinstance(value, dict):
        normalized_dict: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:20]:
            key = str(raw_key or "").strip()
            if not key:
                continue
            normalized_value = _normalize_llm_review_json_value(raw_value, depth=depth + 1)
            if normalized_value is None:
                continue
            normalized_dict[key] = normalized_value
        return normalized_dict
    return _field_value_to_str(value)


def _normalize_llm_review_summary(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        normalized = _normalize_llm_review_json_value(value)
        if isinstance(normalized, dict):
            return normalized
    if isinstance(value, str) and value.strip():
        return {"text": value.strip()}
    return {}


def _normalize_llm_review_issue(item: object, *, issue_id: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    row_id = str(item.get("row_id") or "").strip()
    field = str(item.get("field") or "").strip()
    if not row_id or not field:
        return None
    normalized: dict[str, Any] = {
        "issue_id": issue_id,
        "row_id": row_id,
        "field": field,
        "issue_code": str(item.get("issue_code") or item.get("status") or item.get("reason") or "review_required").strip()
        or "review_required",
        "status": str(item.get("status") or "").strip(),
        "current_text": _field_value_to_str(item.get("current_text")),
        "confidence": round(_parse_llm_review_confidence(item.get("confidence")), 4),
        "evidence": str(item.get("evidence") or "").strip(),
        "reason": str(item.get("reason") or "").strip(),
        "severity": str(item.get("severity") or "warning").strip() or "warning",
        "source": "llm_review",
    }
    table_id = str(item.get("table_id") or "").strip()
    if table_id:
        normalized["table_id"] = table_id
    page_index = _parse_llm_review_int(item.get("page_index"))
    if page_index is not None:
        normalized["page_index"] = page_index
    return normalized


def _normalize_llm_review_output_issue(
    item: object,
    *,
    issue_id: str,
    fields: list[str],
    row_ids: list[str],
    current_rows: list[list[str]],
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    field = str(item.get("field") or "").strip()
    if not field or field not in fields:
        return None
    row_id = str(item.get("row_id") or "").strip()
    row_index = _parse_llm_review_int(item.get("row_index"))
    if row_index is None:
        row_index = _parse_llm_review_int(item.get("source_row_index"))
    if not row_id and row_index is not None and 0 <= row_index < len(row_ids):
        row_id = row_ids[row_index]
    if not row_id:
        return None
    if row_index is None and row_id in row_ids:
        row_index = row_ids.index(row_id)
    normalized = _normalize_llm_review_issue(
        {
            **item,
            "row_id": row_id,
            "field": field,
        },
        issue_id=issue_id,
    )
    if not isinstance(normalized, dict):
        return None
    if row_index is not None and 0 <= row_index < len(current_rows):
        normalized["row_index"] = int(row_index)
        normalized["source_row_index"] = int(row_index)
        try:
            col_index = fields.index(field)
        except ValueError:
            col_index = None
        if col_index is not None:
            normalized["column_index"] = int(col_index)
            normalized["col_index"] = int(col_index)
            normalized.setdefault("current_text", current_rows[row_index][col_index])
    return normalized


def _normalize_llm_review_overwrite(item: object, *, issue_id: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    row_id = str(item.get("row_id") or "").strip()
    field = str(item.get("field") or "").strip()
    if not row_id or not field:
        return None
    current_text = _field_value_to_str(item.get("current_text"))
    old_text = item.get("old_text")
    normalized: dict[str, Any] = {
        "issue_id": issue_id,
        "row_id": row_id,
        "field": field,
        "status": str(item.get("status") or "").strip(),
        "current_text": current_text,
        "old_text": _field_value_to_str(old_text if old_text is not None else current_text),
        "new_text": _field_value_to_str(item.get("new_text")),
        "confidence": round(_parse_llm_review_confidence(item.get("confidence")), 4),
        "evidence": str(item.get("evidence") or "").strip(),
        "reason": str(item.get("reason") or "").strip(),
        "source": "llm_review",
    }
    table_id = str(item.get("table_id") or "").strip()
    if table_id:
        normalized["table_id"] = table_id
    page_index = _parse_llm_review_int(item.get("page_index"))
    if page_index is not None:
        normalized["page_index"] = page_index
    return normalized


def _parse_llm_review_response(raw_text: object) -> dict[str, Any] | None:
    payload = _extract_llm_review_json_object(raw_text)
    if not isinstance(payload, dict):
        return None

    if any(key in payload for key in ("rows", "tables", "table_raw", "llm_review")) and "overwrites" not in payload:
        llm_review_payload = payload.get("llm_review") if isinstance(payload.get("llm_review"), dict) else {}
        return {
            "summary": _normalize_llm_review_summary(llm_review_payload or payload.get("summary")),
            "issues": [],
            "overwrites": [],
            "output_payload": payload,
        }

    issues_payload = payload.get("issues")
    if isinstance(issues_payload, dict):
        issues_payload = [issues_payload]
    if not isinstance(issues_payload, list):
        issues_payload = []

    overwrites_payload = payload.get("overwrites")
    if isinstance(overwrites_payload, dict):
        overwrites_payload = [overwrites_payload]
    if not isinstance(overwrites_payload, list):
        overwrites_payload = []

    issues: list[dict[str, Any]] = []
    overwrites: list[dict[str, Any]] = []
    generated_issue_seq = 0

    def _next_issue_id(raw_item: object) -> str:
        nonlocal generated_issue_seq
        if isinstance(raw_item, dict):
            existing = str(raw_item.get("issue_id") or "").strip()
            if existing:
                return existing
        generated_issue_seq += 1
        return f"llm-review-{generated_issue_seq}"

    for item in issues_payload:
        normalized = _normalize_llm_review_issue(item, issue_id=_next_issue_id(item))
        if normalized:
            issues.append(normalized)
    for item in overwrites_payload:
        normalized = _normalize_llm_review_overwrite(item, issue_id=_next_issue_id(item))
        if normalized:
            overwrites.append(normalized)

    return {
        "summary": _normalize_llm_review_summary(payload.get("summary")),
        "issues": issues,
        "overwrites": overwrites,
    }


def _prepare_llm_review_output_payload(
    *,
    payload: dict[str, Any],
    baseline: dict[str, Any],
    template: dict[str, Any],
    pdf_variant_requested: str,
    pdf_variant_used: str,
    pdf_variant_fallback_reason: str | None = None,
) -> dict[str, Any] | None:
    fields = [str(field).strip() for field in (baseline.get("fields") or []) if str(field).strip()]
    if not fields:
        return None
    header = [str(cell or "").strip() for cell in (baseline.get("header") or [])]
    if len(header) < len(fields):
        header.extend([_field_label(field) for field in fields[len(header) :]])
    baseline_rows = _sanitize_revision_rows(rows_payload=baseline.get("rows"), fields=fields)
    current_rows = _sanitize_revision_rows(rows_payload=payload.get("rows"), fields=fields)
    if not current_rows:
        current_rows = _extract_first_pass_rows_from_payload(payload, template)
    if not current_rows:
        return None

    normalized_payload = dict(payload)
    normalized_payload["rows"] = _build_llm_review_payload_rows(fields=fields, rows=current_rows)
    if not isinstance(normalized_payload.get("table_raw"), str) or not str(normalized_payload.get("table_raw") or "").strip():
        normalized_payload["table_raw"] = _build_markdown_table_string(header, current_rows)

    existing_tables = _collect_structured_tables_from_payload(normalized_payload)
    if not existing_tables:
        baseline_table = _collect_structured_tables_from_payload(
            baseline.get("raw_output") if isinstance(baseline.get("raw_output"), dict) else {}
        )
        template_table = baseline_table[0] if baseline_table else {}
        table_id = str(template_table.get("table_id") or "").strip() or "llm_review_table_1"
        page_index = _parse_llm_review_int(template_table.get("page_index"))
        normalized_payload["tables"] = [
            {
                "table_id": table_id,
                "page_index": page_index if page_index is not None else 1,
                "rows": [header, *current_rows],
            }
        ]

    llm_review_payload = normalized_payload.get("llm_review")
    llm_review_payload = dict(llm_review_payload) if isinstance(llm_review_payload, dict) else {}
    summary = _normalize_llm_review_summary(llm_review_payload or normalized_payload.get("summary"))
    status = str(
        llm_review_payload.get("status")
        or summary.get("status")
        or summary.get("review_status")
        or "verified"
    ).strip() or "verified"
    notes = str(llm_review_payload.get("notes") or summary.get("notes") or "").strip()
    needs_more_review = _llm_review_summary_needs_more_review(
        {
            **summary,
            "status": status,
            "needs_more_review": llm_review_payload.get("needs_more_review"),
        }
    )

    row_ids = _resolve_llm_review_row_ids(
        baseline_row_ids=[str(item) for item in (baseline.get("row_ids") or [])],
        row_count=len(current_rows),
    )
    raw_issue_candidates: list[object] = []
    for candidate in (
        llm_review_payload.get("issues"),
        normalized_payload.get("issues"),
        normalized_payload.get("cell_issues"),
    ):
        if isinstance(candidate, list):
            raw_issue_candidates.extend(candidate)
        elif isinstance(candidate, dict):
            raw_issue_candidates.append(candidate)
    normalized_issues: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_issue_candidates, start=1):
        normalized = _normalize_llm_review_output_issue(
            item,
            issue_id=f"llm-review-{idx}",
            fields=fields,
            row_ids=row_ids,
            current_rows=current_rows,
        )
        if normalized:
            normalized_issues.append(normalized)

    issue_by_target = {
        (
            str(issue.get("row_id") or "").strip(),
            str(issue.get("field") or "").strip(),
        ): issue
        for issue in normalized_issues
    }
    applied_overwrites: list[dict[str, Any]] = []
    changed_targets: set[tuple[str, str]] = set()
    for row_index, row in enumerate(current_rows):
        row_id = row_ids[row_index] if row_index < len(row_ids) else f"row-{row_index + 1}"
        baseline_row = baseline_rows[row_index] if row_index < len(baseline_rows) else [""] * len(fields)
        for col_index, field in enumerate(fields):
            old_text = baseline_row[col_index] if col_index < len(baseline_row) else ""
            new_text = row[col_index] if col_index < len(row) else ""
            if old_text == new_text:
                continue
            changed_targets.add((row_id, field))
            issue = issue_by_target.get((row_id, field), {})
            overwrite = {
                "issue_id": str(issue.get("issue_id") or f"llm-review-change-{row_index + 1}-{col_index + 1}").strip(),
                "row_id": row_id,
                "row_index": int(row_index),
                "source_row_index": int(row_index),
                "field": field,
                "column_index": int(col_index),
                "col_index": int(col_index),
                "current_text": old_text,
                "old_text": old_text,
                "new_text": new_text,
                "status": str(issue.get("status") or "").strip(),
                "confidence": round(_parse_llm_review_confidence(issue.get("confidence")), 4),
                "evidence": str(issue.get("evidence") or "").strip(),
                "reason": str(issue.get("reason") or "").strip(),
                "source": "llm_review",
            }
            table_id = str(issue.get("table_id") or "").strip()
            if table_id:
                overwrite["table_id"] = table_id
            page_index = _parse_llm_review_int(issue.get("page_index"))
            if page_index is not None:
                overwrite["page_index"] = page_index
            applied_overwrites.append(overwrite)

    unresolved_issues = [
        issue
        for issue in normalized_issues
        if (str(issue.get("row_id") or "").strip(), str(issue.get("field") or "").strip()) not in changed_targets
    ]
    needs_more_review = bool(needs_more_review or unresolved_issues)
    llm_review_payload.update(
        {
            "status": status,
            "needs_more_review": needs_more_review,
            "notes": notes,
            "issues": unresolved_issues,
            "pdf_variant_requested": pdf_variant_requested,
            "pdf_variant_used": pdf_variant_used,
        }
    )
    if pdf_variant_fallback_reason:
        llm_review_payload["pdf_variant_fallback_reason"] = pdf_variant_fallback_reason
    normalized_payload["cell_issues"] = unresolved_issues
    normalized_payload["llm_review"] = llm_review_payload

    return {
        "summary": {
            **summary,
            "status": status,
            "needs_more_review": needs_more_review,
            "notes": notes,
        },
        "issues": unresolved_issues,
        "applied_overwrites": applied_overwrites,
        "rejected_overwrites": [],
        "rows": current_rows,
        "row_ids": row_ids,
        "output_payload": normalized_payload,
        "needs_more_review": needs_more_review,
    }


def _llm_review_summary_needs_more_review(summary: dict[str, Any] | None) -> bool:
    if not isinstance(summary, dict):
        return False
    direct = summary.get("needs_more_review")
    if isinstance(direct, bool):
        return direct
    status = str(summary.get("status") or summary.get("review_status") or "").strip().lower()
    return status in {"needs_review", "needs_more_review", "review_required", "unresolved"}


def _apply_llm_review_overwrites(
    *,
    fields: list[str],
    rows: list[list[str]],
    row_ids: list[str],
    issues: list[dict[str, Any]],
    overwrites: list[dict[str, Any]],
) -> dict[str, Any]:
    normalized_fields = [str(field).strip() for field in fields if str(field).strip()]
    if not normalized_fields:
        return {
            "rows": [],
            "applied_overwrites": [],
            "rejected_overwrites": [],
            "issues": list(issues or []),
            "needs_more_review": bool(issues),
        }

    updated_rows: list[list[str]] = []
    for row in rows:
        current = [_field_value_to_str(cell) for cell in list(row)[: len(normalized_fields)]]
        if len(current) < len(normalized_fields):
            current.extend([""] * (len(normalized_fields) - len(current)))
        updated_rows.append(current)

    resolved_row_ids: list[str] = []
    for idx in range(len(updated_rows)):
        row_id = str(row_ids[idx] if idx < len(row_ids) else "").strip()
        resolved_row_ids.append(row_id or f"row-{idx + 1}")

    row_index_by_id = {row_id: idx for idx, row_id in enumerate(resolved_row_ids) if row_id}
    field_index = {
        field: idx
        for idx, field in enumerate(normalized_fields)
        if field
    }
    min_confidence = _read_reparse_float_env(
        "OCR_LLM_REVIEW_OVERWRITE_MIN_CONFIDENCE",
        0.75,
        min_value=0.0,
    )
    applied: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    applied_issue_ids: set[str] = set()
    applied_targets: set[tuple[str, str]] = set()

    def _issue_with_mapping(item: dict[str, Any], *, reject_reason: str | None = None) -> dict[str, Any]:
        normalized = dict(item)
        row_id = str(item.get("row_id") or "").strip()
        field = str(item.get("field") or "").strip()
        target_row_index = row_index_by_id.get(row_id)
        target_col_index = field_index.get(field)
        if target_row_index is not None:
            normalized["source_row_index"] = int(target_row_index)
            normalized["row_index"] = int(target_row_index)
        if target_col_index is not None:
            normalized["column_index"] = int(target_col_index)
            normalized["col_index"] = int(target_col_index)
        if target_row_index is not None and target_col_index is not None:
            current_value = updated_rows[target_row_index][target_col_index]
            normalized.setdefault("current_text", current_value)
        if reject_reason:
            normalized["reject_reason"] = reject_reason
            normalized["issue_code"] = "overwrite_rejected"
            normalized.setdefault("reason", reject_reason)
            normalized.setdefault("severity", "warning")
        return normalized

    for overwrite in overwrites:
        row_id = str(overwrite.get("row_id") or "").strip()
        field = str(overwrite.get("field") or "").strip()
        reject_reason = ""
        target_row_index = row_index_by_id.get(row_id)
        if target_row_index is None:
            reject_reason = "row_id_not_found"
        target_col_index = field_index.get(field)
        if not reject_reason and target_col_index is None:
            reject_reason = "field_not_found"
        confidence = _parse_llm_review_confidence(overwrite.get("confidence"))
        if not reject_reason and confidence < min_confidence:
            reject_reason = "low_confidence"
        evidence = str(overwrite.get("evidence") or "").strip()
        if not reject_reason and not evidence:
            reject_reason = "missing_evidence"
        current_value = ""
        if not reject_reason and target_row_index is not None and target_col_index is not None:
            current_value = updated_rows[target_row_index][target_col_index]
            old_text = _field_value_to_str(overwrite.get("old_text"))
            if old_text != current_value:
                reject_reason = "old_text_mismatch"
            new_text = _field_value_to_str(overwrite.get("new_text"))
            if not reject_reason and field.startswith("qty.") and new_text and not re.fullmatch(r"\d+", new_text):
                reject_reason = "invalid_quantity_text"
        if reject_reason:
            rejected.append(_issue_with_mapping(overwrite, reject_reason=reject_reason))
            continue
        new_text = _field_value_to_str(overwrite.get("new_text"))
        updated_rows[target_row_index][target_col_index] = new_text
        applied_item = _issue_with_mapping(overwrite)
        applied_item["old_text"] = current_value
        applied_item["new_text"] = new_text
        applied.append(applied_item)
        issue_id = str(overwrite.get("issue_id") or "").strip()
        if issue_id:
            applied_issue_ids.add(issue_id)
        applied_targets.add((row_id, field))

    unresolved_issues: list[dict[str, Any]] = []
    for issue in issues:
        issue_id = str(issue.get("issue_id") or "").strip()
        issue_target = (
            str(issue.get("row_id") or "").strip(),
            str(issue.get("field") or "").strip(),
        )
        if issue_id and issue_id in applied_issue_ids:
            continue
        if issue_target in applied_targets:
            continue
        unresolved_issues.append(_issue_with_mapping(issue))
    unresolved_issues.extend(rejected)

    return {
        "rows": updated_rows,
        "row_ids": resolved_row_ids,
        "applied_overwrites": applied,
        "rejected_overwrites": rejected,
        "issues": unresolved_issues,
        "needs_more_review": bool(unresolved_issues),
    }


def _extract_corrected_pdf_uri_from_payload(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    artifacts = payload.get("page_correction_artifacts")
    receipt = artifacts.get("corrected_pdf_receipt") if isinstance(artifacts, dict) else None
    uri = receipt.get("storage_uri") if isinstance(receipt, dict) else None
    if not isinstance(uri, str) or not uri:
        return None
    combined = payload.get("combined") if isinstance(payload.get("combined"), dict) else {}
    correction = payload.get("page_correction") if isinstance(payload.get("page_correction"), dict) else {}
    claims = {value for value in (
        payload.get("corrected_pdf_uri"), combined.get("corrected_pdf"),
        correction.get("corrected_pdf_uri"), artifacts.get("corrected_pdf_uri"),
    ) if isinstance(value, str) and value}
    if claims and claims != {uri}:
        raise ValueError("corrected_pdf_source_mismatch")
    return uri


def _resolve_llm_review_pdf_bytes(
    *,
    document_uri: str,
    payload: dict[str, Any] | None = None,
    requested_variant: str | None = None,
    selected_pdf_receipt: dict[str, Any] | None = None,
    original_pdf_bytes: bytes | None = None,
) -> tuple[bytes, dict[str, Any]]:
    from src.services.storage_service import load_selected_pdf_bytes, verify_selected_pdf_bytes
    receipt = selected_pdf_receipt if selected_pdf_receipt is not None else processing_start_pdf_receipt()
    if original_pdf_bytes is None:
        original_pdf_bytes = load_selected_pdf_bytes(document_uri, receipt)
    else:
        verify_selected_pdf_bytes(original_pdf_bytes, receipt)
    requested = "raw" if requested_variant is None else str(requested_variant).strip().lower()
    if requested not in {"raw", "corrected"}:
        raise ValueError("selected_pdf_variant_invalid")
    if requested == "corrected":
        corrected_pdf_uri = _extract_corrected_pdf_uri_from_payload(payload)
        artifacts = (payload or {}).get("page_correction_artifacts")
        derived = artifacts.get("corrected_pdf_receipt") if isinstance(artifacts, dict) else None
        if not isinstance(derived, dict) or not corrected_pdf_uri:
            raise ValueError("corrected_pdf_receipt_required")
        if derived.get("storage_uri") != corrected_pdf_uri or derived.get("source_sha256") != receipt.get("sha256"):
            raise ValueError("corrected_pdf_source_mismatch")
        corrected_pdf_bytes = load_selected_pdf_bytes(corrected_pdf_uri, {**derived, "parent": receipt})
        return corrected_pdf_bytes, {
            "requested": requested, "used": "corrected", "fallback_reason": None,
            "corrected_pdf_uri": corrected_pdf_uri,
        }
    return original_pdf_bytes, {
        "requested": requested,
        "used": "raw",
        "fallback_reason": None,
    }


def _resolve_reparse_llm_pdf_bytes(
    *,
    document_uri: str,
    payload: dict[str, Any] | None = None,
    original_pdf_bytes: bytes | None = None,
) -> tuple[bytes, dict[str, Any]]:
    artifacts = (payload or {}).get("page_correction_artifacts")
    declared = artifacts.get("recognition_input") if isinstance(artifacts, dict) else None
    if not isinstance(declared, dict):
        raise ValueError("recognition_input_receipt_required")
    receipt = processing_start_pdf_receipt()
    representation = declared.get("representation")
    if representation == "original_identity":
        if declared.get("receipt") != receipt:
            raise ValueError("recognition_input_source_mismatch")
        variant = "raw"
    elif representation == "corrected":
        if declared.get("receipt") != artifacts.get("corrected_pdf_receipt"):
            raise ValueError("recognition_input_source_mismatch")
        variant = "corrected"
    else:
        raise ValueError("recognition_input_representation_invalid")
    return _resolve_llm_review_pdf_bytes(
        document_uri=document_uri,
        payload=payload,
        requested_variant=variant,
        selected_pdf_receipt=receipt,
        original_pdf_bytes=original_pdf_bytes,
    )


def review_ocr_table_with_llm(
    order_id: str,
    *,
    provider: str | None = None,
    prompt: str | None = None,
    pdf_variant: str | None = None,
):
    synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
    if synchronous_write_input is None:
        return None, "synchronous_input_missing"
    captured_order = synchronous_write_input["input_versions"]["order"]
    facility_id = str(captured_order.get("facility_code") or "").strip() or None
    document_uri = str(captured_order.get("document_uri") or "").strip() or None
    if not facility_id and not document_uri:
        return None, "order_not_found"
    if not facility_id:
        return None, "facility_missing"
    if not document_uri:
        return None, "document_missing"

    payload = synchronous_write_input["evidence"].get("payload_json")
    if not isinstance(payload, dict):
        return None, "ocr_payload_missing"
    facility_config = deepcopy(synchronous_write_input["configured_input"]["facility"])
    template = facility_config["fax_template"]
    if not facility_config:
        return None, "facility_not_found"
    if not isinstance(template, dict):
        return None, "template_unresolved"

    try:
        baseline = _resolve_llm_review_baseline(
            order_id=order_id, payload=payload, template=template,
            synchronous_write_input=synchronous_write_input,
        )
    except _CanonicalOcrProjectionError as exc:
        return None, str(exc)
    baseline_rows = baseline.get("rows") if isinstance(baseline, dict) else []
    baseline_fields = baseline.get("fields") if isinstance(baseline, dict) else []
    baseline_row_ids = baseline.get("row_ids") if isinstance(baseline, dict) else []
    baseline_header = baseline.get("header") if isinstance(baseline, dict) else []
    if not isinstance(baseline_rows, list) or not baseline_rows:
        return None, "rows_empty"
    if not isinstance(baseline_fields, list) or not baseline_fields:
        return None, "fields_empty"

    resolved_provider = _normalize_reparse_provider(provider)
    effective_provider = (
        resolved_provider
        or str(template.get("main_ocr_provider") or _runtime_setting("OCR_MAIN_PROVIDER") or "gemini").strip().lower()
    )
    if effective_provider not in {"openai", "gemini"}:
        effective_provider = "gemini"

    pdf_bytes, pdf_variant_meta = _resolve_llm_review_pdf_bytes(
        document_uri=document_uri,
        payload=payload,
        requested_variant=pdf_variant,
        selected_pdf_receipt=synchronous_write_input["selected_pdf_receipt"],
    )
    system_prompt, user_prompt = _build_llm_review_prompts(
        provider=effective_provider,
        template=template,
        baseline=baseline,
        pdf_variant_requested=str(pdf_variant_meta.get("requested") or "raw"),
        pdf_variant_used=str(pdf_variant_meta.get("used") or "raw"),
        pdf_variant_fallback_reason=(
            str(pdf_variant_meta.get("fallback_reason")).strip()
            if pdf_variant_meta.get("fallback_reason")
            else None
        ),
        prompt_override=prompt,
    )
    review_template = dict(template)
    review_template["main_ocr_provider"] = effective_provider
    review_template["_force_main_ocr_provider"] = effective_provider
    review_template["llm_quantity_only_mode"] = False
    review_template["main_ocr_row_fields"] = baseline_fields
    if effective_provider == "openai":
        review_template["openai_ocr_enabled"] = True
        review_template["openai_ocr_fallback_provider"] = "disabled"
        review_template["openai_ocr_prompt"] = system_prompt
        review_template["openai_ocr_user_prompt"] = user_prompt
    else:
        review_template["gemini_ocr_enabled"] = True
        review_template["gemini_ocr_fallback_provider"] = "disabled"
        review_template["gemini_ocr_prompt"] = system_prompt
        review_template["gemini_ocr_user_prompt"] = user_prompt
        review_template["gemini_ocr_response_schema"] = _build_llm_review_response_schema(
            [str(field) for field in baseline_fields]
        )

    extracted = extract_fax_data(
        pdf_bytes,
        review_template,
        facility_id=facility_id,
    )
    parsed_review = _parse_llm_review_response(getattr(extracted, "raw_text", None))
    if not isinstance(parsed_review, dict):
        return None, "llm_review_invalid_json"
    provider_debug = extracted.provider_debug if isinstance(extracted.provider_debug, dict) else {}
    model_name = str(provider_debug.get("model") or "").strip() or None
    prepared_payload = None
    if isinstance(parsed_review.get("output_payload"), dict):
        try:
            prepared_payload = _prepare_llm_review_output_payload(
                payload=parsed_review["output_payload"],
                baseline=baseline,
                template=template,
                pdf_variant_requested=str(pdf_variant_meta.get("requested") or "raw"),
                pdf_variant_used=str(pdf_variant_meta.get("used") or "raw"),
                pdf_variant_fallback_reason=(
                    str(pdf_variant_meta.get("fallback_reason")).strip()
                    if pdf_variant_meta.get("fallback_reason")
                    else None
                ),
            )
        except _CanonicalOcrProjectionError as exc:
            return None, str(exc)
        if prepared_payload is None:
            return None, "llm_review_invalid_json"
    if prepared_payload is None:
        prepared_payload = _apply_llm_review_overwrites(
            fields=baseline_fields,
            rows=[list(row) for row in baseline_rows if isinstance(row, list)],
            row_ids=[str(item) for item in baseline_row_ids],
            issues=parsed_review.get("issues") or [],
            overwrites=parsed_review.get("overwrites") or [],
        )
        prepared_payload["summary"] = parsed_review.get("summary") or {}
        prepared_payload["output_payload"] = None
    needs_more_review = bool(
        prepared_payload.get("needs_more_review")
        or _llm_review_summary_needs_more_review(prepared_payload.get("summary"))
    )
    review_mode = "llm_yomitoku_payload_review" if prepared_payload.get("output_payload") else "llm_verify_overwrite"
    review_meta = {
        "review_mode": review_mode,
        "llm_review": {
            "provider": effective_provider,
            "model": model_name,
            "summary": prepared_payload.get("summary") or {},
            "baseline_source": baseline.get("baseline_source"),
            "baseline_revision_id": baseline.get("baseline_revision_id"),
            "issues": prepared_payload.get("issues") or [],
            "proposed_overwrites": prepared_payload.get("applied_overwrites") or parsed_review.get("overwrites") or [],
            "applied_overwrites": prepared_payload.get("applied_overwrites") or [],
            "rejected_overwrites": prepared_payload.get("rejected_overwrites") or [],
            "applied_count": len(prepared_payload.get("applied_overwrites") or []),
            "rejected_count": len(prepared_payload.get("rejected_overwrites") or []),
            "needs_more_review": needs_more_review,
            "pdf_variant_requested": str(pdf_variant_meta.get("requested") or "raw"),
            "pdf_variant_used": str(pdf_variant_meta.get("used") or "raw"),
        },
    }
    if pdf_variant_meta.get("fallback_reason"):
        review_meta["llm_review"]["pdf_variant_fallback_reason"] = str(pdf_variant_meta["fallback_reason"])
    if isinstance(prepared_payload.get("output_payload"), dict):
        review_meta["llm_review"]["output_payload"] = prepared_payload["output_payload"]
    latest_draft = synchronous_write_input.get("draft")
    candidate_rows = prepared_payload.get("rows") or baseline_rows
    candidate_row_ids = prepared_payload.get("row_ids") or baseline_row_ids
    candidate_sheet_json = {
        "fields": list(baseline_fields),
        "header": list(baseline_header),
        "rows": [list(row) for row in candidate_rows if isinstance(row, list)],
        "row_ids": [str(item) for item in candidate_row_ids],
        "ui_mode": "sheet",
        "source": "llm_patch_candidate",
        "warnings": ["llm_patch_needs_review"] if needs_more_review else [],
    }
    latest_evidence = synchronous_write_input["evidence"]
    patch_candidate = patch_candidate_service.persist_patch_candidate(
        order_id=order_id,
        base_draft_id=(latest_draft or {}).get("id") if isinstance(latest_draft, dict) else None,
        base_evidence_run_id=(latest_evidence or {}).get("id") if isinstance(latest_evidence, dict) else None,
        provider=effective_provider,
        model=model_name,
        prompt_preset=None,
        baseline_source=review_meta["llm_review"].get("baseline_source"),
        baseline_revision_id=review_meta["llm_review"].get("baseline_revision_id"),
        candidate_state="proposed",
        summary_json={
            "llm_review": review_meta["llm_review"],
            "pdf_variant_requested": str(pdf_variant_meta.get("requested") or "raw"),
            "pdf_variant_used": str(pdf_variant_meta.get("used") or "raw"),
            "needs_more_review": needs_more_review,
        },
        issues_json=list(review_meta["llm_review"].get("issues") or []),
        patches_json={
            "applied_overwrites": prepared_payload.get("applied_overwrites") or [],
            "rejected_overwrites": prepared_payload.get("rejected_overwrites") or [],
        },
        proposed_draft_sheet_json=candidate_sheet_json,
        synchronous_write_input=synchronous_write_input,
    )
    if patch_candidate is None:
        return None, "llm_patch_candidate_persist_failed"
    try:
        workflow_state_service.refresh_workflow_state(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after LLM review candidate persist", order_id=order_id, error=str(exc))
    return {
        "id": order_id,
        "patch_candidate": patch_candidate,
        "latest_patch_candidate_id": patch_candidate.get("id"),
        "draft": get_latest_sheet_draft(order_id, backfill_from_revision=False),
        "workflow_state": get_order_workflow_state(order_id, refresh=False),
        "llm_review": review_meta["llm_review"],
    }, None
