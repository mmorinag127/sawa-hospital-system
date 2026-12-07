"""Reparse provider selection, prompts, and audit."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any
import json
import os
from loguru import logger
from datetime import date
from src.services.ocr_audit_contract import (
    parse_audit_int as _parse_audit_int,
    normalize_issue_code as _normalize_audit_issue_code,
    parse_issues as _parse_llm_reparse_audit_issues,
)
from src.services import ocr_llm_review_service
from src.services.fax_extractor import extract_fax_data
from src.services.ocr_pipeline_service import OCRPipelineOutputPendingError
from .current_sheet import (
    _resolve_llm_review_baseline,
    _resolve_reparse_current_sheet_baseline_rows,
)
from .primitives import (
    _build_markdown_table_string,
    _coerce_usage_int,
    _field_value_to_str,
    _normalize_daypart_key,
    _normalize_entry_date,
    _parse_strict_numeric_cell,
    _read_reparse_bool_env,
    _read_reparse_float_env,
    _read_reparse_int_env,
    _read_sheet_quantity_max_abs,
    _row_fields_from_template,
)
from .projection import (
    _collect_raw_payload_cell_issues,
    _extract_first_pass_rows_from_payload,
    _parse_sheet_fill_decision,
)
from .reparse_quality import (
    _build_reparse_block_anchor_hints,
    _compact_line_debug_item,
    _quantity_column_non_empty_counts,
)
from .runtime import _captured_reparse_read_input, _run_reparse_with_heartbeat
from .sheet_cells import (
    _extract_sheet_rows_from_payload,
    _template_quantity_column_indexes,
    _template_quantity_columns,
)


def _extract_usage_from_provider_debug(provider_debug: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(provider_debug, dict):
        return {}

    usage_raw = provider_debug.get("usage")
    if not isinstance(usage_raw, dict):
        attempts = provider_debug.get("attempts")
        if isinstance(attempts, list) and attempts:
            last_attempt = attempts[-1]
            if isinstance(last_attempt, dict):
                usage_raw = last_attempt.get("usage")
    if not isinstance(usage_raw, dict):
        return {}

    prompt_tokens = _coerce_usage_int(usage_raw.get("prompt_tokens"))
    completion_tokens = _coerce_usage_int(usage_raw.get("completion_tokens"))
    total_tokens = _coerce_usage_int(usage_raw.get("total_tokens"))
    cached_content_tokens = _coerce_usage_int(usage_raw.get("cached_content_tokens"))

    if total_tokens <= 0:
        total_tokens = prompt_tokens + completion_tokens
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cached_content_tokens": cached_content_tokens,
    }


def _resolve_reparse_cost_rates(
    *,
    provider: str,
    model: str | None,
) -> tuple[float, float]:
    normalized_provider = str(provider or "").strip().lower()
    normalized_model = str(model or "").strip().lower()
    if normalized_provider == "gemini":
        if "pro" in normalized_model:
            input_rate = _read_reparse_float_env(
                "OCR_REPARSE_COST_GEMINI_PRO_INPUT_USD_PER_1M",
                1.25,
                min_value=0.0,
            )
            output_rate = _read_reparse_float_env(
                "OCR_REPARSE_COST_GEMINI_PRO_OUTPUT_USD_PER_1M",
                10.0,
                min_value=0.0,
            )
        else:
            input_rate = _read_reparse_float_env(
                "OCR_REPARSE_COST_GEMINI_FLASH_INPUT_USD_PER_1M",
                0.30,
                min_value=0.0,
            )
            output_rate = _read_reparse_float_env(
                "OCR_REPARSE_COST_GEMINI_FLASH_OUTPUT_USD_PER_1M",
                2.50,
                min_value=0.0,
            )
    elif normalized_provider == "openai":
        input_rate = _read_reparse_float_env(
            "OCR_REPARSE_COST_OPENAI_INPUT_USD_PER_1M",
            5.0,
            min_value=0.0,
        )
        output_rate = _read_reparse_float_env(
            "OCR_REPARSE_COST_OPENAI_OUTPUT_USD_PER_1M",
            15.0,
            min_value=0.0,
        )
    else:
        input_rate = _read_reparse_float_env(
            "OCR_REPARSE_COST_INPUT_USD_PER_1M",
            0.0,
            min_value=0.0,
        )
        output_rate = _read_reparse_float_env(
            "OCR_REPARSE_COST_OUTPUT_USD_PER_1M",
            0.0,
            min_value=0.0,
        )
    return input_rate, output_rate


def _estimate_reparse_llm_cost(
    *,
    provider: str | None,
    model: str | None,
    provider_debug: dict[str, Any] | None,
) -> dict[str, Any] | None:
    normalized_provider = str(provider or "").strip().lower()
    if normalized_provider not in {"gemini", "openai"}:
        return None

    usage = _extract_usage_from_provider_debug(provider_debug)
    if not usage or usage.get("total_tokens", 0) <= 0:
        return None

    input_rate, output_rate = _resolve_reparse_cost_rates(
        provider=normalized_provider,
        model=model,
    )
    estimated_cost: float | None = None
    if input_rate > 0.0 or output_rate > 0.0:
        estimated_cost = (
            (float(usage.get("prompt_tokens", 0)) * input_rate)
            + (float(usage.get("completion_tokens", 0)) * output_rate)
        ) / 1_000_000.0

    soft_limit = _read_reparse_float_env(
        "OCR_REPARSE_COST_SOFT_LIMIT_USD",
        0.10,
        min_value=0.0,
    )
    hard_limit = _read_reparse_float_env(
        "OCR_REPARSE_COST_HARD_LIMIT_USD",
        1.00,
        min_value=0.0,
    )

    over_soft = (
        estimated_cost is not None
        and soft_limit > 0.0
        and estimated_cost > soft_limit
    )
    over_hard = (
        estimated_cost is not None
        and hard_limit > 0.0
        and estimated_cost > hard_limit
    )
    return {
        "provider": normalized_provider,
        "model": str(model or "").strip() or None,
        "usage": usage,
        "pricing": {
            "input_usd_per_1m_tokens": input_rate,
            "output_usd_per_1m_tokens": output_rate,
        },
        "estimated_cost_usd": estimated_cost,
        "soft_limit_usd": soft_limit,
        "hard_limit_usd": hard_limit,
        "over_soft_limit": bool(over_soft),
        "over_hard_limit": bool(over_hard),
    }


def _build_llm_review_prompt_rows(
    *,
    fields: list[str],
    rows: list[list[str]],
    row_ids: list[str],
) -> list[dict[str, Any]]:
    return ocr_llm_review_service.build_llm_review_prompt_rows(
        fields=fields,
        rows=rows,
        row_ids=row_ids,
    )


def _build_llm_review_prompts(
    *,
    provider: str,
    template: dict[str, Any],
    baseline: dict[str, Any],
    pdf_variant_requested: str = "raw",
    pdf_variant_used: str = "raw",
    pdf_variant_fallback_reason: str | None = None,
    prompt_override: str | None = None,
) -> tuple[str, str]:
    return ocr_llm_review_service.build_llm_review_prompts(
        provider=provider,
        template=template,
        baseline=baseline,
        pdf_variant_requested=pdf_variant_requested,
        pdf_variant_used=pdf_variant_used,
        pdf_variant_fallback_reason=pdf_variant_fallback_reason,
        prompt_override=prompt_override,
        truncate_assist_text=_truncate_assist_text,
        compact_prompt_tables=_compact_prompt_tables,
        compact_prompt_cell_issues=_compact_prompt_cell_issues,
    )


class RemovedOcrProviderError(ValueError):
    pass


def _normalize_reparse_provider(value: str | None) -> str | None:
    if not value:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"pipeline", "openai", "gemini"}:
        return normalized
    if normalized == "tesseract":
        raise RemovedOcrProviderError("ocr_provider=tesseract has been removed")
    return None


def _truncate_assist_text(value: str, max_chars: int = 6000) -> str:
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n...(truncated)"


def _looks_like_generated_reparse_prompt(value: object) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    markers = (
        "Second-pass repair mode:",
        "Second-pass OCR repair mode:",
        "Current sheet/baseline rows shown to the user:",
        "Structural block anchor summary:",
        "Evaluator feedback from previous OCR draft:",
        "Automatic fallback context:",
        "Date block layout summary:",
        "Suspicious blank-edge placement hints from the current OCR draft:",
    )
    return any(marker in text for marker in markers)


def _compact_prompt_tables(pipeline_output: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(pipeline_output, dict):
        return []
    collected: list[dict[str, Any]] = []
    seen_table_ids: set[str] = set()

    def _push(table_payload: object) -> None:
        if not isinstance(table_payload, dict):
            return
        table_id = str(table_payload.get("table_id") or "").strip()
        if table_id and table_id in seen_table_ids:
            return
        if table_id:
            seen_table_ids.add(table_id)
        rows = table_payload.get("rows")
        cells = table_payload.get("cells")
        entry: dict[str, Any] = {
            "table_id": table_id,
            "page_index": table_payload.get("page_index"),
            "row_count": table_payload.get("row_count"),
            "col_count": table_payload.get("col_count"),
        }
        if isinstance(rows, list) and rows:
            entry["rows_preview"] = rows[:12]
        if isinstance(cells, list) and cells:
            compact_cells: list[dict[str, Any]] = []
            for cell in cells[:24]:
                if not isinstance(cell, dict):
                    continue
                compact_cells.append(
                    {
                        "row_index": cell.get("row_index"),
                        "col_index": cell.get("col_index"),
                        "row_span": cell.get("row_span"),
                        "col_span": cell.get("col_span"),
                        "text": cell.get("text"),
                        "bbox": cell.get("bbox"),
                    }
                )
            if compact_cells:
                entry["cells_preview"] = compact_cells
        if entry.get("rows_preview") or entry.get("cells_preview"):
            collected.append(entry)

    top_tables = pipeline_output.get("tables")
    if isinstance(top_tables, list):
        for table_payload in top_tables[:6]:
            _push(table_payload)
    pages = pipeline_output.get("pages")
    if isinstance(pages, list):
        for page_payload in pages[:4]:
            if not isinstance(page_payload, dict):
                continue
            page_tables = page_payload.get("tables")
            if not isinstance(page_tables, list):
                continue
            for table_payload in page_tables[:4]:
                _push(table_payload)
    return collected[:6]


def _compact_prompt_quantity_subgrid_passes(
    pipeline_output: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(pipeline_output, dict):
        return []
    raw_passes = pipeline_output.get("quantity_subgrid_passes")
    if not isinstance(raw_passes, list):
        return []
    collected: list[dict[str, Any]] = []
    for item in raw_passes[:4]:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for key in (
            "page_index",
            "table_index",
            "body_start_row",
            "menu_col_index",
            "quantity_start_col_index",
            "row_count",
            "quantity_col_count",
            "crop_box_norm",
        ):
            value = item.get(key)
            if value is not None:
                entry[key] = value
        table_raw = item.get("table_raw")
        if isinstance(table_raw, str) and table_raw.strip():
            entry["table_raw"] = _truncate_assist_text(table_raw.strip(), max_chars=4000)
        tables = item.get("tables")
        if isinstance(tables, list) and tables:
            compact_tables: list[dict[str, Any]] = []
            for table in tables[:2]:
                if not isinstance(table, dict):
                    continue
                compact_table: dict[str, Any] = {
                    "table_id": table.get("table_id"),
                    "page_index": table.get("page_index"),
                    "row_count": table.get("row_count"),
                    "col_count": table.get("col_count"),
                }
                rows = table.get("rows")
                if isinstance(rows, list) and rows:
                    compact_table["rows_preview"] = [list(row) for row in rows[:20] if isinstance(row, list)]
                if compact_table.get("rows_preview"):
                    compact_tables.append(compact_table)
            if compact_tables:
                entry["tables"] = compact_tables
        normalized_rows = item.get("normalized_rows")
        if isinstance(normalized_rows, list) and normalized_rows:
            entry["normalized_rows_preview"] = [
                list(row) for row in normalized_rows[:20] if isinstance(row, list)
            ]
        normalization_patches = item.get("normalization_patches")
        if isinstance(normalization_patches, list) and normalization_patches:
            entry["normalization_patches"] = [
                {
                    "row_index": patch.get("row_index"),
                    "col_index": patch.get("col_index"),
                    "original_text": patch.get("original_text"),
                    "normalized_text": patch.get("normalized_text"),
                    "prev_neighbor": patch.get("prev_neighbor"),
                    "next_neighbor": patch.get("next_neighbor"),
                }
                for patch in normalization_patches[:40]
                if isinstance(patch, dict)
            ]
        if entry:
            collected.append(entry)
    return collected


def _compact_prompt_cell_issues(
    pipeline_output: dict[str, Any] | None,
    template: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(pipeline_output, dict):
        return []
    raw_issues = _collect_raw_payload_cell_issues(pipeline_output, template)
    compact: list[dict[str, Any]] = []
    for issue in raw_issues[:60]:
        compact.append(
            {
                "table_id": issue.get("table_id"),
                "source_row_index": issue.get("source_row_index", issue.get("row_index")),
                "column_index": issue.get("column_index"),
                "field": issue.get("field"),
                "issue_code": issue.get("issue_code"),
                "severity": issue.get("severity"),
                "bbox": issue.get("bbox"),
                "text": issue.get("text"),
                "value": issue.get("value"),
                "row_span": issue.get("row_span"),
                "col_span": issue.get("col_span"),
                "max_allowed": issue.get("max_allowed"),
                "source": issue.get("source"),
            }
        )
    return compact


def _build_llm_assist_baseline_rows(
    baseline: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(baseline, dict):
        return []
    fields = [str(field).strip() for field in (baseline.get("fields") or []) if str(field).strip()]
    rows = [list(row) for row in (baseline.get("rows") or []) if isinstance(row, list)]
    row_ids = [str(item).strip() for item in (baseline.get("row_ids") or []) if str(item).strip()]
    if not fields or not rows:
        return []
    return _build_llm_review_prompt_rows(
        fields=fields,
        rows=rows,
        row_ids=row_ids,
    )


def _resolve_reparse_baseline_rows_for_structure(
    baseline: dict[str, Any] | None,
) -> tuple[list[str], list[list[str]], list[str], str]:
    if not isinstance(baseline, dict):
        return [], [], [], ""
    structure_fields = baseline.get("structure_fields")
    fields = [
        str(field or "").strip()
        for field in ((structure_fields if isinstance(structure_fields, list) and structure_fields else baseline.get("fields")) or [])
        if str(field or "").strip()
    ]
    if not fields:
        return [], [], [], ""
    structural_rows = [
        list(row)
        for row in ((baseline.get("structural_rows") or baseline.get("structure_rows")) or [])
        if isinstance(row, list)
    ]
    structural_row_ids = [
        str(item).strip()
        for item in ((baseline.get("structural_row_ids") or baseline.get("structure_row_ids")) or [])
        if str(item).strip()
    ]
    structural_source = str(
        baseline.get("structural_baseline_source") or baseline.get("structure_source") or ""
    ).strip()
    if structural_rows:
        if len(structural_row_ids) < len(structural_rows):
            structural_row_ids.extend(
                [f"structural-row-{idx + 1}" for idx in range(len(structural_row_ids), len(structural_rows))]
            )
        return fields, structural_rows, structural_row_ids[: len(structural_rows)], structural_source or "structure"

    rows = [list(row) for row in (baseline.get("rows") or []) if isinstance(row, list)]
    row_ids = [str(item).strip() for item in (baseline.get("row_ids") or []) if str(item).strip()]
    if len(row_ids) < len(rows):
        row_ids.extend([f"sheet-row-{idx + 1}" for idx in range(len(row_ids), len(rows))])
    return fields, rows, row_ids[: len(rows)], str(baseline.get("baseline_source") or "").strip() or "sheet"


def _build_llm_assist_structural_rows(
    baseline: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    fields, rows, row_ids, _source = _resolve_reparse_baseline_rows_for_structure(baseline)
    if not fields or not rows:
        return []
    return _build_llm_review_prompt_rows(
        fields=fields,
        rows=rows,
        row_ids=row_ids,
    )


def _build_reparse_current_sheet_markdown_anchor(
    baseline: dict[str, Any] | None,
) -> str:
    fields, header, rows, row_ids, _source = _resolve_reparse_current_sheet_baseline_rows(baseline)
    if not fields or not rows:
        return ""
    markdown_rows: list[list[str]] = []
    for idx, row in enumerate(rows):
        row_id = row_ids[idx] if idx < len(row_ids) else f"sheet-row-{idx + 1}"
        markdown_rows.append([row_id, *[_field_value_to_str(cell) for cell in row]])
    return _build_markdown_table_string(["row_id", *header], markdown_rows)


def _normalize_prompt_block_date(value: object) -> str:
    normalized = _normalize_entry_date(value)
    if isinstance(normalized, date):
        return normalized.strftime("%m/%d")
    return str(value or "").strip()


def _prompt_row_value(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def _summarize_prompt_row_blocks(
    prompt_rows: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    rows = [dict(row) for row in (prompt_rows or []) if isinstance(row, dict)]
    if not rows:
        return []
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for idx, row in enumerate(rows):
        date_label = _normalize_prompt_block_date(
            _prompt_row_value(row, "date_mmdd", "date", "menu_date")
        )
        daypart_raw = _prompt_row_value(row, "daypart")
        daypart = _normalize_daypart_key(daypart_raw) or daypart_raw
        menu_name = _prompt_row_value(row, "menu_name", "menu")
        key = (date_label, daypart)
        if current and current.get("_key") == key:
            current["row_end"] = idx
            current["row_count"] = int(current.get("row_count") or 0) + 1
            if menu_name:
                current_menus = current.setdefault("_menus", [])
                if menu_name not in current_menus and len(current_menus) < 4:
                    current_menus.append(menu_name)
            continue
        current = {
            "_key": key,
            "_menus": [menu_name] if menu_name else [],
            "row_start": idx,
            "row_end": idx,
            "row_count": 1,
            "date_mmdd": date_label,
            "daypart": daypart,
        }
        blocks.append(current)
    summarized: list[dict[str, Any]] = []
    for block in blocks:
        entry = {
            "row_start": int(block.get("row_start") or 0),
            "row_end": int(block.get("row_end") or 0),
            "row_count": int(block.get("row_count") or 0),
            "date_mmdd": str(block.get("date_mmdd") or ""),
            "daypart": str(block.get("daypart") or ""),
        }
        menus = [str(item).strip() for item in block.get("_menus", []) if str(item).strip()]
        if menus:
            entry["menu_examples"] = menus[:4]
        summarized.append(entry)
    return summarized


def _summarize_prompt_date_blocks(
    prompt_rows: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    blocks = _summarize_prompt_row_blocks(prompt_rows)
    if not blocks:
        return []
    summarized: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for block in blocks:
        if not isinstance(block, dict):
            continue
        date_mmdd = str(block.get("date_mmdd") or "").strip()
        row_start = block.get("row_start")
        row_end = block.get("row_end")
        row_count = block.get("row_count")
        daypart = str(block.get("daypart") or "").strip()
        if not isinstance(row_start, int) or not isinstance(row_end, int):
            continue
        if current is None or current.get("date_mmdd") != date_mmdd:
            current = {
                "date_mmdd": date_mmdd,
                "row_start": row_start,
                "row_end": row_end,
                "row_count": int(row_count or 0),
                "sub_blocks": [
                    {
                        "daypart": daypart,
                        "row_start": row_start,
                        "row_end": row_end,
                        "row_count": int(row_count or 0),
                    }
                ],
            }
            summarized.append(current)
            continue
        current["row_end"] = row_end
        current["row_count"] = int(current.get("row_count") or 0) + int(row_count or 0)
        sub_blocks = current.setdefault("sub_blocks", [])
        if isinstance(sub_blocks, list):
            sub_blocks.append(
                {
                    "daypart": daypart,
                    "row_start": row_start,
                    "row_end": row_end,
                    "row_count": int(row_count or 0),
                }
            )
    return summarized


def _summarize_tabular_row_blocks(
    rows: list[list[str]] | None,
    *,
    date_index: int = 0,
    daypart_index: int = 1,
    menu_index: int = 2,
) -> list[dict[str, Any]]:
    prompt_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(rows or []):
        if not isinstance(row, list):
            continue
        prompt_rows.append(
            {
                "row_id": f"row-{idx + 1}",
                "date_mmdd": row[date_index] if date_index < len(row) else "",
                "daypart": row[daypart_index] if daypart_index < len(row) else "",
                "menu_name": row[menu_index] if menu_index < len(row) else "",
            }
        )
    return _summarize_prompt_row_blocks(prompt_rows)


def _summarize_tabular_date_blocks(
    rows: list[list[str]] | None,
    *,
    date_index: int = 0,
    daypart_index: int = 1,
    menu_index: int = 2,
) -> list[dict[str, Any]]:
    prompt_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(rows or []):
        if not isinstance(row, list):
            continue
        prompt_rows.append(
            {
                "row_id": f"row-{idx + 1}",
                "date_mmdd": row[date_index] if date_index < len(row) else "",
                "daypart": row[daypart_index] if daypart_index < len(row) else "",
                "menu_name": row[menu_index] if menu_index < len(row) else "",
            }
        )
    return _summarize_prompt_date_blocks(prompt_rows)


def _collect_candidate_blank_edge_hints(
    *,
    candidate_rows: list[list[str]] | None,
    quantity_columns: list[dict[str, str | int]] | None,
    date_blocks: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    normalized_rows = [list(row) for row in (candidate_rows or []) if isinstance(row, list)]
    if not normalized_rows:
        return []
    quantity_indexes: list[int] = []
    for column in quantity_columns or []:
        try:
            col_idx = int(column.get("index"))  # type: ignore[arg-type]
        except Exception:
            continue
        if col_idx >= 0:
            quantity_indexes.append(col_idx)
    if not quantity_indexes:
        return []

    hints: list[dict[str, Any]] = []
    for block in date_blocks or []:
        if not isinstance(block, dict):
            continue
        row_start = block.get("row_start")
        row_end = block.get("row_end")
        if not isinstance(row_start, int) or not isinstance(row_end, int):
            continue
        if row_start < 0 or row_end < row_start:
            continue
        row_indexes = list(range(row_start, min(row_end, len(normalized_rows) - 1) + 1))
        if not row_indexes:
            continue
        filled_row_indexes: list[int] = []
        blank_row_indexes: list[int] = []
        for row_idx in row_indexes:
            row = normalized_rows[row_idx]
            has_numeric = False
            for col_idx in quantity_indexes:
                if col_idx < len(row) and _parse_strict_numeric_cell(row[col_idx]) is not None:
                    has_numeric = True
                    break
            if has_numeric:
                filled_row_indexes.append(row_idx)
            else:
                blank_row_indexes.append(row_idx)
        if not filled_row_indexes or not blank_row_indexes:
            continue
        leading_blank_count = 0
        for row_idx in row_indexes:
            if row_idx in blank_row_indexes:
                leading_blank_count += 1
                continue
            break
        trailing_blank_count = 0
        for row_idx in reversed(row_indexes):
            if row_idx in blank_row_indexes:
                trailing_blank_count += 1
                continue
            break
        if trailing_blank_count <= 0 or leading_blank_count > 0:
            continue
        hint = {
            "date_mmdd": block.get("date_mmdd"),
            "row_start": row_start,
            "row_end": row_end,
            "filled_row_indexes": filled_row_indexes[:40],
            "blank_row_indexes": blank_row_indexes[:40],
            "trailing_blank_row_indexes": row_indexes[-trailing_blank_count:][:20],
            "pattern": "trailing_blank_run_after_filled_rows",
            "note": "Verify that blank rows were not rotated to the end of the date block.",
        }
        sub_blocks = block.get("sub_blocks")
        if isinstance(sub_blocks, list) and sub_blocks:
            hint["sub_blocks"] = sub_blocks[:8]
        hints.append(hint)
    return hints


def _compact_llm_reparse_audit_feedback(audit_result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(audit_result, dict) or not audit_result:
        return None
    compact = {
        "status": str(audit_result.get("status") or "").strip().lower() or None,
        "provider": str(audit_result.get("actual_provider") or audit_result.get("provider") or "").strip() or None,
        "model": str(audit_result.get("model") or "").strip() or None,
        "issue_count": int(audit_result.get("issue_count") or 0),
        "blocking_issue_count": int(audit_result.get("blocking_issue_count") or 0),
        "issues": [dict(item) for item in (audit_result.get("issues") or [])[:12] if isinstance(item, dict)],
        "blocking_issues": [
            dict(item) for item in (audit_result.get("blocking_issues") or [])[:8] if isinstance(item, dict)
        ],
    }
    error = str(audit_result.get("error") or "").strip()
    if error:
        compact["error"] = error
    threshold = audit_result.get("threshold")
    if isinstance(threshold, dict) and threshold:
        compact["threshold"] = dict(threshold)
    return compact


def _resolve_reparse_llm_baseline(
    *, order_id: str, template: dict[str, Any],
    fallback_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    captured = _captured_reparse_read_input(order_id)
    if captured is None or not isinstance(fallback_payload, dict):
        return None
    return _resolve_llm_review_baseline(
        order_id=order_id, payload=fallback_payload, template=template,
        synchronous_write_input=captured,
    )


def _build_llm_assist_prompt(
    *,
    provider: str,
    template: dict,
    pipeline_output: dict | None,
    llm_assist: bool,
    prompt_preset: str | None = None,
    failure_context: dict[str, Any] | None = None,
    baseline: dict[str, Any] | None = None,
    evaluator_feedback: dict[str, Any] | None = None,
    draft_rows_override: list[list[str]] | None = None,
    draft_rows_label: str | None = None,
    first_pass_rows_override: list[list[str]] | None = None,
) -> str | None:
    prompt_key = "openai_ocr_prompt" if provider == "openai" else "gemini_ocr_prompt"
    base_custom = str(template.get(prompt_key) or "").strip()
    sections: list[str] = []
    if base_custom and not _looks_like_generated_reparse_prompt(base_custom):
        sections.append(f"Facility-specific instruction:\n{base_custom}")
    if llm_assist:
        preset_text = _build_llm_assist_preset_instruction(prompt_preset)
        if preset_text:
            sections.append(f"Operator-selected focus preset:\n{preset_text}")
        first_pass_rows = [list(row) for row in (first_pass_rows_override or []) if isinstance(row, list)]
        if not first_pass_rows and isinstance(pipeline_output, dict):
            first_pass_rows = _extract_first_pass_rows_from_payload(pipeline_output, template)
            if not first_pass_rows:
                first_pass_rows = _extract_sheet_rows_from_payload(pipeline_output, template)
        structural_fields = (
            [str(field).strip() for field in (baseline.get("structure_fields") or []) if str(field).strip()]
            if isinstance(baseline, dict)
            else []
        )
        if not structural_fields and isinstance(baseline, dict):
            structural_fields = [
                str(field).strip() for field in (baseline.get("fields") or []) if str(field).strip()
            ]
        structural_rows = (
            [list(row) for row in (baseline.get("structure_rows") or []) if isinstance(row, list)]
            if isinstance(baseline, dict)
            else []
        )
        if not structural_rows and isinstance(baseline, dict):
            structural_rows = [list(row) for row in (baseline.get("rows") or []) if isinstance(row, list)]
        block_anchor_hints = _build_reparse_block_anchor_hints(
            structural_fields=structural_fields,
            structural_rows=structural_rows,
            first_pass_fields=_row_fields_from_template(template) or structural_fields,
            first_pass_rows=first_pass_rows,
        )
        sections.append(
            "Second-pass repair mode:\n"
            "- Treat the first-pass yomitoku output as the baseline draft.\n"
            "- Treat the current sheet/baseline rows as the row structure shown to the user; existing quantities may be stale and must be re-verified against the fax.\n"
            "- Use the fax image to repair or confirm that draft, not to replace the whole table unnecessarily.\n"
            "- Determine each date/daypart block's quantity pattern first, then emit only the row-level patches needed against the current sheet.\n"
            "- The current sheet's canonical daypart blocks are 朝/昼/夕.\n"
            "- Fax-side 区分/category tokens may be aliases, sublabels, continuation marks, OCR noise, or blanks rather than literal 朝/昼/夕 values.\n"
            "- Treat fax-side 区分/category tokens such as 主, 副, 汁, タ, VE, MO, 品, A/B, single letters, and blank cells as auxiliary within-block hints unless the fax clearly shows a new canonical 朝/昼/夕 boundary.\n"
            "- The output quantity columns are only the target qty.* columns from the current sheet.\n"
            "- Fax-side numeric columns with no clear target header match (for example totals, subtotal/helper columns, '#'-style helper columns, symbols, or facility-only extra columns) must be ignored rather than shifted into the nearest target column.\n"
            "- Never shift a contiguous run of quantities left or right just to populate more target columns.\n"
            "- If the fax only supports some target quantity columns for a row, fill only those supported targets and leave the remaining target columns blank.\n"
            "- Keep row order stable.\n"
            "- row_index is the structural row position from the current sheet; blank rows still consume row indexes.\n"
            "- Return sparse row patches only.\n"
            "- Omit unchanged rows entirely.\n"
            "- In each returned row object, include row_index plus only the mutable fields that must change.\n"
            "- Omit unchanged fields inside a returned row object.\n"
            "- To explicitly blank a mutable cell, include that field with empty string.\n"
            "- Do not return structural anchor fields such as date/daypart/menu; the current sheet already owns them.\n"
            "- Display-only helper cells include operator-configured helper columns such as 合計 or 副区分; keep them in their own columns and never reinterpret them as qty.* targets.\n"
            "- Block-level helper columns such as 合計 belong to the whole date/daypart block, not to an arbitrary sibling row.\n"
            "- When a block-level helper value appears once within a date/daypart block, place it only on the first structural row of that block and leave the remaining rows blank.\n"
            "- If a block-level helper column shows conflicting values inside one date/daypart block, leave that helper column blank for the block instead of guessing.\n"
            "- remarks is mutable only when the fax shows text in the actual 備考/notes cell.\n"
            "- Do not create new remarks from side notes, allergy notes, prohibited-diet annotations, or margin text when the current sheet remarks cell is blank.\n"
            "- Fill missing cells when readable; keep empty string when unreadable.\n"
            "- It is valid for some rows to remain blank across all quantity columns.\n"
            "- Do not compress blank rows out of the output, even when the first visible quantity appears later in the block.\n"
            "- If evaluator feedback identifies one structural drift example, re-check every date/daypart block for the same pattern before returning JSON.\n"
            "- Do NOT fill a row unless a quantity is directly visible for that row or an explicit visual span clearly covers that row.\n"
            "- When the sheet contains more structural rows than first-pass OCR, preserve the structural rows and insert blank quantity rows where evidence is missing.\n"
            "- If a handwritten quantity is unreadable, infer only from nearby recognized quantities within the same date/daypart block when continuity is clear; otherwise keep empty string.\n"
            "- Continuity is never clear across a block boundary or across blank-anchor structural rows.\n"
            "- Keep blank-anchor structural rows at their exact row indexes; never rotate them to the end of a block.\n"
            "- Leading blank rows inside a date/daypart block may be intentional; keep them at the start of that block unless direct row-level evidence says otherwise.\n"
            "- Do not trade missing blank rows for extra repeated quantities later in the block.\n"
            "- If a parenthesis/bracket mark spans multiple quantity cells with one number, copy that number to every covered cell.\n"
            "- If arrows/vertical range lines indicate a number applies to a span, copy that number to all cells in that span.\n"
            "- Never extend a quantity into visually separate rows above or below the marked block.\n"
            "- Apply copying/inference only within the clearly indicated range.\n"
            "- Quantity cells must contain digits only.\n"
            "- Structured table cells and suspicious-cell diagnostics are provided below; use them when deciding what to repair.\n"
            "- Return strict JSON only."
        )
        if isinstance(failure_context, dict) and failure_context:
            try:
                failure_text = json.dumps(failure_context, ensure_ascii=False)
            except TypeError:
                failure_text = str(failure_context)
            sections.append(
                "Automatic fallback context:\n"
                "The first-pass yomitoku/pipeline OCR did not produce parseable order lines.\n"
                f"{_truncate_assist_text(failure_text, max_chars=4000)}"
            )
        baseline_rows = _build_llm_assist_baseline_rows(baseline)
        structural_prompt_rows = _build_llm_assist_structural_rows(baseline)
        baseline_date_ranges = _summarize_prompt_date_blocks(structural_prompt_rows or baseline_rows)
        if baseline_rows:
            baseline_source = (
                str(baseline.get("baseline_source") or "").strip()
                if isinstance(baseline, dict)
                else ""
            )
            baseline_revision_id = (
                str(baseline.get("baseline_revision_id") or "").strip()
                if isinstance(baseline, dict)
                else ""
            )
            baseline_sections = [
                "Current sheet/baseline rows shown to the user:\n"
                f"{_truncate_assist_text(json.dumps(baseline_rows[:80], ensure_ascii=False), max_chars=5000)}"
            ]
            if baseline_source:
                baseline_sections.append(f"Current baseline source: {baseline_source}")
            if baseline_revision_id:
                baseline_sections.append(f"Current baseline revision_id: {baseline_revision_id}")
            sections.append("\n".join(baseline_sections))
            current_sheet_markdown = _build_reparse_current_sheet_markdown_anchor(baseline)
            if current_sheet_markdown:
                sections.append(
                    "Current sheet markdown anchor (leading row_id column is anchor-only; do not include row_id in output JSON):\n"
                    f"{_truncate_assist_text(current_sheet_markdown, max_chars=7000)}"
                )
            baseline_block_ranges = _summarize_prompt_row_blocks(structural_prompt_rows or baseline_rows)
            if baseline_block_ranges:
                sections.append(
                    "Row block boundaries from structural sheet/baseline:\n"
                    f"{_truncate_assist_text(json.dumps(baseline_block_ranges[:80], ensure_ascii=False), max_chars=5000)}"
                )
                sections.append(
                    "Block boundary rules:\n"
                    "- Treat each consecutive date/daypart block above as a hard row boundary.\n"
                    "- Keep every quantity inside its own block.\n"
                    "- If a block has no direct visual quantity evidence, keep the whole block blank.\n"
                    "- Never start the next block's quantity before that block begins.\n"
                    "- Never let one handwritten number continue past the end row of its marked block."
                )
                sections.append(
                    "Daypart/category normalization rules:\n"
                    "- A change in fax-side 区分/category token alone is not enough to move a row into another canonical block.\n"
                    "- When fax-side 区分/category tokens are blank, noisy, or facility-specific, anchor rows by current-sheet order, neighboring menu names, and quantity continuity inside the same canonical block.\n"
                    "- Prefer the current-sheet 朝/昼/夕 block unless the fax explicitly shows a different canonical boundary.\n"
                    "- Do not move fax-side side notes or forbidden-diet annotations into the remarks column unless the current-sheet row already has that same note.\n"
                    "- For labeled side-note counts such as 肉4, 魚5, or 揚げ物6, map the number only to the semantically matching target column when that label is explicit and singular.\n"
                    "- If a side-note label is compound, facility-specific, or has no clear target qty.* column, do not force it into the nearest quantity column."
                )
        if baseline_date_ranges:
            sections.append(
                "Date block layout summary:\n"
                f"{_truncate_assist_text(json.dumps(baseline_date_ranges[:80], ensure_ascii=False), max_chars=5000)}"
            )
            sections.append(
                "Date block rules:\n"
                "- Inside each date block, preserve the exact order of its sub-blocks.\n"
                "- Blank sub-blocks may appear at the start, middle, or end of a date block.\n"
                "- Do NOT rotate a blank sub-block to the end of a date block just because later rows have quantities.\n"
                "- If the first visible quantity for a date block appears below the top rows, keep all earlier structural rows blank.\n"
                "- Never shift a lower handwritten quantity upward into earlier rows of the same date block.\n"
                "- If a sequence of blank-anchor rows exists before a visible handwritten quantity, keep that full sequence blank.\n"
                "- If one or more blank rows appear before the next visible handwritten number, those earlier rows must stay blank.\n"
                "- Never pull the next meal block's number upward just to remove blank rows.\n"
                "- A later meal block's quantity must never overwrite an earlier meal block's filled rows."
            )
        if structural_prompt_rows:
            structure_source = ""
            if isinstance(baseline, dict):
                structure_source = str(
                    baseline.get("structural_baseline_source")
                    or baseline.get("structure_source")
                    or ""
                ).strip()
            structure_sections = [
                "Structural sheet rows for blank-anchor preservation:\n"
                f"{_truncate_assist_text(json.dumps(structural_prompt_rows[:80], ensure_ascii=False), max_chars=5000)}"
            ]
            if structure_source:
                structure_sections.append(f"Structural baseline source: {structure_source}")
            sections.append("\n".join(structure_sections))
        block_ranges = block_anchor_hints.get("blocks")
        if isinstance(block_ranges, list) and block_ranges:
            sections.append(
                "Structural block anchor summary:\n"
                f"{_truncate_assist_text(json.dumps(block_ranges[:80], ensure_ascii=False), max_chars=5000)}"
            )
        if bool(block_anchor_hints.get("reference_alignment_weak")):
            sections.append(
                "Reference row alignment warning:\n"
                "- First-pass row keys are too noisy to use as row-index anchors.\n"
                "- Use only the structural date/daypart block boundaries from the current sheet.\n"
                "- Do not infer blank-anchor row indexes from the noisy first-pass rows."
            )
        unmatched_structural_row_indexes = block_anchor_hints.get("unmatched_structural_row_indexes")
        if not unmatched_structural_row_indexes:
            unmatched_structural_row_indexes = block_anchor_hints.get("structural_blank_anchor_row_indexes")
        if isinstance(unmatched_structural_row_indexes, list) and unmatched_structural_row_indexes:
            sections.append(
                "Blank-anchor structural row indexes:\n"
                f"{_truncate_assist_text(json.dumps(unmatched_structural_row_indexes[:120], ensure_ascii=False), max_chars=2000)}\n"
                "- These structural rows were not matched by first-pass OCR.\n"
                "- Keep them blank unless the fax shows direct row-level evidence.\n"
                "- Never backfill them from the next block."
            )
        if baseline_rows and first_pass_rows and len(baseline_rows) > len(first_pass_rows):
            sections.append(
                "Structural row preservation hint:\n"
                f"- Current sheet rows: {len(baseline_rows)}.\n"
                f"- First-pass yomitoku rows: {len(first_pass_rows)}.\n"
                "- Missing structural rows are not a license to copy neighboring quantities.\n"
                "- Keep quantity cells empty on unmatched structural rows unless the fax shows a direct mark or explicit span for them."
            )
        if baseline_rows:
            baseline_quantity_columns = [
                column
                for column in _template_quantity_columns(template)
                if isinstance(column, dict)
            ]
            candidate_blank_hint_rows = (
                [list(row) for row in (draft_rows_override or []) if isinstance(row, list)]
                or first_pass_rows
            )
            trailing_blank_hints = _collect_candidate_blank_edge_hints(
                candidate_rows=candidate_blank_hint_rows,
                quantity_columns=baseline_quantity_columns,
                date_blocks=baseline_date_ranges,
            )
            if trailing_blank_hints:
                sections.append(
                    "Suspicious blank-edge placement hints from the current OCR draft:\n"
                    f"{_truncate_assist_text(json.dumps(trailing_blank_hints[:40], ensure_ascii=False), max_chars=4000)}\n"
                    "- These are suspicious only; verify against the fax image before changing rows.\n"
                    "- If a blank run belongs earlier in the date block, move it back to the correct structural rows."
                )
        compact_feedback = _compact_llm_reparse_audit_feedback(evaluator_feedback)
        feedback_issue_codes: set[str] = set()
        if compact_feedback:
            feedback_issue_codes = {
                _normalize_audit_issue_code(item.get("issue_code"))
                for item in (compact_feedback.get("issues") or [])
                if isinstance(item, dict)
            }
            sections.append(
                "Evaluator feedback from previous OCR draft:\n"
                f"{_truncate_assist_text(json.dumps(compact_feedback, ensure_ascii=False), max_chars=6000)}"
            )
            feedback_row_indexes = sorted(
                {
                    int(item.get("row_index"))
                    for item in (compact_feedback.get("issues") or [])
                    if isinstance(item, dict)
                    and item.get("row_index") is not None
                    and str(item.get("row_index")).strip().lstrip("-").isdigit()
                    and int(item.get("row_index")) >= 0
                }
            )
            if feedback_row_indexes:
                sections.append(
                    "Evaluator row-index repair hints:\n"
                    f"{_truncate_assist_text(json.dumps(feedback_row_indexes[:120], ensure_ascii=False), max_chars=2000)}\n"
                    "- Re-check these rows first against the fax image.\n"
                    "- If evaluator feedback marks overextended_span or missing_blank_anchor_rows on a row, keep that row blank unless the fax shows direct row-level evidence.\n"
                    "- Do not fix an earlier flagged row by pulling the next block's quantity upward."
                )
        structure_sensitive_mode = bool(
            feedback_issue_codes
            & {
                "unexpected_dense_fill",
                "missing_blank_anchor_rows",
                "overextended_span",
                "date_anchor_drift",
                "invalid_numeric_spike",
            }
        ) or bool(isinstance(unmatched_structural_row_indexes, list) and unmatched_structural_row_indexes)
        if draft_rows_override:
            draft_label = str(draft_rows_label or "").strip() or "Previous OCR draft rows"
            try:
                draft_rows_text = json.dumps(draft_rows_override[:120], ensure_ascii=False)
            except TypeError:
                draft_rows_text = ""
            if draft_rows_text:
                sections.append(
                    f"{draft_label}:\n"
                    f"{_truncate_assist_text(draft_rows_text, max_chars=6000)}"
                )
        if isinstance(pipeline_output, dict):
            table_raw = pipeline_output.get("table_raw")
            if isinstance(table_raw, str) and table_raw.strip() and not structure_sensitive_mode:
                sections.append(
                    "First-pass yomitoku markdown:\n"
                    f"{_truncate_assist_text(table_raw.strip(), max_chars=7000)}"
                )
            if first_pass_rows:
                try:
                    rows_text = json.dumps(first_pass_rows[:80], ensure_ascii=False)
                except TypeError:
                    rows_text = ""
                if rows_text:
                    sections.append(
                        "First-pass yomitoku structured rows:\n"
                        f"{_truncate_assist_text(rows_text, max_chars=4000)}"
                    )
            quantity_subgrid_passes = _compact_prompt_quantity_subgrid_passes(pipeline_output)
            if quantity_subgrid_passes:
                sections.append(
                    "Quantity-only second pass on the numeric subgrid:\n"
                    "- This OCR pass sees only the quantity band on the right side of the table.\n"
                    "- It intentionally omits left-side notes, helper marks, and most row anchors.\n"
                    "- Use it to verify numeric patterns and repeated quantities.\n"
                    "- Prefer normalized_rows_preview when it is present; those rows keep the same quantity-grid shape but apply conservative digit-only normalization using neighboring rows.\n"
                    "- normalization_patches show where non-digit OCR text was converted into digits because surrounding numeric evidence matched.\n"
                    "- Do NOT derive date/daypart/menu anchors from this quantity-only pass.\n"
                    "- Keep row anchors from the structural current sheet and first-pass baseline.\n"
                    f"{_truncate_assist_text(json.dumps(quantity_subgrid_passes, ensure_ascii=False), max_chars=8000)}"
                )
            if structure_sensitive_mode:
                sections.append(
                    "Block-anchored repair mode:\n"
                    "- First-pass markdown/cell dumps are omitted here because structural drift was detected.\n"
                    "- Rely on structural sheet rows, block boundaries, quantity-only numeric-band OCR, and evaluator feedback before copying any quantity."
                )
            else:
                tables = _compact_prompt_tables(pipeline_output)
                if tables:
                    sections.append(
                        "First-pass yomitoku structured tables/cells:\n"
                        f"{_truncate_assist_text(json.dumps(tables, ensure_ascii=False), max_chars=10000)}"
                    )
                issues = _compact_prompt_cell_issues(pipeline_output, template)
                if issues:
                    sections.append(
                        "Suspicious first-pass cells (review before changing):\n"
                        f"{_truncate_assist_text(json.dumps(issues, ensure_ascii=False), max_chars=6000)}"
                    )
    if not sections:
        return None
    return "\n\n".join(sections)


def _build_llm_assist_preset_instruction(prompt_preset: str | None) -> str | None:
    normalized = str(prompt_preset or "").strip().lower()
    if not normalized or normalized == "freeform":
        return None
    preset_map = {
        "numeric_verification": (
            "- Primary goal: verify quantity digits before changing structure.\n"
            "- Compare neighboring quantity cells, repeated spans, and quantity-only OCR before editing a number.\n"
            "- Do not rewrite date/daypart/menu anchors unless the fax clearly contradicts them.\n"
            "- When uncertain, keep the structural row and leave the quantity blank instead of forcing a guess."
        ),
        "column_missing": (
            "- Primary goal: recover partially clipped or missing quantity columns.\n"
            "- Focus on whether leftmost/rightmost quantity columns are visible, truncated, or shifted.\n"
            "- Infer a missing quantity only when the fax shows direct evidence for that column or a clearly indicated repeated span.\n"
            "- Do not swap stable columns just to fill a gap."
        ),
        "row_alignment": (
            "- Primary goal: preserve row/block alignment across date and daypart boundaries.\n"
            "- Treat blank-anchor rows and block boundaries as hard constraints.\n"
            "- Prefer leaving quantities blank over shifting them into earlier or later rows.\n"
            "- Re-check every row in the same block if one row looks rotated or offset."
        ),
        "special_diet_semantics": (
            "- Primary goal: protect special diet semantics and prohibited-diet columns.\n"
            "- Pay extra attention to 肉禁, 魚禁, 糖尿, お茶, 袋分け, 常食(袋分け) and similar specialty columns.\n"
            "- Do not merge specialty quantities into regular columns.\n"
            "- If a specialty column is ambiguous, keep it unresolved instead of copying a regular quantity."
        ),
        "merged_cell_quantity_spans": (
            "- Primary goal: resolve quantity cells that visually span multiple menu rows or adjacent quantity cells.\n"
            "- Treat merged numeric cells, braces, repeated spans, and vertically centered handwritten numbers as span evidence.\n"
            "- First determine the exact covered rows inside the same date/daypart block, then copy the quantity to every row in that span.\n"
            "- Never carry a merged quantity across a date boundary, daypart boundary, blank-anchor row, or into a different diet column.\n"
            "- If the covered span is ambiguous, keep the affected quantity cells blank instead of shifting the number up or down."
        ),
    }
    return preset_map.get(normalized)


def _resolve_provider_model_name(
    *,
    provider: str,
    template: dict[str, Any],
) -> str:
    normalized_provider = str(provider or "").strip().lower()
    if normalized_provider == "gemini":
        return (
            str(template.get("gemini_ocr_model") or "").strip()
            or _runtime_setting("GEMINI_OCR_MODEL", "").strip()
            or "gemini-2.5-flash"
        )
    if normalized_provider == "openai":
        return (
            str(template.get("openai_ocr_model") or "").strip()
            or _runtime_setting("OPENAI_OCR_MODEL", "").strip()
            or "gpt-4.1-mini"
        )
    return ""


def _resolve_repair_focus_locations(
    *,
    current_rows: list[list[str]],
    expected_row_count: int,
    quality_detail: dict[str, Any] | None,
) -> tuple[list[int], list[int]]:
    normalized_rows = [list(row) for row in current_rows if isinstance(row, list)]
    focus_rows: set[int] = set()
    focus_columns: set[int] = set()

    if expected_row_count > 0 and len(normalized_rows) < expected_row_count:
        focus_rows.update(range(len(normalized_rows), expected_row_count))

    if not isinstance(quality_detail, dict):
        return sorted(focus_rows)[:80], sorted(focus_columns)[:40]

    for key in ("invalid_line_indexes", "source_row_mismatches", "source_row_missing"):
        values = quality_detail.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            try:
                idx = int(value)
            except Exception:
                continue
            if idx >= 0:
                focus_rows.add(idx)

    anomaly_rows = quality_detail.get("suspicious_row_indexes")
    if isinstance(anomaly_rows, list):
        for value in anomaly_rows:
            try:
                idx = int(value)
            except Exception:
                continue
            if idx >= 0:
                focus_rows.add(idx)

    column_anomalies = quality_detail.get("column_anomalies")
    if isinstance(column_anomalies, list):
        for item in column_anomalies:
            if not isinstance(item, dict):
                continue
            idx_raw = item.get("index")
            try:
                idx = int(idx_raw)
            except Exception:
                continue
            if idx >= 0:
                focus_columns.add(idx)

    return sorted(focus_rows)[:80], sorted(focus_columns)[:40]


def _build_flash_repair_summary(
    *,
    current_rows: list[list[str]],
    template: dict[str, Any],
    expected_row_count: int,
    quality_error: str,
    quality_detail: dict[str, Any] | None,
    first_pass_model: str | None,
    target_model: str | None,
) -> dict[str, Any]:
    normalized_rows = [list(row) for row in current_rows if isinstance(row, list)]
    row_count = len(normalized_rows)
    quantity_indexes = _template_quantity_column_indexes(template)
    non_empty_counts = _quantity_column_non_empty_counts(
        rows=normalized_rows,
        quantity_indexes=quantity_indexes,
    )
    rows_all_blank: list[int] = []
    if quantity_indexes:
        for row_idx, row in enumerate(normalized_rows):
            has_numeric_qty = False
            for col_idx in quantity_indexes:
                if col_idx < 0 or col_idx >= len(row):
                    continue
                if _parse_strict_numeric_cell(row[col_idx]) is not None:
                    has_numeric_qty = True
                    break
            if not has_numeric_qty:
                rows_all_blank.append(row_idx)

    focus_rows, focus_columns = _resolve_repair_focus_locations(
        current_rows=normalized_rows,
        expected_row_count=expected_row_count,
        quality_detail=quality_detail,
    )
    return {
        "quality_error": str(quality_error or ""),
        "first_pass_model": str(first_pass_model or "") or None,
        "target_model": str(target_model or "") or None,
        "expected_row_count": int(expected_row_count) if expected_row_count > 0 else None,
        "first_pass_row_count": int(row_count),
        "focus_row_indexes": focus_rows,
        "focus_quantity_column_indexes": focus_columns,
        "quantity_non_empty_by_column": {str(idx): int(non_empty_counts.get(idx, 0)) for idx in quantity_indexes},
        "rows_all_quantity_blank": rows_all_blank[:80],
        "quality_detail": quality_detail or {},
    }


def _should_use_gemini_pro_repair_pass(
    *,
    provider: str,
    template: dict[str, Any],
    quality_error: str,
) -> tuple[bool, str]:
    if provider != "gemini":
        return False, ""
    if quality_error not in {"sheet_row_coverage_low", "sheet_row_overfill", "sheet_column_anomaly"}:
        return False, ""
    enabled = str(
        _runtime_setting("OCR_REPARSE_ENABLE_GEMINI_PRO_ON_QUALITY_FAIL", "1")
    ).strip().lower() not in {"0", "false", "no", "off"}
    if not enabled:
        return False, ""

    first_pass_model = _resolve_provider_model_name(provider=provider, template=template)
    if "flash" not in first_pass_model.lower():
        return False, first_pass_model

    repair_model = (
        str(template.get("gemini_ocr_repair_model") or "").strip()
        or _runtime_setting("OCR_REPARSE_GEMINI_REPAIR_MODEL", "").strip()
        or "gemini-2.5-pro"
    )
    if repair_model.lower() == first_pass_model.lower():
        return False, repair_model
    return True, repair_model


def _build_quantity_only_repair_prompts(
    *,
    provider: str,
    template: dict[str, Any],
    current_rows: list[list[str]],
    expected_row_count: int,
    quality_error: str,
    quality_detail: dict[str, Any] | None,
    first_pass_model: str | None = None,
    target_model: str | None = None,
    baseline_rows: list[list[str]] | None = None,
    baseline_fields: list[str] | None = None,
    structural_rows: list[list[str]] | None = None,
    structural_fields: list[str] | None = None,
    evaluator_feedback: dict[str, Any] | None = None,
) -> tuple[str, str]:
    prompt_key = "openai_ocr_prompt" if provider == "openai" else "gemini_ocr_prompt"
    user_key = "openai_ocr_user_prompt" if provider == "openai" else "gemini_ocr_user_prompt"
    base_system_prompt = str(template.get(prompt_key) or "").strip()
    base_user_prompt = str(template.get(user_key) or "").strip()
    row_fields = [
        str(field)
        for field in (template.get("main_ocr_row_fields") or [])
        if isinstance(field, str) and str(field).strip()
    ]
    quantity_fields = [field for field in row_fields if field.startswith("qty.")]
    quantity_list = ", ".join(quantity_fields) if quantity_fields else "qty.*"

    missing_indexes: list[int] = []
    if expected_row_count > 0:
        current_count = len([row for row in current_rows if isinstance(row, list)])
        if current_count < expected_row_count:
            missing_indexes = list(range(current_count, expected_row_count))

    detail_text = ""
    if isinstance(quality_detail, dict) and quality_detail:
        try:
            detail_text = json.dumps(quality_detail, ensure_ascii=False)
        except Exception:
            detail_text = ""
    rows_hint = _truncate_assist_text(
        json.dumps(current_rows[:200], ensure_ascii=False),
        max_chars=12000,
    )
    normalized_baseline_rows = [list(row) for row in (baseline_rows or []) if isinstance(row, list)]
    normalized_structural_rows = [list(row) for row in (structural_rows or []) if isinstance(row, list)]
    resolved_structural_rows = normalized_structural_rows or normalized_baseline_rows
    resolved_structural_fields = list(structural_fields or baseline_fields or row_fields)
    block_anchor_hints = _build_reparse_block_anchor_hints(
        structural_fields=resolved_structural_fields,
        structural_rows=resolved_structural_rows,
        first_pass_fields=row_fields or baseline_fields or resolved_structural_fields,
        first_pass_rows=current_rows,
    )
    baseline_rows_hint = ""
    if normalized_baseline_rows:
        baseline_rows_hint = _truncate_assist_text(
            json.dumps(normalized_baseline_rows[:200], ensure_ascii=False),
            max_chars=12000,
        ) or ""
    baseline_block_ranges = _summarize_tabular_row_blocks(normalized_baseline_rows)
    baseline_block_ranges_hint = ""
    if baseline_block_ranges:
        baseline_block_ranges_hint = _truncate_assist_text(
            json.dumps(baseline_block_ranges[:120], ensure_ascii=False),
            max_chars=6000,
        ) or ""
    flash_summary = _build_flash_repair_summary(
        current_rows=current_rows,
        template=template,
        expected_row_count=expected_row_count,
        quality_error=quality_error,
        quality_detail=quality_detail,
        first_pass_model=first_pass_model,
        target_model=target_model,
    )
    summary_text = _truncate_assist_text(
        json.dumps(flash_summary, ensure_ascii=False),
        max_chars=6000,
    )
    focus_rows = flash_summary.get("focus_row_indexes") if isinstance(flash_summary, dict) else []
    focus_cols = flash_summary.get("focus_quantity_column_indexes") if isinstance(flash_summary, dict) else []
    focus_rows_hint = ", ".join(str(idx) for idx in (focus_rows or [])[:40]) if focus_rows else "none"
    focus_cols_hint = ", ".join(str(idx) for idx in (focus_cols or [])[:20]) if focus_cols else "none"
    missing_hint = (
        ", ".join(str(idx) for idx in missing_indexes[:40]) if missing_indexes else "none"
    )
    hard_rules = (
        "Second-pass OCR repair mode:\n"
        "- Use fax image as the primary source of truth.\n"
        "- Start from first-pass (Flash) output as a draft and correct only with visible evidence.\n"
        "- Treat the current sheet/baseline rows as the user-visible structural context.\n"
        "- Determine each date/daypart block's quantity pattern first, then emit only the row-level patches needed against the current sheet.\n"
        "- row_index is the structural row position from the current sheet; blank rows still consume row indexes.\n"
        "- Return sparse row patches only.\n"
        "- Omit unchanged rows entirely.\n"
        "- In each returned row object, include row_index plus only the mutable fields that must change.\n"
        "- Omit unchanged fields inside a returned row object.\n"
        "- To explicitly blank a mutable cell, include that field with empty string.\n"
        "- Do not return structural anchor fields such as date/daypart/menu; the current sheet already owns them.\n"
        "- Keep quantity columns independent and never swap values across columns.\n"
        "- Quantity fields must be digits only; unreadable cells must be empty string.\n"
        "- It is valid for some rows to remain blank across all quantity columns.\n"
        "- Do not compress blank rows out of the output, even when the first visible quantity appears later in the block.\n"
        "- If evaluator feedback identifies one structural drift example, re-check every date/daypart block for the same pattern before returning JSON.\n"
        "- Do NOT fill a row unless a quantity is directly visible for that row or an explicit visual span clearly covers that row.\n"
        "- Existing quantities in the current sheet may be stale; use them only as structural context unless the fax confirms them.\n"
        "- If the current sheet/baseline leaves a row blank, keep it blank unless the fax shows direct row-level evidence for that row.\n"
        "- If structural rows are missing from first-pass OCR, insert blank rows where evidence is missing instead of copying neighboring quantities.\n"
        "- Infer unreadable quantities only within the same date/daypart block.\n"
        "- Continuity is never clear across a block boundary or across unmatched structural row indexes.\n"
        "- Keep blank-anchor structural rows at their exact row indexes; never rotate them to the end of a block.\n"
        "- Copy numbers across cells only when explicit span marks exist.\n"
        "- Treat each consecutive date/daypart block from the current sheet as a hard boundary.\n"
        "- If a block has no direct visual quantity evidence, leave the whole block blank.\n"
        "- Treat unmatched structural row indexes as blank anchors unless the fax shows direct row-level evidence.\n"
        "- Never extend one handwritten number into visually separate rows above or below the marked block.\n"
        "- If a visible number starts below blank rows, keep those blank rows empty instead of pulling that number upward.\n"
        "- If consecutive meal blocks each have their own handwritten number, stop the earlier number before the next block begins.\n"
        "- Return strict JSON only."
    )
    if expected_row_count > 0:
        hard_rules += (
            f"\n- Output EXACTLY {expected_row_count} table body rows."
            f"\n- row_index must be continuous 0..{max(expected_row_count - 1, 0)} with no gaps."
            f"\n- Missing row indexes from first pass: {missing_hint}."
            "\n- Missing row indexes are rows to re-check carefully; if the fax does not show a number for them, leave their quantity cells empty."
            "\n- Do not invent extra rows or duplicate row indexes to make the output denser."
        )
    if quantity_fields:
        hard_rules += (
            "\n- Quantity keys (left-to-right mapping) must stay exactly this order:\n"
            f"{quantity_list}"
        )
    hard_rules += (
        f"\n- Recheck focus row indexes first: {focus_rows_hint}."
        f"\n- Recheck focus quantity column indexes first: {focus_cols_hint}."
    )

    system_sections: list[str] = []
    if base_system_prompt:
        system_sections.append(base_system_prompt)
    system_sections.append(hard_rules)

    user_sections: list[str] = []
    if base_user_prompt:
        user_sections.append(base_user_prompt)
    user_sections.append(
        "First-pass OCR candidate rows (for repair hint only):\n"
        f"{rows_hint}"
    )
    if baseline_rows_hint:
        user_sections.append(
            "Current sheet/baseline rows shown to the user:\n"
            f"{baseline_rows_hint}"
        )
    if baseline_block_ranges_hint:
        user_sections.append(
            "Current sheet block boundaries:\n"
            f"{baseline_block_ranges_hint}"
        )
    unmatched_structural_row_indexes = block_anchor_hints.get("unmatched_structural_row_indexes")
    if not unmatched_structural_row_indexes:
        unmatched_structural_row_indexes = block_anchor_hints.get("structural_blank_anchor_row_indexes")
    if isinstance(unmatched_structural_row_indexes, list) and unmatched_structural_row_indexes:
        user_sections.append(
            "Blank-anchor structural row indexes:\n"
            f"{_truncate_assist_text(json.dumps(unmatched_structural_row_indexes[:120], ensure_ascii=False), max_chars=2000)}"
        )
    if summary_text:
        user_sections.append(
            "Failure focus locations and first-pass inference summary:\n"
            f"{summary_text}"
        )
    compact_feedback = _compact_llm_reparse_audit_feedback(evaluator_feedback)
    if compact_feedback:
        user_sections.append(
            "Evaluator feedback from previous OCR draft:\n"
            f"{_truncate_assist_text(json.dumps(compact_feedback, ensure_ascii=False), max_chars=6000)}"
        )
    if detail_text:
        user_sections.append(
            "First-pass quality issue detail:\n"
            f'{{"error":"{quality_error}","detail":{detail_text}}}'
        )
    user_sections.append(
        "Repair the extraction and return JSON only. Do not output explanations."
    )

    return "\n\n".join(system_sections), "\n\n".join(user_sections)


def _resolve_llm_audit_provider(
    *,
    primary_provider: str,
    template: dict[str, Any],
) -> str:
    normalized_primary = str(primary_provider or "").strip().lower()
    if normalized_primary not in {"gemini", "openai"}:
        normalized_primary = "gemini"

    def _alternate(provider: str) -> str:
        return "openai" if provider == "gemini" else "gemini"

    configured = (
        str(template.get("llm_audit_provider") or "").strip().lower()
        or str(_runtime_setting("OCR_REPARSE_AUDIT_PROVIDER", "alternate")).strip().lower()
    )
    if configured in {"", "same", "alternate", "other", "cross", "opposite"}:
        return _alternate(normalized_primary)
    if configured in {"gemini", "openai"}:
        if configured == normalized_primary:
            # Enforce cross-model verification to avoid self-approval.
            return _alternate(normalized_primary)
        return configured
    return _alternate(normalized_primary)


def _has_openai_api_key() -> bool:
    return bool(str(os.getenv("OPENAI_API_KEY", "")).strip())


def _has_gemini_api_key() -> bool:
    return bool(
        str(os.getenv("GEMINI_API_KEY", "")).strip()
        or str(os.getenv("GOOGLE_API_KEY", "")).strip()
    )


def _resolve_gemini_audit_model(
    *,
    primary_provider: str,
    primary_model: str,
    template: dict[str, Any],
) -> str:
    configured = str(
        template.get("gemini_ocr_audit_model")
        or _runtime_setting("OCR_REPARSE_GEMINI_AUDIT_MODEL", "")
    ).strip()
    if configured:
        candidate = configured
    else:
        primary_model_lower = str(primary_model or "").strip().lower()
        if primary_provider == "gemini" and "flash" in primary_model_lower:
            candidate = "gemini-2.5-pro"
        elif primary_provider == "gemini" and "pro" in primary_model_lower:
            candidate = "gemini-2.5-flash"
        else:
            candidate = (
                str(_runtime_setting("GEMINI_OCR_MODEL", "")).strip()
                or "gemini-2.5-flash"
            )
    if (
        primary_provider == "gemini"
        and candidate.strip().lower() == str(primary_model or "").strip().lower()
    ):
        if "flash" in candidate.lower():
            return "gemini-2.5-pro"
        if "pro" in candidate.lower():
            return "gemini-2.5-flash"
    return candidate


def _build_llm_reparse_audit_prompts(
    *,
    candidate_rows: list[list[str]],
    reference_rows: list[list[str]] | None,
    quantity_columns: list[dict[str, str | int]],
    expected_row_count: int,
    baseline_rows: list[list[str]] | None = None,
    block_anchor_hints: dict[str, Any] | None = None,
) -> tuple[str, str, list[str]]:
    fields = [
        "issue_code",
        "severity",
        "row_index",
        "column_index",
        "confidence",
        "evidence",
        "reason",
    ]
    current_sheet_date_ranges = (
        _summarize_tabular_date_blocks(baseline_rows)
        if isinstance(baseline_rows, list)
        else []
    )
    candidate_blank_edge_hints = _collect_candidate_blank_edge_hints(
        candidate_rows=candidate_rows,
        quantity_columns=quantity_columns,
        date_blocks=current_sheet_date_ranges,
    )
    system_prompt = (
        "You are an OCR quality auditor for Japanese fax order sheets.\n"
        "Your task is defect finding only. Do NOT correct OCR rows.\n"
        "Use the fax image as primary evidence and candidate OCR rows as a draft.\n"
        "Return strict JSON only with shape:\n"
        '{"facility_name":"", "date_strings":[], "rows":[{"issue_code":"","severity":"","row_index":"","column_index":"","confidence":"","evidence":"","reason":""}]}\n'
        "If no clear defect is found, return rows as [].\n"
        "Rules:\n"
        "- issue_code should be one of: row_count_shortfall, week_scope_mismatch, date_anchor_drift, mirrored_sibling_columns, column_swap, invalid_numeric_spike, all_quantity_blank, unexpected_dense_fill, overextended_span, missing_blank_anchor_rows.\n"
        "- severity should be one of: critical, high, medium, low.\n"
        "- confidence must be 0.00-1.00.\n"
        "- evidence must quote concrete visual evidence from the image (short text).\n"
        "- row_index/column_index should be digits when identifiable, otherwise empty string.\n"
        "- Treat current_sheet_block_ranges as hard structural boundaries between date/daypart blocks.\n"
        "- Treat current_sheet_date_ranges as ordered parent blocks that contain those date/daypart sub-blocks.\n"
        "- Treat blank_anchor_row_indexes_hint as rows that should stay blank unless direct row-level evidence exists.\n"
        "- Flag unexpected_dense_fill when quantities are copied into rows without direct visual evidence.\n"
        "- Flag missing_blank_anchor_rows when rows that should remain blank are filled.\n"
        "- Flag missing_blank_anchor_rows when blank-anchor rows are rotated to the tail of a block instead of staying at their hinted row indexes.\n"
        "- Flag overextended_span when one handwritten number is copied beyond the visually covered block or across a current_sheet_block_ranges boundary.\n"
        "- When checking overextended_span, reject upward propagation from lower rows into earlier blank-anchor rows.\n"
        "- Flag overextended_span when a lower handwritten quantity is shifted upward into earlier rows of the same date block.\n"
        "- Never output markdown or explanations."
    )
    blank_anchor_row_indexes_hint = []
    if isinstance(block_anchor_hints, dict):
        raw_blank_anchor_hint = block_anchor_hints.get("unmatched_structural_row_indexes") or []
        if isinstance(raw_blank_anchor_hint, list):
            blank_anchor_row_indexes_hint = raw_blank_anchor_hint[:160]
        if not blank_anchor_row_indexes_hint:
            fallback_blank_anchor_hint = block_anchor_hints.get("structural_blank_anchor_row_indexes") or []
            if isinstance(fallback_blank_anchor_hint, list):
                blank_anchor_row_indexes_hint = fallback_blank_anchor_hint[:160]
    user_payload = {
        "expected_row_count": int(expected_row_count) if expected_row_count > 0 else None,
        "candidate_rows": candidate_rows[:260],
        "reference_rows_hint": (reference_rows or [])[:120],
        "current_sheet_rows_hint": (baseline_rows or [])[:120],
        "current_sheet_date_ranges": current_sheet_date_ranges[:80],
        "current_sheet_block_ranges": (
            (block_anchor_hints or {}).get("blocks")
                if isinstance(block_anchor_hints, dict)
                else _summarize_tabular_row_blocks(baseline_rows)
            ),
        "blank_anchor_row_indexes_hint": blank_anchor_row_indexes_hint,
        "candidate_blank_edge_hints": candidate_blank_edge_hints[:40],
        "quantity_columns": quantity_columns,
    }
    user_prompt = (
        "Audit the OCR candidate rows and list only defects with evidence.\n"
        f"{_truncate_assist_text(json.dumps(user_payload, ensure_ascii=False), max_chars=18000)}"
    )
    return system_prompt, user_prompt, fields


def _run_llm_reparse_audit(
    *,
    pdf_bytes: bytes,
    provider: str,
    template: dict[str, Any],
    facility_id: str | None,
    preferred_template_id: str | None,
    candidate_rows: list[list[str]],
    reference_rows: list[list[str]] | None,
    expected_row_count: int,
    baseline_rows: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    if provider not in {"gemini", "openai"}:
        return None
    if not _read_reparse_bool_env("OCR_REPARSE_ENABLE_LLM_AUDIT_GATE", True):
        return None

    primary_provider = str(provider or "").strip().lower()
    primary_model = _resolve_provider_model_name(
        provider=primary_provider,
        template=template,
    )
    quantity_columns = _template_quantity_columns(template)
    template_fields = _row_fields_from_template(template)
    block_anchor_hints = _build_reparse_block_anchor_hints(
        structural_fields=template_fields,
        structural_rows=[list(row) for row in (baseline_rows or []) if isinstance(row, list)],
        first_pass_fields=template_fields,
        first_pass_rows=candidate_rows,
    )
    requested_audit_provider = _resolve_llm_audit_provider(
        primary_provider=provider,
        template=template,
    )
    audit_provider = str(requested_audit_provider or "").strip().lower() or "gemini"
    fail_closed = _read_reparse_bool_env("OCR_REPARSE_LLM_AUDIT_FAIL_CLOSED", False)
    provider_switch_reason: str | None = None
    if audit_provider == "openai" and not _has_openai_api_key():
        if _has_gemini_api_key():
            audit_provider = "gemini"
            provider_switch_reason = "openai_api_key_missing_fallback_gemini"
        else:
            return {
                "status": "fail" if fail_closed else "unknown",
                "provider": requested_audit_provider,
                "requested_provider": requested_audit_provider,
                "actual_provider": None,
                "provider_switch_reason": "openai_api_key_missing",
                "model": None,
                "issue_count": 0,
                "blocking_issue_count": 0,
                "issues": [],
                "blocking_issues": [],
                "error": "openai_api_key_missing",
            }
    elif audit_provider == "gemini" and not _has_gemini_api_key():
        if _has_openai_api_key():
            audit_provider = "openai"
            provider_switch_reason = "gemini_api_key_missing_fallback_openai"
        else:
            return {
                "status": "fail" if fail_closed else "unknown",
                "provider": requested_audit_provider,
                "requested_provider": requested_audit_provider,
                "actual_provider": None,
                "provider_switch_reason": "gemini_api_key_missing",
                "model": None,
                "issue_count": 0,
                "blocking_issue_count": 0,
                "issues": [],
                "blocking_issues": [],
                "error": "gemini_api_key_missing",
            }

    system_prompt, user_prompt, row_fields = _build_llm_reparse_audit_prompts(
        candidate_rows=candidate_rows,
        reference_rows=reference_rows,
        baseline_rows=baseline_rows,
        quantity_columns=quantity_columns,
        expected_row_count=expected_row_count,
        block_anchor_hints=block_anchor_hints,
    )

    audit_template = dict(template)
    audit_template["main_ocr_provider"] = audit_provider
    audit_template["_force_main_ocr_provider"] = audit_provider
    audit_template["llm_quantity_only_mode"] = False
    audit_template["main_ocr_row_fields"] = row_fields
    if audit_provider == "openai":
        audit_template["openai_ocr_enabled"] = True
        audit_template["openai_ocr_prompt"] = system_prompt
        audit_template["openai_ocr_user_prompt"] = user_prompt
        model_override = str(
            audit_template.get("openai_ocr_audit_model")
            or _runtime_setting("OCR_REPARSE_OPENAI_AUDIT_MODEL", "")
        ).strip()
        if model_override:
            audit_template["openai_ocr_model"] = model_override
    else:
        audit_template["gemini_ocr_enabled"] = True
        audit_template["gemini_ocr_prompt"] = system_prompt
        audit_template["gemini_ocr_user_prompt"] = user_prompt
        model_override = _resolve_gemini_audit_model(
            primary_provider=primary_provider,
            primary_model=primary_model,
            template=audit_template,
        )
        if model_override:
            audit_template["gemini_ocr_model"] = model_override

    min_confidence = _read_reparse_float_env(
        "OCR_REPARSE_LLM_AUDIT_MIN_CONFIDENCE",
        0.75,
        min_value=0.0,
    )
    if min_confidence > 1.0:
        min_confidence = 1.0
    blocking_codes = {
        _normalize_audit_issue_code(token)
        for token in str(
            _runtime_setting(
                "OCR_REPARSE_LLM_AUDIT_BLOCKING_CODES",
                (
                    "row_count_shortfall,week_scope_mismatch,date_anchor_drift,"
                    "mirrored_sibling_columns,column_swap,invalid_numeric_spike,all_quantity_blank,"
                    "unexpected_dense_fill,overextended_span,missing_blank_anchor_rows"
                ),
            )
        ).split(",")
        if str(token).strip()
    }
    template_blocking_codes = template.get("llm_audit_blocking_codes")
    if isinstance(template_blocking_codes, (list, tuple, set)):
        blocking_codes |= {
            _normalize_audit_issue_code(token)
            for token in template_blocking_codes
            if str(token).strip()
        }
    ignored_blocking_codes: set[str] = set()
    template_non_blocking_codes = template.get("llm_audit_non_blocking_codes")
    if isinstance(template_non_blocking_codes, (list, tuple, set)):
        ignored_blocking_codes = {
            _normalize_audit_issue_code(token)
            for token in template_non_blocking_codes
            if str(token).strip()
        }
        blocking_codes -= ignored_blocking_codes
    blocking_severity = {
        str(token).strip().lower()
        for token in str(
            _runtime_setting("OCR_REPARSE_LLM_AUDIT_BLOCKING_SEVERITY", "critical,high")
        ).split(",")
        if str(token).strip()
    }

    try:
        extracted = extract_fax_data(
            pdf_bytes,
            audit_template,
            facility_id=facility_id,
            preferred_template_id=preferred_template_id,
        )
        provider_debug = (
            extracted.provider_debug
            if isinstance(extracted.provider_debug, dict)
            else {}
        )
        actual_provider = str(
            extracted.ocr_provider
            or provider_debug.get("provider")
            or audit_provider
        ).strip().lower()
        if actual_provider.endswith("_fallback_pipeline"):
            return {
                "status": "fail" if fail_closed else "unknown",
                "provider": audit_provider,
                "requested_provider": requested_audit_provider,
                "actual_provider": actual_provider,
                "provider_switch_reason": provider_switch_reason,
                "model": str(provider_debug.get("model") or "").strip() or None,
                "issue_count": 0,
                "blocking_issue_count": 0,
                "issues": [],
                "blocking_issues": [],
                "error": "audit_provider_fallback_pipeline",
            }

        parsed_rows = [list(row) for row in (extracted.table_rows or []) if isinstance(row, list)]
        issues = _parse_llm_reparse_audit_issues(
            rows=parsed_rows,
            fields=row_fields,
        )
        blocking_issues: list[dict[str, Any]] = []
        for issue in issues:
            evidence = str(issue.get("evidence") or "").strip()
            if not evidence:
                continue
            confidence = float(issue.get("confidence") or 0.0)
            if confidence < min_confidence:
                continue
            issue_code = _normalize_audit_issue_code(issue.get("issue_code"))
            severity = str(issue.get("severity") or "").strip().lower()
            if issue_code in ignored_blocking_codes:
                continue
            if issue_code in blocking_codes or severity in blocking_severity:
                blocking_issues.append(issue)
        status = "pass"
        if blocking_issues:
            status = "fail"
        elif issues:
            status = "unknown"
        return {
            "status": status,
            "provider": audit_provider,
            "requested_provider": requested_audit_provider,
            "actual_provider": actual_provider,
            "provider_switch_reason": provider_switch_reason,
            "model": str(provider_debug.get("model") or "").strip() or None,
            "issue_count": len(issues),
            "blocking_issue_count": len(blocking_issues),
            "issues": issues[:40],
            "blocking_issues": blocking_issues[:20],
            "threshold": {
                "min_confidence": min_confidence,
                "blocking_codes": sorted(token for token in blocking_codes if token),
                "blocking_severity": sorted(token for token in blocking_severity if token),
            },
        }
    except OCRPipelineOutputPendingError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "fail" if fail_closed else "unknown",
            "provider": audit_provider,
            "requested_provider": requested_audit_provider,
            "actual_provider": None,
            "provider_switch_reason": provider_switch_reason,
            "model": None,
            "issue_count": 0,
            "blocking_issue_count": 0,
            "issues": [],
            "blocking_issues": [],
            "error": str(exc),
            "threshold": {
                "min_confidence": min_confidence,
                "blocking_codes": sorted(token for token in blocking_codes if token),
                "blocking_severity": sorted(token for token in blocking_severity if token),
            },
        }


def _evaluate_reparse_line_count_regression(
    *,
    provider: str,
    llm_quantity_only_active: bool,
    before_count: int,
    after_count: int,
) -> tuple[str | None, dict[str, Any] | None]:
    if provider not in {"gemini", "openai"}:
        return None, None
    if not llm_quantity_only_active:
        return None, None
    if before_count <= 0:
        return None, None

    min_before = _read_reparse_int_env(
        "OCR_REPARSE_LINE_COUNT_GUARD_MIN_BEFORE",
        24,
        min_value=1,
    )
    if before_count < min_before:
        return None, None

    min_ratio = _read_reparse_float_env(
        "OCR_REPARSE_LINE_COUNT_MIN_RATIO",
        0.70,
        min_value=0.0,
    )
    if min_ratio > 1.0:
        min_ratio = 1.0
    max_drop_abs = _read_reparse_int_env(
        "OCR_REPARSE_LINE_COUNT_MAX_DROP_ABS",
        24,
        min_value=1,
    )
    ratio = float(after_count) / float(before_count) if before_count > 0 else 1.0
    drop_abs = max(before_count - after_count, 0)
    detail = {
        "before_count": int(before_count),
        "after_count": int(after_count),
        "line_count_ratio": round(ratio, 4),
        "drop_abs": int(drop_abs),
        "min_ratio": float(min_ratio),
        "max_drop_abs": int(max_drop_abs),
        "min_before_count": int(min_before),
    }
    if ratio < min_ratio and drop_abs > max_drop_abs:
        detail["quality_issue"] = "line_count_regression"
        return "sheet_line_count_regression", detail
    return None, detail


def _build_reparse_quantity_rules(
    base_rules: dict[str, Any] | None,
    *,
    strict_llm_quantity: bool,
) -> dict[str, Any]:
    rules = dict(base_rules or {})
    if not strict_llm_quantity:
        return rules
    rules["zero_as_empty"] = False
    rules["strict_numeric_quantity_cell"] = True
    # LLM quantity-only mode can intentionally omit non-quantity columns.
    # Keep these rows for quality/blocker evaluation only; legacy
    # source_row_index-based date/daypart/menu restoration is disabled.
    rules["allow_blank_structure_rows"] = True
    # LLM quantity-only rows already represent table-body row indexes.
    # Do not skip template header rows again when parsing them.
    rules["rows_are_body_only"] = True
    if rules.get("max_quantity_abs") is None:
        rules["max_quantity_abs"] = _read_sheet_quantity_max_abs()
    return rules


def _resolve_reparse_prompt_text(
    *,
    provider: str | None,
    template: dict[str, Any],
    user_prompt: str | None,
) -> str | None:
    normalized_provider = str(provider or "").strip().lower()
    system_prompt = ""
    provider_user_prompt = ""
    if normalized_provider == "openai":
        system_prompt = str(template.get("openai_ocr_prompt") or "").strip()
        provider_user_prompt = str(template.get("openai_ocr_user_prompt") or "").strip()
    elif normalized_provider == "gemini":
        system_prompt = str(template.get("gemini_ocr_prompt") or "").strip()
        provider_user_prompt = str(template.get("gemini_ocr_user_prompt") or "").strip()
    explicit_user_prompt = user_prompt.strip() if isinstance(user_prompt, str) else ""
    resolved_user_prompt = provider_user_prompt or explicit_user_prompt
    parts: list[str] = []
    if system_prompt:
        parts.append(f"[system]\n{system_prompt}")
    if resolved_user_prompt:
        parts.append(f"[user]\n{resolved_user_prompt}")
    if not parts:
        return None
    return "\n\n".join(parts)


def _debug_text_max_chars() -> int:
    raw = str(os.getenv("OCR_REPARSE_DEBUG_MAX_CHARS", "20000")).strip()
    try:
        value = int(raw)
    except ValueError:
        return 20000
    return min(max(value, 2000), 120000)


def _truncate_debug_text(value: object, *, max_chars: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    trimmed = text[:max_chars].rstrip()
    omitted = len(text) - len(trimmed)
    return f"{trimmed}\n...[truncated {omitted} chars]"


def _compact_debug_rows(rows: object, *, max_rows: int = 8, max_cells: int = 16) -> list[list[str]]:
    if not isinstance(rows, list):
        return []
    compact: list[list[str]] = []
    for row in rows[:max_rows]:
        if isinstance(row, list):
            compact.append([str(cell or "") for cell in row[:max_cells]])
        elif isinstance(row, dict):
            values: list[str] = []
            for key, value in list(row.items())[:max_cells]:
                values.append(f"{key}={value}")
            compact.append(values)
    return compact


def _compact_debug_lines(lines: object, *, max_lines: int = 20) -> list[dict[str, Any]]:
    if not isinstance(lines, list):
        return []
    compact: list[dict[str, Any]] = []
    for line in lines[:max_lines]:
        if not isinstance(line, dict):
            continue
        compact.append(_compact_line_debug_item(line))
    return compact


def _resolve_llm_audit_cluster_fill_decision(llm_audit: dict[str, Any] | None) -> str | None:
    if not isinstance(llm_audit, dict) or not llm_audit:
        return None
    for candidate in (
        llm_audit.get("sheet_cluster_fill_decision"),
        llm_audit.get("order_line_cluster_fill_decision"),
        llm_audit.get("sheet_fill_decision"),
    ):
        parsed = _parse_sheet_fill_decision(candidate)
        if parsed is None:
            continue
        return "allow" if parsed else "deny"
    audit_status = str(llm_audit.get("status") or "").strip().lower()
    if audit_status == "fail":
        return "deny"
    return None


def _llm_reparse_audit_requires_second_pass(llm_audit: dict[str, Any] | None) -> bool:
    if not isinstance(llm_audit, dict) or not llm_audit:
        return False
    status = str(llm_audit.get("status") or "").strip().lower()
    if status == "fail":
        return True
    try:
        if int(llm_audit.get("blocking_issue_count") or 0) > 0:
            return True
    except Exception:
        pass
    try:
        if int(llm_audit.get("issue_count") or 0) > 0:
            return True
    except Exception:
        pass
    return False


def _llm_reparse_audit_issue_codes(llm_audit: dict[str, Any] | None) -> set[str]:
    if not isinstance(llm_audit, dict) or not llm_audit:
        return set()
    issue_codes: set[str] = set()
    for item in (llm_audit.get("issues") or []):
        if not isinstance(item, dict):
            continue
        code = _normalize_audit_issue_code(item.get("issue_code"))
        if code:
            issue_codes.add(code)
    return issue_codes


def _llm_reparse_audit_requires_structural_repair_prompt(
    llm_audit: dict[str, Any] | None,
) -> bool:
    issue_codes = _llm_reparse_audit_issue_codes(llm_audit)
    if not issue_codes:
        return False
    return bool(
        issue_codes
        & {
            "unexpected_dense_fill",
            "missing_blank_anchor_rows",
            "overextended_span",
            "date_anchor_drift",
        }
    )


def _augment_llm_reparse_audit_with_structural_feedback(
    *,
    llm_audit: dict[str, Any] | None,
    candidate_rows: list[list[str]] | None,
    template: dict[str, Any],
    baseline_fields: list[str] | None,
    baseline_structure_rows: list[list[str]] | None,
    reference_rows: list[list[str]] | None,
    reference_fields: list[str] | None,
) -> dict[str, Any] | None:
    if not isinstance(llm_audit, dict) or not llm_audit:
        return llm_audit
    if str(llm_audit.get("provider_switch_reason") or "").strip():
        return llm_audit
    normalized_rows = [list(row) for row in (candidate_rows or []) if isinstance(row, list)]
    if not normalized_rows:
        return llm_audit
    structural_rows = [list(row) for row in (baseline_structure_rows or []) if isinstance(row, list)]
    if not structural_rows:
        return llm_audit
    structural_fields = [str(field).strip() for field in (baseline_fields or []) if str(field).strip()]
    if not structural_fields:
        return llm_audit
    reference_row_values = [list(row) for row in (reference_rows or []) if isinstance(row, list)]
    normalized_reference_fields = [str(field).strip() for field in (reference_fields or []) if str(field).strip()]
    quantity_columns = [col for col in _template_quantity_columns(template) if isinstance(col, dict)]
    if not quantity_columns:
        return llm_audit
    try:
        default_column_index = int(quantity_columns[0].get("index"))
    except Exception:
        default_column_index = 3
    existing_issues = [dict(item) for item in (llm_audit.get("issues") or []) if isinstance(item, dict)]
    existing_keys = {
        (
            _normalize_audit_issue_code(item.get("issue_code")),
            _parse_audit_int(item.get("row_index")),
            _parse_audit_int(item.get("column_index")),
        )
        for item in existing_issues
    }
    block_anchor_hints = _build_reparse_block_anchor_hints(
        structural_fields=structural_fields,
        structural_rows=structural_rows,
        first_pass_fields=normalized_reference_fields or structural_fields,
        first_pass_rows=reference_row_values,
    )
    blank_anchor_row_indexes = block_anchor_hints.get("unmatched_structural_row_indexes")
    if not blank_anchor_row_indexes:
        blank_anchor_row_indexes = block_anchor_hints.get("structural_blank_anchor_row_indexes")
    normalized_blank_anchor_rows = [
        int(item)
        for item in (blank_anchor_row_indexes or [])
        if str(item).strip().lstrip("-").isdigit()
    ]
    quantity_indexes: list[int] = []
    for column in quantity_columns:
        try:
            col_idx = int(column.get("index"))
        except Exception:
            continue
        if col_idx >= 0:
            quantity_indexes.append(col_idx)
    offending_rows: list[int] = []
    for row_index in normalized_blank_anchor_rows:
        if row_index < 0 or row_index >= len(normalized_rows):
            continue
        row = normalized_rows[row_index]
        has_numeric = False
        for col_idx in quantity_indexes:
            if col_idx < len(row) and _parse_strict_numeric_cell(row[col_idx]) is not None:
                has_numeric = True
                break
        if has_numeric:
            offending_rows.append(row_index)
    structural_date_blocks = _summarize_tabular_date_blocks(structural_rows)
    signature_groups: dict[tuple[tuple[str, int], ...], list[dict[str, Any]]] = {}
    for block in structural_date_blocks:
        if not isinstance(block, dict):
            continue
        sub_blocks = block.get("sub_blocks")
        if not isinstance(sub_blocks, list) or not sub_blocks:
            continue
        signature: tuple[tuple[str, int], ...] = tuple(
            (
                str(item.get("daypart") or "").strip(),
                int(item.get("row_count") or 0),
            )
            for item in sub_blocks
            if isinstance(item, dict)
        )
        if not signature:
            continue
        row_start = block.get("row_start")
        row_end = block.get("row_end")
        if not isinstance(row_start, int) or not isinstance(row_end, int) or row_end < row_start:
            continue
        block_rows = normalized_rows[row_start : row_end + 1]
        if not block_rows:
            continue
        leading_blank_count = 0
        any_filled = False
        for row in block_rows:
            has_numeric = False
            for col_idx in quantity_indexes:
                if col_idx < len(row) and _parse_strict_numeric_cell(row[col_idx]) is not None:
                    has_numeric = True
                    any_filled = True
                    break
            if has_numeric:
                break
            leading_blank_count += 1
        if not any_filled:
            continue
        signature_groups.setdefault(signature, []).append(
            {
                "row_start": row_start,
                "row_end": row_end,
                "leading_blank_count": leading_blank_count,
            }
        )
    for group in signature_groups.values():
        if len(group) < 3:
            continue
        counts: dict[int, int] = {}
        for item in group:
            count = int(item.get("leading_blank_count") or 0)
            counts[count] = counts.get(count, 0) + 1
        majority_count = None
        majority_frequency = 0
        for count, frequency in counts.items():
            if frequency > majority_frequency:
                majority_count = count
                majority_frequency = frequency
        if majority_count is None or majority_count <= 0 or majority_frequency < 2:
            continue
        if majority_frequency * 2 <= len(group):
            continue
        for item in group:
            row_start = int(item.get("row_start") or 0)
            leading_blank_count = int(item.get("leading_blank_count") or 0)
            if leading_blank_count >= majority_count:
                continue
            for row_index in range(row_start + leading_blank_count, row_start + majority_count):
                if 0 <= row_index < len(normalized_rows):
                    offending_rows.append(row_index)
    offending_rows = sorted(set(offending_rows))
    if not offending_rows:
        return llm_audit
    augmented_issues = list(existing_issues)
    for row_index in offending_rows[:80]:
        for issue_code, reason in (
            (
                "missing_blank_anchor_rows",
                "Keep this structural row blank unless the fax shows direct row-level evidence.",
            ),
            (
                "unexpected_dense_fill",
                "Do not fill structurally blank rows unless the fax shows explicit row-local evidence.",
            ),
        ):
            key = (issue_code, row_index, default_column_index)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            augmented_issues.append(
                {
                    "issue_code": issue_code,
                    "severity": "high",
                    "row_index": row_index,
                    "column_index": default_column_index,
                    "confidence": 0.99,
                    "evidence": "Structural blank-anchor row was filled by the current OCR candidate.",
                    "reason": reason,
                }
            )
    if len(augmented_issues) == len(existing_issues):
        return llm_audit
    augmented = dict(llm_audit)
    augmented["issues"] = augmented_issues
    augmented["issue_count"] = len(augmented_issues)
    blocking_issues = [dict(item) for item in (augmented.get("blocking_issues") or []) if isinstance(item, dict)]
    blocking_keys = {
        (
            _normalize_audit_issue_code(item.get("issue_code")),
            _parse_audit_int(item.get("row_index")),
            _parse_audit_int(item.get("column_index")),
        )
        for item in blocking_issues
    }
    for item in augmented_issues:
        severity = str(item.get("severity") or "").strip().lower()
        if severity not in {"high", "critical"}:
            continue
        key = (
            _normalize_audit_issue_code(item.get("issue_code")),
            _parse_audit_int(item.get("row_index")),
            _parse_audit_int(item.get("column_index")),
        )
        if key in blocking_keys:
            continue
        blocking_keys.add(key)
        blocking_issues.append(dict(item))
    augmented["blocking_issues"] = blocking_issues
    augmented["blocking_issue_count"] = len(blocking_issues)
    augmented["status"] = "fail"
    return augmented


def _build_deterministic_llm_reparse_feedback(
    *,
    candidate_rows: list[list[str]] | None,
    template: dict[str, Any],
    baseline_fields: list[str] | None,
    baseline_rows: list[list[str]] | None,
    reference_rows: list[list[str]] | None,
    expected_row_count: int,
) -> dict[str, Any] | None:
    normalized_candidate_rows = [list(row) for row in (candidate_rows or []) if isinstance(row, list)]
    normalized_baseline_rows = [list(row) for row in (baseline_rows or []) if isinstance(row, list)]
    normalized_reference_rows = [list(row) for row in (reference_rows or []) if isinstance(row, list)]
    normalized_baseline_fields = [str(field).strip() for field in (baseline_fields or []) if str(field).strip()]
    if not normalized_candidate_rows and not normalized_baseline_rows:
        return None

    quantity_columns = [column for column in _template_quantity_columns(template) if isinstance(column, dict)]
    quantity_indexes: list[int] = []
    for column in quantity_columns:
        try:
            index = int(column.get("index"))
        except Exception:
            continue
        if index >= 0:
            quantity_indexes.append(index)

    issues: list[dict[str, Any]] = []
    if expected_row_count > 0 and len(normalized_candidate_rows) < expected_row_count:
        issues.append(
            {
                "issue_code": "row_count_shortfall",
                "severity": "high",
                "confidence": 0.99,
                "evidence": f"candidate_rows={len(normalized_candidate_rows)} expected_rows={int(expected_row_count)}",
                "reason": "Current sheet structural rows exceed first-pass OCR row coverage.",
            }
        )
    if normalized_candidate_rows and quantity_indexes:
        has_numeric_quantity = False
        for row in normalized_candidate_rows:
            for col_idx in quantity_indexes:
                if col_idx < len(row) and _parse_strict_numeric_cell(row[col_idx]) is not None:
                    has_numeric_quantity = True
                    break
            if has_numeric_quantity:
                break
        if not has_numeric_quantity:
            issues.append(
                {
                    "issue_code": "all_quantity_blank",
                    "severity": "high",
                    "confidence": 0.99,
                    "evidence": "Candidate OCR rows contain no readable quantity digits.",
                    "reason": "Keep structural anchors and re-check every quantity cell against the fax image.",
                }
            )

    feedback: dict[str, Any] = {
        "status": "pass",
        "provider": "deterministic",
        "requested_provider": "deterministic",
        "actual_provider": "deterministic",
        "model": "deterministic-structural-feedback",
        "issue_count": len(issues),
        "blocking_issue_count": 0,
        "issues": issues,
        "blocking_issues": [],
        "threshold": {"mode": "deterministic_structural_feedback"},
    }
    feedback = _augment_llm_reparse_audit_with_structural_feedback(
        llm_audit=feedback,
        candidate_rows=normalized_candidate_rows,
        template=template,
        baseline_fields=normalized_baseline_fields,
        baseline_structure_rows=normalized_baseline_rows,
        reference_rows=normalized_reference_rows,
        reference_fields=normalized_baseline_fields,
    ) or feedback
    normalized_issues = [dict(item) for item in (feedback.get("issues") or []) if isinstance(item, dict)]
    blocking_issues = [
        dict(item)
        for item in (feedback.get("blocking_issues") or [])
        if isinstance(item, dict)
    ]
    if not blocking_issues:
        blocking_issues = [
            dict(item)
            for item in normalized_issues
            if str(item.get("severity") or "").strip().lower() in {"high", "critical"}
        ]
    feedback["issues"] = normalized_issues
    feedback["blocking_issues"] = blocking_issues
    feedback["issue_count"] = len(normalized_issues)
    feedback["blocking_issue_count"] = len(blocking_issues)
    if blocking_issues:
        feedback["status"] = "fail"
    elif normalized_issues:
        feedback["status"] = "unknown"
    else:
        feedback["status"] = "pass"
    return feedback


def _run_optional_llm_reparse_audit(
    *,
    job_id: str,
    processing_stage: str,
    pdf_bytes: bytes,
    provider: str,
    template: dict[str, Any],
    facility_id: str | None,
    preferred_template_id: str | None,
    candidate_rows: list[list[str]],
    reference_rows: list[list[str]] | None,
    baseline_rows: list[list[str]] | None,
    expected_row_count: int,
    metrics_patch: dict[str, Any] | None = None,
    result_state: str = "processing",
) -> dict[str, Any] | None:
    try:
        audit_timeout_seconds = _read_reparse_float_env(
            "OCR_REPARSE_LLM_AUDIT_TIMEOUT_SECONDS",
            60.0,
            min_value=5.0,
        )
        return _run_reparse_with_heartbeat(
            job_id,
            processing_stage=processing_stage,
            result_state=result_state,
            metrics_patch=metrics_patch,
            timeout_marks_job_failed=False,
            timeout_seconds_override=audit_timeout_seconds,
            func=lambda: _run_llm_reparse_audit(
                pdf_bytes=pdf_bytes,
                provider=provider,
                template=template,
                facility_id=facility_id,
                preferred_template_id=preferred_template_id,
                candidate_rows=candidate_rows,
                reference_rows=reference_rows,
                baseline_rows=baseline_rows,
                expected_row_count=expected_row_count,
            ),
        )
    except OCRPipelineOutputPendingError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Optional LLM reparse audit skipped stage={} provider={} error={}",
            processing_stage,
            provider,
            str(exc),
        )
        return {
            "status": "unknown",
            "provider": provider,
            "requested_provider": provider,
            "actual_provider": None,
            "provider_switch_reason": "optional_audit_error",
            "model": None,
            "issue_count": 0,
            "blocking_issue_count": 0,
            "issues": [],
            "blocking_issues": [],
            "error": str(exc),
            "threshold": {"mode": "optional_llm_reparse_audit"},
        }
