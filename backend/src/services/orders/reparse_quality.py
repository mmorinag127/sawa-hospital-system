"""Quantity quality evaluation and structural alignment."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any
import re
from .current_sheet import _resolve_reparse_current_sheet_baseline_rows
from .menu_position import (
    _apply_menu_position_mapping,
    _build_position_menu_entries_safe,
    _collect_line_dates_for_position_scope,
)
from .primitives import (
    _build_canonical_menu_key,
    _is_aux_sheet_field,
    _normalize_daypart_key,
    _normalize_sheet_date_key,
    _normalize_sheet_text,
    _parse_strict_numeric_cell,
    _read_reparse_bool_env,
    _read_reparse_float_env,
    _read_reparse_int_env,
    _read_sheet_quantity_max_abs,
    _resolve_structural_row_field_indexes,
    _sanitize_revision_rows,
)
from .projection import (
    _canonical_quantity_cell_issues,
    _project_payload_quantities_onto_sheet_row_lists,
    _resolved_quantity_source_target_pairs,
)
from .sheet_cells import (
    _CanonicalOcrProjectionError,
    _canonicalize_block_helper_display_rows,
    _extract_sheet_rows_from_payload_uncanonicalized,
    _resolve_helper_column_semantics,
    _template_quantity_column_indexes,
    _template_quantity_columns,
)


def _apply_menu_position_mapping_safe(
    lines: list[dict[str, Any]],
    week_id: str | None,
    *,
    facility_id: str | None = None,
    entries_override: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    _ = entries_override
    return _apply_menu_position_mapping(lines, week_id, facility_id=facility_id)


def _collect_numeric_source_rows_for_reparse(
    *,
    rows: list[list[str]],
    template: dict[str, Any],
    rows_are_body_only: bool = False,
) -> set[int]:
    if not rows:
        return set()
    columns = template.get("columns")
    if not isinstance(columns, list):
        return set()
    quantity_indexes = sorted(
        {
            int(col.get("index"))
            for col in columns
            if isinstance(col, dict)
            and col.get("role") in {"quantity", "quantity_change"}
            and isinstance(col.get("index"), int)
        }
    )
    if not quantity_indexes:
        return set()
    header_rows_raw = template.get("header_rows", 0)
    try:
        header_rows = max(0, int(header_rows_raw))
    except Exception:
        header_rows = 0
    effective_header_rows = 0 if rows_are_body_only else header_rows
    numeric_rows: set[int] = set()
    for source_row_index, row in enumerate(rows[effective_header_rows:]):
        if not isinstance(row, list):
            continue
        for col_idx in quantity_indexes:
            if col_idx < 0 or col_idx >= len(row):
                continue
            qty = _parse_strict_numeric_cell(row[col_idx])
            if qty is None:
                continue
            numeric_rows.add(source_row_index)
            break
    return numeric_rows


def _template_structural_column_indexes(template: dict[str, Any]) -> list[int]:
    columns = template.get("columns")
    if not isinstance(columns, list):
        return []
    roles = {"date", "daypart", "menu", "menu_name"}
    structural_indexes: set[int] = set()
    for col in columns:
        if not isinstance(col, dict):
            continue
        if str(col.get("role") or "").strip() not in roles:
            continue
        index_raw = col.get("index")
        if not isinstance(index_raw, int):
            continue
        structural_indexes.add(int(index_raw))
    return sorted(structural_indexes)


def _row_has_structural_data(
    row: list[str],
    structural_indexes: list[int],
) -> bool:
    for col_index in structural_indexes:
        if col_index < 0 or col_index >= len(row):
            continue
        if str(row[col_index]).strip():
            return True
    return False


def _should_project_quantity_rows_to_structural_rows(
    *,
    rows: list[list[str]],
    structural_rows: list[list[str]],
    template: dict[str, Any],
) -> bool:
    normalized_rows = [list(row) for row in rows if isinstance(row, list)]
    normalized_structural_rows = [list(row) for row in structural_rows if isinstance(row, list)]
    if not normalized_rows or not normalized_structural_rows:
        return False
    max_row_overflow = max(2, int(len(normalized_structural_rows) * 0.1))
    if len(normalized_rows) > len(normalized_structural_rows) + max_row_overflow:
        return False
    if _rows_look_like_quantity_only(
        rows=normalized_rows,
        template=template,
        rows_are_body_only=True,
    ):
        return True
    structural_indexes = _template_structural_column_indexes(template)
    if not structural_indexes:
        return False
    rows_with_structural_data = sum(
        1
        for row in normalized_rows
        if _row_has_structural_data(row=row, structural_indexes=structural_indexes)
    )
    if rows_with_structural_data <= 0:
        return len(normalized_rows) <= len(normalized_structural_rows)
    structural_ratio = float(rows_with_structural_data) / float(len(normalized_rows))
    if len(normalized_rows) < len(normalized_structural_rows):
        return structural_ratio <= 0.2
    return structural_ratio < 0.1


def _analyze_quantity_pair_similarity(
    *,
    rows: list[list[str]],
    left_index: int,
    right_index: int,
) -> dict[str, Any]:
    overlap = 0
    equal_count = 0
    non_zero_overlap = 0
    distinct_pairs: set[tuple[str, str]] = set()
    sample_rows: list[int] = []
    for row_idx, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        if left_index < 0 or right_index < 0:
            continue
        if left_index >= len(row) or right_index >= len(row):
            continue
        left_qty = _parse_strict_numeric_cell(row[left_index])
        right_qty = _parse_strict_numeric_cell(row[right_index])
        if left_qty is None or right_qty is None:
            continue
        overlap += 1
        if abs(left_qty) > 1e-9 or abs(right_qty) > 1e-9:
            non_zero_overlap += 1
        left_repr = _format_merged_quantity_cell(left_qty)
        right_repr = _format_merged_quantity_cell(right_qty)
        distinct_pairs.add((left_repr, right_repr))
        if abs(left_qty - right_qty) <= 1e-9:
            equal_count += 1
            if len(sample_rows) < 12:
                sample_rows.append(row_idx)
    equal_ratio = float(equal_count) / float(overlap) if overlap > 0 else 0.0
    return {
        "overlap": overlap,
        "equal_count": equal_count,
        "equal_ratio": equal_ratio,
        "non_zero_overlap": non_zero_overlap,
        "distinct_pairs": len(distinct_pairs),
        "sample_row_indexes": sample_rows,
    }


def _detect_mirrored_quantity_column_anomalies(
    *,
    rows: list[list[str]],
    quantity_columns: list[dict[str, str | int]],
    reference_rows: list[list[str]] | None = None,
) -> list[dict[str, Any]]:
    if len(quantity_columns) < 2:
        return []
    min_overlap = _read_reparse_int_env("OCR_REPARSE_COLUMN_MIRROR_MIN_OVERLAP", 10, min_value=2)
    min_non_zero_overlap = _read_reparse_int_env(
        "OCR_REPARSE_COLUMN_MIRROR_MIN_NONZERO_OVERLAP",
        4,
        min_value=1,
    )
    min_equal_ratio = _read_reparse_float_env(
        "OCR_REPARSE_COLUMN_MIRROR_MIN_EQUAL_RATIO",
        0.98,
        min_value=0.0,
    )
    if min_equal_ratio > 1.0:
        min_equal_ratio = 1.0
    min_distinct_pairs = _read_reparse_int_env(
        "OCR_REPARSE_COLUMN_MIRROR_MIN_DISTINCT_PAIRS",
        3,
        min_value=1,
    )

    anomalies: list[dict[str, Any]] = []
    for left_pos, left_col in enumerate(quantity_columns):
        left_index_raw = left_col.get("index")
        left_index = int(left_index_raw) if isinstance(left_index_raw, int) else -1
        left_area = str(left_col.get("area_id") or "").strip().lower()
        left_diet = str(left_col.get("diet_type") or "").strip().lower()
        left_bag = str(left_col.get("bag_type") or "").strip().lower()
        if left_index < 0 or not left_area:
            continue
        for right_col in quantity_columns[left_pos + 1 :]:
            right_index_raw = right_col.get("index")
            right_index = int(right_index_raw) if isinstance(right_index_raw, int) else -1
            right_area = str(right_col.get("area_id") or "").strip().lower()
            right_diet = str(right_col.get("diet_type") or "").strip().lower()
            right_bag = str(right_col.get("bag_type") or "").strip().lower()
            if right_index < 0 or not right_area:
                continue
            if left_area == right_area:
                continue
            if left_diet != right_diet or left_bag != right_bag:
                continue

            stats = _analyze_quantity_pair_similarity(
                rows=rows,
                left_index=left_index,
                right_index=right_index,
            )
            overlap = int(stats.get("overlap") or 0)
            equal_ratio = float(stats.get("equal_ratio") or 0.0)
            non_zero_overlap = int(stats.get("non_zero_overlap") or 0)
            distinct_pairs = int(stats.get("distinct_pairs") or 0)
            if overlap < min_overlap:
                continue
            if non_zero_overlap < min_non_zero_overlap:
                continue
            if distinct_pairs < min_distinct_pairs:
                continue
            if equal_ratio < min_equal_ratio:
                continue

            if isinstance(reference_rows, list) and reference_rows:
                reference_stats = _analyze_quantity_pair_similarity(
                    rows=reference_rows,
                    left_index=left_index,
                    right_index=right_index,
                )
                ref_overlap = int(reference_stats.get("overlap") or 0)
                ref_equal_ratio = float(reference_stats.get("equal_ratio") or 0.0)
                ref_non_zero_overlap = int(reference_stats.get("non_zero_overlap") or 0)
                ref_distinct_pairs = int(reference_stats.get("distinct_pairs") or 0)
                # When reference rows show the same mirror pattern, treat it as valid
                # sheet structure and avoid false positives.
                if (
                    ref_overlap >= min_overlap
                    and ref_non_zero_overlap >= min_non_zero_overlap
                    and ref_distinct_pairs >= min_distinct_pairs
                    and ref_equal_ratio >= min_equal_ratio
                ):
                    continue

            anomalies.append(
                {
                    "index": right_index,
                    "reason": "mirrored_sibling_columns",
                    "mirror_with_index": left_index,
                    "pair_signature": {
                        "diet_type": str(left_col.get("diet_type") or ""),
                        "bag_type": str(left_col.get("bag_type") or ""),
                        "left_area_id": str(left_col.get("area_id") or ""),
                        "right_area_id": str(right_col.get("area_id") or ""),
                    },
                    "overlap": overlap,
                    "equal_count": int(stats.get("equal_count") or 0),
                    "equal_ratio": round(equal_ratio, 4),
                    "non_zero_overlap": non_zero_overlap,
                    "distinct_pairs": distinct_pairs,
                    "sample_row_indexes": list(stats.get("sample_row_indexes") or []),
                    "thresholds": {
                        "min_overlap": min_overlap,
                        "min_non_zero_overlap": min_non_zero_overlap,
                        "min_equal_ratio": min_equal_ratio,
                        "min_distinct_pairs": min_distinct_pairs,
                    },
                }
            )
    return anomalies


def _format_merged_quantity_cell(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _merge_llm_quantity_only_rows_with_pipeline(
    *,
    llm_rows: list[list[str]],
    pipeline_rows: list[list[str]],
    template: dict[str, Any],
) -> tuple[list[list[str]], dict[str, int]]:
    stats = {
        "pipeline_rows": len(pipeline_rows),
        "llm_rows": len(llm_rows),
        "rows_with_qty": 0,
        "quantity_cells_updated": 0,
    }
    if not llm_rows or not pipeline_rows:
        return llm_rows, stats
    quantity_indexes = _template_quantity_column_indexes(template)
    if not quantity_indexes:
        return llm_rows, stats

    merged_rows: list[list[str]] = [list(row) if isinstance(row, list) else [] for row in pipeline_rows]
    for row_index, llm_row in enumerate(llm_rows):
        if not isinstance(llm_row, list):
            continue
        while row_index >= len(merged_rows):
            merged_rows.append([])
        target_row = merged_rows[row_index]
        row_has_qty = False
        for col_index in quantity_indexes:
            if col_index < 0 or col_index >= len(llm_row):
                continue
            qty = _parse_strict_numeric_cell(llm_row[col_index])
            if qty is None:
                continue
            while len(target_row) <= col_index:
                target_row.append("")
            target_row[col_index] = _format_merged_quantity_cell(qty)
            stats["quantity_cells_updated"] += 1
            row_has_qty = True
        if row_has_qty:
            stats["rows_with_qty"] += 1
    return merged_rows, stats


def _rows_look_like_quantity_only(
    *,
    rows: list[list[str]],
    template: dict[str, Any],
    rows_are_body_only: bool = False,
) -> bool:
    if not rows:
        return False
    columns = template.get("columns")
    if not isinstance(columns, list):
        return False
    quantity_indexes = sorted(
        {
            int(col.get("index"))
            for col in columns
            if isinstance(col, dict)
            and col.get("role") in {"quantity", "quantity_change"}
            and isinstance(col.get("index"), int)
        }
    )
    if not quantity_indexes:
        return False
    structural_indexes = sorted(
        {
            int(col.get("index"))
            for col in columns
            if isinstance(col, dict)
            and col.get("role") in {"date", "daypart", "menu_name"}
            and isinstance(col.get("index"), int)
        }
    )
    if not structural_indexes:
        return False
    header_rows_raw = template.get("header_rows", 0)
    try:
        header_rows = max(0, int(header_rows_raw))
    except Exception:
        header_rows = 0
    effective_header_rows = 0 if rows_are_body_only else header_rows
    data_rows = [row for row in rows[effective_header_rows:] if isinstance(row, list)]
    if not data_rows:
        return False

    rows_with_qty = 0
    rows_with_empty_structure = 0
    for row in data_rows:
        has_qty = False
        for col_idx in quantity_indexes:
            if col_idx < 0 or col_idx >= len(row):
                continue
            if _parse_strict_numeric_cell(row[col_idx]) is not None:
                has_qty = True
                break
        if has_qty:
            rows_with_qty += 1
        structure_values = [
            str(row[col_idx]).strip()
            for col_idx in structural_indexes
            if col_idx >= 0 and col_idx < len(row)
        ]
        if not any(structure_values):
            rows_with_empty_structure += 1
    if rows_with_qty == 0:
        return False
    # Treat as quantity-only when most rows have quantity cells but all structural
    # columns (date/daypart/menu) are blank.
    return rows_with_empty_structure >= max(1, int(len(data_rows) * 0.7))


def _resolve_reparse_soft_warning_codes() -> set[str]:
    raw = str(
        _runtime_setting(
            "OCR_REPARSE_SOFT_WARNING_CODES",
            "sheet_column_anomaly",
        )
        or ""
    ).strip()
    if not raw:
        return set()
    return {
        token.strip().lower()
        for token in raw.split(",")
        if token and token.strip()
    }


def _is_soft_warning_validation_error(error_code: str | None) -> bool:
    if not _read_reparse_bool_env("OCR_REPARSE_ENABLE_SOFT_WARNINGS", True):
        return False
    normalized = str(error_code or "").strip().lower()
    if not normalized:
        return False
    return normalized in _resolve_reparse_soft_warning_codes()


def _coerce_quantity_with_custom_max(value: float | int | None, *, max_abs: float) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed < 0:
        return None
    if not float(parsed).is_integer():
        return None
    current = int(round(parsed))
    if max_abs > 0 and current > max_abs:
        return None
    return float(current)


def _coerce_reparse_quantity_value(value: object, *, max_abs: float) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed < 0:
        return None
    # Meal counts are integers; OCR/LLM can emit split digits like "2.1".
    if not float(parsed).is_integer():
        scaled = parsed * 10.0
        if 0 < parsed < 10 and abs(scaled - round(scaled)) < 1e-9:
            parsed = float(round(scaled))
        else:
            return None
    return _coerce_quantity_with_custom_max(parsed, max_abs=max_abs)


def _sanitize_reparse_line_quantities(lines: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    max_abs = _read_reparse_float_env(
        "OCR_REPARSE_MAX_QTY",
        _read_sheet_quantity_max_abs(),
        min_value=1.0,
    )
    stats = {
        "max_abs_qty": int(max_abs),
        "lines_in": len(lines),
        "lines_out": 0,
        "quantity_adjusted": 0,
        "quantity_dropped": 0,
        "lines_dropped": 0,
    }
    sanitized: list[dict[str, Any]] = []
    for raw in lines:
        if not isinstance(raw, dict):
            continue
        line = dict(raw)
        for key in ("quantity_corrected", "quantity_original"):
            if key not in line:
                continue
            original = line.get(key)
            if original is None:
                continue
            coerced = _coerce_reparse_quantity_value(original, max_abs=max_abs)
            if coerced is None:
                line[key] = None
                stats["quantity_dropped"] += 1
                continue
            if isinstance(original, (int, float)) and abs(float(original) - coerced) < 1e-9:
                line[key] = coerced
                continue
            line[key] = coerced
            stats["quantity_adjusted"] += 1
        if line.get("quantity_corrected") is None and line.get("quantity_original") is None:
            stats["lines_dropped"] += 1
            continue
        sanitized.append(line)
    stats["lines_out"] = len(sanitized)
    return sanitized, stats


def _quantity_column_non_empty_counts(
    *,
    rows: list[list[str]],
    quantity_indexes: list[int],
) -> dict[int, int]:
    counts: dict[int, int] = {idx: 0 for idx in quantity_indexes}
    for row in rows:
        if not isinstance(row, list):
            continue
        for idx in quantity_indexes:
            if idx < 0 or idx >= len(row):
                continue
            if _parse_strict_numeric_cell(row[idx]) is not None:
                counts[idx] = counts.get(idx, 0) + 1
    return counts


def _evaluate_quantity_only_rows_quality(
    *,
    rows: list[list[str]],
    template: dict[str, Any],
    expected_row_count: int,
    reference_rows: list[list[str]] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    normalized_rows = [list(row) for row in rows if isinstance(row, list)]
    row_count = len(normalized_rows)
    effective_expected = max(int(expected_row_count or 0), 0)
    if effective_expected <= 0 and isinstance(reference_rows, list):
        effective_expected = max(len([row for row in reference_rows if isinstance(row, list)]), 0)
    if effective_expected <= 0:
        return None, None

    row_coverage_ratio = float(row_count) / float(effective_expected) if effective_expected > 0 else 1.0
    missing_tail_rows = max(effective_expected - row_count, 0)
    min_coverage_ratio = _read_reparse_float_env(
        "OCR_REPARSE_ROW_COVERAGE_MIN_RATIO",
        0.98,
        min_value=0.0,
    )
    max_missing_tail = _read_reparse_int_env(
        "OCR_REPARSE_MAX_MISSING_TAIL_ROWS",
        0,
        min_value=0,
    )

    detail: dict[str, Any] = {
        "expected_row_count": int(effective_expected),
        "actual_row_count": int(row_count),
        "row_coverage_ratio": round(row_coverage_ratio, 4),
        "missing_tail_rows": int(missing_tail_rows),
        "min_coverage_ratio": float(min_coverage_ratio),
        "max_missing_tail_rows": int(max_missing_tail),
    }

    if row_coverage_ratio < min_coverage_ratio or missing_tail_rows > max_missing_tail:
        detail["quality_issue"] = "row_coverage"
        return "sheet_row_coverage_low", detail

    extra_rows = max(row_count - effective_expected, 0)
    max_extra_rows = _read_reparse_int_env(
        "OCR_REPARSE_MAX_EXTRA_ROWS",
        0,
        min_value=0,
    )
    detail["extra_rows"] = int(extra_rows)
    detail["max_extra_rows"] = int(max_extra_rows)
    if extra_rows > max_extra_rows:
        detail["quality_issue"] = "row_overfill"
        return "sheet_row_overfill", detail

    if str(_runtime_setting("OCR_REPARSE_ENABLE_COLUMN_ANOMALY_GATE", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return None, detail

    quantity_columns = _template_quantity_columns(template)
    quantity_indexes: list[int] = []
    for item in quantity_columns:
        index_raw = item.get("index")
        if not isinstance(index_raw, int):
            continue
        if index_raw < 0:
            continue
        quantity_indexes.append(index_raw)
    reference_normalized = (
        [list(row) for row in reference_rows if isinstance(row, list)]
        if isinstance(reference_rows, list)
        else []
    )
    if not quantity_indexes:
        return None, detail

    llm_counts = _quantity_column_non_empty_counts(
        rows=normalized_rows,
        quantity_indexes=quantity_indexes,
    )
    detail["column_non_empty"] = {
        "llm": {str(idx): int(llm_counts.get(idx, 0)) for idx in quantity_indexes},
    }

    anomaly_columns: list[dict[str, Any]] = []
    if not reference_normalized:
        detail["column_reference_missing"] = True
    else:
        detail["column_reference_missing"] = False
        ref_counts = _quantity_column_non_empty_counts(
            rows=reference_normalized,
            quantity_indexes=quantity_indexes,
        )
        detail["column_non_empty"]["reference"] = {
            str(idx): int(ref_counts.get(idx, 0)) for idx in quantity_indexes
        }
        min_ratio = _read_reparse_float_env("OCR_REPARSE_COLUMN_NONEMPTY_MIN_RATIO", 0.25, min_value=0.0)
        max_ratio = _read_reparse_float_env("OCR_REPARSE_COLUMN_NONEMPTY_MAX_RATIO", 3.0, min_value=0.1)
        if max_ratio < min_ratio:
            max_ratio = min_ratio
        min_reference_count = _read_reparse_int_env(
            "OCR_REPARSE_COLUMN_RATIO_MIN_REFERENCE_COUNT",
            6,
            min_value=1,
        )
        enable_unexpected_nonempty = _read_reparse_bool_env(
            "OCR_REPARSE_ENABLE_COLUMN_UNEXPECTED_NONEMPTY_GATE",
            False,
        )
        unexpected_abs = _read_reparse_int_env("OCR_REPARSE_COLUMN_UNEXPECTED_NONEMPTY_ABS", 4, min_value=1)
        unexpected_ratio = _read_reparse_float_env(
            "OCR_REPARSE_COLUMN_UNEXPECTED_NONEMPTY_RATIO",
            0.12,
            min_value=0.0,
        )

        expected_for_threshold = max(effective_expected, len(reference_normalized))
        unexpected_threshold = max(unexpected_abs, int(expected_for_threshold * unexpected_ratio))
        ratio_skipped_low_reference: dict[str, int] = {}
        for idx in quantity_indexes:
            llm_count = int(llm_counts.get(idx, 0))
            ref_count = int(ref_counts.get(idx, 0))
            if ref_count <= 0:
                if enable_unexpected_nonempty and llm_count >= unexpected_threshold:
                    anomaly_columns.append(
                        {
                            "index": idx,
                            "reason": "unexpected_non_empty",
                            "llm_non_empty": llm_count,
                            "reference_non_empty": ref_count,
                            "threshold": unexpected_threshold,
                        }
                    )
                continue
            if ref_count < min_reference_count:
                ratio_skipped_low_reference[str(idx)] = ref_count
                continue
            ratio = float(llm_count) / float(ref_count)
            if ratio < min_ratio or ratio > max_ratio:
                anomaly_columns.append(
                    {
                        "index": idx,
                        "reason": "non_empty_ratio_out_of_range",
                        "llm_non_empty": llm_count,
                        "reference_non_empty": ref_count,
                        "ratio": round(ratio, 4),
                        "min_ratio": min_ratio,
                        "max_ratio": max_ratio,
                    }
                )
        detail["column_ratio_min_reference_count"] = int(min_reference_count)
        detail["column_ratio_skipped_low_reference"] = ratio_skipped_low_reference
        detail["column_unexpected_nonempty_enabled"] = bool(enable_unexpected_nonempty)

    enable_mirror_gate = _read_reparse_bool_env("OCR_REPARSE_ENABLE_COLUMN_MIRROR_GATE", True)
    mirrored_column_anomalies: list[dict[str, Any]] = []
    if enable_mirror_gate:
        mirrored_column_anomalies = _detect_mirrored_quantity_column_anomalies(
            rows=normalized_rows,
            quantity_columns=quantity_columns,
            reference_rows=reference_normalized if reference_normalized else None,
        )
    if mirrored_column_anomalies:
        anomaly_columns.extend(mirrored_column_anomalies)
    detail["column_mirror_anomaly_count"] = len(mirrored_column_anomalies)

    if "reference" not in detail["column_non_empty"]:
        detail["column_non_empty"]["reference"] = {}

    detail["column_anomaly_count"] = len(anomaly_columns)
    if anomaly_columns:
        detail["quality_issue"] = "column_anomaly"
        detail["column_anomalies"] = anomaly_columns[:20]
        return "sheet_column_anomaly", detail
    return None, detail


def _is_reparse_quality_improved(
    *,
    before_error: str | None,
    before_detail: dict[str, Any] | None,
    after_error: str | None,
    after_detail: dict[str, Any] | None,
) -> bool:
    if before_error and not after_error:
        return True
    if not before_error:
        return False
    if before_error != after_error:
        return False
    if not isinstance(before_detail, dict) or not isinstance(after_detail, dict):
        return False

    before_coverage = float(before_detail.get("row_coverage_ratio") or 0.0)
    after_coverage = float(after_detail.get("row_coverage_ratio") or 0.0)
    before_missing_tail = int(before_detail.get("missing_tail_rows") or 0)
    after_missing_tail = int(after_detail.get("missing_tail_rows") or 0)
    before_extra_rows = int(before_detail.get("extra_rows") or 0)
    after_extra_rows = int(after_detail.get("extra_rows") or 0)
    before_col_anomaly = int(before_detail.get("column_anomaly_count") or 0)
    after_col_anomaly = int(after_detail.get("column_anomaly_count") or 0)

    if after_coverage > before_coverage:
        return True
    if after_missing_tail < before_missing_tail:
        return True
    if after_extra_rows < before_extra_rows:
        return True
    if after_col_anomaly < before_col_anomaly:
        return True
    return False


def _compact_line_debug_item(line: dict[str, Any]) -> dict[str, Any]:
    qty_corrected = line.get("quantity_corrected")
    qty_original = line.get("quantity_original")
    quantity = qty_corrected if qty_corrected is not None else qty_original
    return {
        "source_row_index": line.get("source_row_index"),
        "date": str(line.get("date") or ""),
        "daypart": str(line.get("daypart") or ""),
        "menu_name": str(line.get("menu_name") or ""),
        "diet_type": str(line.get("diet_type") or ""),
        "area_id": str(line.get("area_id") or ""),
        "bag_type": str(line.get("bag_type") or ""),
        "quantity": quantity,
    }


def _validate_reparse_lines_against_weekly_menu(
    *,
    lines: list[dict[str, Any]],
    week_id: str | None,
    facility_id: str | None = None,
    ocr_rows: list[list[str]] | None,
    template: dict[str, Any],
    entries_override: list[dict[str, Any]] | None = None,
    rows_are_body_only: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    if not lines:
        return None, None
    entries: list[dict[str, Any]]
    if isinstance(entries_override, list):
        entries = [item for item in entries_override if isinstance(item, dict)]
    else:
        if not week_id:
            return None, None
        entries = _build_position_menu_entries_safe(week_id, facility_id)
    if not entries:
        return None, None

    weekly_key_set: set[tuple[str, str, str]] = set()
    weekly_keys_by_source_row: dict[int, set[tuple[str, str, str]]] = {}
    for idx, entry in enumerate(entries):
        if "diet_variants" in entry and not entry.get("menu_name"):
            raise ValueError("physical_menu_common_name_unresolved")
        variants = entry.get("diet_variants")
        logical_entries = list(variants.values()) if isinstance(variants, dict) else [entry]
        keys = {
            key for logical_entry in logical_entries
            if (key := _build_canonical_menu_key(
                menu_date=logical_entry.get("menu_date"),
                daypart=logical_entry.get("daypart_key"),
                menu_name=logical_entry.get("menu_name"),
            )) is not None
        }
        weekly_key_set.update(keys)
        weekly_keys_by_source_row[idx] = keys

    if not weekly_key_set:
        return None, None

    invalid_lines: list[int] = []
    mismatch_source_rows: list[int] = []
    missing_source_rows: list[int] = []
    line_keys_by_source_row: dict[int, set[tuple[str, str, str]]] = {}
    line_samples: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        line_key = _build_canonical_menu_key(
            menu_date=line.get("date"),
            daypart=line.get("daypart"),
            menu_name=line.get("menu_name"),
        )
        if len(line_samples) < 8:
            line_samples.append(_compact_line_debug_item(line))
        if line_key is None or line_key not in weekly_key_set:
            invalid_lines.append(idx)
            continue
        source_row_raw = line.get("source_row_index")
        try:
            source_row_index = int(source_row_raw) if source_row_raw is not None else None
        except Exception:
            source_row_index = None
        if source_row_index is not None and source_row_index >= 0:
            line_keys_by_source_row.setdefault(source_row_index, set()).add(line_key)

    numeric_source_rows = _collect_numeric_source_rows_for_reparse(
        rows=[list(item) for item in (ocr_rows or []) if isinstance(item, list)],
        template=template,
        rows_are_body_only=rows_are_body_only,
    )
    for source_row_index in sorted(numeric_source_rows):
        expected_keys = weekly_keys_by_source_row.get(source_row_index)
        if not expected_keys:
            continue
        actual_keys = line_keys_by_source_row.get(source_row_index) or set()
        if not actual_keys:
            missing_source_rows.append(source_row_index)
            continue
        if not expected_keys.intersection(actual_keys):
            mismatch_source_rows.append(source_row_index)

    if not invalid_lines and not mismatch_source_rows and not missing_source_rows:
        return None, None

    detail = {
        "week_id": week_id,
        "weekly_entry_count": len(entries),
        "line_count": len(lines),
        "invalid_line_indexes": invalid_lines[:40],
        "source_row_mismatches": mismatch_source_rows[:40],
        "source_row_missing": missing_source_rows[:40],
        "numeric_source_rows_checked": sorted(numeric_source_rows)[:80],
        "line_sample": line_samples,
    }
    if invalid_lines or mismatch_source_rows:
        return "sheet_canonical_mismatch", detail
    if _rows_look_like_quantity_only(
        rows=[list(row) for row in (ocr_rows or []) if isinstance(row, list)],
        template=template,
        rows_are_body_only=rows_are_body_only,
    ):
        return None, None
    return "sheet_suspicious_blank_row", detail


def _collect_filled_source_rows_from_lines(
    lines: list[dict[str, Any]] | None,
) -> list[int]:
    indexes: set[int] = set()
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        quantity_value = line.get("quantity_corrected")
        if quantity_value is None or quantity_value == "":
            quantity_value = line.get("quantity_original")
        if _parse_strict_numeric_cell(quantity_value) is None:
            continue
        source_row_raw = line.get("source_row_index")
        try:
            source_row_index = int(source_row_raw) if source_row_raw is not None else -1
        except Exception:
            source_row_index = -1
        if source_row_index >= 0:
            indexes.add(source_row_index)
    return sorted(indexes)


def _validate_reparse_blank_anchor_drift(
    *,
    lines: list[dict[str, Any]],
    structural_fields: list[str] | None,
    structural_rows: list[list[str]] | None,
    reference_rows: list[list[str]] | None,
    reference_fields: list[str] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    normalized_structural_rows = [list(row) for row in (structural_rows or []) if isinstance(row, list)]
    normalized_reference_rows = [list(row) for row in (reference_rows or []) if isinstance(row, list)]
    if not lines or not normalized_structural_rows or not normalized_reference_rows:
        return None, None

    resolved_structural_fields = [
        str(field or "").strip()
        for field in (structural_fields or [])
        if str(field or "").strip()
    ]
    resolved_reference_fields = [
        str(field or "").strip()
        for field in ((reference_fields or structural_fields) or [])
        if str(field or "").strip()
    ]
    if not resolved_structural_fields:
        return None, None

    block_anchor_hints = _build_reparse_block_anchor_hints(
        structural_fields=resolved_structural_fields,
        structural_rows=normalized_structural_rows,
        first_pass_fields=resolved_reference_fields or resolved_structural_fields,
        first_pass_rows=normalized_reference_rows,
    )
    blank_anchor_row_indexes = sorted(
        {
            int(item)
            for item in (block_anchor_hints.get("unmatched_structural_row_indexes") or [])
            if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
        }
    )
    if not blank_anchor_row_indexes:
        blank_anchor_row_indexes = sorted(
            {
                int(item)
                for item in (block_anchor_hints.get("structural_blank_anchor_row_indexes") or [])
                if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
            }
        )
    if not blank_anchor_row_indexes:
        return None, None

    filled_source_rows = _collect_filled_source_rows_from_lines(lines)
    offending_rows = sorted(set(filled_source_rows) & set(blank_anchor_row_indexes))
    if not offending_rows:
        return None, None

    offending_blocks: list[dict[str, Any]] = []
    for block in (block_anchor_hints.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        try:
            row_start = int(block.get("row_start"))
            row_end = int(block.get("row_end"))
        except Exception:
            continue
        block_offending = [idx for idx in offending_rows if row_start <= idx <= row_end]
        if not block_offending:
            continue
        offending_blocks.append(
            {
                "date_mmdd": block.get("date_mmdd"),
                "daypart": block.get("daypart"),
                "row_start": row_start,
                "row_end": row_end,
                "offending_source_rows": block_offending,
            }
        )

    return "sheet_blank_anchor_drift", {
        "quality_issue": "blank_anchor_drift",
        "offending_source_rows": offending_rows[:80],
        "offending_rows": offending_rows[:80],
        "blank_anchor_row_indexes": blank_anchor_row_indexes[:160],
        "filled_source_rows": filled_source_rows[:160],
        "offending_blocks": offending_blocks[:40],
    }


def _realign_quantity_only_rows_to_structural_blank_anchors(
    *,
    rows: list[list[str]],
    template: dict[str, Any],
    structural_fields: list[str] | None,
    structural_rows: list[list[str]] | None,
    reference_rows: list[list[str]] | None,
    reference_fields: list[str] | None = None,
) -> tuple[list[list[str]], dict[str, Any] | None]:
    normalized_rows = [list(row) for row in (rows or []) if isinstance(row, list)]
    normalized_structural_rows = [list(row) for row in (structural_rows or []) if isinstance(row, list)]
    normalized_reference_rows = [list(row) for row in (reference_rows or []) if isinstance(row, list)]
    if not normalized_rows or not normalized_structural_rows or not normalized_reference_rows:
        return normalized_rows, None

    quantity_indexes = _template_quantity_column_indexes(template)
    if not quantity_indexes:
        return normalized_rows, None

    resolved_structural_fields = [
        str(field or "").strip()
        for field in (structural_fields or [])
        if str(field or "").strip()
    ]
    resolved_reference_fields = [
        str(field or "").strip()
        for field in ((reference_fields or structural_fields) or [])
        if str(field or "").strip()
    ]
    if not resolved_structural_fields:
        return normalized_rows, None

    block_anchor_hints = _build_reparse_block_anchor_hints(
        structural_fields=resolved_structural_fields,
        structural_rows=normalized_structural_rows,
        first_pass_fields=resolved_reference_fields or resolved_structural_fields,
        first_pass_rows=normalized_reference_rows,
    )
    unmatched_structural_row_indexes = {
        int(item)
        for item in (block_anchor_hints.get("unmatched_structural_row_indexes") or [])
        if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
    }
    used_structural_blank_fallback = not bool(unmatched_structural_row_indexes)
    if not unmatched_structural_row_indexes:
        unmatched_structural_row_indexes = {
            int(item)
            for item in (block_anchor_hints.get("structural_blank_anchor_row_indexes") or [])
            if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
        }
    blocks = block_anchor_hints.get("blocks") or []
    if not unmatched_structural_row_indexes or not isinstance(blocks, list):
        return normalized_rows, None

    realigned_rows = [list(row) for row in normalized_rows]
    stats: dict[str, Any] = {
        "blocks_evaluated": 0,
        "blocks_realigned": 0,
        "rows_shifted": 0,
        "quantity_cells_shifted": 0,
        "skipped_blocks": [],
    }

    def _row_quantity_vector(row: list[str]) -> dict[int, str]:
        vector: dict[int, str] = {}
        for col_index in quantity_indexes:
            if col_index < 0 or col_index >= len(row):
                continue
            qty = _parse_strict_numeric_cell(row[col_index])
            if qty is None:
                continue
            vector[col_index] = _format_merged_quantity_cell(qty)
        return vector

    def _clear_row_quantities(row: list[str]) -> int:
        cleared_cells = 0
        for col_index in quantity_indexes:
            if col_index < 0 or col_index >= len(row):
                continue
            if row[col_index]:
                row[col_index] = ""
                cleared_cells += 1
        return cleared_cells

    for block in blocks:
        if not isinstance(block, dict):
            continue
        try:
            row_start = int(block.get("row_start"))
            row_end = int(block.get("row_end"))
        except Exception:
            continue
        if row_start < 0 or row_end < row_start:
            continue
        if row_end >= len(realigned_rows):
            continue
        block_indexes = list(range(row_start, row_end + 1))
        blank_anchor_rows = [
            idx for idx in block_indexes if idx in unmatched_structural_row_indexes
        ]
        if not blank_anchor_rows:
            continue
        target_indexes = [idx for idx in block_indexes if idx not in unmatched_structural_row_indexes]
        if not target_indexes:
            continue

        clear_made = False
        for row_index in blank_anchor_rows:
            if row_index < 0 or row_index >= len(realigned_rows):
                continue
            row = realigned_rows[row_index]
            clear_made = bool(clear_made or any(row[col_index] for col_index in quantity_indexes if 0 <= col_index < len(row)))

        candidate_vectors: list[tuple[int, dict[int, str]]] = []
        candidate_pattern: list[bool] = []
        for row_index in block_indexes:
            vector = _row_quantity_vector(realigned_rows[row_index])
            if 0 <= row_index < len(realigned_rows):
                candidate_pattern.append(bool(vector))
            if vector:
                candidate_vectors.append((row_index, vector))
        structural_pattern = [row_index in target_indexes for row_index in block_indexes]
        stats["blocks_evaluated"] = int(stats.get("blocks_evaluated") or 0) + 1
        if candidate_pattern == structural_pattern:
            if not clear_made:
                continue
            cleared_cells = 0
            for row_index in blank_anchor_rows:
                if 0 <= row_index < len(realigned_rows):
                    cleared_cells += _clear_row_quantities(realigned_rows[row_index])
            stats["blocks_realigned"] = int(stats.get("blocks_realigned") or 0) + 1
            stats["rows_shifted"] = int(stats.get("rows_shifted") or 0) + len(blank_anchor_rows)
            stats["quantity_cells_shifted"] = int(stats.get("quantity_cells_shifted") or 0) + cleared_cells
            continue
        if len(candidate_vectors) != len(target_indexes):
            if (
                used_structural_blank_fallback
                and clear_made
                and len(candidate_vectors) > 1
                and len(candidate_vectors) >= len(target_indexes)
            ):
                cleared_cells = 0
                for row_index in blank_anchor_rows:
                    if 0 <= row_index < len(realigned_rows):
                        cleared_cells += _clear_row_quantities(realigned_rows[row_index])
                stats["blocks_realigned"] = int(stats.get("blocks_realigned") or 0) + 1
                stats["rows_shifted"] = int(stats.get("rows_shifted") or 0) + len(blank_anchor_rows)
                stats["quantity_cells_shifted"] = int(stats.get("quantity_cells_shifted") or 0) + cleared_cells
                continue
            skipped = stats.setdefault("skipped_blocks", [])
            if isinstance(skipped, list):
                skipped.append(
                    {
                        "date_mmdd": block.get("date_mmdd"),
                        "daypart": block.get("daypart"),
                        "row_start": row_start,
                        "row_end": row_end,
                        "reason": "filled_count_mismatch",
                        "filled_rows": len(candidate_vectors),
                        "target_rows": len(target_indexes),
                    }
                )
            continue

        for row_index in block_indexes:
            target_row = realigned_rows[row_index]
            for col_index in quantity_indexes:
                if 0 <= col_index < len(target_row):
                    target_row[col_index] = ""

        block_shifted_rows = 0
        block_shifted_cells = 0
        for (source_row_index, quantity_vector), target_row_index in zip(candidate_vectors, target_indexes):
            target_row = realigned_rows[target_row_index]
            for col_index, value in quantity_vector.items():
                while len(target_row) <= col_index:
                    target_row.append("")
                target_row[col_index] = value
                block_shifted_cells += 1
            if source_row_index != target_row_index:
                block_shifted_rows += 1
        if block_shifted_cells <= 0:
            continue
        stats["blocks_realigned"] = int(stats.get("blocks_realigned") or 0) + 1
        stats["rows_shifted"] = int(stats.get("rows_shifted") or 0) + block_shifted_rows
        stats["quantity_cells_shifted"] = int(stats.get("quantity_cells_shifted") or 0) + block_shifted_cells

    if int(stats.get("blocks_realigned") or 0) <= 0:
        return normalized_rows, None
    skipped_blocks = stats.get("skipped_blocks")
    if isinstance(skipped_blocks, list):
        stats["skipped_blocks"] = skipped_blocks[:20]
    return realigned_rows, stats


def _project_quantity_only_rows_onto_structural_rows(
    *,
    rows: list[list[str]],
    template: dict[str, Any],
    structural_fields: list[str] | None,
    structural_rows: list[list[str]] | None,
) -> tuple[list[list[str]], dict[str, Any] | None]:
    normalized_rows = [list(row) for row in (rows or []) if isinstance(row, list)]
    normalized_structural_rows = [list(row) for row in (structural_rows or []) if isinstance(row, list)]
    resolved_fields = [str(field or "").strip() for field in (structural_fields or []) if str(field or "").strip()]
    if not normalized_rows or not normalized_structural_rows or not resolved_fields:
        return normalized_rows, None
    if not _should_project_quantity_rows_to_structural_rows(
        rows=normalized_rows,
        structural_rows=normalized_structural_rows,
        template=template,
    ):
        return normalized_rows, None

    quantity_indexes = _template_quantity_column_indexes(template)
    if not quantity_indexes:
        return normalized_rows, None

    target_width = max(
        len(resolved_fields),
        max((len(row) for row in normalized_structural_rows), default=0),
        max((len(row) for row in normalized_rows), default=0),
    )
    projected_rows: list[list[str]] = []
    rows_with_projected_quantity = 0
    quantity_cells_copied = 0
    padded_blank_rows = 0

    for row_index, structural_row in enumerate(normalized_structural_rows):
        target_row = list(structural_row)
        if len(target_row) < target_width:
            target_row.extend([""] * (target_width - len(target_row)))
        source_row = normalized_rows[row_index] if row_index < len(normalized_rows) else []
        if len(source_row) < target_width:
            source_row = list(source_row) + [""] * (target_width - len(source_row))
        copied_in_row = False
        for col_index in quantity_indexes:
            if col_index < 0 or col_index >= target_width:
                continue
            value = str(source_row[col_index] or "").strip()
            if target_row[col_index] != value:
                target_row[col_index] = value
            if value:
                copied_in_row = True
                quantity_cells_copied += 1
        if copied_in_row:
            rows_with_projected_quantity += 1
        elif row_index >= len(normalized_rows):
            padded_blank_rows += 1
        projected_rows.append(target_row)

    return projected_rows, {
        "projected_row_count": len(projected_rows),
        "source_row_count": len(normalized_rows),
        "structural_row_count": len(normalized_structural_rows),
        "rows_with_projected_quantity": rows_with_projected_quantity,
        "quantity_cells_copied": quantity_cells_copied,
        "padded_blank_rows": padded_blank_rows,
    }


def _validate_reparse_date_anchor_stability(
    *,
    previous_lines: list[dict[str, Any]] | None,
    candidate_lines: list[dict[str, Any]] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    previous_dates = sorted(_collect_line_dates_for_position_scope(previous_lines))
    candidate_dates = sorted(_collect_line_dates_for_position_scope(candidate_lines))
    if len(previous_dates) < 2 or len(candidate_dates) < 2:
        return None, None

    previous_set = set(previous_dates)
    candidate_set = set(candidate_dates)
    overlap_dates = sorted(previous_set & candidate_set)
    overlap_prev_ratio = len(overlap_dates) / len(previous_set) if previous_set else 0.0
    overlap_candidate_ratio = len(overlap_dates) / len(candidate_set) if candidate_set else 0.0

    previous_start = previous_dates[0]
    previous_end = previous_dates[-1]
    candidate_start = candidate_dates[0]
    candidate_end = candidate_dates[-1]
    start_shift_days = abs((candidate_start - previous_start).days)
    end_shift_days = abs((candidate_end - previous_end).days)

    severe_shift = start_shift_days > 1 or end_shift_days > 1
    low_overlap = overlap_prev_ratio < 0.5 and overlap_candidate_ratio < 0.5
    if severe_shift and low_overlap:
        return "sheet_date_anchor_drift", {
            "previous_dates": [item.isoformat() for item in previous_dates],
            "candidate_dates": [item.isoformat() for item in candidate_dates],
            "overlap_dates": [item.isoformat() for item in overlap_dates],
            "overlap_prev_ratio": round(overlap_prev_ratio, 4),
            "overlap_candidate_ratio": round(overlap_candidate_ratio, 4),
            "start_shift_days": start_shift_days,
            "end_shift_days": end_shift_days,
        }

    return None, None


def _is_llm_full_table_quantity_field(field: object) -> bool:
    token = str(field or "").strip()
    return bool(token.startswith("qty."))


def _is_llm_full_table_ignored_shell_field(field: object) -> bool:
    token = _normalize_sheet_text(field).lower()
    return token in {"remarks", "note"}


def _is_llm_full_table_mergeable_display_field(field: object) -> bool:
    return _is_aux_sheet_field(field)


def _is_llm_full_table_structural_anchor_field(field: object) -> bool:
    if (
        _is_llm_full_table_quantity_field(field)
        or _is_llm_full_table_ignored_shell_field(field)
        or _is_llm_full_table_mergeable_display_field(field)
    ):
        return False
    token = _normalize_sheet_text(field).lower()
    if token in {"date_mmdd", "date", "daypart", "menu", "menu_name"}:
        return True
    return bool(token)


def _validate_and_merge_reparse_full_table_candidate(
    *,
    baseline: dict[str, Any] | None,
    candidate_rows: object,
    candidate_returned_row_indexes: list[int] | None = None,
    candidate_returned_field_map: dict[int, set[str]] | None = None,
    authoritative_quantity_rows: list[list[str]] | None = None,
) -> tuple[list[list[str]], dict[str, Any]]:
    fields, header, baseline_rows, row_ids, baseline_source = _resolve_reparse_current_sheet_baseline_rows(baseline)
    if not fields or not baseline_rows:
        return [], {
            "error": "llm_full_table_baseline_missing",
            "detail": {
                "reason": "current_sheet_baseline_missing",
            },
        }

    normalized_baseline_rows = _sanitize_revision_rows(rows_payload=baseline_rows, fields=fields)
    normalized_baseline_rows, baseline_helper_stats = _canonicalize_block_helper_display_rows(
        rows=normalized_baseline_rows,
        fields=fields,
        header=header,
    )
    normalized_candidate_rows = _sanitize_revision_rows(rows_payload=candidate_rows, fields=fields)
    normalized_candidate_rows, candidate_helper_stats = _canonicalize_block_helper_display_rows(
        rows=normalized_candidate_rows,
        fields=fields,
        header=header,
    )
    detail: dict[str, Any] = {
        "baseline_source": baseline_source,
        "field_count": len(fields),
        "row_count_expected": len(normalized_baseline_rows),
        "row_count_actual": len(normalized_candidate_rows),
        "fields": list(fields),
        "header": list(header),
        "baseline_helper_reanchor_count": int((baseline_helper_stats or {}).get("helper_reanchor_count") or 0),
        "candidate_helper_reanchor_count": int((candidate_helper_stats or {}).get("helper_reanchor_count") or 0),
    }
    returned_row_index_set: set[int] | None = None
    if isinstance(candidate_returned_row_indexes, list):
        returned_row_index_set = set()
        for item in candidate_returned_row_indexes:
            try:
                row_index = int(item)
            except Exception:
                continue
            if 0 <= row_index < len(normalized_baseline_rows):
                returned_row_index_set.add(row_index)
        if returned_row_index_set:
            detail["returned_row_index_count"] = len(returned_row_index_set)
            detail["returned_row_indexes"] = sorted(returned_row_index_set)
    normalized_returned_field_map: dict[int, set[str]] = {}
    if isinstance(candidate_returned_field_map, dict):
        for row_index, fields_for_row in candidate_returned_field_map.items():
            try:
                normalized_row_index = int(row_index)
            except Exception:
                continue
            if normalized_row_index < 0 or normalized_row_index >= len(normalized_baseline_rows):
                continue
            if isinstance(fields_for_row, set):
                normalized_fields = {
                    str(field or "").strip()
                    for field in fields_for_row
                    if str(field or "").strip()
                }
            elif isinstance(fields_for_row, list):
                normalized_fields = {
                    str(field or "").strip()
                    for field in fields_for_row
                    if str(field or "").strip()
                }
            else:
                continue
            if normalized_fields:
                normalized_returned_field_map[normalized_row_index] = normalized_fields
    if normalized_returned_field_map:
        detail["returned_row_field_count"] = sum(len(item) for item in normalized_returned_field_map.values())
        detail["returned_row_fields"] = {
            str(idx): sorted(values)
            for idx, values in sorted(normalized_returned_field_map.items())
        }
    if len(normalized_candidate_rows) != len(normalized_baseline_rows):
        return [], {
            "error": "llm_full_table_row_count_mismatch",
            "detail": {
                **detail,
                "row_ids": row_ids,
            },
        }

    helper_conflicts = list((candidate_helper_stats or {}).get("helper_conflicts") or [])
    if helper_conflicts:
        return [], {
            "error": "llm_full_table_helper_column_conflict",
            "detail": {
                **detail,
                "helper_conflict_count": len(helper_conflicts),
                "helper_conflicts": helper_conflicts[:20],
            },
        }

    merged_rows = [list(row) for row in normalized_baseline_rows]
    quantity_changes: list[dict[str, Any]] = []
    display_changes: list[dict[str, Any]] = []
    invalid_quantities: list[dict[str, Any]] = []
    structural_drift: list[dict[str, Any]] = []
    ignored_shell_drift: list[dict[str, Any]] = []
    quantity_field_indexes = {
        idx
        for idx, field in enumerate(fields)
        if _is_llm_full_table_quantity_field(field)
    }
    mergeable_display_field_indexes = {
        idx
        for idx, field in enumerate(fields)
        if _is_llm_full_table_mergeable_display_field(field)
    }
    preserved_display_field_indexes = {
        idx
        for idx, semantic in _resolve_helper_column_semantics(fields=fields, header=header).items()
        if semantic in {"slot_label", "block_total"}
    }
    authoritative_quantity_requested = authoritative_quantity_rows is not None
    normalized_authoritative_quantity_rows: list[list[str]] = []
    authoritative_quantity_resets: list[dict[str, Any]] = []
    if isinstance(authoritative_quantity_rows, list):
        normalized_authoritative_quantity_rows = _sanitize_revision_rows(
            rows_payload=authoritative_quantity_rows,
            fields=fields,
        )
        if len(normalized_authoritative_quantity_rows) != len(normalized_baseline_rows):
            return [], {"error": "sheet_canonical_mismatch", "detail": detail}
    if authoritative_quantity_requested:
        for row_index in range(len(normalized_baseline_rows)):
            authoritative_row = (
                normalized_authoritative_quantity_rows[row_index]
                if row_index < len(normalized_authoritative_quantity_rows)
                else []
            )
            baseline_row = normalized_baseline_rows[row_index] if row_index < len(normalized_baseline_rows) else [""] * len(fields)
            row_id = row_ids[row_index] if row_index < len(row_ids) else f"sheet-row-{row_index + 1}"
            for col_index in quantity_field_indexes:
                authoritative_value = authoritative_row[col_index] if col_index < len(authoritative_row) else ""
                baseline_value = baseline_row[col_index] if col_index < len(baseline_row) else ""
                merged_rows[row_index][col_index] = authoritative_value
                if baseline_value != authoritative_value:
                    authoritative_quantity_resets.append(
                        {
                            "row_index": row_index,
                            "row_id": row_id,
                            "field": fields[col_index],
                            "old_text": baseline_value,
                            "new_text": authoritative_value,
                        }
                    )

    for row_index, candidate_row in enumerate(normalized_candidate_rows):
        if returned_row_index_set is not None and row_index not in returned_row_index_set:
            continue
        returned_fields_for_row = normalized_returned_field_map.get(row_index)
        baseline_row = normalized_baseline_rows[row_index] if row_index < len(normalized_baseline_rows) else [""] * len(fields)
        row_id = row_ids[row_index] if row_index < len(row_ids) else f"sheet-row-{row_index + 1}"
        for col_index, field in enumerate(fields):
            if returned_fields_for_row is not None and field not in returned_fields_for_row:
                continue
            baseline_value = baseline_row[col_index] if col_index < len(baseline_row) else ""
            candidate_value = candidate_row[col_index] if col_index < len(candidate_row) else ""
            if col_index in quantity_field_indexes:
                if candidate_value and not re.fullmatch(r"\d+", str(candidate_value)):
                    invalid_quantities.append(
                        {
                            "row_index": row_index,
                            "row_id": row_id,
                            "field": field,
                            "old_text": baseline_value,
                            "new_text": candidate_value,
                        }
                    )
                    continue
                merged_rows[row_index][col_index] = candidate_value
                if baseline_value != candidate_value:
                    quantity_changes.append(
                        {
                            "row_index": row_index,
                            "row_id": row_id,
                            "field": field,
                            "old_text": baseline_value,
                            "new_text": candidate_value,
                        }
                    )
                continue
            if col_index in mergeable_display_field_indexes:
                if col_index in preserved_display_field_indexes and baseline_value:
                    if baseline_value != candidate_value:
                        ignored_shell_drift.append(
                            {
                                "row_index": row_index,
                                "row_id": row_id,
                                "field": field,
                                "old_text": baseline_value,
                                "new_text": candidate_value,
                            }
                        )
                    continue
                merged_rows[row_index][col_index] = candidate_value
                if baseline_value != candidate_value:
                    display_changes.append(
                        {
                            "row_index": row_index,
                            "row_id": row_id,
                            "field": field,
                            "old_text": baseline_value,
                            "new_text": candidate_value,
                        }
                    )
                continue
            if baseline_value != candidate_value:
                drift_record = {
                    "row_index": row_index,
                    "row_id": row_id,
                    "field": field,
                    "old_text": baseline_value,
                    "new_text": candidate_value,
                }
                if _is_llm_full_table_ignored_shell_field(field):
                    ignored_shell_drift.append(drift_record)
                    continue
                structural_drift.append(
                    {
                        **drift_record,
                        "field_class": "structural_anchor" if _is_llm_full_table_structural_anchor_field(field) else "non_quantity",
                    }
                )

    if authoritative_quantity_requested:
        quantity_issues = _canonical_quantity_cell_issues(merged_rows, fields)
        if quantity_issues:
            return [], {
                "error": "sheet_ocr_review_required",
                "detail": {**detail, "cell_issues": quantity_issues},
            }
    if invalid_quantities:
        return [], {
            "error": "llm_full_table_invalid_quantity_text",
            "detail": {
                **detail,
                "invalid_quantity_count": len(invalid_quantities),
                "invalid_quantity_cells": invalid_quantities[:20],
            },
        }
    if structural_drift:
        return [], {
            "error": "llm_full_table_structural_drift",
            "detail": {
                **detail,
                "structural_drift_count": len(structural_drift),
                "structural_drift_cells": structural_drift[:20],
                "ignored_shell_drift_count": len(ignored_shell_drift),
                "ignored_shell_drift_cells": ignored_shell_drift[:20],
            },
        }

    return merged_rows, {
        "error": None,
        "detail": {
            **detail,
            "quantity_change_count": len(quantity_changes),
            "quantity_changes": quantity_changes[:40],
            "display_change_count": len(display_changes),
            "display_changes": display_changes[:40],
            "authoritative_quantity_reset_count": len(authoritative_quantity_resets),
            "authoritative_quantity_resets": authoritative_quantity_resets[:40],
            "ignored_shell_drift_count": len(ignored_shell_drift),
            "ignored_shell_drift_cells": ignored_shell_drift[:20],
        },
    }


def _build_reparse_authoritative_quantity_baseline_rows(
    *,
    baseline: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> tuple[list[list[str]], dict[str, int]]:
    if not isinstance(baseline, dict) or not isinstance(template, dict):
        return [], {}
    raw_output = baseline.get("raw_output")
    if not isinstance(raw_output, dict):
        return [], {}
    fields, _header, baseline_rows, _row_ids, _source = _resolve_reparse_current_sheet_baseline_rows(baseline)
    if not fields or not baseline_rows:
        return [], {}
    payload_rows = _extract_sheet_rows_from_payload_uncanonicalized(raw_output, template)
    if not payload_rows:
        return [], {}
    projected_rows, projection_stats = _project_payload_quantities_onto_sheet_row_lists(
        rows=baseline_rows,
        fields=fields,
        payload_rows=payload_rows,
        explicit_quantity_pairs=_resolved_quantity_source_target_pairs(raw_output, fields, template),
        strict_raw_ocr_only=True,
        template=template,
    )
    if projection_stats.get("unmapped"):
        raise _CanonicalOcrProjectionError("sheet_quantity_column_unmapped")
    if not any(int(value or 0) > 0 for value in projection_stats.values()):
        return [], projection_stats
    return projected_rows, projection_stats


def _build_structural_row_key(
    *,
    row: list[str],
    fields: list[str] | None,
) -> tuple[str, str, str] | None:
    date_idx, daypart_idx, menu_idx, _ = _resolve_structural_row_field_indexes(fields)
    if menu_idx is None or menu_idx >= len(row):
        return None
    menu_key = _normalize_sheet_text(row[menu_idx])
    if not menu_key:
        return None
    raw_date = row[date_idx] if date_idx is not None and date_idx < len(row) else ""
    raw_daypart = row[daypart_idx] if daypart_idx is not None and daypart_idx < len(row) else ""
    return (
        _normalize_sheet_date_key(raw_date),
        _normalize_daypart_key(raw_daypart),
        menu_key,
    )


def _build_reparse_block_anchor_hints(
    *,
    structural_fields: list[str] | None,
    structural_rows: list[list[str]],
    first_pass_fields: list[str] | None = None,
    first_pass_rows: list[list[str]] | None = None,
) -> dict[str, Any]:
    normalized_rows = [list(row) for row in structural_rows if isinstance(row, list)]
    if not normalized_rows:
        return {}

    date_idx, daypart_idx, _menu_idx, quantity_indexes = _resolve_structural_row_field_indexes(structural_fields)
    structural_blank_hint_enabled = False
    if quantity_indexes:
        for row in normalized_rows:
            has_structural_quantity = False
            for col_idx in quantity_indexes:
                if col_idx < 0 or col_idx >= len(row):
                    continue
                if _parse_strict_numeric_cell(row[col_idx]) is not None:
                    has_structural_quantity = True
                    break
            if has_structural_quantity:
                structural_blank_hint_enabled = True
                break
    blocks: list[dict[str, Any]] = []
    current_block: dict[str, Any] | None = None
    for row_idx, row in enumerate(normalized_rows):
        raw_date = row[date_idx] if date_idx is not None and date_idx < len(row) else ""
        raw_daypart = row[daypart_idx] if daypart_idx is not None and daypart_idx < len(row) else ""
        block_date = _normalize_sheet_date_key(raw_date) or str(raw_date or "").strip()
        block_daypart = _normalize_daypart_key(raw_daypart) or str(raw_daypart or "").strip()
        block_key = (block_date, block_daypart)
        has_quantity = False
        for col_idx in quantity_indexes:
            if col_idx < 0 or col_idx >= len(row):
                continue
            if _parse_strict_numeric_cell(row[col_idx]) is not None:
                has_quantity = True
                break
        if current_block is None or current_block.get("key") != block_key:
            current_block = {
                "key": block_key,
                "date_mmdd": block_date,
                "daypart": block_daypart,
                "row_start": row_idx,
                "row_end": row_idx,
                "row_count": 1,
            }
            if structural_blank_hint_enabled:
                current_block["blank_quantity_row_indexes"] = ([] if has_quantity else [row_idx])
            blocks.append(current_block)
            continue
        current_block["row_end"] = row_idx
        current_block["row_count"] = int(current_block.get("row_count") or 0) + 1
        if structural_blank_hint_enabled and not has_quantity:
            blank_indexes = current_block.get("blank_quantity_row_indexes")
            if isinstance(blank_indexes, list):
                blank_indexes.append(row_idx)

    unmatched_structural_row_indexes: list[int] = []
    matched_reference_key_count = 0
    reference_key_count = 0
    reference_alignment_weak = False
    normalized_first_rows = [list(row) for row in (first_pass_rows or []) if isinstance(row, list)]
    if normalized_first_rows:
        resolved_first_fields = list(first_pass_fields or structural_fields or [])
        first_keys = [
            key
            for key in (
                _build_structural_row_key(row=row, fields=resolved_first_fields)
                for row in normalized_first_rows
            )
            if key is not None
        ]
        reference_key_count = len(first_keys)
        if first_keys:
            first_idx = 0
            for row_idx, row in enumerate(normalized_rows):
                structure_key = _build_structural_row_key(row=row, fields=structural_fields)
                if structure_key is None:
                    continue
                if first_idx < len(first_keys) and structure_key == first_keys[first_idx]:
                    first_idx += 1
                    matched_reference_key_count += 1
                    continue
                unmatched_structural_row_indexes.append(row_idx)
            match_ratio = (
                float(matched_reference_key_count) / float(reference_key_count)
                if reference_key_count > 0
                else 0.0
            )
            if matched_reference_key_count <= 0 or match_ratio < 0.5:
                reference_alignment_weak = True
                unmatched_structural_row_indexes = []

    structural_blank_anchor_row_indexes: list[int] = []
    if structural_blank_hint_enabled:
        for block in blocks:
            blank_indexes = block.get("blank_quantity_row_indexes")
            if isinstance(blank_indexes, list):
                structural_blank_anchor_row_indexes.extend(
                    int(item)
                    for item in blank_indexes
                    if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
                )
        structural_blank_anchor_row_indexes = sorted(set(structural_blank_anchor_row_indexes))

    compact_blocks: list[dict[str, Any]] = []
    for block in blocks[:48]:
        compact_block = {
            "date_mmdd": block.get("date_mmdd"),
            "daypart": block.get("daypart"),
            "row_start": block.get("row_start"),
            "row_end": block.get("row_end"),
            "row_count": block.get("row_count"),
        }
        blank_indexes = block.get("blank_quantity_row_indexes")
        if isinstance(blank_indexes, list) and blank_indexes:
            compact_block["blank_quantity_row_indexes"] = [int(idx) for idx in blank_indexes[:24]]
        compact_blocks.append(compact_block)
    return {
        "blocks": compact_blocks,
        "unmatched_structural_row_indexes": unmatched_structural_row_indexes[:160],
        "structural_blank_anchor_row_indexes": structural_blank_anchor_row_indexes[:160],
        "reference_alignment_weak": bool(reference_alignment_weak),
        "matched_reference_key_count": int(matched_reference_key_count),
        "reference_key_count": int(reference_key_count),
        "reference_key_match_ratio": (
            round(float(matched_reference_key_count) / float(reference_key_count), 4)
            if reference_key_count > 0
            else None
        ),
    }
