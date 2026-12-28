from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from hashlib import sha256
from dataclasses import asdict, dataclass
from datetime import date
import itertools
import json
from pathlib import Path
from src.services.hakodate_template_input import captured_fax_template
from src.services.hakodate_physical_menu_row_service import resolve_fax_menu_row_indexes
from typing import Any

import cv2
import numpy as np
from openpyxl.utils import get_column_letter
from openpyxl.utils import range_boundaries
from PIL import Image, ImageDraw, ImageFont

from src.services import config_service, hakodate_assignment_service, hakodate_physical_menu_row_service, master_order_form_template_service, sheet_week_service, workbook_pdf_renderer
from src.services.hakodate_fixed_quad_registration_service import (
    build_fixed_quad_template_registration,
    render_pdf_page_to_bgr,
    render_template_pdf_to_canvas,
    rectify_fax_to_template_grid,
    resolve_fixed_quad_px_for_manifest_item,
    resolve_template_axes_from_manifest_or_image,
)


WEEK_SHEET_NAME = "4月26日～4月30日"
TARGET_RULE = "all columns strictly right of menu(献立)"
STEP_REVIEW_BODY_START_ROW = master_order_form_template_service.BODY_START_ROW
STEP_REVIEW_BODY_END_ROW = master_order_form_template_service.BODY_END_ROW
STEP_REVIEW_HEADER_BANDS = len(master_order_form_template_service.TEMPLATE_HEADER_EDGE_ROWS)


@dataclass(frozen=True)
class HakodateStepReviewResult:
    page: int
    facility_code: str
    order_id: str
    fax_pdf: str
    template_pdf: str
    source_template: str
    target_rule: str
    target_worksheet_cols: list[int]
    region_count: int
    logical_target_count: int
    label_counts: dict[str, int]
    axis_evidence: dict[str, Any]
    outputs: dict[str, str]


def _source_template_name(facility_id: str, *, configured_input: dict) -> str:
    facility = configured_input.get("facility") if isinstance(configured_input, dict) else None
    if not isinstance(facility, dict) or facility.get("facility_id") != facility_id:
        raise ValueError("hakodate_captured_config_required")
    template = facility.get("fax_template")
    config_service._validate_authored_facility_config(facility, None)
    return template["template_id"]


def _bgr_to_rgb_image(image: np.ndarray) -> Image.Image:
    return Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)).convert("RGB")


def _write_pdf_from_pages(pages: list[Image.Image], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if pages:
        pages[0].save(path, save_all=True, append_images=pages[1:])


def _make_review_canvas(
    *,
    title: str,
    facility_code: str,
    order_id: str,
    image: Image.Image,
    details: list[str] | None = None,
    target_width: int = 1600,
) -> Image.Image:
    scale = min(1.0, float(target_width) / max(1, image.width))
    if scale < 1.0:
        image = image.resize(
            (int(round(image.width * scale)), int(round(image.height * scale))),
            Image.Resampling.BICUBIC,
        )
    header_h = 110 + 18 * len(details or [])
    canvas = Image.new("RGB", (image.width + 40, image.height + header_h), "white")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    draw.text((20, 14), f"{title}  {facility_code} {order_id}", fill=(0, 0, 0), font=font)
    y = 42
    for detail in details or []:
        draw.text((20, y), detail, fill=(0, 0, 0), font=font)
        y += 18
    canvas.paste(image, (20, header_h - 20))
    return canvas


def _bbox_quad_points(bbox: list[float] | list[int]) -> list[tuple[float, float]]:
    x0, y0, x1, y1 = [float(value) for value in bbox]
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _draw_quad_points(
    image: Image.Image,
    points: list[tuple[float, float]] | list[list[float]],
    *,
    prefix: str,
) -> Image.Image:
    out = image.convert("RGBA")
    layer = Image.new("RGBA", out.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    colors = [(255, 0, 255, 230), (0, 80, 255, 230), (0, 170, 0, 230), (255, 140, 0, 230)]
    labels = ["TL", "TR", "BR", "BL"]
    pts = [(float(point[0]), float(point[1])) for point in points]
    if len(pts) == 4:
        draw.line([*pts, pts[0]], fill=(255, 0, 255, 180), width=4)
    font = ImageFont.load_default()
    for point, label, color in zip(pts, labels, colors):
        x, y = point
        draw.ellipse((x - 12, y - 12, x + 12, y + 12), outline=color, width=4)
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=color)
        draw.text((x + 14, y + 12), f"{prefix}{label}", fill=color, font=font)
    return Image.alpha_composite(out, layer).convert("RGB")


_line_masks = ContextVar("ocr_line_masks", default=None)


@contextmanager
def reuse_line_masks():
    """Limit reuse to the last image in one page's preprocessing pass."""
    token = _line_masks.set({})
    try:
        yield
    finally:
        _line_masks.reset(token)


def _split_line_masks(image_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    cache = _line_masks.get()
    if cache is None:
        return _compute_line_masks(image_bgr)
    key = (image_bgr.shape, image_bgr.dtype, sha256(np.ascontiguousarray(image_bgr)).digest())
    if key not in cache:
        cache.clear()
        cache[key] = _compute_line_masks(image_bgr)
    horizontal, vertical = cache[key]
    return horizontal.copy(), vertical.copy()


def _compute_line_masks(image_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.fastNlMeansDenoising(gray, None, h=7, templateWindowSize=7, searchWindowSize=21)
    _thr, inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    height, width = inv.shape[:2]
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(18, width // 55), 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(18, height // 75)))
    h_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, h_kernel, iterations=1)
    v_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, v_kernel, iterations=1)
    return h_lines, v_lines


def dewarp_rectified_y_to_template_rows(
    rectified: np.ndarray,
    *,
    source_ys: list[float],
    template_ys: list[int | float],
) -> tuple[np.ndarray, dict[str, Any]]:
    if len(source_ys) != len(template_ys) or len(source_ys) < 3:
        return rectified, {
            "applied": False,
            "reason": "row_dewarp_axis_count_mismatch",
            "source_count": len(source_ys),
            "template_count": len(template_ys),
        }
    source = np.array([float(value) for value in source_ys], dtype=np.float32)
    target = np.array([float(value) for value in template_ys], dtype=np.float32)
    if not np.all(np.diff(source) > 0) or not np.all(np.diff(target) > 0):
        return rectified, {"applied": False, "reason": "row_dewarp_axes_not_monotonic"}
    source_heights = np.diff(source)
    target_heights = np.diff(target)
    if float(np.min(source_heights)) <= 4.0 or float(np.min(target_heights)) <= 4.0:
        return rectified, {"applied": False, "reason": "row_dewarp_axis_gap_too_small"}
    offsets = source - target
    max_abs_offset = float(np.max(np.abs(offsets)))
    if max_abs_offset <= 2.0:
        return rectified, {
            "applied": False,
            "reason": "row_dewarp_offsets_within_tolerance",
            "max_abs_offset": round(max_abs_offset, 3),
        }
    source_height_quality = _row_height_outlier_evidence([float(value) for value in source.tolist()])
    if source_height_quality.get("manual_review_required"):
        return rectified, {
            "applied": False,
            "reason": "row_dewarp_source_height_outlier_rejected",
            "source_count": len(source_ys),
            "template_count": len(template_ys),
            "max_abs_offset": round(max_abs_offset, 3),
            "mean_abs_offset": round(float(np.mean(np.abs(offsets))), 3),
            "source_height_quality": source_height_quality,
        }

    height, width = rectified.shape[:2]
    output_y = np.arange(height, dtype=np.float32)
    source_y = np.interp(output_y, target, source).astype(np.float32)
    source_y[: int(max(0, round(float(target[0]))))] = output_y[: int(max(0, round(float(target[0]))))]
    tail_start = int(min(height, max(0, round(float(target[-1])))))
    if tail_start < height:
        source_y[tail_start:] = output_y[tail_start:]
    map_y = np.repeat(source_y[:, None], width, axis=1).astype(np.float32)
    map_x = np.repeat(np.arange(width, dtype=np.float32)[None, :], height, axis=0)
    dewarped = cv2.remap(
        rectified,
        map_x,
        map_y,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return dewarped, {
        "applied": True,
        "method": "vertical_row_axis_dewarp_after_quad_rectification",
        "source_count": len(source_ys),
        "template_count": len(template_ys),
        "max_abs_offset": round(max_abs_offset, 3),
        "mean_abs_offset": round(float(np.mean(np.abs(offsets))), 3),
        "source_height_quality": source_height_quality,
    }


def prepare_rectified_ruling_canvas(rectified, *, table_bbox, row_axis_override=None):
    """Remove observed ruling slant before intersections are grouped by Y.

    Long ink segments provide the displacement field, independently of any
    menu row count. Legacy operator Y coordinates retain their original canvas.
    """
    if isinstance(row_axis_override, dict) and row_axis_override.get("coordinate_space", {}).get("ruling_slant_version") != 1:
        return rectified, {"applied": False, "reason": "legacy_operator_canvas_preserved"}
    height, width = rectified.shape[:2]
    x0, y0, x1, y1 = [int(round(float(v))) for v in table_bbox]
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
    span = x1 - x0
    if span <= 0 or y1 <= y0:
        return rectified, {"applied": False, "reason": "ruling_slant_empty_table"}
    gray = cv2.cvtColor(rectified[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    segments = cv2.HoughLinesP(ink, 1, np.pi / 1800, threshold=max(2, span // 20),
                               minLineLength=max(2, span // 3), maxLineGap=max(18, width // 55))
    center = (x0 + x1 - 1) / 2.0
    observations = []
    for segment in ([] if segments is None else segments.reshape(-1, 4)):
        ax, ay, bx, by = map(float, segment)
        if ax == bx:
            continue
        slope = (by - ay) / (bx - ax)
        # Reuse the bounded-slant safety envelope, not an expected row spacing.
        if abs(slope) > 0.070 or abs(slope * span) > 110:
            continue
        cy = y0 + ay + (center - x0 - ax) * slope
        observations.append((cy, slope, abs(bx - ax)))
    observations.sort()
    bands = []
    for observation in observations:
        if not bands or observation[0] - np.median([v[0] for v in bands[-1]]) > 18:
            bands.append([])
        bands[-1].append(observation)
    if len(bands) < 3:
        return rectified, {"applied": False, "reason": "ruling_slant_insufficient_observed_lines"}
    anchors = []
    for band in bands:
        slopes = sorted(band, key=lambda v: v[1])
        half = sum(v[2] for v in slopes) / 2
        cumulative = 0.0
        for _, slope, length in slopes:
            cumulative += length
            if cumulative >= half:
                break
        anchors.append((float(np.median([v[0] for v in band])), slope))
    ys = np.arange(height, dtype=np.float32)
    slopes = np.interp(ys, [a[0] for a in anchors], [a[1] for a in anchors]).astype(np.float32)
    offsets = np.arange(width, dtype=np.float32) - center
    map_y = ys[:, None] + slopes[:, None] * offsets[None, :]
    if np.any(np.diff(map_y, axis=0) <= 0):
        return rectified, {"applied": False, "reason": "ruling_slant_nonmonotonic_map_rejected"}
    map_x = np.broadcast_to(np.arange(width, dtype=np.float32), (height, width)).copy()
    corrected = cv2.remap(rectified, map_x, map_y, cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
    return corrected, {"applied": True, "method": "observed_ruling_slant_before_axis_detection",
                       "coordinate_version": 1, "observed_line_count": len(anchors),
                       "anchors": [[round(y, 3), round(s, 7)] for y, s in anchors],
                       "max_abs_shift": float(np.max(np.abs(map_y - ys[:, None])))}


def dewarp_rectified_rows_by_bounded_slant(
    rectified: np.ndarray,
    *,
    corrected_xs: list[float],
    template_ys: list[int | float],
) -> tuple[np.ndarray, dict[str, Any]]:
    if len(corrected_xs) < 2 or len(template_ys) < 3:
        return rectified, {
            "applied": False,
            "reason": "row_slant_dewarp_insufficient_axes",
            "x_count": len(corrected_xs),
            "template_y_count": len(template_ys),
        }
    target = np.array([float(value) for value in template_ys], dtype=np.float32)
    if not np.all(np.diff(target) > 0):
        return rectified, {"applied": False, "reason": "row_slant_dewarp_template_not_monotonic"}
    height, width = rectified.shape[:2]
    horizontal_mask, _vertical_mask = _split_line_masks(rectified)
    x0 = max(0, int(round(float(min(corrected_xs)))) + 8)
    x1 = min(width, int(round(float(max(corrected_xs)))) - 8)
    if x1 <= x0 + 80:
        return rectified, {"applied": False, "reason": "row_slant_dewarp_empty_x_span"}
    x_center = (float(x0) + float(x1)) / 2.0
    sample_count = 13
    edges = np.linspace(float(x0), float(x1), sample_count + 1)
    row_slopes: list[float] = []
    row_offsets: list[float] = []
    fitted_rows: list[dict[str, Any]] = []
    for row_index, template_y in enumerate(target.tolist()):
        band_top = max(0, int(round(float(template_y) - 16.0)))
        band_bottom = min(height, int(round(float(template_y) + 16.0)))
        if band_bottom <= band_top:
            row_slopes.append(0.0)
            row_offsets.append(0.0)
            continue
        samples: list[tuple[float, float]] = []
        for left, right in zip(edges[:-1], edges[1:]):
            lx = max(0, int(round(float(left))))
            rx = min(width, int(round(float(right))))
            if rx <= lx:
                continue
            roi = horizontal_mask[band_top:band_bottom, lx:rx]
            projection = roi.sum(axis=1).astype(np.float32) / 255.0
            if float(projection.max(initial=0.0)) < max(4.0, float(rx - lx) * 0.10):
                continue
            yy = int(np.argmax(projection))
            y_value = float(band_top + yy)
            x_value = (float(lx) + float(rx)) / 2.0
            samples.append((x_value, y_value))
        if len(samples) < 5:
            row_slopes.append(0.0)
            row_offsets.append(0.0)
            continue
        xs = np.array([item[0] for item in samples], dtype=np.float64)
        ys = np.array([item[1] for item in samples], dtype=np.float64)
        slope, intercept = np.polyfit(xs, ys, 1)
        residuals = ys - (slope * xs + intercept)
        max_abs_residual = float(np.max(np.abs(residuals))) if residuals.size else 0.0
        y_at_left = float(slope * float(x0) + intercept)
        y_at_right = float(slope * float(x1) + intercept)
        span_delta = y_at_right - y_at_left
        if abs(float(slope)) > 0.070 or abs(span_delta) > 110.0 or max_abs_residual > 10.0:
            row_slopes.append(0.0)
            row_offsets.append(0.0)
            continue
        center_offset = float(slope * x_center + intercept - float(template_y))
        if abs(center_offset) > 65.0:
            row_slopes.append(0.0)
            row_offsets.append(0.0)
            continue
        row_slopes.append(float(slope))
        row_offsets.append(center_offset)
        fitted_rows.append(
            {
                "row_index": row_index,
                "template_y": round(float(template_y), 3),
                "slope": round(float(slope), 6),
                "center_offset": round(float(center_offset), 3),
                "span_delta": round(float(span_delta), 3),
                "sample_count": len(samples),
                "max_abs_residual": round(max_abs_residual, 3),
            }
        )
    nonzero = [abs(value) for value in row_slopes if abs(float(value)) > 0.003]
    if len(nonzero) < max(3, int(round(float(len(target)) * 0.08))):
        return rectified, {
            "applied": False,
            "reason": "row_slant_dewarp_insufficient_reliable_rows",
            "fitted_row_count": len(fitted_rows),
            "nonzero_slope_count": len(nonzero),
        }
    slope_axis = np.array(row_slopes, dtype=np.float32)
    offset_axis = np.array(row_offsets, dtype=np.float32)
    output_y = np.arange(height, dtype=np.float32)
    x_positions = np.arange(width, dtype=np.float32)
    map_y = np.empty((height, width), dtype=np.float32)
    for x_index, x_value in enumerate(x_positions.tolist()):
        slopes_for_y = np.interp(output_y, target, slope_axis).astype(np.float32)
        offsets_for_y = np.interp(output_y, target, offset_axis).astype(np.float32)
        source_y = output_y + offsets_for_y + slopes_for_y * (float(x_value) - x_center)
        head_end = int(max(0, round(float(target[0]) - 32.0)))
        if head_end > 0:
            source_y[:head_end] = output_y[:head_end]
        tail_start = int(min(height, max(0, round(float(target[-1]) + 32.0))))
        if tail_start < height:
            source_y[tail_start:] = output_y[tail_start:]
        map_y[:, x_index] = source_y
    if float(np.max(np.abs(map_y - output_y[:, None]))) > 95.0:
        return rectified, {
            "applied": False,
            "reason": "row_slant_dewarp_shift_limit_exceeded",
            "fitted_rows": fitted_rows[:20],
        }
    map_x = np.repeat(x_positions[None, :], height, axis=0)
    dewarped = cv2.remap(
        rectified,
        map_x,
        map_y,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return dewarped, {
        "applied": True,
        "method": "bounded_horizontal_row_slant_dewarp",
        "fitted_row_count": len(fitted_rows),
        "nonzero_slope_count": len(nonzero),
        "max_abs_slope": round(float(max(nonzero)), 6),
        "max_abs_shift": round(float(np.max(np.abs(map_y - output_y[:, None]))), 3),
        "fitted_rows": fitted_rows[:20],
    }


def dewarp_rectified_rows_by_intersections(
    rectified: np.ndarray,
    *,
    corrected_xs: list[float],
    template_ys: list[int | float],
    max_shift_px: float = 72.0,
) -> tuple[np.ndarray, dict[str, Any]]:
    if len(corrected_xs) < 2 or len(template_ys) < 3:
        return rectified, {
            "applied": False,
            "reason": "row_mesh_dewarp_insufficient_axes",
            "x_count": len(corrected_xs),
            "template_y_count": len(template_ys),
        }
    target = np.array([float(value) for value in template_ys], dtype=np.float32)
    if not np.all(np.diff(target) > 0):
        return rectified, {"applied": False, "reason": "row_mesh_dewarp_template_not_monotonic"}
    x_anchors = np.array(sorted(set(round(float(value), 3) for value in corrected_xs)), dtype=np.float32)
    if x_anchors.size < 2:
        return rectified, {"applied": False, "reason": "row_mesh_dewarp_insufficient_unique_x_anchors"}

    points, detection = _detect_table_intersections_for_row_axis(
        rectified,
        corrected_xs=[float(value) for value in x_anchors.tolist()],
        template_ys=[int(round(float(value))) for value in target.tolist()],
    )
    if not points:
        return rectified, {
            "applied": False,
            "reason": "row_mesh_dewarp_no_intersections",
            **detection,
        }

    source_grid = np.repeat(target[None, :], x_anchors.size, axis=0).astype(np.float32)
    matched_counts: list[int] = []
    max_abs_offset = 0.0
    for anchor_index, x_value in enumerate(x_anchors.tolist()):
        column_points = [
            point
            for point in points
            if abs(float(point.get("x", -9999.0)) - float(x_value)) <= 28.0
        ]
        matched = 0
        for row_index, template_y in enumerate(target.tolist()):
            candidates = [
                float(point.get("y", 0.0))
                for point in column_points
                if abs(float(point.get("y", 0.0)) - float(template_y)) <= 42.0
            ]
            if not candidates:
                continue
            source_y = min(candidates, key=lambda value: abs(float(value) - float(template_y)))
            source_grid[anchor_index, row_index] = float(source_y)
            max_abs_offset = max(max_abs_offset, abs(float(source_y) - float(template_y)))
            matched += 1
        matched_counts.append(matched)

    required_per_anchor = max(3, int(round(float(len(target)) * 0.28)))
    usable_anchor_indexes = [
        index for index, count in enumerate(matched_counts) if int(count) >= required_per_anchor
    ]
    if len(usable_anchor_indexes) < 2:
        return rectified, {
            "applied": False,
            "reason": "row_mesh_dewarp_insufficient_matched_anchors",
            **detection,
            "matched_counts": matched_counts,
            "required_per_anchor": required_per_anchor,
        }
    if max_abs_offset <= 2.0:
        return rectified, {
            "applied": False,
            "reason": "row_mesh_dewarp_offsets_within_tolerance",
            **detection,
            "matched_counts": matched_counts,
            "max_abs_offset": round(max_abs_offset, 3),
        }

    height, width = rectified.shape[:2]
    x_positions = np.arange(width, dtype=np.float32)
    output_y = np.arange(height, dtype=np.float32)
    usable_x = x_anchors[usable_anchor_indexes]
    usable_grid = source_grid[usable_anchor_indexes, :]
    map_y = np.empty((height, width), dtype=np.float32)
    median_target_gap = float(np.median(np.diff(target))) if len(target) >= 2 else 48.0
    head_guard = min(8.0, max(2.0, median_target_gap * 0.20))
    tail_guard = min(48.0, max(8.0, median_target_gap * 0.45))
    for x_index, x_value in enumerate(x_positions.tolist()):
        source_axis = np.array(
            [
                np.interp(float(x_value), usable_x, usable_grid[:, row_index])
                for row_index in range(len(target))
            ],
            dtype=np.float32,
        )
        if not np.all(np.diff(source_axis) > 1.5):
            return rectified, {
                "applied": False,
                "reason": "row_mesh_dewarp_source_axis_not_monotonic",
                **detection,
                "x": round(float(x_value), 3),
            }
        source_y = np.interp(output_y, target, source_axis).astype(np.float32)
        head_end = int(max(0, round(float(target[0]) + head_guard)))
        if head_end > 0:
            source_y[:head_end] = output_y[:head_end]
        tail_start = int(min(height, max(0, round(float(target[-1]) - tail_guard))))
        if tail_start < height:
            source_y[tail_start:] = output_y[tail_start:]
        map_y[:, x_index] = source_y
    max_abs_shift = float(np.max(np.abs(map_y - output_y[:, None])))
    if max_abs_shift > float(max_shift_px):
        return rectified, {
            "applied": False,
            "reason": "row_mesh_dewarp_shift_limit_exceeded",
            **detection,
            "matched_counts": matched_counts,
            "required_per_anchor": required_per_anchor,
            "max_abs_offset": round(max_abs_offset, 3),
            "max_abs_shift": round(max_abs_shift, 3),
            "max_shift_px": round(float(max_shift_px), 3),
        }
    map_x = np.repeat(x_positions[None, :], height, axis=0)
    dewarped = cv2.remap(
        rectified,
        map_x,
        map_y,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return dewarped, {
        "applied": True,
        "method": "intersection_row_mesh_dewarp",
        **detection,
        "x_anchor_count": int(x_anchors.size),
        "usable_anchor_count": len(usable_anchor_indexes),
        "matched_counts": matched_counts,
        "required_per_anchor": required_per_anchor,
        "max_abs_offset": round(max_abs_offset, 3),
        "max_abs_shift": round(max_abs_shift, 3),
    }


def snap_regions_x_to_local_fax_rulings(
    rectified: np.ndarray,
    regions: list[dict[str, Any]],
    *,
    snap_y: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    target_regions = [
        region
        for region in regions
        if isinstance(region.get("bbox"), list) and len(region["bbox"]) == 4
    ]
    if not target_regions:
        return regions, {"applied": False, "reason": "no_target_regions"}
    original_boundaries = sorted(
        {int(round(float(region["bbox"][0]))) for region in target_regions}
        | {int(round(float(region["bbox"][2]))) for region in target_regions}
    )
    if len(original_boundaries) < 2:
        return regions, {"applied": False, "reason": "insufficient_boundaries"}
    raw_row_boundaries = sorted(
        {int(round(float(region["bbox"][1]))) for region in target_regions}
        | {int(round(float(region["bbox"][3]))) for region in target_regions}
    )
    if len(raw_row_boundaries) < 2:
        return regions, {"applied": False, "reason": "insufficient_row_boundaries"}

    def clustered_boundary_keys(values: list[int], *, max_gap: int) -> tuple[list[int], dict[int, int], list[dict[str, Any]]]:
        clusters: list[list[int]] = []
        for value in sorted({int(item) for item in values}):
            if clusters and int(value) - int(clusters[-1][-1]) <= max_gap:
                clusters[-1].append(int(value))
            else:
                clusters.append([int(value)])
        keys: list[int] = []
        raw_to_key: dict[int, int] = {}
        debug: list[dict[str, Any]] = []
        for cluster in clusters:
            key = int(round(float(np.median(np.array(cluster, dtype=np.float32)))))
            keys.append(key)
            for raw_value in cluster:
                raw_to_key[int(raw_value)] = key
            if len(cluster) > 1:
                debug.append(
                    {
                        "key": key,
                        "raw_min": int(cluster[0]),
                        "raw_max": int(cluster[-1]),
                        "raw_count": len(cluster),
                    }
                )
        return keys, raw_to_key, debug

    row_boundaries, raw_row_boundary_to_key, row_boundary_cluster_debug = clustered_boundary_keys(
        raw_row_boundaries,
        max_gap=8,
    )
    if len(row_boundaries) < 2:
        return regions, {"applied": False, "reason": "insufficient_clustered_row_boundaries"}

    gray = cv2.cvtColor(rectified, cv2.COLOR_BGR2GRAY) if rectified.ndim == 3 else rectified
    if rectified.ndim == 3:
        blue, green, red = cv2.split(rectified)
        dark_mask = ((gray < 95) & (green < 130) & (red < 130) & (blue < 130)).astype(np.uint8)
    else:
        dark_mask = (gray < 95).astype(np.uint8)
    height, width = dark_mask.shape[:2]
    line_source = rectified if rectified.ndim == 3 else cv2.cvtColor(rectified, cv2.COLOR_GRAY2BGR)
    horizontal_mask, vertical_mask = _split_line_masks(line_source)

    def projection_centers(projection: np.ndarray, *, threshold: float, min_len: int) -> list[float]:
        if projection.size == 0:
            return []
        centers: list[float] = []
        in_segment = False
        start = 0
        for index, value in enumerate(projection):
            if value >= threshold and not in_segment:
                start = index
                in_segment = True
            elif (value < threshold or index == len(projection) - 1) and in_segment:
                end = index if value < threshold else index + 1
                if end - start >= min_len:
                    values = projection[start:end]
                    if values.size and float(values.sum()) > 0.0:
                        positions = np.arange(start, end, dtype=np.float32)
                        centers.append(float(np.average(positions, weights=values)))
                in_segment = False
        return centers

    def nearest(value: float, candidates: list[float], *, max_distance: float) -> float | None:
        if not candidates:
            return None
        best = min(candidates, key=lambda candidate: abs(float(candidate) - value))
        return float(best) if abs(float(best) - value) <= max_distance else None

    @lru_cache(maxsize=128)
    def detected_y_edges_for_x_span(x0: float, x1: float) -> list[float]:
        span_width = max(1.0, float(x1) - float(x0))
        inset = min(6.0, span_width * 0.22)
        span_left = max(0, int(round(float(x0) + inset)))
        span_right = min(width, int(round(float(x1) - inset)))
        if span_right <= span_left:
            return []
        detected: list[float] = []
        line_projection = horizontal_mask[:, span_left:span_right].sum(axis=1).astype(np.float32) / 255.0
        if float(line_projection.max(initial=0.0)) > 0.0:
            line_smooth = np.convolve(line_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
            line_threshold = max(3.0, float(line_smooth.max(initial=0.0)) * 0.34)
            detected.extend(projection_centers(line_smooth, threshold=line_threshold, min_len=2))
        dark_projection = dark_mask[:, span_left:span_right].sum(axis=1).astype(np.float32)
        if float(dark_projection.max(initial=0.0)) > 0.0:
            dark_smooth = np.convolve(dark_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
            dark_threshold = max(4.0, float(dark_smooth.max(initial=0.0)) * 0.44)
            detected.extend(projection_centers(dark_smooth, threshold=dark_threshold, min_len=2))
        if not detected:
            return []
        merged: list[float] = []
        for value in sorted(float(item) for item in detected):
            if merged and abs(float(value) - float(merged[-1])) <= 2.0:
                merged[-1] = (float(merged[-1]) + float(value)) / 2.0
            else:
                merged.append(float(value))
        return merged

    @lru_cache(maxsize=128)
    def detected_x_edges_for_y_span(y0: float, y1: float) -> list[float]:
        span_height = max(1.0, float(y1) - float(y0))
        inset = min(5.0, span_height * 0.18)
        span_top = max(0, int(round(float(y0) + inset)))
        span_bottom = min(height, int(round(float(y1) - inset)))
        if span_bottom <= span_top:
            return []
        detected: list[float] = []
        line_projection = vertical_mask[span_top:span_bottom, :].sum(axis=0).astype(np.float32) / 255.0
        if float(line_projection.max(initial=0.0)) > 0.0:
            line_smooth = np.convolve(line_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
            line_threshold = max(3.0, float(line_smooth.max(initial=0.0)) * 0.34)
            detected.extend(projection_centers(line_smooth, threshold=line_threshold, min_len=2))
        dark_projection = dark_mask[span_top:span_bottom, :].sum(axis=0).astype(np.float32)
        if float(dark_projection.max(initial=0.0)) > 0.0:
            dark_smooth = np.convolve(dark_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
            dark_threshold = max(4.0, float(dark_smooth.max(initial=0.0)) * 0.44)
            detected.extend(projection_centers(dark_smooth, threshold=dark_threshold, min_len=2))
        if not detected:
            return []
        merged: list[float] = []
        for value in sorted(float(item) for item in detected):
            if merged and abs(float(value) - float(merged[-1])) <= 2.0:
                merged[-1] = (float(merged[-1]) + float(value)) / 2.0
            else:
                merged.append(float(value))
        return merged

    def local_y_edge(
        value: float,
        candidates: list[float],
        *,
        expected_fallback: float | None,
    ) -> tuple[float | None, bool]:
        snapped = nearest(float(value), candidates, max_distance=70.0) if snap_y else None
        if snapped is not None:
            return float(snapped), True
        if expected_fallback is not None:
            return float(expected_fallback), False
        return None, False

    def side_y_edges_for_cell(
        x0: float,
        x1: float,
        *,
        top_key: float,
        bottom_key: float,
        snapped_top: float,
        snapped_bottom: float,
    ) -> tuple[list[list[float]], bool]:
        cell_width = max(1.0, float(x1) - float(x0))
        probe_width = max(8.0, min(48.0, cell_width * 0.32))
        left_edges = detected_y_edges_for_x_span(float(x0), min(float(x1), float(x0) + probe_width)) if snap_y else []
        right_edges = detected_y_edges_for_x_span(max(float(x0), float(x1) - probe_width), float(x1)) if snap_y else []
        top_left, top_left_detected = local_y_edge(float(top_key), left_edges, expected_fallback=snapped_top)
        bottom_left, bottom_left_detected = local_y_edge(float(bottom_key), left_edges, expected_fallback=snapped_bottom)
        top_right, top_right_detected = local_y_edge(float(top_key), right_edges, expected_fallback=snapped_top)
        bottom_right, bottom_right_detected = local_y_edge(float(bottom_key), right_edges, expected_fallback=snapped_bottom)
        if None in (top_left, bottom_left, top_right, bottom_right):
            return [], False
        expected_height = max(1.0, float(bottom_key) - float(top_key))
        left_height = float(bottom_left) - float(top_left)
        right_height = float(bottom_right) - float(top_right)
        height_ok = (
            expected_height * 0.50 <= left_height <= expected_height * 1.85
            and expected_height * 0.50 <= right_height <= expected_height * 1.85
            and left_height > 8.0
            and right_height > 8.0
        )
        detected_side_count = sum(
            (
                bool(top_left_detected or bottom_left_detected),
                bool(top_right_detected or bottom_right_detected),
            )
        )
        max_side_delta = max(5.0, expected_height * 0.35)
        side_delta_ok = (
            abs(float(top_right) - float(top_left)) <= max_side_delta
            and abs(float(bottom_right) - float(bottom_left)) <= max_side_delta
        )
        polygon = [
            [float(x0), float(top_left)],
            [float(x1), float(top_right)],
            [float(x1), float(bottom_right)],
            [float(x0), float(bottom_left)],
        ]
        return polygon, bool(height_ok and side_delta_ok and detected_side_count == 2)

    def median_row_height_for_boundary(boundary: float) -> float:
        rounded_boundary = int(round(float(boundary)))
        index = row_boundaries.index(rounded_boundary) if rounded_boundary in row_boundaries else -1
        neighbor_heights: list[float] = []
        if index > 0:
            neighbor_heights.append(float(row_boundaries[index]) - float(row_boundaries[index - 1]))
        if 0 <= index < len(row_boundaries) - 1:
            neighbor_heights.append(float(row_boundaries[index + 1]) - float(row_boundaries[index]))
        if neighbor_heights:
            return max(1.0, float(np.median(np.array(neighbor_heights, dtype=np.float32))))
        all_heights = [float(b) - float(a) for a, b in zip(row_boundaries[:-1], row_boundaries[1:]) if float(b) > float(a)]
        return max(1.0, float(np.median(np.array(all_heights, dtype=np.float32)))) if all_heights else 24.0

    def ordered_row_boundary_snaps_for_interval(candidates: list[float]) -> tuple[dict[int, float], dict[str, Any]]:
        candidate_values = sorted(float(value) for value in candidates)
        template_values = [float(value) for value in row_boundaries]
        n = len(template_values)
        m = len(candidate_values)
        if n < 2 or m < 2:
            return {}, {"used": False, "reason": "insufficient_interval_row_candidates", "candidate_count": m}
        best_by_template: dict[int, tuple[int, float, float]] = {}
        for candidate_index, candidate in enumerate(candidate_values):
            template_index = min(range(n), key=lambda index: abs(template_values[index] - float(candidate)))
            distance = abs(template_values[template_index] - float(candidate))
            max_distance = max(18.0, min(45.0, median_row_height_for_boundary(template_values[template_index]) * 1.25))
            if distance > max_distance:
                continue
            current = best_by_template.get(template_index)
            if current is None or distance < float(current[2]):
                best_by_template[template_index] = (candidate_index, float(candidate), distance)
        matched_pairs = [
            (template_index, int(candidate_index))
            for template_index, (candidate_index, _candidate, _distance) in sorted(best_by_template.items())
        ]
        min_matches = max(2, min(8, int(np.ceil(float(min(m, n)) * 0.50))))
        if len(matched_pairs) < min_matches:
            return {}, {
                "used": False,
                "reason": "too_few_ordered_interval_row_matches",
                "match_count": len(matched_pairs),
                "required_match_count": min_matches,
                "candidate_count": m,
            }
        matched_template_indexes = [template_index for template_index, _candidate_index in matched_pairs]
        matched_candidate_values = [candidate_values[candidate_index] for _template_index, candidate_index in matched_pairs]
        if not np.all(np.diff(np.array(matched_template_indexes, dtype=np.int32)) > 0):
            return {}, {
                "used": False,
                "reason": "ordered_interval_template_match_not_unique",
                "match_count": len(matched_pairs),
            }
        corrected = np.interp(
            np.array(template_values, dtype=np.float64),
            np.array([template_values[index] for index in matched_template_indexes], dtype=np.float64),
            np.array(matched_candidate_values, dtype=np.float64),
        ).tolist()
        if not np.all(np.diff(np.array(corrected, dtype=np.float64)) > 1.5):
            return {}, {
                "used": False,
                "reason": "ordered_interval_row_match_not_monotonic",
                "match_count": len(matched_pairs),
            }
        return {
            int(row_boundary): float(snapped)
            for row_boundary, snapped in zip(row_boundaries, corrected, strict=False)
        }, {
            "used": True,
            "method": "unique_nearest_interval_row_boundary_match",
            "match_count": len(matched_pairs),
            "candidate_count": m,
            "mean_abs_distance": round(
                float(np.mean([abs(template_values[t] - candidate_values[c]) for t, c in matched_pairs])),
                3,
            ),
        }

    def build_row_boundary_curves() -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
        curves: dict[int, dict[str, Any]] = {}
        debug: list[dict[str, Any]] = []
        table_top = max(0, int(round(float(min(row_boundaries)) - 48.0)))
        table_bottom = min(height, int(round(float(max(row_boundaries)) + 48.0)))
        vertical_projection = vertical_mask[table_top:table_bottom, :].sum(axis=0).astype(np.float32) / 255.0
        vertical_smooth = np.convolve(vertical_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
        vertical_threshold = max(18.0, float(vertical_smooth.max(initial=0.0)) * 0.34)
        vertical_centers = projection_centers(vertical_smooth, threshold=vertical_threshold, min_len=2)
        first_target_x = float(min(original_boundaries))
        left_table_candidates = [
            int(round(float(value)))
            for value in vertical_centers
            if 4.0 <= float(value) < first_target_x - 24.0
        ]
        curve_boundaries = sorted(
            {
                *original_boundaries,
                *left_table_candidates,
            }
        )
        intervals = list(zip(curve_boundaries[:-1], curve_boundaries[1:]))
        if len(intervals) < 2:
            return curves, debug
        interval_snaps: list[tuple[float, dict[int, float], dict[str, Any]]] = []
        for left, right in intervals:
            if float(right) <= float(left) + 8.0:
                continue
            candidates = detected_y_edges_for_x_span(float(left), float(right)) if snap_y else []
            ordered_snaps, ordered_debug = ordered_row_boundary_snaps_for_interval(candidates)
            if ordered_snaps:
                interval_snaps.append(((float(left) + float(right)) / 2.0, ordered_snaps, ordered_debug))
        for row_boundary in row_boundaries:
            samples: list[tuple[float, float]] = []
            ordered_interval_count = 0
            for mid_x, ordered_snaps, _ordered_debug in interval_snaps:
                snapped = ordered_snaps.get(int(row_boundary))
                if snapped is None:
                    continue
                ordered_interval_count += 1
                samples.append((float(mid_x), float(snapped)))
            required_curve_samples = max(2, min(7, len(intervals) // 2))
            if len(samples) < required_curve_samples:
                debug.append(
                    {
                        "row_y": int(row_boundary),
                        "used": False,
                        "sample_count": len(samples),
                        "required_sample_count": required_curve_samples,
                        "reason": "insufficient_curve_samples",
                        "curve_boundary_count": len(curve_boundaries),
                        "left_curve_boundary_count": len(left_table_candidates),
                        "ordered_interval_count": ordered_interval_count,
                    }
                )
                continue
            x_values = np.array([item[0] for item in samples], dtype=np.float64)
            y_values = np.array([item[1] for item in samples], dtype=np.float64)
            deltas = y_values - float(row_boundary)
            median_delta = float(np.median(deltas))
            tolerance = max(9.0, median_row_height_for_boundary(float(row_boundary)) * 0.62)
            keep = np.abs(deltas - median_delta) <= tolerance
            if int(np.sum(keep)) >= 3 and int(np.sum(keep)) < len(samples):
                x_values = x_values[keep]
                y_values = y_values[keep]
            order = np.argsort(x_values)
            x_values = x_values[order]
            y_values = y_values[order]
            # Collapse duplicate probe centers without letting a single noisy
            # interval create a discontinuity in the row boundary.
            collapsed_x: list[float] = []
            collapsed_y: list[float] = []
            for x_value, y_value in zip(x_values.tolist(), y_values.tolist()):
                if collapsed_x and abs(float(x_value) - float(collapsed_x[-1])) <= 1.0:
                    collapsed_y[-1] = (float(collapsed_y[-1]) + float(y_value)) / 2.0
                else:
                    collapsed_x.append(float(x_value))
                    collapsed_y.append(float(y_value))
            if len(collapsed_x) < required_curve_samples:
                debug.append(
                    {
                        "row_y": int(row_boundary),
                        "used": False,
                        "sample_count": len(samples),
                        "required_sample_count": required_curve_samples,
                        "reason": "insufficient_unique_curve_samples",
                        "curve_boundary_count": len(curve_boundaries),
                        "left_curve_boundary_count": len(left_table_candidates),
                        "ordered_interval_count": ordered_interval_count,
                    }
                )
                continue
            smooth_x = collapsed_x
            smooth_y = collapsed_y
            smooth_method = "piecewise_linear"
            smooth_max_residual: float | None = None
            if len(collapsed_x) >= 3:
                fit_x = np.array(collapsed_x, dtype=np.float64)
                fit_y = np.array(collapsed_y, dtype=np.float64)
                for _fit_iteration in range(3):
                    slope, intercept = np.polyfit(fit_x, fit_y, deg=1).tolist()
                    fitted = fit_x * float(slope) + float(intercept)
                    residuals = fit_y - fitted
                    residual_limit = max(5.0, median_row_height_for_boundary(float(row_boundary)) * 0.35)
                    keep_fit = np.abs(residuals - float(np.median(residuals))) <= residual_limit
                    if int(np.sum(keep_fit)) < 3 or int(np.sum(keep_fit)) == len(fit_x):
                        break
                    fit_x = fit_x[keep_fit]
                    fit_y = fit_y[keep_fit]
                if len(fit_x) >= 3:
                    slope, intercept = np.polyfit(fit_x, fit_y, deg=1).tolist()
                    smooth_y = (np.array(collapsed_x, dtype=np.float64) * float(slope) + float(intercept)).tolist()
                    smooth_method = "robust_linear_row_curve"
                    smooth_max_residual = float(
                        np.max(np.abs(np.array(collapsed_y, dtype=np.float64) - np.array(smooth_y, dtype=np.float64)))
                    )
            curves[int(row_boundary)] = {
                "xs": smooth_x,
                "ys": smooth_y,
                "median_delta": float(np.median(np.array(smooth_y, dtype=np.float64) - float(row_boundary))),
                "raw_xs": collapsed_x,
                "raw_ys": collapsed_y,
                "smooth_method": smooth_method,
            }
            span_delta = float(np.interp(float(original_boundaries[-1]), collapsed_x, collapsed_y)) - float(
                np.interp(float(original_boundaries[0]), collapsed_x, collapsed_y)
            )
            smooth_span_delta = float(np.interp(float(original_boundaries[-1]), smooth_x, smooth_y)) - float(
                np.interp(float(original_boundaries[0]), smooth_x, smooth_y)
            )
            debug.append(
                {
                    "row_y": int(row_boundary),
                    "used": True,
                    "sample_count": len(samples),
                    "kept_sample_count": len(collapsed_x),
                    "median_delta": round(median_delta, 3),
                    "span_delta": round(span_delta, 3),
                    "smooth_method": smooth_method,
                    "smooth_span_delta": round(smooth_span_delta, 3),
                    "smooth_max_residual": None if smooth_max_residual is None else round(float(smooth_max_residual), 3),
                    "curve_boundary_count": len(curve_boundaries),
                    "left_curve_boundary_count": len(left_table_candidates),
                    "ordered_interval_count": ordered_interval_count,
                }
            )
        return curves, debug

    def build_column_boundary_curves() -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
        curves: dict[int, dict[str, Any]] = {}
        debug: list[dict[str, Any]] = []
        row_intervals = [
            (float(top), float(bottom))
            for top, bottom in zip(row_boundaries[:-1], row_boundaries[1:])
            if float(bottom) > float(top) + 8.0
        ]
        if len(row_intervals) < 3:
            return curves, debug
        interval_edges: list[tuple[float, list[float]]] = []
        for top, bottom in row_intervals:
            candidates = detected_x_edges_for_y_span(top, bottom) if snap_y else []
            if candidates:
                interval_edges.append(((top + bottom) / 2.0, candidates))
        for x_boundary in original_boundaries:
            samples: list[tuple[float, float]] = []
            for mid_y, candidates in interval_edges:
                snapped = nearest(float(x_boundary), candidates, max_distance=30.0) if snap_y else None
                if snapped is None:
                    continue
                samples.append((mid_y, float(snapped)))
            required_samples = max(3, min(16, len(row_intervals) // 4))
            if len(samples) < required_samples:
                debug.append(
                    {
                        "x": int(x_boundary),
                        "used": False,
                        "sample_count": len(samples),
                        "reason": "insufficient_column_curve_samples",
                    }
                )
                continue
            y_values = np.array([item[0] for item in samples], dtype=np.float64)
            x_values = np.array([item[1] for item in samples], dtype=np.float64)
            deltas = x_values - float(x_boundary)
            median_delta = float(np.median(deltas))
            keep = np.abs(deltas - median_delta) <= 18.0
            if int(np.sum(keep)) >= required_samples and int(np.sum(keep)) < len(samples):
                y_values = y_values[keep]
                x_values = x_values[keep]
            order = np.argsort(y_values)
            y_values = y_values[order]
            x_values = x_values[order]
            collapsed_y: list[float] = []
            collapsed_x: list[float] = []
            for y_value, x_value in zip(y_values.tolist(), x_values.tolist()):
                if collapsed_y and abs(float(y_value) - float(collapsed_y[-1])) <= 1.0:
                    collapsed_x[-1] = (float(collapsed_x[-1]) + float(x_value)) / 2.0
                else:
                    collapsed_y.append(float(y_value))
                    collapsed_x.append(float(x_value))
            if len(collapsed_y) < required_samples:
                debug.append(
                    {
                        "x": int(x_boundary),
                        "used": False,
                        "sample_count": len(samples),
                        "reason": "insufficient_unique_column_curve_samples",
                    }
                )
                continue
            curves[int(x_boundary)] = {
                "ys": collapsed_y,
                "xs": collapsed_x,
                "median_delta": median_delta,
            }
            span_delta = float(np.interp(float(row_boundaries[-1]), collapsed_y, collapsed_x)) - float(
                np.interp(float(row_boundaries[0]), collapsed_y, collapsed_x)
            )
            debug.append(
                {
                    "x": int(x_boundary),
                    "used": True,
                    "sample_count": len(samples),
                    "kept_sample_count": len(collapsed_y),
                    "median_delta": round(median_delta, 3),
                    "span_delta": round(span_delta, 3),
                }
            )
        return curves, debug

    def interpolate_with_linear_edge_extrapolation(axis: list[float], values: list[float], probe: float) -> float | None:
        if len(axis) < 2 or len(axis) != len(values):
            return None
        x_axis = [float(item) for item in axis]
        y_values = [float(item) for item in values]
        if float(probe) < x_axis[0]:
            dx = x_axis[1] - x_axis[0]
            if abs(dx) <= 1e-6:
                return y_values[0]
            return y_values[0] + (float(probe) - x_axis[0]) * ((y_values[1] - y_values[0]) / dx)
        if float(probe) > x_axis[-1]:
            dx = x_axis[-1] - x_axis[-2]
            if abs(dx) <= 1e-6:
                return y_values[-1]
            return y_values[-1] + (float(probe) - x_axis[-1]) * ((y_values[-1] - y_values[-2]) / dx)
        return float(np.interp(float(probe), x_axis, y_values))

    def curve_y(curves: dict[int, dict[str, Any]], boundary: int, x_value: float) -> float | None:
        curve = curves.get(int(boundary))
        if not curve:
            return None
        xs = curve.get("xs")
        ys = curve.get("ys")
        if not isinstance(xs, list) or not isinstance(ys, list) or len(xs) < 2 or len(xs) != len(ys):
            return None
        return interpolate_with_linear_edge_extrapolation(xs, ys, float(x_value))

    def validate_row_curve_pair(
        curves: dict[int, dict[str, Any]],
        top_key: int,
        bottom_key: int,
        sample_xs: list[float],
    ) -> tuple[bool, list[float]]:
        expected_height = max(1.0, float(bottom_key) - float(top_key))
        heights: list[float] = []
        for x_value in sample_xs:
            top_y = curve_y(curves, int(top_key), float(x_value))
            bottom_y = curve_y(curves, int(bottom_key), float(x_value))
            if top_y is None or bottom_y is None:
                return False, heights
            heights.append(float(bottom_y) - float(top_y))
        if not heights:
            return False, heights
        min_height = min(heights)
        max_height = max(heights)
        valid = (
            min_height > 8.0
            and min_height >= expected_height * 0.50
            and max_height <= expected_height * 1.85
        )
        return bool(valid), heights

    def interpolated_row_curve(
        curves: dict[int, dict[str, Any]],
        *,
        target_key: int,
        upper_key: int,
        lower_key: int,
        sample_xs: list[float],
    ) -> dict[str, Any] | None:
        if int(lower_key) <= int(upper_key):
            return None
        ratio = (float(target_key) - float(upper_key)) / (float(lower_key) - float(upper_key))
        ys: list[float] = []
        for x_value in sample_xs:
            upper_y = curve_y(curves, int(upper_key), float(x_value))
            lower_y = curve_y(curves, int(lower_key), float(x_value))
            if upper_y is None or lower_y is None:
                return None
            ys.append(float(upper_y) + (float(lower_y) - float(upper_y)) * ratio)
        if not np.all(np.diff(np.array(ys, dtype=np.float64)) < max(120.0, float(height))):
            return None
        return {
            "xs": [float(value) for value in sample_xs],
            "ys": ys,
            "median_delta": float(np.median(np.array(ys, dtype=np.float64) - float(target_key))),
            "repaired_from_neighbors": [int(upper_key), int(lower_key)],
        }

    def repair_row_boundary_curves(
        curves: dict[int, dict[str, Any]],
        debug: list[dict[str, Any]],
    ) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        if len(curves) < 3:
            return curves, debug, []
        sample_xs = np.linspace(float(original_boundaries[0]), float(original_boundaries[-1]), 9).tolist()
        repaired = dict(curves)
        repair_debug: list[dict[str, Any]] = []
        for _iteration in range(8):
            invalid_pairs: list[dict[str, Any]] = []
            for top_key, bottom_key in zip(row_boundaries[:-1], row_boundaries[1:]):
                if int(top_key) not in repaired or int(bottom_key) not in repaired:
                    continue
                pair_ok, heights = validate_row_curve_pair(repaired, int(top_key), int(bottom_key), sample_xs)
                if pair_ok:
                    continue
                expected_height = max(1.0, float(bottom_key) - float(top_key))
                invalid_pairs.append(
                    {
                        "top_key": int(top_key),
                        "bottom_key": int(bottom_key),
                        "expected_height": round(expected_height, 3),
                        "min_height": round(float(min(heights)), 3) if heights else None,
                        "max_height": round(float(max(heights)), 3) if heights else None,
                    }
                )
            if not invalid_pairs:
                break
            boundary_scores: dict[int, int] = {}
            for item in invalid_pairs:
                boundary_scores[int(item["top_key"])] = boundary_scores.get(int(item["top_key"]), 0) + 1
                boundary_scores[int(item["bottom_key"])] = boundary_scores.get(int(item["bottom_key"]), 0) + 1
            candidate_keys = [
                int(key)
                for key, _score in sorted(boundary_scores.items(), key=lambda item: (-item[1], item[0]))
                if int(key) not in {int(row_boundaries[0]), int(row_boundaries[-1])}
            ]
            repaired_this_iteration = False
            for candidate_key in candidate_keys:
                valid_keys = sorted(key for key in repaired if int(key) != int(candidate_key))
                upper_keys = [key for key in valid_keys if int(key) < int(candidate_key)]
                lower_keys = [key for key in valid_keys if int(key) > int(candidate_key)]
                if not upper_keys or not lower_keys:
                    continue
                upper_key = int(upper_keys[-1])
                lower_key = int(lower_keys[0])
                replacement = interpolated_row_curve(
                    repaired,
                    target_key=int(candidate_key),
                    upper_key=upper_key,
                    lower_key=lower_key,
                    sample_xs=sample_xs,
                )
                if replacement is None:
                    continue
                original_curve = repaired.get(int(candidate_key), {})
                repaired[int(candidate_key)] = replacement
                repair_debug.append(
                    {
                        "row_y": int(candidate_key),
                        "repaired": True,
                        "reason": "adjacent_row_curve_height_inconsistent",
                        "upper_key": upper_key,
                        "lower_key": lower_key,
                        "original_median_delta": round(float(original_curve.get("median_delta", 0.0)), 3),
                        "replacement_median_delta": round(float(replacement["median_delta"]), 3),
                        "invalid_pair_count": len(invalid_pairs),
                    }
                )
                repaired_this_iteration = True
                break
            if not repaired_this_iteration:
                repair_debug.append(
                    {
                        "repaired": False,
                        "reason": "unable_to_repair_adjacent_row_curve_height_inconsistent",
                        "invalid_pairs": invalid_pairs[:8],
                    }
                )
                break
        if repair_debug:
            repaired_by_key = {int(item["row_y"]): item for item in repair_debug if item.get("repaired") and "row_y" in item}
            updated_debug: list[dict[str, Any]] = []
            for item in debug:
                row_y = item.get("row_y")
                if isinstance(row_y, int) and row_y in repaired_by_key:
                    updated = dict(item)
                    updated["repaired"] = True
                    updated["repair_reason"] = str(repaired_by_key[row_y].get("reason"))
                    updated["repair_upper_key"] = repaired_by_key[row_y].get("upper_key")
                    updated["repair_lower_key"] = repaired_by_key[row_y].get("lower_key")
                    updated_debug.append(updated)
                else:
                    updated_debug.append(item)
            debug = updated_debug
        return repaired, debug, repair_debug

    def curve_x(curves: dict[int, dict[str, Any]], boundary: int, y_value: float) -> float | None:
        curve = curves.get(int(boundary))
        if not curve:
            return None
        ys = curve.get("ys")
        xs = curve.get("xs")
        if not isinstance(ys, list) or not isinstance(xs, list) or len(ys) < 2 or len(ys) != len(xs):
            return None
        return interpolate_with_linear_edge_extrapolation(ys, xs, float(y_value))

    def row_curve_display_polygon_for_cell(
        curves: dict[int, dict[str, Any]],
        x0: float,
        x1: float,
        *,
        top_key: int,
        bottom_key: int,
    ) -> list[list[float]]:
        sample_count = 7
        xs = np.linspace(float(x0), float(x1), sample_count).tolist()
        top_points: list[list[float]] = []
        bottom_points: list[list[float]] = []
        for x_value in xs:
            top_y = curve_y(curves, top_key, float(x_value))
            bottom_y = curve_y(curves, bottom_key, float(x_value))
            if top_y is None or bottom_y is None:
                return []
            top_points.append([float(x_value), float(top_y)])
            bottom_points.append([float(x_value), float(bottom_y)])
        return [*top_points, *reversed(bottom_points)]

    def row_curve_polygon_for_cell(
        curves: dict[int, dict[str, Any]],
        column_curves: dict[int, dict[str, Any]],
        x0: float,
        x1: float,
        *,
        left_key: int,
        right_key: int,
        top_key: int,
        bottom_key: int,
    ) -> tuple[list[list[float]], list[list[float]], bool, bool, str | None]:
        top_left = curve_y(curves, top_key, float(x0))
        top_right = curve_y(curves, top_key, float(x1))
        bottom_left = curve_y(curves, bottom_key, float(x0))
        bottom_right = curve_y(curves, bottom_key, float(x1))
        if None in (top_left, top_right, bottom_left, bottom_right):
            return [], [], False, False, "missing_row_curve_endpoint"
        expected_height = max(1.0, float(bottom_key) - float(top_key))
        left_height = float(bottom_left) - float(top_left)
        right_height = float(bottom_right) - float(top_right)
        if not (
            expected_height * 0.50 <= left_height <= expected_height * 1.85
            and expected_height * 0.50 <= right_height <= expected_height * 1.85
            and left_height > 8.0
            and right_height > 8.0
        ):
            if len(row_curve_reject_samples) < 40:
                row_curve_reject_samples.append(
                    {
                        "reason": "row_curve_height_out_of_range",
                        "left_key": int(left_key),
                        "right_key": int(right_key),
                        "top_key": int(top_key),
                        "bottom_key": int(bottom_key),
                        "x0": round(float(x0), 3),
                        "x1": round(float(x1), 3),
                        "top_left": round(float(top_left), 3),
                        "top_right": round(float(top_right), 3),
                        "bottom_left": round(float(bottom_left), 3),
                        "bottom_right": round(float(bottom_right), 3),
                        "expected_height": round(float(expected_height), 3),
                        "left_height": round(float(left_height), 3),
                        "right_height": round(float(right_height), 3),
                    }
                )
            return [], [], False, False, "row_curve_height_out_of_range"
        expected_width = max(1.0, float(x1) - float(x0))
        # A distorted FAX can move a long cell's top/bottom rulings by more
        # than a single row height across the cell width.  Rejecting that case
        # pushes exactly the cells that need correction back to straight
        # template boxes, so keep this guard for wild discontinuities only.
        max_side_delta = max(18.0, expected_height * 1.35, min(90.0, expected_width * 0.18))
        if (
            abs(float(top_right) - float(top_left)) > max_side_delta
            or abs(float(bottom_right) - float(bottom_left)) > max_side_delta
        ):
            return [], [], False, False, "row_curve_side_delta_too_large"
        left_top_x = curve_x(column_curves, left_key, float(top_left))
        left_bottom_x = curve_x(column_curves, left_key, float(bottom_left))
        right_top_x = curve_x(column_curves, right_key, float(top_right))
        right_bottom_x = curve_x(column_curves, right_key, float(bottom_right))
        column_curve_applied = True
        max_column_skew = min(10.0, max(4.0, expected_width * 0.08))
        max_width_delta = min(14.0, max(6.0, expected_width * 0.10))
        if None in (left_top_x, left_bottom_x, right_top_x, right_bottom_x):
            left_top_x = left_bottom_x = float(x0)
            right_top_x = right_bottom_x = float(x1)
            column_curve_applied = False
        top_width = float(right_top_x) - float(left_top_x)
        bottom_width = float(right_bottom_x) - float(left_bottom_x)
        if column_curve_applied and (
            abs(float(left_bottom_x) - float(left_top_x)) > max_column_skew
            or abs(float(right_bottom_x) - float(right_top_x)) > max_column_skew
            or abs(top_width - expected_width) > max_width_delta
            or abs(bottom_width - expected_width) > max_width_delta
        ):
            left_top_x = left_bottom_x = float(x0)
            right_top_x = right_bottom_x = float(x1)
            column_curve_applied = False
        if min(float(right_top_x), float(right_bottom_x)) <= max(float(left_top_x), float(left_bottom_x)) + 8.0:
            return [], [], False, False, "row_curve_width_collapsed"
        display_polygon = row_curve_display_polygon_for_cell(
            curves,
            min(float(left_top_x), float(left_bottom_x)),
            max(float(right_top_x), float(right_bottom_x)),
            top_key=top_key,
            bottom_key=bottom_key,
        )
        return [
            [float(left_top_x), float(top_left)],
            [float(right_top_x), float(top_right)],
            [float(right_bottom_x), float(bottom_right)],
            [float(left_bottom_x), float(bottom_left)],
        ], display_polygon, True, column_curve_applied, None

    row_boundary_curves, row_curve_debug = build_row_boundary_curves()
    row_boundary_curves, row_curve_debug, row_curve_repair_debug = repair_row_boundary_curves(
        row_boundary_curves,
        row_curve_debug,
    )
    column_boundary_curves, column_curve_debug = build_column_boundary_curves()
    row_edge_snaps: dict[int, list[float | None]] = {}
    row_debug: list[dict[str, Any]] = []
    def snapped_x_edges_for_y(y_value: float) -> list[float | None] | None:
        band_top = max(0, int(round(float(y_value) - 24.0)))
        band_bottom = min(height, int(round(float(y_value) + 24.0)))
        if band_bottom <= band_top:
            return None
        projection = dark_mask[band_top:band_bottom, :].sum(axis=0).astype(np.float32)
        if float(projection.max(initial=0.0)) <= 0.0:
            return None
        smooth = np.convolve(projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
        threshold = max(7.0, float(smooth.max(initial=0.0)) * 0.36)
        centers = projection_centers(smooth, threshold=threshold, min_len=2)
        return [
            nearest(float(boundary), centers, max_distance=18.0)
            for boundary in original_boundaries
        ]

    for row_boundary in row_boundaries:
        snapped = snapped_x_edges_for_y(float(row_boundary))
        if snapped is None:
            continue
        deltas = [
            None if snapped_x is None else float(snapped_x) - float(boundary)
            for boundary, snapped_x in zip(original_boundaries, snapped)
        ]
        matched = [delta for delta in deltas if delta is not None]
        row_edge_snaps[int(row_boundary)] = snapped
        row_debug.append(
            {
                "row_y": int(row_boundary),
                "matched_count": len(matched),
                "mean_delta": None if not matched else round(float(np.mean(matched)), 3),
                "max_abs_delta": None if not matched else round(float(max(abs(delta) for delta in matched)), 3),
            }
        )

    y_span_left = max(0, min(original_boundaries))
    y_span_right = min(width, max(original_boundaries))
    y_projection = dark_mask[:, y_span_left:y_span_right].sum(axis=1).astype(np.float32)
    y_smooth = np.convolve(y_projection, np.ones(5, dtype=np.float32) / 5.0, mode="same")
    y_threshold = max(15.0, float(y_smooth.max(initial=0.0)) * 0.35)
    detected_y_edges = projection_centers(y_smooth, threshold=y_threshold, min_len=2)
    y_edge_snaps = {
        int(boundary): nearest(float(boundary), detected_y_edges, max_distance=45.0)
        for boundary in row_boundaries
    }
    top_boundary = int(min(row_boundaries))
    bottom_boundary = int(max(row_boundaries))
    if y_edge_snaps.get(top_boundary) is None:
        top_candidates = [
            float(value)
            for value in detected_y_edges
            if float(top_boundary) - 80.0 <= float(value) <= float(top_boundary) + 80.0
        ]
        if top_candidates:
            y_edge_snaps[top_boundary] = min(
                top_candidates,
                key=lambda value: abs(float(value) - float(top_boundary)),
            )
    bottom_candidates = [
        float(value)
        for value in detected_y_edges
        if float(bottom_boundary) - 160.0 <= float(value) <= float(bottom_boundary) + 20.0
    ]
    if bottom_candidates:
        # The bottom table ruling can be far above the template edge after
        # local warp correction.  Prefer the lowest detected long ruling in
        # the lower band; near-template dark peaks can be edge noise rather
        # than the actual bottom horizontal ruling.
        y_edge_snaps[bottom_boundary] = max(bottom_candidates)
    for boundary in (top_boundary, bottom_boundary):
        snapped_y = y_edge_snaps.get(boundary)
        if snapped_y is None or abs(float(snapped_y) - float(boundary)) <= 1.0:
            continue
        moved_snaps = snapped_x_edges_for_y(float(snapped_y))
        if moved_snaps is not None:
            row_edge_snaps[boundary] = moved_snaps

    boundary_index = {boundary: index for index, boundary in enumerate(original_boundaries)}
    snapped_regions: list[dict[str, Any]] = []
    snapped_count = 0
    fallback_count = 0
    fallback_reason_counts: dict[str, int] = {}
    row_curve_reject_samples: list[dict[str, Any]] = []

    def append_fallback(region: dict[str, Any], reason: str) -> None:
        nonlocal fallback_count
        fallback_count += 1
        fallback_reason_counts[reason] = fallback_reason_counts.get(reason, 0) + 1
        snapped_regions.append(
            {
                **region,
                "local_grid_snap": {
                    "applied": False,
                    "fallback_reason": reason,
                    "method": "row_edge_local_fax_ruling_polygon_snap_v5",
                    "y_snap_enabled": bool(snap_y),
                },
            }
        )

    for region in regions:
        box = region.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            snapped_regions.append(region)
            continue
        x0, y0, x1, y1 = [float(value) for value in box]
        left_key = int(round(x0))
        right_key = int(round(x1))
        raw_top_key = int(round(y0))
        raw_bottom_key = int(round(y1))
        top_key = raw_row_boundary_to_key.get(raw_top_key, raw_top_key)
        bottom_key = raw_row_boundary_to_key.get(raw_bottom_key, raw_bottom_key)
        left_index = boundary_index.get(left_key)
        right_index = boundary_index.get(right_key)
        top_snaps = row_edge_snaps.get(top_key)
        bottom_snaps = row_edge_snaps.get(bottom_key)
        snapped_left_values: list[float] = []
        snapped_right_values: list[float] = []
        if top_snaps and left_index is not None and left_index < len(top_snaps) and top_snaps[left_index] is not None:
            snapped_left_values.append(float(top_snaps[left_index]))
        if bottom_snaps and left_index is not None and left_index < len(bottom_snaps) and bottom_snaps[left_index] is not None:
            snapped_left_values.append(float(bottom_snaps[left_index]))
        if top_snaps and right_index is not None and right_index < len(top_snaps) and top_snaps[right_index] is not None:
            snapped_right_values.append(float(top_snaps[right_index]))
        if bottom_snaps and right_index is not None and right_index < len(bottom_snaps) and bottom_snaps[right_index] is not None:
            snapped_right_values.append(float(bottom_snaps[right_index]))
        if snap_y:
            snapped_top = y_edge_snaps.get(top_key)
            snapped_bottom = y_edge_snaps.get(bottom_key)
        else:
            snapped_top = float(y0)
            snapped_bottom = float(y1)
        local_y_edges = detected_y_edges_for_x_span(x0, x1) if snap_y else []
        local_top = nearest(float(top_key), local_y_edges, max_distance=70.0) if snap_y else None
        local_bottom = nearest(float(bottom_key), local_y_edges, max_distance=70.0) if snap_y else None
        expected_height = max(1.0, float(y1) - float(y0))
        local_height_ok = (
            local_top is not None
            and local_bottom is not None
            and expected_height * 0.50 <= float(local_bottom) - float(local_top) <= expected_height * 1.85
        )
        if (
            local_top is not None
            and local_bottom is not None
            and float(local_bottom) > float(local_top) + 8.0
            and local_height_ok
        ):
            snapped_top = local_top
            snapped_bottom = local_bottom
        shared_row_curve_available = top_key in row_boundary_curves and bottom_key in row_boundary_curves
        if (
            len(snapped_left_values) < 2
            or len(snapped_right_values) < 2
            or ((snapped_top is None or snapped_bottom is None) and not shared_row_curve_available)
        ):
            missing_parts = []
            if len(snapped_left_values) < 2:
                missing_parts.append("left_x")
            if len(snapped_right_values) < 2:
                missing_parts.append("right_x")
            if snapped_top is None:
                missing_parts.append("top_y")
            if snapped_bottom is None:
                missing_parts.append("bottom_y")
            append_fallback(region, "missing_snapped_edges:" + ",".join(missing_parts))
            continue
        snapped_x0 = float(np.mean(snapped_left_values))
        snapped_x1 = float(np.mean(snapped_right_values))
        snapped_y0 = float(snapped_top) if snapped_top is not None else float(y0)
        snapped_y1 = float(snapped_bottom) if snapped_bottom is not None else float(y1)
        if snapped_x1 <= snapped_x0 + 8.0 or snapped_y1 <= snapped_y0 + 8.0:
            append_fallback(region, "invalid_snapped_axis_bbox")
            continue
        polygon: list[list[float]] = []
        display_polygon: list[list[float]] = []
        polygon_ok = False
        column_curve_applied = False
        polygon_reject_reason: str | None = None
        polygon_method = "cell_side_local_fax_ruling"
        if local_height_ok and len(target_regions) <= 2:
            polygon, polygon_ok = side_y_edges_for_cell(
                snapped_x0,
                snapped_x1,
                top_key=float(top_key),
                bottom_key=float(bottom_key),
                snapped_top=snapped_y0,
                snapped_bottom=snapped_y1,
            )
            display_polygon = polygon
            if not polygon_ok:
                polygon = [
                    [snapped_x0, snapped_y0],
                    [snapped_x1, snapped_y0],
                    [snapped_x1, snapped_y1],
                    [snapped_x0, snapped_y1],
                ]
                display_polygon = polygon
                polygon_ok = True
        if not polygon_ok:
            polygon, display_polygon, polygon_ok, column_curve_applied, polygon_reject_reason = row_curve_polygon_for_cell(
                row_boundary_curves,
                column_boundary_curves,
                snapped_x0,
                snapped_x1,
                left_key=left_key,
                right_key=right_key,
                top_key=top_key,
                bottom_key=bottom_key,
            )
            polygon_method = "shared_row_boundary_curve"
            if polygon_ok and column_curve_applied:
                polygon_method = "shared_row_and_column_boundary_curve"
        if not polygon_ok:
            if shared_row_curve_available:
                append_fallback(region, "shared_row_curve_polygon_rejected:" + str(polygon_reject_reason or "unknown"))
                continue
            polygon, polygon_ok = side_y_edges_for_cell(
                snapped_x0,
                snapped_x1,
                top_key=float(top_key),
                bottom_key=float(bottom_key),
                snapped_top=snapped_y0,
                snapped_bottom=snapped_y1,
            )
            display_polygon = polygon
            polygon_method = "cell_side_local_fax_ruling"
        if polygon_ok:
            px_values = [float(point[0]) for point in polygon]
            py_values = [float(point[1]) for point in polygon]
            snapped_bbox = [min(px_values), min(py_values), max(px_values), max(py_values)]
        else:
            polygon = [
                [snapped_x0, snapped_y0],
                [snapped_x1, snapped_y0],
                [snapped_x1, snapped_y1],
                [snapped_x0, snapped_y1],
            ]
            display_polygon = polygon
            snapped_bbox = [snapped_x0, snapped_y0, snapped_x1, snapped_y1]
        snapped_count += 1
        snapped_regions.append(
            {
                **region,
                "bbox": snapped_bbox,
                "polygon": polygon,
                "display_polygon": display_polygon if display_polygon else polygon,
                "local_grid_snap": {
                    "source_bbox": [x0, y0, x1, y1],
                    "snapped_bbox": snapped_bbox,
                    "snapped_axis_bbox": [snapped_x0, snapped_y0, snapped_x1, snapped_y1],
                    "snapped_polygon": polygon,
                    "x_delta": [snapped_x0 - x0, snapped_x1 - x1],
                    "y_delta": [snapped_bbox[1] - y0, snapped_bbox[3] - y1],
                    "method": "row_edge_local_fax_ruling_polygon_snap_v5",
                    "y_snap_enabled": bool(snap_y),
                    "local_y_snap_applied": bool(snap_y and local_height_ok and snapped_top is not None and snapped_bottom is not None),
                    "local_polygon_snap_applied": bool(polygon_ok),
                    "column_curve_applied": bool(column_curve_applied if polygon_ok else False),
                    "polygon_method": polygon_method if polygon_ok else None,
                },
            }
        )
    required_min = max(1, int(round(float(len(target_regions)) * 0.55)))
    if snapped_count < required_min:
        return regions, {
            "applied": False,
            "reason": "local_grid_snap_insufficient_matches",
            "original_boundaries": original_boundaries,
            "row_boundary_count": len(row_boundaries),
            "raw_row_boundary_count": len(raw_row_boundaries),
            "row_boundary_cluster_count": len(row_boundary_cluster_debug),
            "row_boundary_cluster_samples": row_boundary_cluster_debug[:20],
            "row_boundary_curve_count": len(row_boundary_curves),
            "column_boundary_curve_count": len(column_boundary_curves),
            "snapped_region_count": snapped_count,
            "fallback_region_count": fallback_count,
            "fallback_reason_counts": fallback_reason_counts,
            "required_min_snapped_region_count": required_min,
            "row_debug": row_debug,
            "row_curve_debug": row_curve_debug,
            "row_curve_repair_debug": row_curve_repair_debug,
            "column_curve_debug": column_curve_debug,
            "row_curve_reject_samples": row_curve_reject_samples,
        }
    return snapped_regions, {
        "applied": True,
        "method": "row_edge_local_fax_ruling_polygon_snap_v5",
        "y_snap_enabled": bool(snap_y),
        "original_boundaries": original_boundaries,
        "row_boundary_count": len(row_boundaries),
        "raw_row_boundary_count": len(raw_row_boundaries),
        "row_boundary_cluster_count": len(row_boundary_cluster_debug),
        "row_boundary_cluster_samples": row_boundary_cluster_debug[:20],
        "row_boundary_curve_count": len(row_boundary_curves),
        "column_boundary_curve_count": len(column_boundary_curves),
        "outer_y_snap": {
            "top_template_y": top_boundary,
            "top_snapped_y": y_edge_snaps.get(top_boundary),
            "bottom_template_y": bottom_boundary,
            "bottom_snapped_y": y_edge_snaps.get(bottom_boundary),
        },
        "snapped_region_count": snapped_count,
        "fallback_region_count": fallback_count,
        "fallback_reason_counts": fallback_reason_counts,
        "row_debug": row_debug,
        "row_curve_debug": row_curve_debug,
        "row_curve_repair_debug": row_curve_repair_debug,
        "column_curve_debug": column_curve_debug,
        "row_curve_reject_samples": row_curve_reject_samples,
    }


def _clustered_projection_positions(
    projection: np.ndarray,
    *,
    threshold_ratio: float = 0.18,
    min_value: float = 18.0,
    max_gap: int = 3,
) -> list[int]:
    if projection.size == 0 or float(projection.max()) <= 0:
        return []
    threshold = max(min_value, float(projection.max()) * threshold_ratio)
    indices = np.where(projection >= threshold)[0].tolist()
    if not indices:
        return []
    groups: list[list[int]] = [[indices[0]]]
    for value in indices[1:]:
        if value - groups[-1][-1] > max_gap:
            groups.append([value])
        else:
            groups[-1].append(value)
    return [int(round(sum(group) / len(group))) for group in groups]


def _header_bounds_for_axis_alignment(table_bbox: list[int], template_ys: list[int]) -> tuple[int, int, int, int]:
    x0, _table_y0, x1, _table_y1 = [int(round(float(value))) for value in table_bbox]
    sorted_ys = sorted(int(round(float(value))) for value in template_ys)
    if len(sorted_ys) >= 3:
        y0 = sorted_ys[0] - 18
        y1 = sorted_ys[2] + 12
    else:
        y0 = table_bbox[1] - 18
        y1 = table_bbox[1] + 240
    return x0, max(0, int(y0)), x1, max(0, int(y1))


def _cluster_header_intersection_points(mask: np.ndarray) -> list[dict[str, Any]]:
    count, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
    points: list[dict[str, Any]] = []
    for label in range(1, count):
        x, y, w, h, area = [int(value) for value in stats[label]]
        if area < 4:
            continue
        cx, cy = centroids[label]
        points.append(
            {
                "x": round(float(cx), 2),
                "y": round(float(cy), 2),
                "bbox": [x, y, w, h],
                "area": area,
            }
        )
    return sorted(points, key=lambda item: (float(item["y"]), float(item["x"])))


def _detect_header_intersections_for_axis_alignment(
    rectified_bgr: np.ndarray,
    *,
    table_bbox: list[int],
    template_ys: list[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    h_mask, v_mask = _split_line_masks(rectified_bgr)
    gray = cv2.cvtColor(rectified_bgr, cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    h_mask = _restore_supported_ruling_junctions(
        ink, h_mask, v_mask, opening_width=max(18, ink.shape[1] // 55),
    )
    x0, y0, x1, y1 = _header_bounds_for_axis_alignment(table_bbox, template_ys)
    # Use the same observed-frame margin as row detection. FAX curvature can
    # place real outer-frame ink outside its rectification target coordinate.
    x0 = max(0, x0 - 14)
    x1 = min(rectified_bgr.shape[1], x1 + 14)
    # A grid coordinate is inclusive; NumPy's slice stop is exclusive.
    x1 = min(rectified_bgr.shape[1], x1 + 1)
    # Merged header columns may first intersect at the body edge. Locate that
    # edge in the observed table instead of clipping it at template pixel height.
    vertical_axes = _detect_vertical_candidates(rectified_bgr, table_bbox)
    header_extent = None
    if len(vertical_axes) >= 2:
        table_points, _ = _detect_table_intersections_for_row_axis(
            rectified_bgr, corrected_xs=vertical_axes, template_ys=template_ys,
        )
        levels = _cluster_header_axis_values(table_points, "y")
        levels, _ = _join_observed_row_ruling_fragments(
            rectified_bgr, table_points, levels, vertical_axes,
        )
        voted = _enrich_y_clusters_with_column_votes(
            points=table_points, y_clusters=levels, corrected_xs=vertical_axes,
        )
        for level in voted[1:]:
            if level["column_votes"] == list(range(len(vertical_axes))):
                boxes = [table_points[index]["bbox"] for index in level["point_indexes"]]
                header_extent = max(box[1] + box[3] for box in boxes)
                y1 = max(y1, header_extent)
                break
    h = h_mask[y0:y1, x0:x1]
    v = v_mask[y0:y1, x0:x1]
    if h.size == 0 or v.size == 0:
        return [], {"reason": "empty_header_roi", "header_roi": [x0, y0, x1, y1]}
    h_dilated = cv2.dilate(h, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 5)), iterations=1)
    v_dilated = cv2.dilate(v, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 7)), iterations=1)
    intersections = cv2.bitwise_and(h_dilated, v_dilated)
    points = _cluster_header_intersection_points(intersections)
    for point in points:
        point["x"] = round(float(point["x"]) + x0, 2)
        point["y"] = round(float(point["y"]) + y0, 2)
        bx, by, bw, bh = point["bbox"]
        point["bbox"] = [int(bx + x0), int(by + y0), int(bw), int(bh)]
    return points, {
        "header_roi": [x0, y0, x1, y1],
        "horizontal_pixels": int(np.count_nonzero(h)),
        "vertical_pixels": int(np.count_nonzero(v)),
        "intersection_count": len(points),
        "observed_header_extent": header_extent,
    }


def _cluster_header_axis_values(points: list[dict[str, Any]], axis: str, tolerance_px: float = 18.0) -> list[dict[str, Any]]:
    indexed_values = sorted(
        [(index, float(point[axis])) for index, point in enumerate(points)],
        key=lambda item: item[1],
    )
    clusters: list[list[tuple[int, float]]] = []
    for point_index, value in indexed_values:
        if not clusters:
            clusters.append([(point_index, value)])
            continue
        center = float(np.median([item[1] for item in clusters[-1]]))
        if abs(value - center) <= tolerance_px:
            clusters[-1].append((point_index, value))
        else:
            clusters.append([(point_index, value)])
    result: list[dict[str, Any]] = []
    for cluster_index, cluster in enumerate(clusters):
        values = [item[1] for item in cluster]
        result.append(
            {
                "cluster_index": cluster_index,
                "value": round(float(np.median(values)), 2),
                "count": len(cluster),
                "point_indexes": [item[0] for item in cluster],
            }
        )
    return result


def _filter_header_x_clusters_by_y_coverage(
    *,
    x_clusters: list[dict[str, Any]],
    y_clusters: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    point_to_y: dict[int, int] = {}
    for cluster in y_clusters:
        for point_index in cluster["point_indexes"]:
            point_to_y[int(point_index)] = int(cluster["cluster_index"])

    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for cluster in x_clusters:
        y_cluster_indexes = sorted(
            {point_to_y[int(point_index)] for point_index in cluster["point_indexes"] if int(point_index) in point_to_y}
        )
        enriched = dict(cluster)
        enriched["raw_cluster_index"] = int(cluster["cluster_index"])
        enriched["covered_y_cluster_indexes"] = y_cluster_indexes
        if len(y_cluster_indexes) >= 2:
            enriched["cluster_index"] = len(accepted)
            accepted.append(enriched)
        else:
            enriched["reject_reason"] = "x_cluster_touches_less_than_two_header_y_levels"
            rejected.append(enriched)
    return accepted, rejected


def _filter_header_x_clusters_by_table_span(
    *,
    x_clusters: list[dict[str, Any]],
    vertical_mask: np.ndarray,
    table_y0: int,
    table_y1: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for cluster in x_clusters:
        evidence = _vertical_line_span_evidence(
            vertical_mask,
            x=int(round(float(cluster["value"]))),
            y0=table_y0,
            y1=table_y1,
        )
        enriched = dict(cluster)
        enriched["table_span_evidence"] = evidence
        if evidence.get("valid"):
            enriched["cluster_index"] = len(accepted)
            accepted.append(enriched)
        else:
            enriched["reject_reason"] = "x_cluster_not_full_table_vertical_line"
            rejected.append(enriched)
    return accepted, rejected


def _structural_match_header_x_clusters(
    *,
    template_xs: list[int],
    x_clusters: list[dict[str, Any]],
) -> tuple[list[float] | None, dict[str, Any]]:
    """Match complete observed axes; missing axes require operator review."""
    n = len(template_xs)
    m = len(x_clusters)
    if n != m:
        return None, {"used": False, "reason": "header_axis_count_requires_review",
                      "template_count": n, "cluster_count": m}
    if n < 2 or m < 2:
        return None, {
            "used": False,
            "reason": "insufficient_header_x_clusters_for_structural_match",
            "template_count": n,
            "cluster_count": m,
        }

    template = [float(value) for value in template_xs]
    clusters = [float(cluster["value"]) for cluster in x_clusters]

    expected_match_count = min(n, m)
    if n >= m:
        cluster_index_sets = [tuple(range(m))]
        template_index_sets = itertools.combinations(range(n), expected_match_count)
    else:
        cluster_index_sets = itertools.combinations(range(m), expected_match_count)
        template_index_sets = [tuple(range(n))]

    best_score = float("inf")
    best_cluster_indexes: tuple[int, ...] | None = None
    best_template_indexes: tuple[int, ...] | None = None
    checked = 0
    max_combinations = 250_000
    for cluster_indexes in cluster_index_sets:
        cluster_values = np.array([clusters[index] for index in cluster_indexes], dtype=np.float32)
        cluster_span = max(1.0, float(cluster_values[-1] - cluster_values[0]))
        cluster_gaps = np.diff(cluster_values) / cluster_span
        for template_indexes in template_index_sets:
            if (cluster_indexes[0] != 0 or cluster_indexes[-1] != m - 1
                    or template_indexes[0] != 0 or template_indexes[-1] != n - 1):
                continue
            checked += 1
            if checked > max_combinations:
                break
            template_values = np.array([template[index] for index in template_indexes], dtype=np.float32)
            template_span = max(1.0, float(template_values[-1] - template_values[0]))
            template_gaps = np.diff(template_values) / template_span
            gap_score = float(np.mean(np.abs(cluster_gaps - template_gaps))) if len(cluster_gaps) else 0.0
            scale = cluster_span / template_span
            projected = cluster_values[0] + (template_values - template_values[0]) * scale
            affine_residual = float(np.mean(np.abs(projected - cluster_values))) / cluster_span
            score = gap_score + 0.35 * affine_residual
            if score < best_score:
                best_score = score
                best_cluster_indexes = tuple(int(index) for index in cluster_indexes)
                best_template_indexes = tuple(int(index) for index in template_indexes)
        if checked > max_combinations:
            break

    if best_cluster_indexes is None or best_template_indexes is None:
        return None, {
            "used": False,
            "reason": "no_structural_header_gap_match",
            "template_count": n,
            "cluster_count": m,
            "checked": checked,
        }

    matched_pairs = list(zip(best_cluster_indexes, best_template_indexes, strict=False))
    skipped_template_indexes = [index for index in range(n) if index not in set(best_template_indexes)]
    skipped_cluster_indexes = [index for index in range(m) if index not in set(best_cluster_indexes)]

    min_matches = max(4, min(n, m) - 1)
    if len(matched_pairs) < min_matches:
        return None, {
            "used": False,
            "reason": "too_few_structural_header_matches",
            "match_count": len(matched_pairs),
            "required_match_count": min_matches,
            "skipped_template_indexes": skipped_template_indexes,
            "skipped_cluster_indexes": skipped_cluster_indexes,
            "score": round(float(best_score), 6),
        }

    corrected: list[float | None] = [None for _ in range(n)]
    for cluster_index, template_index in matched_pairs:
        corrected[template_index] = clusters[cluster_index]
    # The outer lines are observed ink, not the ideal rectification rectangle.

    known_indexes = [index for index, value in enumerate(corrected) if value is not None]
    if len(known_indexes) < 2:
        return None, {
            "used": False,
            "reason": "insufficient_known_axes_after_structural_match",
            "match_count": len(matched_pairs),
        }
    known_template = np.array([template[index] for index in known_indexes], dtype=np.float32)
    known_corrected = np.array([float(corrected[index]) for index in known_indexes], dtype=np.float32)
    all_template = np.array(template, dtype=np.float32)
    interpolated = np.interp(all_template, known_template, known_corrected).astype(np.float32).tolist()
    if not np.all(np.diff(np.array(interpolated, dtype=np.float32)) > 0):
        return None, {
            "used": False,
            "reason": "structural_header_match_not_monotonic",
            "matched_pairs": matched_pairs,
            "skipped_template_indexes": skipped_template_indexes,
            "skipped_cluster_indexes": skipped_cluster_indexes,
        }
    return [float(value) for value in interpolated], {
        "used": True,
        "reason": "applied_structural_header_x_match",
        "match_count": len(matched_pairs),
        "score": round(float(best_score), 6),
        "checked": checked,
        "matched_pairs": [
            {
                "cluster_index": int(cluster_index),
                "template_index": int(template_index),
                "cluster_x": round(float(clusters[cluster_index]), 3),
                "template_x": round(float(template[template_index]), 3),
            }
            for cluster_index, template_index in matched_pairs
        ],
        "skipped_template_indexes": skipped_template_indexes,
        "skipped_cluster_indexes": skipped_cluster_indexes,
    }


def _header_intersection_correct_xs(
    *,
    rectified_fax: np.ndarray,
    template_xs: list[int],
    template_ys: list[int],
) -> tuple[list[float] | None, dict[str, Any]]:
    if len(template_xs) < 5 or len(template_ys) < 3:
        return None, {"used": False, "reason": "insufficient_template_axes"}
    table_bbox = [template_xs[0], template_ys[0], template_xs[-1], template_ys[-1]]
    points, detection = _detect_header_intersections_for_axis_alignment(
        rectified_fax,
        table_bbox=table_bbox,
        template_ys=template_ys,
    )
    _h_mask, v_mask = _split_line_masks(rectified_fax)
    v_mask = cv2.dilate(v_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (2, 5)), iterations=1)
    raw_x_clusters = _cluster_header_axis_values(points, "x")
    y_clusters = _cluster_header_axis_values(points, "y")
    span_x_clusters, span_rejected_x_clusters = _filter_header_x_clusters_by_table_span(
        x_clusters=raw_x_clusters,
        vertical_mask=v_mask,
        table_y0=max(0, int(round(float(template_ys[0])))),
        table_y1=min(v_mask.shape[0], int(round(float(template_ys[-1])))),
    )
    filtered_x_clusters, rejected_x_clusters = _filter_header_x_clusters_by_y_coverage(
        x_clusters=raw_x_clusters,
        y_clusters=y_clusters,
    )
    span_and_y_x_clusters, span_and_y_rejected = _filter_header_x_clusters_by_y_coverage(
        x_clusters=span_x_clusters,
        y_clusters=y_clusters,
    )
    x_clusters = raw_x_clusters
    x_cluster_source = "raw_x_clusters"
    if len(span_and_y_x_clusters) == len(template_xs):
        x_clusters = span_and_y_x_clusters
        rejected_x_clusters = span_rejected_x_clusters + span_and_y_rejected
        x_cluster_source = "filtered_by_table_span_and_header_y_coverage"
    elif len(span_x_clusters) == len(template_xs):
        x_clusters = span_x_clusters
        rejected_x_clusters = span_rejected_x_clusters
        x_cluster_source = "filtered_by_table_span"
    elif len(raw_x_clusters) > len(template_xs) and len(filtered_x_clusters) == len(template_xs):
        x_clusters = filtered_x_clusters
        x_cluster_source = "filtered_extra_x_clusters_by_header_y_coverage"
    elif len(raw_x_clusters) > len(template_xs):
        fixed_left_count = 4
        fixed_right_count = 1
        span_source = span_x_clusters if len(span_x_clusters) >= fixed_left_count + fixed_right_count else raw_x_clusters
        left_clusters = [dict(cluster) for cluster in span_source[:fixed_left_count]]
        right_clusters = [dict(cluster) for cluster in span_source[-fixed_right_count:]]
        rest_filtered, rest_rejected = _filter_header_x_clusters_by_y_coverage(
            x_clusters=span_source[fixed_left_count:-fixed_right_count],
            y_clusters=y_clusters,
        )
        left_and_filtered = left_clusters + rest_filtered + right_clusters
        if len(left_and_filtered) == len(template_xs):
            x_clusters = []
            for cluster in left_and_filtered:
                enriched = dict(cluster)
                enriched["cluster_index"] = len(x_clusters)
                enriched.setdefault("raw_cluster_index", int(cluster["cluster_index"]))
                x_clusters.append(enriched)
            rejected_x_clusters = span_rejected_x_clusters + rest_rejected
            x_cluster_source = "fixed_outer_then_filtered_extra_x_clusters_by_header_y_coverage"

    evidence = {
        "used": False,
        "method": "header_intersection_structural_x_axis_correction",
        **detection,
        "raw_fax_x_cluster_count": len(raw_x_clusters),
        "span_filtered_fax_x_cluster_count": len(span_x_clusters),
        "fax_x_cluster_count": len(x_clusters),
        "fax_y_cluster_count": len(y_clusters),
        "template_x_count": len(template_xs),
        "template_header_y_count": min(3, len(template_ys)),
        "fax_x_cluster_source": x_cluster_source,
        "header_intersection_points": points,
        "raw_fax_x_clusters": raw_x_clusters,
        "span_filtered_fax_x_clusters": span_x_clusters,
        "fax_x_clusters": x_clusters,
        "rejected_fax_x_clusters": rejected_x_clusters,
    }
    if len(y_clusters) < 2:
        evidence["reason"] = "header_y_cluster_count_mismatch"
        return None, evidence
    structural_corrected, structural_evidence = _structural_match_header_x_clusters(
        template_xs=template_xs,
        x_clusters=x_clusters,
    )
    evidence["structural_match"] = structural_evidence
    if structural_corrected is not None:
        corrected = structural_corrected
    else:
        if len(x_clusters) != len(template_xs):
            evidence["reason"] = "header_x_cluster_count_mismatch"
            return None, evidence
        corrected = [float(cluster["value"]) for cluster in x_clusters]
    if not np.all(np.diff(np.array(corrected, dtype=np.float32)) > 0):
        evidence["reason"] = "corrected_x_not_monotonic"
        return None, evidence
    evidence["used"] = True
    evidence["reason"] = "applied"
    evidence["corrected_xs"] = [round(float(value), 3) for value in corrected]
    evidence["x_offsets_px"] = [round(float(value) - float(template_xs[index]), 3) for index, value in enumerate(corrected)]
    return corrected, evidence


def normalize_header_axis_override(
    value: object,
    *,
    expected_count: int,
    canvas_width: int,
) -> list[float] | None:
    if not isinstance(value, dict):
        return None
    coordinate_space = value.get("coordinate_space")
    if not isinstance(coordinate_space, dict):
        return None
    if str(coordinate_space.get("mode") or "").strip() != "template_canvas":
        return None
    try:
        width_value = int(coordinate_space.get("width"))
    except (TypeError, ValueError):
        return None
    if width_value != int(canvas_width):
        return None
    raw_xs = value.get("corrected_xs")
    if not isinstance(raw_xs, list) or len(raw_xs) != int(expected_count):
        return None
    xs: list[float] = []
    for raw in raw_xs:
        if type(raw) not in (int, float):
            return None
        try:
            x = float(raw)
        except (TypeError, ValueError):
            return None
        if not np.isfinite(x) or x < 0 or x > float(canvas_width):
            return None
        xs.append(x)
    if not np.all(np.diff(np.array(xs, dtype=np.float32)) > 0):
        return None
    return xs


def normalize_row_axis_override(
    value: object,
    *,
    expected_count: int,
    canvas_height: int,
) -> list[float] | None:
    if value is None:
        return None
    from src.services.ocr_row_recovery_service import coordinates
    return coordinates(value, canvas_height=canvas_height)


def _row_height_quality_score(row_edges: list[float]) -> tuple[int, float, float]:
    heights = np.diff(np.array([float(value) for value in row_edges], dtype=np.float64))
    if heights.size == 0:
        return (9999, 9999.0, 9999.0)
    median = float(np.median(heights))
    if median <= 0:
        return (9999, 9999.0, 9999.0)
    ratios = np.array([float(height) / median for height in heights], dtype=np.float64)
    outlier_count = int(np.count_nonzero((ratios < 0.55) | (ratios > 1.75)))
    max_deviation = float(np.max(np.abs(ratios - 1.0)))
    spread = float(np.max(heights) - np.min(heights))
    return (outlier_count, max_deviation, spread)


def _fit_extra_y_clusters_to_template_count(
    *,
    template_ys: list[float],
    clusters: list[float],
) -> tuple[list[float] | None, dict[str, Any]]:
    n = len(template_ys)
    m = len(clusters)
    if n < 2 or m < n:
        return None, {"used": False, "reason": "insufficient_clusters_for_extra_row_fit", "template_count": n, "cluster_count": m}
    if m == n:
        return [float(value) for value in clusters], {
            "used": False,
            "reason": "cluster_count_matches_template",
            "template_count": n,
            "cluster_count": m,
            "skipped_cluster_indexes": [],
        }
    if m - n > 3:
        return None, {
            "used": False,
            "reason": "too_many_extra_row_clusters_for_safe_fit",
            "template_count": n,
            "cluster_count": m,
            "extra_count": m - n,
        }

    template = np.array([float(value) for value in template_ys], dtype=np.float64)
    cluster_values = np.array([float(value) for value in clusters], dtype=np.float64)
    template_span = max(1.0, float(template[-1] - template[0]))
    cluster_span = max(1.0, float(cluster_values[-1] - cluster_values[0]))
    projected = cluster_values[0] + ((template - template[0]) / template_span) * cluster_span
    skip_count = m - n
    best: tuple[tuple[int, float, float, float], list[int], list[float]] | None = None
    for skipped_tuple in itertools.combinations(range(m), skip_count):
        skipped = set(skipped_tuple)
        selected_indexes = [index for index in range(m) if index not in skipped]
        selected = [float(cluster_values[index]) for index in selected_indexes]
        if len(selected) != n or not np.all(np.diff(np.array(selected, dtype=np.float64)) > 0):
            continue
        height_score = _row_height_quality_score(selected)
        alignment_cost = 0.0
        for template_index, cluster_index in enumerate(selected_indexes):
            alignment_cost += abs(float(projected[template_index]) - float(cluster_values[cluster_index])) / cluster_span
            if template_index > 0:
                template_gap = (template[template_index] - template[template_index - 1]) / template_span
                cluster_gap = (cluster_values[cluster_index] - cluster_values[selected_indexes[template_index - 1]]) / cluster_span
                alignment_cost += 0.45 * abs(float(template_gap) - float(cluster_gap))
        score = (*height_score, float(alignment_cost))
        if best is None or score < best[0]:
            best = (score, selected_indexes, selected)
    if best is None:
        return None, {"used": False, "reason": "no_safe_extra_row_cluster_fit", "template_count": n, "cluster_count": m}
    _score, selected_indexes, selected = best
    skipped_indexes = [index for index in range(m) if index not in set(selected_indexes)]
    return selected, {
        "used": True,
        "reason": "extra_row_clusters_fitted_by_row_height_quality",
        "method": "exhaustive_extra_y_cluster_skip_selection",
        "template_count": n,
        "cluster_count": m,
        "extra_count": skip_count,
        "selected_cluster_indexes": [int(index) for index in selected_indexes],
        "skipped_cluster_indexes": [int(index) for index in skipped_indexes],
        "row_height_score": {
            "outlier_count": int(_score[0]),
            "max_ratio_deviation": round(float(_score[1]), 6),
            "height_spread": round(float(_score[2]), 3),
            "alignment_cost": round(float(_score[3]), 6),
        },
    }


_COLUMN_INTERSECTION_TOLERANCE_PX = 30.0


def _enrich_y_clusters_with_column_votes(
    *,
    points: list[dict[str, Any]],
    y_clusters: list[dict[str, Any]],
    corrected_xs: list[float],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for cluster in y_clusters:
        column_votes: list[int] = []
        for point_index in cluster.get("point_indexes") or []:
            try:
                point = points[int(point_index)]
                x = float(point["x"])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            nearest_index = min(range(len(corrected_xs)), key=lambda index: abs(float(corrected_xs[index]) - x))
            if abs(float(corrected_xs[nearest_index]) - x) <= _COLUMN_INTERSECTION_TOLERANCE_PX:
                column_votes.append(nearest_index)
        unique_columns = sorted(set(column_votes))
        item = dict(cluster)
        item["column_votes"] = unique_columns
        item["column_vote_count"] = len(unique_columns)
        item["menu_support"] = any(index in unique_columns for index in (3, 4, 5))
        item["quantity_support_count"] = len([index for index in unique_columns if index >= 5])
        enriched.append(item)
    return enriched


def _join_observed_row_ruling_fragments(rectified_fax, points, y_clusters, corrected_xs):
    """Join disjoint column fragments only across an observed ink ruling."""
    voted = _enrich_y_clusters_with_column_votes(
        points=points, y_clusters=y_clusters, corrected_xs=corrected_xs,
    )
    gray = cv2.cvtColor(rectified_fax, cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((1, 3), dtype=np.uint8))
    links, segment_links = [], []
    for left, right in zip(voted, voted[1:]):
        a_columns, b_columns = set(left["column_votes"]), set(right["column_votes"])
        if not a_columns or not b_columns or a_columns & b_columns:
            continue
        observed = False
        for ai in left["point_indexes"]:
            for bi in right["point_indexes"]:
                a, b = points[ai], points[bi]
                ac = min(range(len(corrected_xs)), key=lambda i: abs(corrected_xs[i] - a["x"]))
                bc = min(range(len(corrected_xs)), key=lambda i: abs(corrected_xs[i] - b["x"]))
                if abs(ac - bc) != 1:
                    continue
                if a["x"] > b["x"]:
                    a, b = b, a
                width = float(b["x"]) - float(a["x"])
                if width <= 0 or abs(float(b["y"]) - float(a["y"])) >= width:
                    continue
                if any(not isinstance(point.get("bbox"), (list, tuple)) or len(point["bbox"]) != 4
                       for point in (a, b)):
                    continue
                xs = np.arange(int(np.ceil(a["x"])), int(np.floor(b["x"])) + 1)
                radius = max(2, min(a["bbox"][3], b["bbox"][3]) // 2)
                if not xs.size:
                    continue
                x0, x1 = int(xs[0]), int(xs[-1]) + 1
                y0 = max(0, int(np.floor(min(a["y"], b["y"]))) - radius)
                y1 = min(ink.shape[0], int(np.ceil(max(a["y"], b["y"]))) + radius + 1)
                # Follow the observed ruling, including fax curvature, rather
                # than requiring every pixel to lie on a straight fitted ray.
                window = ink[y0:y1, x0:x1] > 0
                _, labels = cv2.connectedComponents(window.astype(np.uint8), connectivity=8)
                ends = []
                for point, column in ((a, 0), (b, -1)):
                    center = int(round(point["y"])) - y0
                    ends.append(set(labels[max(0, center-radius):center+radius+1, column]))
                if (ends[0] & ends[1]) - {0}:
                    observed = True
                    break
                # A fax dropout can disconnect a printed ruling. Require a
                # long observed segment reaching both intersection endpoints;
                # use the detector's existing horizontal feature width as its
                # maximum gap, never the template row count or row spacing.
                minimum_span = max(1, xs.size - radius * 2)
                segments = cv2.HoughLinesP(
                    window.astype(np.uint8) * 255, 1, np.pi / 720,
                    threshold=max(2, xs.size // 2), minLineLength=minimum_span,
                    maxLineGap=max(18, rectified_fax.shape[1] // 55),
                )
                for segment in ([] if segments is None else segments.reshape(-1, 4)):
                    sx0, sy0, sx1, sy1 = map(float, segment)
                    if abs(sx1 - sx0) < minimum_span:
                        continue
                    slope = (sy1 - sy0) / (sx1 - sx0)
                    if all(abs(sy0 + (point["x"] - x0 - sx0) * slope - (point["y"] - y0)) <= radius
                           for point in (a, b)):
                        observed = True
                        segment_links.append({"clusters": [left["cluster_index"], right["cluster_index"]],
                                              "segment": [int(sx0+x0), int(sy0+y0), int(sx1+x0), int(sy1+y0)]})
                        break
                if observed:
                    break
            if observed:
                break
        if observed:
            links.append((left["cluster_index"], right["cluster_index"]))
    groups = [{i} for i in range(len(voted))]
    for a, b in links:
        ga = next(group for group in groups if a in group)
        gb = next(group for group in groups if b in group)
        if ga is not gb:
            ga.update(gb)
            groups.remove(gb)
    joined, merges = [], []
    for group in groups:
        columns = [column for i in group for column in voted[i]["column_votes"]]
        # Conflicting alternatives stay separate: a ruling cannot cross the
        # same vertical axis twice. Do not choose a fit using expected row count.
        if len(columns) != len(set(columns)):
            joined.extend(y_clusters[i] for i in sorted(group))
            continue
        indexes = sorted({index for i in group for index in voted[i]["point_indexes"]})
        joined.append({"value": round(float(np.median([points[i]["y"] for i in indexes])), 2),
                       "count": len(indexes), "point_indexes": indexes})
        if len(group) > 1:
            merges.append(sorted(group))
    joined.sort(key=lambda cluster: cluster["value"])
    return [{**cluster, "cluster_index": i} for i, cluster in enumerate(joined)], {
        "method": "observed_ruling_between_adjacent_column_intersections", "joined_clusters": merges,
        "long_observed_segments": segment_links,
    }


def _filter_structural_y_clusters(y_clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    accepted: list[dict[str, Any]] = []
    for cluster in y_clusters:
        vote_count = int(cluster.get("column_vote_count") or 0)
        quantity_count = int(cluster.get("quantity_support_count") or 0)
        menu_support = bool(cluster.get("menu_support"))
        if vote_count >= 4 or quantity_count >= 3 or (menu_support and vote_count >= 2):
            item = dict(cluster)
            item["cluster_index"] = len(accepted)
            accepted.append(item)
    return accepted


def _restore_connected_ruling_arms(inv, horizontal, vertical, *, opening_width):
    """Trace observed endpoint ink to a nearby vertical, including stepped joins.

    Opening supplies long-line seeds, not the final connectivity evidence. The
    search height follows the seed's measured stroke width; a disconnected
    nearby mark or another row is never joined by painting pixels.
    """
    restored = horizontal.copy()
    count, labels, stats, _ = cv2.connectedComponentsWithStats(horizontal, connectivity=8)
    height, width = inv.shape
    for label in range(1, count):
        x, y, w, h, _ = map(int, stats[label])
        if w < opening_width:
            continue
        for direction, edge in ((-1, x), (1, x + w - 1)):
            sample_left = max(x, edge - opening_width + 1) if direction == 1 else x
            sample_right = min(x + w, edge + opening_width) if direction == -1 else x + w
            sample = labels[y:y + h, sample_left:sample_right] == label
            thicknesses = np.count_nonzero(sample, axis=0)
            stroke = max(1, int(round(float(np.median(thicknesses[thicknesses > 0])))))
            seed_left = max(x, edge - stroke + 1) if direction == 1 else edge
            seed_right = edge + 1 if direction == 1 else min(x + w, edge + stroke)
            seed_y = np.flatnonzero(np.any(labels[y:y + h, seed_left:seed_right] == label, axis=1))
            top = max(0, y + int(seed_y[0]) - stroke)
            bottom = min(height, y + int(seed_y[-1]) + stroke + 1)
            left = max(0, edge - opening_width) if direction == -1 else seed_left
            right = seed_right if direction == -1 else min(width, edge + opening_width + 1)
            vertical_roi = vertical[top:bottom, left:right] > 0
            columns = np.flatnonzero(np.any(vertical_roi, axis=0)) + left
            outward = columns[columns < edge] if direction == -1 else columns[columns > edge]
            if not outward.size:
                continue
            # Stop at the first vertical axis, rather than traversing a cell or
            # selecting a more distant axis that happens to yield a match.
            target = int(outward[-1] if direction == -1 else outward[0])
            if direction == -1:
                left = target
            else:
                right = target + 1
            ink = (inv[top:bottom, left:right] > 0).astype(np.uint8)
            _, components = cv2.connectedComponents(ink, connectivity=8)
            seed = labels[top:bottom, left:right] == label
            targets = vertical[top:bottom, left:right] > 0
            supported = np.intersect1d(np.unique(components[seed]), np.unique(components[targets]))
            supported = supported[supported != 0]
            if len(supported) != 1:
                continue
            connected = components == supported[0]
            destination = restored[top:bottom, left:right]
            destination[connected] = inv[top:bottom, left:right][connected]
    return restored


def _restore_supported_ruling_junctions(inv, horizontal, vertical, *, opening_width):
    """Restore observed short arms lost by opening, not pixels in a missing gap.

    Both a vertical ruling and a surviving collinear horizontal ruling must
    support the arm. Dropouts require observed runs on both sides; line
    thickness does not describe the length of a horizontal scanning dropout.
    """
    restored = _restore_connected_ruling_arms(inv, horizontal, vertical, opening_width=opening_width)
    for y in np.flatnonzero(np.any(horizontal > 0, axis=1)):
        columns = np.flatnonzero(vertical[y] > 0)
        if not columns.size:
            continue
        spans = np.split(columns, np.flatnonzero(np.diff(columns) > 1) + 1)
        for span in spans:
            thickness = len(span)
            for direction, edge in ((1, int(span[-1])), (-1, int(span[0]))):
                ray = edge + direction * np.arange(1, opening_width + 1)
                ray = ray[(ray >= 0) & (ray < inv.shape[1])]
                hits = np.flatnonzero((horizontal[y, ray] > 0) & (inv[y, ray] > 0))
                if not hits.size:
                    continue
                stop = int(hits[0])
                support = inv[y, ray] > 0
                raw = support[:stop]
                gaps = np.flatnonzero(~raw)
                if gaps.size:
                    if gaps[0] < thickness * 2:
                        continue
                    interruptions = np.split(gaps, np.flatnonzero(np.diff(gaps) > 1) + 1)
                    supported = True
                    previous_end = -1
                    for gap in interruptions:
                        left_run = int(gap[0]) - previous_end - 1
                        following = support[int(gap[-1]) + 1:]
                        next_gap = np.flatnonzero(~following)
                        right_run = int(next_gap[0]) if next_gap.size else len(following)
                        if len(gap) > min(left_run, right_run):
                            supported = False
                            break
                        previous_end = int(gap[-1])
                    if not supported:
                        continue
                # Copy only existing ink. A disconnected mark or absent arm is
                # never promoted into a date boundary.
                restored[y, ray[:stop][raw]] = inv[y, ray[:stop][raw]]
                restored[y, span] = inv[y, span]
    return restored


def _detect_table_intersections_for_row_axis(
    rectified_bgr: np.ndarray,
    *,
    corrected_xs: list[float],
    template_ys: list[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    # FAX dithering breaks thin blank-cell rulings into short runs. Join only
    # two-pixel horizontal gaps before extracting lines; retain observed edges.
    gray = cv2.cvtColor(rectified_bgr, cv2.COLOR_BGR2GRAY)
    _, inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    joined = cv2.morphologyEx(inv, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1)))
    h_mask = cv2.morphologyEx(joined, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(18, inv.shape[1] // 55), 1)))
    v_mask = cv2.morphologyEx(inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(18, inv.shape[0] // 75))))
    h_mask = _restore_supported_ruling_junctions(
        inv, h_mask, v_mask, opening_width=max(18, inv.shape[1] // 55),
    )
    x0 = max(0, int(round(float(corrected_xs[0]))) - 14)
    x1 = min(rectified_bgr.shape[1], int(round(float(corrected_xs[-1]))) + 14)
    y0 = max(0, int(round(float(template_ys[0]))) - 18)
    y1 = min(rectified_bgr.shape[0], int(round(float(template_ys[-1]))) + 18)
    h = h_mask[y0:y1, x0:x1]
    v = v_mask[y0:y1, x0:x1]
    if h.size == 0 or v.size == 0:
        return [], {"reason": "empty_table_roi", "table_roi": [x0, y0, x1, y1]}
    h_dilated = cv2.dilate(h, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 5)), iterations=1)
    v_dilated = cv2.dilate(v, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 9)), iterations=1)
    intersections = cv2.bitwise_and(h_dilated, v_dilated)
    points = _cluster_header_intersection_points(intersections)
    for point in points:
        point["x"] = round(float(point["x"]) + x0, 2)
        point["y"] = round(float(point["y"]) + y0, 2)
        bx, by, bw, bh = point["bbox"]
        point["bbox"] = [int(bx + x0), int(by + y0), int(bw), int(bh)]
    return points, {
        "method": "full_table_intersection_structural_y_axis_correction",
        "table_roi": [x0, y0, x1, y1],
        "menu_roi": [
            max(0, int(round(float(corrected_xs[3]))) - 14) if len(corrected_xs) > 5 else x0,
            y0,
            min(rectified_bgr.shape[1], int(round(float(corrected_xs[5]))) + 14) if len(corrected_xs) > 5 else x1,
            y1,
        ],
        "horizontal_pixels": int(np.count_nonzero(h)),
        "vertical_pixels": int(np.count_nonzero(v)),
        "intersection_count": len(points),
    }




def _row_height_outlier_evidence(row_edges: list[float]) -> dict[str, Any]:
    heights = np.diff(np.array([float(value) for value in row_edges], dtype=np.float64))
    if heights.size == 0:
        return {"manual_review_required": True, "reason": "row_heights_empty"}
    median = float(np.median(heights))
    if median <= 0:
        return {"manual_review_required": True, "reason": "row_height_median_invalid"}
    outliers: list[dict[str, Any]] = []
    for index, height in enumerate(heights.tolist()):
        ratio = float(height) / median
        if ratio < 0.55 or ratio > 1.75:
            outliers.append({"row_band_index": index, "height": round(float(height), 3), "median_ratio": round(ratio, 3)})
    return {
        "manual_review_required": bool(outliers),
        "reason": "row_height_outlier_detected" if outliers else "row_heights_within_tolerance",
        "median_height": round(median, 3),
        "min_height": round(float(np.min(heights)), 3),
        "max_height": round(float(np.max(heights)), 3),
        "outlier_count": len(outliers),
        "outliers": outliers,
    }


def _match_printed_header_topology(
    clusters: list[dict[str, Any]], contract: list[dict[str, Any]],
) -> tuple[dict[int, list[int]] | None, dict[str, Any]]:
    """Match per-column printed edges, allowing staggered merged group heights."""
    expected = {
        column: [index for index, edge in enumerate(contract) if column in edge["column_votes"]]
        for column in contract[-1]["column_votes"]
    }
    candidates = []
    rejected = []
    for end, cluster in enumerate(clusters):
        if not set(expected).issubset(cluster.get("column_votes", [])):
            continue
        actual = {
            column: [index for index, level in enumerate(clusters[:end + 1])
                     if column in level.get("column_votes", [])]
            for column in expected
        }
        mismatches = [
            {"column": column, "expected": len(edges), "observed": len(actual[column])}
            for column, edges in expected.items() if len(actual[column]) != len(edges)
        ]
        if mismatches:
            rejected.append({"body_cluster": end, "column_count_mismatches": mismatches})
            continue
        matches: dict[int, list[int]] = {}
        for column, edges in expected.items():
            for edge, observed in zip(edges, actual[column], strict=True):
                matches.setdefault(edge, []).append(observed)
        matches = {edge: sorted(set(indexes)) for edge, indexes in matches.items()}
        # Table top and body start are common physical boundaries. Internal
        # group edges can be at different heights in different column branches.
        if len(matches.get(0, [])) != 1 or matches.get(len(contract) - 1) != [end]:
            continue
        candidates.append({"body_cluster": end, "matches": matches})
    evidence = {"method": "printed_header_column_topology", "candidates": candidates,
                "rejected_body_candidates": rejected}
    if len(candidates) != 1:
        return None, evidence
    return candidates[0]["matches"], evidence


def _row_intersection_correct_ys(
    *,
    rectified_fax: np.ndarray,
    corrected_xs: list[float],
    template_ys: list[int],
    worksheet: Any,
) -> tuple[list[float] | None, dict[str, Any]]:
    if worksheet is None:
        raise ValueError("fax_row_worksheet_required")
    row_edges = master_order_form_template_service.validated_template_row_edges(worksheet)
    physical_plan = master_order_form_template_service.validated_body_row_plan(worksheet)
    dates = [entry["date"] for entry in physical_plan]
    calendar_start, calendar_end = hakodate_physical_menu_row_service.full_week_fax_period(
        date.fromisoformat(dates[0]), date.fromisoformat(dates[-1]))
    partial_period = dates[0] != calendar_start.isoformat() or dates[-1] != calendar_end.isoformat()
    if len(template_ys) != len(row_edges) or len(corrected_xs) != worksheet.max_column + 1:
        return None, {"used": False, "reason": "fax_row_canonical_axes_mismatch"}
    if any(not np.isfinite(value) for value in [*template_ys, *corrected_xs]) or any(
        right <= left for axis in (template_ys, corrected_xs) for left, right in zip(axis, axis[1:])
    ):
        return None, {"used": False, "reason": "fax_row_canonical_axes_mismatch"}
    header_contract = workbook_pdf_renderer.worksheet_header_boundary_contract(
        worksheet,
        header_edge_rows=tuple(range(
            master_order_form_template_service.HEADER_TOP_ROW, STEP_REVIEW_BODY_START_ROW,
        )),
        body_start_row=STEP_REVIEW_BODY_START_ROW,
    )
    if len(corrected_xs) < 2 or len(template_ys) < 2:
        return None, {"used": False, "reason": "insufficient_axes_for_row_intersection_match"}
    points, detection = _detect_table_intersections_for_row_axis(
        rectified_fax,
        corrected_xs=[float(value) for value in corrected_xs],
        template_ys=template_ys,
    )
    raw_y_clusters = _cluster_header_axis_values(points, "y", tolerance_px=18.0)
    raw_y_clusters, continuity = _join_observed_row_ruling_fragments(
        rectified_fax, points, raw_y_clusters, corrected_xs,
    )
    detection["ruling_continuity"] = continuity
    voted_y_clusters = _enrich_y_clusters_with_column_votes(
        points=points,
        y_clusters=raw_y_clusters,
        corrected_xs=[float(value) for value in corrected_xs],
    )
    detection["raw_fax_y_clusters"] = voted_y_clusters
    y_clusters = _filter_structural_y_clusters(voted_y_clusters)
    physical_matches, topology = _match_printed_header_topology(voted_y_clusters, header_contract)
    detection["header_topology"] = topology
    if physical_matches is None:
        return None, {"used": False, "reason": "fax_body_header_boundary_unresolved",
                      "header_boundary_contract": header_contract, **detection}
    matched_indexes = sorted({index for indexes in physical_matches.values() for index in indexes})
    body_cluster = voted_y_clusters[physical_matches[len(header_contract) - 1][0]]
    body_y = float(body_cluster["value"])
    matched_clusters = [voted_y_clusters[index] for index in matched_indexes]
    if any(float(cluster["value"]) < body_y and cluster not in matched_clusters for cluster in y_clusters):
        return None, {"used": False, "reason": "fax_body_header_boundary_unresolved" if partial_period else "fax_header_sequence_ambiguous", **detection}
    observed_header = {
        logical: float(np.median([voted_y_clusters[index]["value"] for index in indexes]))
        for logical, indexes in physical_matches.items()
    }
    logical_header = []
    header_sources = []
    for logical_index, boundary in enumerate(header_contract[:-1]):
        if boundary["worksheet_row"] not in master_order_form_template_service.TEMPLATE_HEADER_EDGE_ROWS:
            continue
        if logical_index in observed_header:
            value = observed_header[logical_index]
            source = "observed_printed_header_intersections"
            if len(physical_matches[logical_index]) > 1:
                source = "observed_staggered_column_header_median"
        else:
            before = max(index for index in observed_header if index < logical_index)
            after = min(index for index in observed_header if index > logical_index)
            ratio = (boundary["render_y"] - header_contract[before]["render_y"]) / (
                header_contract[after]["render_y"] - header_contract[before]["render_y"]
            )
            value = observed_header[before] + ratio * (observed_header[after] - observed_header[before])
            source = "canonical_relative_position_between_observed_header_boundaries"
        logical_header.append(value)
        header_sources.append({"worksheet_row": boundary["worksheet_row"], "y": value, "source": source})
    # Preserve every observed body band, including blank days; never fit body
    # cardinality to the menu count or synthesize missing body coordinates.
    body_clusters = [body_cluster, *(cluster for cluster in y_clusters if float(cluster["value"]) > body_y)]
    corrected = [*logical_header, *(float(cluster["value"]) for cluster in body_clusters)]
    if any(right <= left for left, right in zip(corrected, corrected[1:])):
        return None, {"used": False, "reason": "fax_header_sequence_ambiguous", **detection}
    if not physical_plan:
        return None, {"used": False, "reason": "fax_canonical_day_source_missing", **detection}
    observed_body_count = len(body_clusters) - 1
    day_source = {
        "source": "validated_generated_template_schema.week_menu_physical_row_plan",
        "worksheet": worksheet.title,
        "body_start_worksheet_row": STEP_REVIEW_BODY_START_ROW,
        "canonical_physical_row_count": len(physical_plan),
        "observed_physical_row_count": observed_body_count,
    }
    if not partial_period and observed_body_count != len(physical_plan):
        return None, {"used": False, "reason": "fax_physical_body_count_changed",
                      "canonical_day_source": day_source, **detection, "corrected_ys": corrected}
    canonical_date_boundaries = workbook_pdf_renderer.worksheet_date_column_boundary_indexes(
        worksheet, body_start_row=physical_plan[0]["worksheet_row"],
        body_end_row=physical_plan[-1]["worksheet_row"],
    )
    observed_date_boundaries = [
        index for index, cluster in enumerate(body_clusters) if 0 in cluster.get("column_votes", [])
    ]
    day_source["date_column_boundary_source"] = "actual_worksheet_renderer.merge_aware_borders.column_A"
    day_source["canonical_date_column_boundary_indexes"] = canonical_date_boundaries
    day_source["observed_date_column_boundary_indexes"] = observed_date_boundaries
    if dates != sorted(dates):
        return None, {"used": False, "reason": "fax_canonical_day_identity_ambiguous",
                      "canonical_day_source": day_source, **detection}
    # Actual day changes are mandatory; known weekday subdivisions are optional.
    day_boundaries = [0, *(index for index in range(1, len(dates)) if dates[index] != dates[index - 1]), len(dates)]
    if partial_period:
        try:
            day_boundaries = hakodate_physical_menu_row_service.resolve_partial_calendar_day_boundaries(
                physical_plan, canonical_date_boundaries, observed_date_boundaries, observed_body_count,
            )
        except ValueError as exc:
            return None, {"used": False, "reason": str(exc), "canonical_day_source": day_source,
                          **detection, "corrected_ys": corrected}
        first_day = (date.fromisoformat(dates[0]) - calendar_start).days
        offset = day_boundaries[first_day]
        canonical_date_boundaries = [edge + offset for edge in canonical_date_boundaries]
        day_source["target_body_row_offset"] = offset
        day_source["canonical_row_scope"] = "target_period"
        day_source["canonical_date_column_boundary_indexes"] = canonical_date_boundaries
    if not partial_period and (not set(day_boundaries).issubset(observed_date_boundaries) or set(observed_date_boundaries) - set(canonical_date_boundaries)):
        return None, {"used": False, "reason": "fax_date_column_physical_boundaries_changed",
                      "canonical_day_source": day_source,
                      "missing_date_column_boundary_indexes": sorted(set(day_boundaries) - set(observed_date_boundaries)),
                      "extra_date_column_boundary_indexes": sorted(set(observed_date_boundaries) - set(canonical_date_boundaries)),
                      **detection, "corrected_ys": corrected}
    target_day_boundaries = [0, *(index for index in range(1, len(dates)) if dates[index] != dates[index - 1]), len(dates)]
    offset = day_source.get("target_body_row_offset", 0)
    day_source["days"] = [
        {"date": dates[first], "first_body_row_index": first + offset, "stop_body_row_index": stop + offset,
         "first_worksheet_row": physical_plan[first]["worksheet_row"],
         "last_worksheet_row": physical_plan[stop - 1]["worksheet_row"]}
        for first, stop in zip(target_day_boundaries, target_day_boundaries[1:])
    ]
    date_subdivisions = [
        {"body_boundary_index": index, "date": dates[index - offset],
         "worksheet_row": physical_plan[index - offset]["worksheet_row"], "observed_y": float(cluster["value"]),
         "source": "canonical_rendered_weekday_or_date_cell_subdivision"}
        for index, cluster in enumerate(body_clusters)
        if index in canonical_date_boundaries and index in observed_date_boundaries and index not in day_boundaries
    ]
    structural_evidence = {
        "used": True,
        "reason": "observed_fax_boundaries_including_blank_bands",
        "body_start_cluster_index": matched_indexes[-1],
        "header_boundaries": header_sources,
        "header_boundary_contract": header_contract,
        "detected_body_band_count": observed_body_count,
        "body_day_boundary_indexes": day_boundaries,
        "canonical_day_source": day_source,
        "date_column_subdivision_boundaries": date_subdivisions,
    }
    evidence = {
        "used": False,
        "method": "full_table_intersection_structural_y_axis_correction",
        **detection,
        "raw_fax_y_cluster_count": len(raw_y_clusters),
        "fax_y_cluster_count": len(y_clusters),
        "template_y_count": len(template_ys),
        "intersection_points": points,
        "raw_fax_y_clusters": voted_y_clusters,
        "fax_y_clusters": y_clusters,
        "structural_match": structural_evidence,
    }
    if corrected is None:
        evidence["reason"] = structural_evidence.get("reason") if isinstance(structural_evidence, dict) else "row_y_match_failed"
        return None, evidence
    height_evidence = _row_height_outlier_evidence(corrected)
    evidence["row_height_quality"] = height_evidence
    evidence["corrected_ys"] = [round(float(value), 3) for value in corrected]
    evidence["y_offsets_px"] = []
    evidence["used"] = True
    if height_evidence.get("manual_review_required"):
        evidence["reason"] = "applied_with_row_height_manual_review_required"
        return corrected, evidence
    evidence["reason"] = "applied"
    return corrected, evidence


def _draw_line_extraction(rectified: np.ndarray) -> tuple[Image.Image, dict[str, Any]]:
    h_mask, v_mask = _split_line_masks(rectified)
    image = _bgr_to_rgb_image(rectified).convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    overlay = np.array(layer)
    overlay[h_mask > 0] = (255, 0, 0, 170)
    overlay[v_mask > 0] = (0, 80, 255, 170)
    composed = Image.alpha_composite(image, Image.fromarray(overlay, "RGBA")).convert("RGB")
    return composed, {
        "method": "rectified_fax_line_extraction",
        "horizontal_pixels": int(np.count_nonzero(h_mask)),
        "vertical_pixels": int(np.count_nonzero(v_mask)),
    }


def _single_cell_bbox(
    *,
    row_index: int,
    col_index: int,
    row_edges: list[float],
    column_edges: list[float],
) -> list[float]:
    from src.services.hakodate_grid_geometry import cell_bbox
    return cell_bbox(row_index=row_index, col_index=col_index, row_edges=row_edges, column_edges=column_edges)


def _step_review_worksheet_row_to_grid_index(worksheet_row: int, *, body_end_row: int = STEP_REVIEW_BODY_END_ROW) -> int | None:
    return master_order_form_template_service.template_row_to_grid_index(worksheet_row, body_end_row=body_end_row)


def _step_review_physical_row_map(worksheet: Any, *, row_count: int) -> dict[int, dict[str, Any]]:
    body_end_row = master_order_form_template_service.validated_body_end_row(worksheet, allow_static=True)
    if row_count != STEP_REVIEW_HEADER_BANDS + body_end_row - STEP_REVIEW_BODY_START_ROW + 1:
        raise ValueError("fax_physical_row_count_changed")
    rows: dict[int, dict[str, Any]] = {}
    last_date = ""
    for row_index in range(STEP_REVIEW_HEADER_BANDS, row_count):
        worksheet_row = STEP_REVIEW_BODY_START_ROW + (row_index - STEP_REVIEW_HEADER_BANDS)
        date_text = hakodate_assignment_service._normalize_slot_text(worksheet.cell(row=worksheet_row, column=1).value)  # noqa: SLF001
        if date_text and not hakodate_assignment_service._is_weekday_only(date_text):  # noqa: SLF001
            last_date = date_text
        rows[row_index] = {
            "worksheet_row": worksheet_row,
            "row_index": row_index,
            "date": date_text,
            "effective_date": last_date,
            "daypart": hakodate_assignment_service._normalize_slot_text(worksheet.cell(row=worksheet_row, column=2).value),  # noqa: SLF001
            "aux": hakodate_assignment_service._normalize_slot_text(worksheet.cell(row=worksheet_row, column=3).value),  # noqa: SLF001
            "menu_name": hakodate_assignment_service._normalize_slot_text(worksheet.cell(row=worksheet_row, column=4).value),  # noqa: SLF001
            "menu_key": hakodate_assignment_service._normalize_menu_key(worksheet.cell(row=worksheet_row, column=4).value),  # noqa: SLF001
        }
    return rows


def _step_review_draft_sheet_row_map(
    draft_sheet: dict[str, Any] | None, *, row_count: int,
    menu_body_row_indexes: list[int] | None = None,
) -> dict[int, dict[str, Any]]:
    if not isinstance(draft_sheet, dict):
        return {}
    fields = [str(field or "").strip() for field in (draft_sheet.get("fields") or [])]
    rows = [row for row in (draft_sheet.get("rows") or []) if isinstance(row, list)]
    if not fields or not rows:
        return {}
    if menu_body_row_indexes is None:
        raise ValueError("fax_menu_row_mapping_unresolved")
    if (
        len(menu_body_row_indexes) != len(rows)
        or any(type(value) is not int or value < 0 for value in menu_body_row_indexes)
        or any(b <= a for a, b in zip(menu_body_row_indexes, menu_body_row_indexes[1:]))
        or any(STEP_REVIEW_HEADER_BANDS + value >= row_count for value in menu_body_row_indexes)
    ):
        raise ValueError("fax_menu_row_mapping_invalid")
    field_index = {field: idx for idx, field in enumerate(fields) if field}
    date_idx = field_index.get("date_mmdd", field_index.get("date"))
    daypart_idx = field_index.get("daypart")
    menu_idx = field_index.get("menu", field_index.get("menu_name"))
    if date_idx is None or daypart_idx is None or menu_idx is None:
        return {}
    mapped: dict[int, dict[str, Any]] = {}
    last_date = ""
    for payload_row_index, row in enumerate(rows):
        row_index = STEP_REVIEW_HEADER_BANDS + menu_body_row_indexes[payload_row_index]
        worksheet_row = STEP_REVIEW_BODY_START_ROW + payload_row_index

        def _cell(index: int | None) -> str:
            if index is None or index >= len(row):
                return ""
            return hakodate_assignment_service._normalize_slot_text(row[index])  # noqa: SLF001

        date_text = _cell(date_idx)
        if date_text and not hakodate_assignment_service._is_weekday_only(date_text):  # noqa: SLF001
            last_date = date_text
        menu_name = _cell(menu_idx)
        mapped[row_index] = {
            "worksheet_row": worksheet_row,
            "row_index": row_index,
            "date": date_text,
            "effective_date": last_date or date_text,
            "daypart": _cell(daypart_idx),
            "aux": "",
            "menu_name": menu_name,
            "menu_key": hakodate_assignment_service._normalize_menu_key(menu_name),  # noqa: SLF001
        }
    return mapped


def _step_review_merged_or_single_cell_bbox(
    *,
    row_index: int,
    col_index: int,
    worksheet_row: int,
    worksheet_col: int,
    row_edges: list[float],
    column_edges: list[float],
    merged_cells: dict[tuple[int, int], dict[str, Any]],
    worksheet_grid_rows: dict[int, int] | None = None,
    body_end_row: int = STEP_REVIEW_BODY_END_ROW,
) -> tuple[list[float], dict[str, Any] | None]:
    merged = merged_cells.get((worksheet_row, worksheet_col))
    if not merged:
        return _single_cell_bbox(
            row_index=row_index,
            col_index=col_index,
            row_edges=row_edges,
            column_edges=column_edges,
        ), None
    if worksheet_grid_rows is not None:
        start_row_index = worksheet_grid_rows.get(int(merged["min_row"]))
        end_row_index = worksheet_grid_rows.get(int(merged["max_row"]))
    else:
        start_row_index = _step_review_worksheet_row_to_grid_index(int(merged["min_row"]), body_end_row=body_end_row)
        end_row_index = _step_review_worksheet_row_to_grid_index(int(merged["max_row"]), body_end_row=body_end_row)
    if start_row_index is None or end_row_index is None:
        raise ValueError("fax_merged_cell_row_mapping_unresolved")
    start_col_index = max(0, int(merged["min_col"]) - 1)
    end_col_index = max(0, int(merged["max_col"]) - 1)
    if (
        start_col_index >= len(column_edges) - 1
        or end_col_index >= len(column_edges) - 1
        or start_row_index >= len(row_edges) - 1
        or end_row_index >= len(row_edges) - 1
        or end_col_index < start_col_index
        or end_row_index < start_row_index
    ):
        raise ValueError("fax_merged_cell_bounds_invalid")
    return [
        float(column_edges[start_col_index]),
        float(row_edges[start_row_index]),
        float(column_edges[end_col_index + 1]),
        float(row_edges[end_row_index + 1]),
    ], dict(merged)


def _step_review_merge_regions_for_grid(
    worksheet: Any,
    *,
    row_edges: list[float],
    column_edges: list[float],
    quantity_columns: set[int] | None = None,
) -> list[dict[str, Any]]:
    quantity_columns = set(quantity_columns or set())
    body_end_row = master_order_form_template_service.validated_body_end_row(worksheet, allow_static=True)
    regions: list[dict[str, Any]] = []
    for merged_range in worksheet.merged_cells.ranges:
        min_col, min_row, max_col, max_row = range_boundaries(str(merged_range))
        start_row_index = _step_review_worksheet_row_to_grid_index(int(min_row), body_end_row=body_end_row)
        end_row_index = _step_review_worksheet_row_to_grid_index(int(max_row), body_end_row=body_end_row)
        if start_row_index is None or end_row_index is None:
            continue
        start_col_index = max(0, int(min_col) - 1)
        end_col_index = max(0, int(max_col) - 1)
        if (
            start_col_index >= len(column_edges) - 1
            or end_col_index >= len(column_edges) - 1
            or start_row_index >= len(row_edges) - 1
            or end_row_index >= len(row_edges) - 1
            or end_col_index < start_col_index
            or end_row_index < start_row_index
        ):
            continue
        regions.append(
            {
                "range": str(merged_range),
                "min_col": int(min_col),
                "min_row": int(min_row),
                "max_col": int(max_col),
                "max_row": int(max_row),
                "row_span": int(end_row_index - start_row_index + 1),
                "worksheet_row_span": int(max_row - min_row + 1),
                "col_span": int(max_col - min_col + 1),
                "start_col_index": start_col_index,
                "end_col_index": end_col_index,
                "start_row_index": start_row_index,
                "end_row_index": end_row_index,
                "bbox": [
                    float(column_edges[start_col_index]),
                    float(row_edges[start_row_index]),
                    float(column_edges[end_col_index + 1]),
                    float(row_edges[end_row_index + 1]),
                ],
                "is_quantity": any(
                    col_idx in quantity_columns
                    for col_idx in range(int(min_col), int(max_col) + 1)
                ),
            }
        )
    return regions


def _physical_internal_horizontal_lines(
    *,
    horizontal_line_mask: np.ndarray | None,
    row_edges: list[float],
    bbox: list[float],
    start_row_index: int,
    row_span: int,
    min_line_ratio: float = 0.65,
    search_px: int = 4,
) -> list[dict[str, Any]]:
    if horizontal_line_mask is None or row_span <= 1 or len(bbox) != 4:
        return []
    x0, _y0, x1, _y1 = [float(value) for value in bbox]
    width = max(1.0, float(x1 - x0))
    x_start = max(0, int(round(x0)))
    x_end = min(horizontal_line_mask.shape[1], int(round(x1)))
    if x_end <= x_start:
        return []
    hits: list[dict[str, Any]] = []
    for boundary_idx in range(start_row_index + 1, start_row_index + row_span):
        if boundary_idx >= len(row_edges):
            continue
        expected_y = int(round(float(row_edges[boundary_idx])))
        best_y = expected_y
        best_ratio = 0.0
        for y in range(max(0, expected_y - search_px), min(horizontal_line_mask.shape[0], expected_y + search_px + 1)):
            row = horizontal_line_mask[y : y + 1, x_start:x_end]
            if row.size == 0:
                continue
            ratio = float(row.sum() / 255.0) / width
            if ratio > best_ratio:
                best_ratio = ratio
                best_y = y
        if best_ratio >= min_line_ratio:
            hits.append(
                {
                    "boundary_row_index": int(boundary_idx),
                    "expected_y": round(float(row_edges[boundary_idx]), 3),
                    "detected_y": int(best_y),
                    "line_ratio": round(float(best_ratio), 4),
                }
            )
    return hits


def _match_axis_by_order(
    predicted: np.ndarray,
    detected: np.ndarray,
    *,
    max_distance: float,
) -> tuple[np.ndarray, dict[str, Any]]:
    if len(predicted) == 0 or len(detected) == 0:
        return np.zeros_like(predicted), {"matched": 0, "detected": int(len(detected))}
    pred_order = np.argsort(predicted)
    det_order = np.argsort(detected)
    predicted_sorted = predicted[pred_order]
    detected_sorted = detected[det_order]
    pairs: list[tuple[int, int, float]] = []
    for pi, p in enumerate(predicted_sorted):
        distances = np.abs(detected_sorted - p)
        di = int(np.argmin(distances))
        distance = float(distances[di])
        if distance <= max_distance:
            pairs.append((pi, di, distance))
    pairs.sort(key=lambda item: item[2])
    used_p: set[int] = set()
    used_d: set[int] = set()
    matched: list[tuple[float, float]] = []
    for pi, di, _distance in pairs:
        if pi in used_p or di in used_d:
            continue
        used_p.add(pi)
        used_d.add(di)
        matched.append((float(predicted_sorted[pi]), float(detected_sorted[di])))
    matched.sort(key=lambda item: item[0])
    if len(matched) < 2:
        return np.zeros_like(predicted), {"matched": len(matched), "detected": int(len(detected))}
    xp = np.array([p for p, _d in matched], dtype=np.float32)
    fp = np.array([d - p for p, d in matched], dtype=np.float32)
    offsets_sorted = np.interp(predicted_sorted, xp, fp)
    offsets_sorted = np.clip(offsets_sorted, -max_distance, max_distance)
    offsets = np.zeros_like(predicted)
    offsets[pred_order] = offsets_sorted.astype(np.float32)
    return offsets, {
        "matched": int(len(matched)),
        "detected": int(len(detected)),
        "mean_abs_offset": round(float(np.mean(np.abs(offsets))), 3),
        "max_abs_offset": round(float(np.max(np.abs(offsets))), 3),
    }


def _axis_identity_bounds(values: np.ndarray, idx: int) -> tuple[float, float]:
    if len(values) == 1:
        return float(values[idx] - 80.0), float(values[idx] + 80.0)
    if idx == 0:
        gap = float(values[1] - values[0])
        return float(values[0] - 0.55 * gap), float((values[0] + values[1]) / 2.0)
    if idx == len(values) - 1:
        gap = float(values[-1] - values[-2])
        return float((values[-2] + values[-1]) / 2.0), float(values[-1] + 0.55 * gap)
    return float((values[idx - 1] + values[idx]) / 2.0), float((values[idx] + values[idx + 1]) / 2.0)


def _nearest_line_positions_in_rectified(
    rectified_bgr: np.ndarray,
    xs: list[int],
    ys: list[int],
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    h_mask, v_mask = _split_line_masks(rectified_bgr)
    h_mask = cv2.dilate(h_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 3)), iterations=1)
    v_mask = cv2.dilate(v_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 9)), iterations=1)
    xs_arr = np.array(xs, dtype=np.float32)
    ys_arr = np.array(ys, dtype=np.float32)
    source_x = np.tile(xs_arr.reshape(1, -1), (len(ys), 1)).astype(np.float32)
    source_y = np.tile(ys_arr.reshape(-1, 1), (1, len(xs))).astype(np.float32)
    h_hits = 0
    v_hits = 0
    height, width = h_mask.shape[:2]

    def axis_band(values: list[int], idx: int, *, floor: int, cap: int, scale: float) -> int:
        if len(values) < 2:
            return floor
        gaps: list[float] = []
        if idx > 0:
            gaps.append(float(values[idx] - values[idx - 1]))
        if idx < len(values) - 1:
            gaps.append(float(values[idx + 1] - values[idx]))
        return int(max(floor, min(cap, min(gaps) * scale)))

    def fill_invalid_bands(values: np.ndarray, valid: np.ndarray) -> np.ndarray:
        out = values.copy()
        valid_indices = np.where(valid)[0]
        if len(valid_indices) == 0:
            return out
        all_indices = np.arange(values.shape[0], dtype=np.float32)
        for col in range(values.shape[1]):
            out[:, col] = np.interp(
                all_indices,
                valid_indices.astype(np.float32),
                values[valid_indices, col].astype(np.float32),
            )
        return out

    horizontal_valid = np.zeros(len(xs), dtype=bool)
    for col_idx, x in enumerate(xs):
        half_w = axis_band(xs, col_idx, floor=8, cap=42, scale=0.42)
        x0 = max(0, int(round(x)) - half_w)
        x1 = min(width, int(round(x)) + half_w + 1)
        roi = h_mask[:, x0:x1]
        if roi.size == 0:
            continue
        projection = roi.sum(axis=1) / 255.0
        detected = np.array(
            _clustered_projection_positions(
                projection,
                threshold_ratio=0.12,
                min_value=max(5.0, (x1 - x0) * 0.16),
            ),
            dtype=np.float32,
        )
        offsets, match_ev = _match_axis_by_order(ys_arr, detected, max_distance=34.0)
        if int(match_ev["matched"]) < max(3, len(ys) // 6):
            continue
        source_y[:, col_idx] = ys_arr + offsets
        horizontal_valid[col_idx] = True
        h_hits += int(match_ev["matched"])

    if horizontal_valid.any():
        source_y = fill_invalid_bands(source_y.T, horizontal_valid).T
        source_y = cv2.GaussianBlur(source_y.astype(np.float32), (3, 1), 0)

    vertical_valid = np.zeros(len(ys), dtype=bool)
    for row_idx, y in enumerate(ys):
        half_h = axis_band(ys, row_idx, floor=7, cap=28, scale=0.45)
        y0 = max(0, int(round(y)) - half_h)
        y1 = min(height, int(round(y)) + half_h + 1)
        roi = v_mask[y0:y1, :]
        if roi.size == 0:
            continue
        projection = roi.sum(axis=0) / 255.0
        detected = np.array(
            _clustered_projection_positions(
                projection,
                threshold_ratio=0.12,
                min_value=max(5.0, (y1 - y0) * 0.16),
            ),
            dtype=np.float32,
        )
        offsets, match_ev = _match_axis_by_order(xs_arr, detected, max_distance=48.0)
        if int(match_ev["matched"]) < max(3, len(xs) // 4):
            continue
        source_x[row_idx, :] = xs_arr + offsets
        vertical_valid[row_idx] = True
        v_hits += int(match_ev["matched"])

    if vertical_valid.any():
        source_x = fill_invalid_bands(source_x, vertical_valid)
        source_x = cv2.GaussianBlur(source_x.astype(np.float32), (1, 5), 0)

    for row_idx in range(source_x.shape[0]):
        for col_idx in range(source_x.shape[1]):
            lower, upper = _axis_identity_bounds(xs_arr, col_idx)
            source_x[row_idx, col_idx] = min(max(source_x[row_idx, col_idx], lower), upper)
        source_x[row_idx] = np.maximum.accumulate(source_x[row_idx])
    for col_idx in range(source_y.shape[1]):
        for row_idx in range(source_y.shape[0]):
            lower, upper = _axis_identity_bounds(ys_arr, row_idx)
            source_y[row_idx, col_idx] = min(max(source_y[row_idx, col_idx], lower), upper)
        source_y[:, col_idx] = np.maximum.accumulate(source_y[:, col_idx])
    return source_x, source_y, {
        "method": "fixed_template_grid_ordered_band_registration",
        "horizontal_hits": int(h_hits),
        "vertical_hits": int(v_hits),
        "horizontal_valid_bands": int(horizontal_valid.sum()),
        "vertical_valid_bands": int(vertical_valid.sum()),
        "grid_points": int(len(xs) * len(ys)),
        "template_horizontal_lines": int(len(ys)),
        "template_vertical_lines": int(len(xs)),
    }


def _vertical_line_span_evidence(
    vertical_mask: np.ndarray,
    *,
    x: int,
    y0: int,
    y1: int,
    band_count: int = 14,
) -> dict[str, Any]:
    height = max(1, int(y1 - y0))
    x0 = max(0, int(x) - 2)
    x1 = min(vertical_mask.shape[1], int(x) + 3)
    strip = vertical_mask[max(0, y0) : min(vertical_mask.shape[0], y1), x0:x1]
    if strip.size == 0:
        return {
            "coverage_ratio": 0.0,
            "hit_band_ratio": 0.0,
            "top_band_hit": False,
            "bottom_band_hit": False,
            "valid": False,
        }
    row_hits = (strip.sum(axis=1) / 255.0) >= 1.0
    coverage_ratio = float(row_hits.sum()) / float(height)
    bands = np.array_split(row_hits, max(1, int(band_count)))
    band_hits = [bool(band.size and band.any()) for band in bands]
    hit_band_ratio = float(sum(1 for hit in band_hits if hit)) / float(len(band_hits))
    top_band_hit = any(band_hits[:2])
    bottom_band_hit = any(band_hits[-2:])
    return {
        "coverage_ratio": round(coverage_ratio, 4),
        "hit_band_ratio": round(hit_band_ratio, 4),
        "top_band_hit": top_band_hit,
        "bottom_band_hit": bottom_band_hit,
        "valid": bool(hit_band_ratio >= 0.72 and top_band_hit and bottom_band_hit),
    }


def _detect_vertical_candidates(rectified_bgr: np.ndarray, table_bbox: list[int]) -> list[float]:
    _h_mask, v_mask = _split_line_masks(rectified_bgr)
    v_mask = cv2.dilate(v_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (2, 5)), iterations=1)
    x0, y0, x1, y1 = [int(round(v)) for v in table_bbox]
    roi = v_mask[max(0, y0) : min(v_mask.shape[0], y1), max(0, x0) : min(v_mask.shape[1], x1)]
    projection = roi.sum(axis=0) / 255.0
    xs = _clustered_projection_positions(
        projection,
        threshold_ratio=0.08,
        min_value=max(6.0, (y1 - y0) * 0.030),
    )
    candidates = [float(x0 + x) for x in xs]
    return [
        candidate
        for candidate in candidates
        if _vertical_line_span_evidence(
            v_mask,
            x=int(round(candidate)),
            y0=max(0, y0),
            y1=min(v_mask.shape[0], y1),
        )["valid"]
    ]


def _gap_order_match(template_xs: list[int], candidates: list[float]) -> tuple[list[float], dict[str, Any]]:
    expected_count = len(template_xs)
    if expected_count < 2:
        return [float(value) for value in template_xs], {"used": False, "reason": "not_enough_template_axes"}
    sorted_candidates = sorted(float(value) for value in candidates)
    if len(sorted_candidates) < expected_count:
        return [float(value) for value in template_xs], {
            "used": False,
            "reason": "candidate_count_less_than_template_count",
            "candidate_count": len(sorted_candidates),
            "template_count": expected_count,
        }
    template = np.array(template_xs, dtype=np.float32)
    template_gaps = np.diff(template)
    template_norm = template_gaps / max(1.0, float(template[-1] - template[0]))
    best_score = float("inf")
    best_indexes: tuple[int, ...] | None = None
    max_combinations = 250_000
    checked = 0
    if len(sorted_candidates) == expected_count:
        combinations_iter = [tuple(range(expected_count))]
    else:
        # The accepted pipeline keeps the detected outer frame fixed. Extra
        # vertical candidates are only allowed to be dropped inside the frame.
        combinations_iter = (
            (0, *middle, len(sorted_candidates) - 1)
            for middle in itertools.combinations(range(1, len(sorted_candidates) - 1), expected_count - 2)
        )
    for indexes in combinations_iter:
        checked += 1
        if checked > max_combinations:
            break
        selected = np.array([sorted_candidates[index] for index in indexes], dtype=np.float32)
        if not np.all(np.diff(selected) > 0):
            continue
        gaps = np.diff(selected)
        span = max(1.0, float(selected[-1] - selected[0]))
        norm = gaps / span
        score = float(np.mean(np.abs(norm - template_norm)))
        score += 0.0001 * abs(span - float(template[-1] - template[0])) / max(1.0, float(template[-1] - template[0]))
        if score < best_score:
            best_score = score
            best_indexes = indexes
    if best_indexes is None:
        return [float(value) for value in template_xs], {"used": False, "reason": "no_valid_gap_order_match"}
    selected_values = [sorted_candidates[index] for index in best_indexes]
    skipped_indexes = [index for index in range(len(sorted_candidates)) if index not in best_indexes]
    return selected_values, {
        "used": True,
        "selected_indexes": list(best_indexes),
        "skipped_indexes": skipped_indexes,
        "selected_values": [round(float(value), 3) for value in selected_values],
        "skipped_values": [round(float(sorted_candidates[index]), 3) for index in skipped_indexes],
        "score": round(best_score, 6),
    }


def _dedupe_close_line_candidates(candidates: list[float], *, min_gap_px: float = 58.0) -> list[float]:
    sorted_candidates = sorted(float(value) for value in candidates)
    if not sorted_candidates:
        return []
    groups: list[list[float]] = [[sorted_candidates[0]]]
    for value in sorted_candidates[1:]:
        if value - groups[-1][-1] < min_gap_px:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [float(group[0]) for group in groups]


def _post_menu_boundary_preserving_xs(
    *,
    worksheet: Any | None,
    matched_xs: list[float],
    fax_x_candidates: list[float],
    fax_template: dict[str, Any] | None = None,
) -> tuple[list[float], dict[str, Any]]:
    if worksheet is None:
        return matched_xs, {"used": False, "reason": "worksheet_unavailable"}
    col_count = worksheet.max_column
    if len(matched_xs) != col_count + 1:
        raise ValueError("hakodate_original_target_inputs_required")
    if col_count < 2:
        return matched_xs, {"used": False, "reason": "not_enough_columns"}
    slots = hakodate_assignment_service.canonical_generated_column_slots(fax_template, col_count=col_count)
    menu_col = _menu_column_from_slots(slots, worksheet)
    post_start_edge_index = int(menu_col)
    if post_start_edge_index <= 0 or post_start_edge_index >= len(matched_xs) - 1:
        return matched_xs, {
            "used": False,
            "reason": "post_menu_edge_out_of_range",
            "menu_worksheet_col": menu_col,
            "edge_count": len(matched_xs),
        }

    previous_edge = float(matched_xs[post_start_edge_index - 1])
    right_edge = float(matched_xs[-1])
    post_candidates = [
        float(value)
        for value in fax_x_candidates
        if previous_edge + 40.0 <= float(value) <= right_edge + 45.0
    ]
    deduped = _dedupe_close_line_candidates(post_candidates)
    required_count = len(matched_xs) - post_start_edge_index
    if len(deduped) < required_count:
        return matched_xs, {
            "used": False,
            "reason": "post_menu_candidate_count_shortfall",
            "menu_worksheet_col": menu_col,
            "required_count": required_count,
            "candidate_count": len(deduped),
            "candidates": [round(float(value), 3) for value in deduped],
        }

    # A full-height projection can also pick up repeated marks inside cells.
    # Match the printed header intersections before discarding any surplus.
    if len(deduped) == required_count:
        selected_post_edges = deduped
    else:
        supports = [
            [x for x in deduped if abs(x - edge) <= _COLUMN_INTERSECTION_TOLERANCE_PX]
            for edge in matched_xs[post_start_edge_index:]
        ]
        if (any(len(group) != 1 for group in supports)
                or len({group[0] for group in supports}) != required_count
                or supports[-1][0] != deduped[-1]):
            return matched_xs, {"used": False, "reason": "post_menu_boundaries_unresolved",
                                "candidate_count": len(deduped), "required_count": required_count}
        selected_post_edges = [group[0] for group in supports]
        if deduped[0] < selected_post_edges[0]:
            # Preserve the established leading quantity edge / absorbed remarks
            # layout only when it accounts for the entire surplus.
            if deduped[1:] != selected_post_edges:
                return matched_xs, {"used": False, "reason": "post_menu_boundaries_unresolved"}
            selected_post_edges = [*deduped[: required_count - 1], deduped[-1]]
    adjusted = [float(value) for value in matched_xs]
    adjusted[post_start_edge_index:] = [float(value) for value in selected_post_edges]
    if len(adjusted) != len(matched_xs) or not np.all(np.diff(np.array(adjusted, dtype=np.float32)) > 0):
        return matched_xs, {
            "used": False,
            "reason": "post_menu_adjustment_not_monotonic",
            "menu_worksheet_col": menu_col,
            "selected_post_edges": [round(float(value), 3) for value in selected_post_edges],
        }
    return adjusted, {
        "used": True,
        "menu_worksheet_col": menu_col,
        "post_start_edge_index": post_start_edge_index,
        "required_count": required_count,
        "candidate_count": len(deduped),
        "raw_candidates": [round(float(value), 3) for value in post_candidates],
        "deduped_candidates": [round(float(value), 3) for value in deduped],
        "selected_post_edges": [round(float(value), 3) for value in selected_post_edges],
        "previous_first_post_edge": round(float(matched_xs[post_start_edge_index]), 3),
        "adjusted_first_post_edge": round(float(adjusted[post_start_edge_index]), 3),
    }


def _align_axes(
    *,
    rectified_fax: np.ndarray,
    template_xs: list[int],
    template_ys: list[int],
    worksheet: Any,
    fax_template: dict[str, Any] | None = None,
    header_axis_override: dict[str, Any] | None = None,
    row_axis_override: dict[str, Any] | None = None,
    diagnostic_only: bool = False,
) -> tuple[list[float], list[float], dict[str, Any], Image.Image]:
    from src.services import ocr_row_recovery_service as recovery

    manual_header_xs = normalize_header_axis_override(
        header_axis_override, expected_count=len(template_xs), canvas_width=rectified_fax.shape[1],
    )
    if header_axis_override is not None and (manual_header_xs is None
            or header_axis_override["coordinate_space"].get("height") != rectified_fax.shape[0]):
        if diagnostic_only:
            return [], [], {
                "header_intersection_x_match": {"used": False, "diagnostic_only": True,
                    "reason": "header_axis_override_invalid", "corrected_xs": []},
                "row_intersection_y_match": {},
            }, Image.fromarray(cv2.cvtColor(rectified_fax, cv2.COLOR_BGR2RGB))
        raise ValueError("header_axis_override_invalid")
    table_bbox = [template_xs[0], template_ys[0], template_xs[-1], template_ys[-1]]
    if manual_header_xs is None:
        grid_evidence = {"method": "header_intersection_structural_x_axis_correction"}
        fax_x_candidates = _detect_vertical_candidates(rectified_fax, table_bbox)
        matched_xs = []
        x_match = {"used": False, "reason": "header_intersection_is_authoritative"}
        header_corrected_xs, header_x_match = _header_intersection_correct_xs(
            rectified_fax=rectified_fax, template_xs=template_xs, template_ys=template_ys,
        )
    else:
        grid_evidence = {"method": "operator_header_axis_override"}
        fax_x_candidates = []
        matched_xs = list(manual_header_xs)
        x_match = {"used": False, "reason": "operator_header_axis_preserved"}
        header_corrected_xs, header_x_match = manual_header_xs, {}
    if manual_header_xs is None and header_corrected_xs is not None:
        matched_xs, post_menu_x_match = _post_menu_boundary_preserving_xs(
            worksheet=worksheet, matched_xs=[float(value) for value in header_corrected_xs],
            fax_x_candidates=fax_x_candidates, fax_template=fax_template,
        )
        if post_menu_x_match.get("reason") == "post_menu_boundaries_unresolved":
            header_x_match = {**header_x_match, "used": False, "reason": post_menu_x_match["reason"],
                              "post_menu": post_menu_x_match}
            header_corrected_xs = None
    if manual_header_xs is None and header_corrected_xs is None:
        reason = str(header_x_match.get("reason") or "header_boundaries_unresolved")
        detected_xs = recovery.header_candidates(header_x_match)
        axis_image = _draw_axis_match(
            rectified_fax,
            template_xs=template_xs,
            template_ys=template_ys,
            fax_x_candidates=fax_x_candidates,
            matched_xs=detected_xs,
            adjusted_ys=[],
            header_x_match=header_x_match,
        )
        evidence = {
            "x_match": x_match,
            "header_intersection_x_match": header_x_match,
            "row_intersection_y_match": {},
            "post_menu_x_match": {"used": False, "reason": "header_axis_unresolved"},
            "grid": grid_evidence,
            "x_gaps": [round(float(b - a), 3) for a, b in zip(detected_xs, detected_xs[1:])],
            "y_gaps": [],
            "counts": {"template_x": len(template_xs), "aligned_x": len(detected_xs),
                       "template_y": len(template_ys), "aligned_y": 0},
        }
        if diagnostic_only:
            return detected_xs, [], evidence, axis_image
        raise ValueError(f"header_axis_unresolved:{reason}")
    if manual_header_xs is not None:
        matched_xs = [float(value) for value in manual_header_xs]
        header_x_match = {
            **(header_x_match if isinstance(header_x_match, dict) else {}),
            "used": True,
            "method": "operator_header_axis_override",
            "reason": "applied_operator_header_axis_override",
            "corrected_xs": list(matched_xs),
            "template_x_count": len(template_xs),
            "coordinate_space": {
                "mode": "template_canvas",
                "width": int(rectified_fax.shape[1]),
                "height": int(rectified_fax.shape[0]),
            },
        }
        post_menu_x_match = {"used": False, "reason": "operator_header_axis_preserved"}
    row_y_match = {}
    adjusted_ys = []
    try:
        if row_axis_override is not None:
            adjusted_ys, row_y_match = recovery.manual_match(
                row_axis_override,
                physical_plan=master_order_form_template_service.validated_body_row_plan(worksheet),
                week_value=master_order_form_template_service.validated_body_week_value(worksheet),
                header_bands=STEP_REVIEW_HEADER_BANDS,
                canvas_height=rectified_fax.shape[0], canvas_width=rectified_fax.shape[1],
            )
        else:
            row_corrected_ys, row_y_match = _row_intersection_correct_ys(
                rectified_fax=rectified_fax, corrected_xs=[float(value) for value in matched_xs],
                template_ys=template_ys, worksheet=worksheet,
            )
            if row_corrected_ys is None:
                raise ValueError(str(row_y_match.get("reason") or "fax_row_boundaries_unresolved"))
            adjusted_ys = list(row_corrected_ys)
    except ValueError as exc:
        if not diagnostic_only:
            raise
        row_y_match = {**row_y_match, "used": False, "reason": str(exc), "diagnostic_only": True}
        # Old authored coordinates remain visible even when their day mapping needs repair.
        if row_axis_override is not None:
            try:
                adjusted_ys = recovery.coordinates(row_axis_override, canvas_height=rectified_fax.shape[0])
            except ValueError:
                adjusted_ys = []
        elif isinstance(row_y_match.get("corrected_ys"), list):
            # Observed lines remain diagnostic candidates, never successful OCR input.
            adjusted_ys = list(row_y_match["corrected_ys"])
    if adjusted_ys:
        row_y_match["corrected_ys"] = list(adjusted_ys)
        row_y_match["row_height_quality"] = _row_height_outlier_evidence(adjusted_ys)
    axis_image = _draw_axis_match(
        rectified_fax,
        template_xs=template_xs,
        template_ys=template_ys,
        fax_x_candidates=fax_x_candidates,
        matched_xs=matched_xs,
        adjusted_ys=adjusted_ys,
        header_x_match=header_x_match,
    )
    evidence = {
        "x_match": x_match,
        "header_intersection_x_match": header_x_match,
        "row_intersection_y_match": row_y_match,
        "post_menu_x_match": post_menu_x_match,
        "grid": grid_evidence,
        "x_gaps": [round(float(b - a), 3) for a, b in zip(matched_xs, matched_xs[1:])],
        "y_gaps": [round(float(b - a), 3) for a, b in zip(adjusted_ys, adjusted_ys[1:])],
        "counts": {
            "template_x": len(template_xs),
            "aligned_x": len(matched_xs),
            "template_y": len(template_ys),
            "aligned_y": len(adjusted_ys),
        },
    }
    return matched_xs, adjusted_ys, evidence, axis_image


def _draw_axis_match(
    rectified_fax: np.ndarray,
    *,
    template_xs: list[int],
    template_ys: list[int],
    fax_x_candidates: list[float],
    matched_xs: list[float],
    adjusted_ys: list[float],
    header_x_match: dict[str, Any] | None = None,
) -> Image.Image:
    image = _bgr_to_rgb_image(rectified_fax).convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    y0, y1 = int(round(template_ys[0])), int(round(template_ys[-1]))
    x0, x1 = int(round(template_xs[0])), int(round(template_xs[-1]))
    for x in matched_xs:
        draw.line((int(round(x)), y0, int(round(x)), y1), fill=(0, 190, 0, 230), width=3)
    for y in adjusted_ys:
        draw.line((x0, int(round(y)), x1, int(round(y))), fill=(0, 190, 0, 210), width=2)
    return Image.alpha_composite(image, layer).convert("RGB")


def _draw_row_intersections_overlay(
    *,
    image: Image.Image,
    axis_evidence: dict[str, Any],
) -> Image.Image:
    match = axis_evidence.get("row_intersection_y_match") if isinstance(axis_evidence, dict) else {}
    if not isinstance(match, dict):
        return image
    points = match.get("intersection_points")
    if not isinstance(points, list):
        points = []
    clusters = match.get("fax_y_clusters")
    if not isinstance(clusters, list):
        clusters = []
    corrected_ys = match.get("corrected_ys")
    if not isinstance(corrected_ys, list):
        corrected_ys = []
    table_roi = match.get("table_roi")
    menu_roi = match.get("menu_roi")
    overlay = image.convert("RGBA")
    layer = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if isinstance(table_roi, list) and len(table_roi) == 4:
        x0, y0, x1, y1 = [int(round(float(value))) for value in table_roi]
        draw.rectangle([x0, y0, x1, y1], outline=(255, 140, 0, 150), width=4)
    if isinstance(menu_roi, list) and len(menu_roi) == 4:
        x0, y0, x1, y1 = [int(round(float(value))) for value in menu_roi]
        draw.rectangle([x0, y0, x1, y1], outline=(255, 140, 0, 240), width=6)
    for point in points:
        if not isinstance(point, dict):
            continue
        try:
            x = float(point["x"])
            y = float(point["y"])
        except (TypeError, ValueError, KeyError):
            continue
        draw.ellipse([x - 4, y - 4, x + 4, y + 4], outline=(255, 0, 0, 210), width=2)
    x_start = 0
    x_end = overlay.size[0]
    if isinstance(table_roi, list) and len(table_roi) == 4:
        x_start = int(round(float(table_roi[0])))
        x_end = int(round(float(table_roi[2])))
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        try:
            y = float(cluster.get("value"))
        except (TypeError, ValueError):
            continue
        vote_count = int(cluster.get("column_vote_count") or 0)
        width = 1 if vote_count < 4 else 3
        color = (255, 0, 0, 110) if vote_count < 4 else (255, 0, 0, 190)
        draw.line([x_start, y, x_end, y], fill=color, width=width)
    for raw_y in corrected_ys:
        try:
            y = float(raw_y)
        except (TypeError, ValueError):
            continue
        draw.line([0, y, overlay.size[0], y], fill=(0, 190, 70, 210), width=2)
    return Image.alpha_composite(overlay, layer).convert("RGB")


def _draw_merge_aware_grid(
    *,
    worksheet: Any,
    rectified_fax: np.ndarray,
    xs: list[float],
    ys: list[float],
    horizontal_line_mask: np.ndarray | None = None,
) -> tuple[Image.Image, dict[str, Any]]:
    image = _bgr_to_rgb_image(rectified_fax).convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    quantity_columns = hakodate_assignment_service._worksheet_quantity_column_indexes(worksheet)  # noqa: SLF001
    merge_regions = _step_review_merge_regions_for_grid(
        worksheet,
        row_edges=[float(value) for value in ys],
        column_edges=[float(value) for value in xs],
        quantity_columns=quantity_columns,
    )
    segments = hakodate_assignment_service._merge_aware_grid_line_segments(  # noqa: SLF001
        row_edges=[float(value) for value in ys],
        column_edges=[float(value) for value in xs],
        merge_regions=merge_regions,
    )
    for segment in segments:
        start = segment.get("start") or []
        end = segment.get("end") or []
        if len(start) != 2 or len(end) != 2:
            continue
        draw.line(
            (int(round(float(start[0]))), int(round(float(start[1]))), int(round(float(end[0]))), int(round(float(end[1])))),
            fill=(0, 180, 0, 230),
            width=2,
        )
    return Image.alpha_composite(image, layer).convert("RGB"), {
        "merge_region_count": len(merge_regions),
        "retained_merge_region_count": len(merge_regions),
        "physically_split_merge_region_count": 0,
        "physically_split_merge_regions": [],
        "merge_aware_segment_count": len(segments),
        "merged_ranges": [str(region.get("range") or "") for region in merge_regions],
    }


def _menu_column_from_slots(slots: list[dict[str, Any]], worksheet: Any) -> int:
    matches = [slot.get("worksheet_col_index") for slot in slots if slot.get("role") == "menu_name" and slot.get("canonical_source") == "facility_fax_template"]
    if len(matches) != 1 or type(matches[0]) is not int or not 0 < matches[0] <= worksheet.max_column:
        raise ValueError("hakodate_authored_menu_role_unresolved")
    return matches[0]


def canonical_target_semantics(regions: list[dict]) -> list[dict]:
    """Retain logical authority while excluding observed geometry and grid offsets."""
    keys = ("region_id", "sheet_cell", "worksheet_row", "worksheet_col", "role", "field", "field_label", "date", "daypart", "menu_name", "covered_sheet_cells")
    logical_keys = ("sheet_cell", "worksheet_row", "worksheet_col", "role", "field", "field_label", "date", "daypart", "menu_name")
    result = []
    for region in regions:
        if not isinstance(region, dict) or not isinstance(region.get("logical_targets"), list) or not region["logical_targets"]:
            raise ValueError("hakodate_logical_targets_required")
        if any(not isinstance(target, dict) for target in region["logical_targets"]):
            raise ValueError("hakodate_logical_targets_invalid")
        result.append({**{key: region.get(key) for key in keys}, "logical_targets": [{key: target.get(key) for key in logical_keys} for target in region["logical_targets"]]})
    return result


def canonical_logical_target_plan(*, worksheet: Any, fax_template: dict, draft_sheet: dict) -> list[dict[str, Any]]:
    """Select original logical cells once; geometry only attaches their observed bounds."""
    from src.services import master_order_form_template_service as master

    slots = hakodate_assignment_service.canonical_generated_column_slots(fax_template, col_count=worksheet.max_column)
    menu_col = _menu_column_from_slots(slots, worksheet)
    by_col = {slot["worksheet_col_index"]: slot for slot in slots}
    fields, rows = draft_sheet.get("fields"), draft_sheet.get("rows")
    physical_plan = master.validated_body_row_plan(worksheet)
    if not isinstance(fields, list) or not isinstance(rows, list) or not rows or len(rows) != len(physical_plan):
        raise ValueError("hakodate_draft_sheet_row_map_unresolved")
    roles = {}
    for role, names in (("date", {"date", "date_mmdd"}), ("daypart", {"daypart"}), ("menu", {"menu", "menu_name"})):
        matches = [i for i, field in enumerate(fields) if field in names]
        if len(matches) != 1:
            raise ValueError("hakodate_draft_sheet_row_map_unresolved")
        roles[role] = matches[0]
    merged_cells = hakodate_assignment_service._worksheet_merged_cell_map(worksheet)
    regions = {}
    for offset, row in enumerate(rows):
        if not isinstance(row, list) or len(row) <= max(roles.values()) or not isinstance(row[roles["menu"]], str) or not row[roles["menu"]].strip():
            raise ValueError("hakodate_physical_row_unresolved")
        worksheet_row = master.BODY_START_ROW + offset
        if hakodate_assignment_service._normalize_menu_key(worksheet.cell(worksheet_row, menu_col).value) != hakodate_assignment_service._normalize_menu_key(row[roles["menu"]]):
            raise ValueError("hakodate_physical_row_changed")
        physical = physical_plan[offset]
        draft_date = master._parse_menu_date(row[roles["date"]])
        if (draft_date is None or draft_date.isoformat() != physical["date"]
                or str(row[roles["daypart"]] or "").strip() != physical["daypart"]):
            raise ValueError("hakodate_physical_row_changed")
        for worksheet_col in range(menu_col + 1, worksheet.max_column + 1):
            slot = by_col.get(worksheet_col)
            if slot is None:
                raise ValueError("hakodate_authored_column_role_unresolved")
            sheet_cell = f"{get_column_letter(worksheet_col)}{worksheet_row}"
            merged = merged_cells.get((worksheet_row, worksheet_col))
            region_id = merged["range"] if merged else sheet_cell
            logical = {"sheet_cell": sheet_cell, "worksheet_row": worksheet_row, "worksheet_col": worksheet_col, "role": slot["role"], "field": slot["slot_name"], "field_label": slot["label"], "date": row[roles["date"]], "daypart": row[roles["daypart"]], "menu_name": hakodate_assignment_service._normalize_slot_text(row[roles["menu"]])}
            region = regions.setdefault(region_id, {**logical, "region_id": region_id, "merged_cell": merged, "physical_split_from_excel_merge": None, "logical_targets": [], "covered_sheet_cells": []})
            region["logical_targets"].append(logical)
            region["covered_sheet_cells"].append(sheet_cell)
    return list(regions.values())


def _post_menu_target_regions(
    *,
    worksheet: Any,
    column_edges: list[float],
    row_edges: list[float],
    fax_template: dict[str, Any] | None = None,
    horizontal_line_mask: np.ndarray | None = None,
    draft_sheet: dict[str, Any] | None = None,
    menu_body_row_indexes: list[int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    col_count = worksheet.max_column
    if len(column_edges) != col_count + 1 or draft_sheet is None:
        raise ValueError("hakodate_original_target_inputs_required")
    plan = canonical_logical_target_plan(worksheet=worksheet, fax_template=fax_template, draft_sheet=draft_sheet)
    slots = hakodate_assignment_service.canonical_generated_column_slots(fax_template, col_count=col_count)
    slot_by_col = {int(slot.get("worksheet_col_index") or 0): slot for slot in slots if isinstance(slot, dict)}
    menu_col = _menu_column_from_slots(slots, worksheet)
    canonical_target_cols = [
        col
        for col in range(menu_col + 1, col_count + 1)
        if str((slot_by_col.get(col) or {}).get("canonical_source") or "").strip() == "facility_fax_template"
        and (
            str((slot_by_col.get(col) or {}).get("role") or "").strip() in {"quantity", "note"}
            or str((slot_by_col.get(col) or {}).get("slot_name") or "").strip().startswith("qty.")
            or str((slot_by_col.get(col) or {}).get("slot_name") or "").strip() in {"note", "remarks"}
        )
    ]
    # The OCR target map is a geometric map: all physical cells to the right of
    # the menu column must stay visible to OCR.  Downstream sheet/materialization
    # logic decides how totals, notes, and helper columns aggregate.
    target_cols = list(range(menu_col + 1, col_count + 1))
    draft_row_map = _step_review_draft_sheet_row_map(
        draft_sheet, row_count=len(row_edges) - 1, menu_body_row_indexes=menu_body_row_indexes,
    )
    if draft_sheet is not None and not draft_row_map:
        raise ValueError("hakodate_draft_sheet_row_map_unresolved")
    worksheet_grid_rows = (
        {int(meta["worksheet_row"]): index for index, meta in draft_row_map.items()}
        if draft_sheet is not None else None
    )
    merged_cells = hakodate_assignment_service._worksheet_merged_cell_map(worksheet)  # noqa: SLF001
    by_region_id: dict[str, dict[str, Any]] = {}
    for planned_region in plan:
        for logical_target in planned_region["logical_targets"]:
            worksheet_row = logical_target["worksheet_row"]
            worksheet_col = logical_target["worksheet_col"]
            row_index = worksheet_grid_rows.get(worksheet_row)
            if row_index is None:
                raise ValueError("hakodate_draft_sheet_row_map_unresolved")
            col_index = worksheet_col - 1
            label = logical_target["field_label"]
            role = logical_target["role"]
            field = logical_target["field"]
            bbox, merged = _step_review_merged_or_single_cell_bbox(
                row_index=int(row_index),
                col_index=col_index,
                worksheet_row=worksheet_row,
                worksheet_col=worksheet_col,
                row_edges=row_edges,
                column_edges=column_edges,
                merged_cells=merged_cells,
                worksheet_grid_rows=worksheet_grid_rows,
            )
            sheet_cell = f"{get_column_letter(worksheet_col)}{worksheet_row}"
            physical_split_from_excel_merge: dict[str, Any] | None = None
            region_id = str(merged.get("range") if merged else sheet_cell)
            logical_target = {
                **logical_target,
                "grid_row_index": int(row_index),
                "grid_col_index": col_index,
            }
            if region_id not in by_region_id:
                by_region_id[region_id] = {
                    "region_id": region_id,
                    "sheet_cell": sheet_cell,
                    "worksheet_row": worksheet_row,
                    "worksheet_col": worksheet_col,
                    "grid_row_index": int(row_index),
                    "grid_col_index": col_index,
                    "role": role,
                    "field": field,
                    "field_label": label,
                    "date": logical_target["date"],
                    "daypart": logical_target["daypart"],
                    "menu_name": logical_target["menu_name"],
                    "bbox": bbox,
                    "merged_cell": merged,
                    "physical_split_from_excel_merge": physical_split_from_excel_merge,
                    "logical_targets": [],
                    "covered_sheet_cells": [],
                }
            region = by_region_id[region_id]
            region["logical_targets"].append(logical_target)
            if sheet_cell not in region["covered_sheet_cells"]:
                region["covered_sheet_cells"].append(sheet_cell)
    regions = list(by_region_id.values())
    label_counts: dict[str, int] = {}
    for region in regions:
        label = str(region.get("field_label") or "")
        label_counts[label] = label_counts.get(label, 0) + max(1, len(region.get("logical_targets") or []))
    return regions, {
        "target_rule": TARGET_RULE,
        "menu_worksheet_col": menu_col,
        "target_worksheet_cols": target_cols,
        "canonical_target_worksheet_cols": canonical_target_cols,
        "template_column_restricted": False,
        "target_selection_mode": "all_physical_columns_right_of_menu",
        "row_source": "draft_sheet" if draft_row_map else "worksheet",
        "blank_menu_row_count": 0,
        "region_count": len(regions),
        "logical_target_count": sum(len(region.get("logical_targets") or []) for region in regions),
        "label_counts": label_counts,
        "physical_split_excel_merge_count": 0,
        "physical_split_excel_merge_ranges": [],
    }


def _draw_target_regions(
    *,
    grid_overlay: Image.Image,
    regions: list[dict[str, Any]],
) -> Image.Image:
    image = grid_overlay.convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = ImageFont.load_default()
    for region in regions:
        polygon = region.get("display_polygon") if isinstance(region.get("display_polygon"), list) else region.get("polygon")
        polygon_points: list[tuple[int, int]] = []
        if isinstance(polygon, list) and len(polygon) >= 4:
            try:
                polygon_points = [
                    (int(round(float(point[0]))), int(round(float(point[1]))))
                    for point in polygon
                    if isinstance(point, (list, tuple)) and len(point) >= 2
                ]
            except Exception:
                polygon_points = []
        if len(polygon_points) >= 4:
            cx = int(round(sum(point[0] for point in polygon_points) / len(polygon_points)))
            cy = int(round(sum(point[1] for point in polygon_points) / len(polygon_points)))
            draw.line(polygon_points + [polygon_points[0]], fill=(0, 120, 255, 150), width=1, joint="curve")
            draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=(255, 255, 255, 230))
            draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(255, 0, 0, 255))
            label = str(region.get("field_label") or "")
            if label:
                draw.text((cx + 5, cy - 5), label[:8], fill=(220, 0, 0, 210), font=font)
            continue
        box = region.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            continue
        x0, y0, x1, y1 = [int(round(float(value))) for value in box]
        cx = int(round((x0 + x1) / 2.0))
        cy = int(round((y0 + y1) / 2.0))
        draw.rectangle((x0, y0, x1, y1), outline=(0, 120, 255, 150), width=1)
        draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=(255, 255, 255, 230))
        draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(255, 0, 0, 255))
        label = str(region.get("field_label") or "")
        if label:
            draw.text((cx + 5, cy - 5), label[:8], fill=(220, 0, 0, 210), font=font)
    return Image.alpha_composite(image, layer).convert("RGB")


def build_hakodate_step_review_for_manifest_item(
    *,
    item: dict[str, Any],
    page: int,
    output_dir: Path,
    render_width: int = 1864,
) -> tuple[HakodateStepReviewResult, dict[str, Image.Image]]:
    facility_code = str(item["facility_code"])
    order_id = str(item["order_id"])
    existing_step2 = cv2.imread(item["step2_png"])
    if existing_step2 is None:
        raise ValueError(f"step2 canvas not found: {item['step2_png']}")
    canvas_height, canvas_width = existing_step2.shape[:2]
    template = render_template_pdf_to_canvas(item["template_pdf"], width=canvas_width, height=canvas_height)
    template_xs, template_ys, _all_xs, _all_ys = resolve_template_axes_from_manifest_or_image(
        item=item,
        template_image=template,
        manifest_template_bbox=item["template_bbox"],
    )
    week_sheet_name = str(item.get("week_sheet_name") or WEEK_SHEET_NAME).strip() or WEEK_SHEET_NAME
    from src.services import hakodate_cell_ocr_batch_service as batch
    fax_template = captured_fax_template(item, facility_code)
    if type(page) is not int or page != fax_template["page"]:
        raise ValueError("geometry_template_page_mismatch")
    draft_sheet = item.get("original_physical_draft")
    if not isinstance(draft_sheet, dict):
        raise ValueError("hakodate_original_draft_required")
    worksheet = hakodate_assignment_service._worksheet_for_manifest_structure_template(  # noqa: SLF001
        item=item,
        facility_id=facility_code,
        week_sheet_name=week_sheet_name,
    )
    quad_px, quad_source, quad_estimate = resolve_fixed_quad_px_for_manifest_item(item, render_width=render_width, page=page)
    registration, step_images_np = build_fixed_quad_template_registration(
        facility_code=facility_code,
        order_id=order_id,
        fax_pdf=item["fax_pdf"],
        template_pdf=item["template_pdf"],
        quad_px=quad_px,
        manifest_template_bbox=item["template_bbox"],
        canvas_width=canvas_width,
        canvas_height=canvas_height,
        render_width=render_width,
        quad_source=quad_source,
        output_dir=None,
        template_axes_x=template_xs,
        template_axes_y=template_ys,
        template_workbook_path=item.get("template_xlsx"),
        template_sheet_name=item.get("template_sheet_name"),
        page=page,
    )
    original = render_pdf_page_to_bgr(item["fax_pdf"], width=render_width, page=page)
    # step2 image contains the red bbox annotation. Rebuild the raw rectified FAX
    # by using the accepted registration service's output dimensions and quad.
    table_bbox = registration.template_outer_grid_bbox_used
    rectified_quad_points = _bbox_quad_points(table_bbox)

    raw_rectified = rectify_fax_to_template_grid(
        original,
        quad_px=quad_px,
        table_bbox=table_bbox,
        canvas_width=canvas_width,
        canvas_height=canvas_height,
    )
    raw_rectified, ruling_slant = prepare_rectified_ruling_canvas(
        raw_rectified, table_bbox=table_bbox, row_axis_override=item.get("row_axis_override"),
    )
    horizontal_line_mask, _vertical_line_mask = _split_line_masks(raw_rectified)
    line_extraction, line_evidence = _draw_line_extraction(raw_rectified)
    aligned_xs, aligned_ys, axis_evidence, axis_match_image = _align_axes(
        rectified_fax=raw_rectified,
        template_xs=template_xs,
        template_ys=template_ys,
        worksheet=worksheet,
        fax_template=fax_template,
        header_axis_override=item.get("header_axis_override") if isinstance(item.get("header_axis_override"), dict) else None,
        row_axis_override=item.get("row_axis_override") if isinstance(item.get("row_axis_override"), dict) else None,
    )
    grid_overlay, merge_evidence = _draw_merge_aware_grid(
        worksheet=worksheet,
        rectified_fax=raw_rectified,
        xs=aligned_xs,
        ys=aligned_ys,
        horizontal_line_mask=horizontal_line_mask,
    )
    target_regions, target_evidence = _post_menu_target_regions(
        worksheet=worksheet,
        column_edges=[float(value) for value in aligned_xs],
        row_edges=[float(value) for value in aligned_ys],
        fax_template=fax_template,
        horizontal_line_mask=horizontal_line_mask,
        draft_sheet=draft_sheet,
        menu_body_row_indexes=resolve_fax_menu_row_indexes(draft_sheet, axis_evidence["row_intersection_y_match"]),
    )
    batch.validate_original_target_plan(item, target_regions)
    target_overlay = _draw_target_regions(
        grid_overlay=grid_overlay,
        regions=target_regions,
    )
    target_overlay = _draw_row_intersections_overlay(image=target_overlay, axis_evidence=axis_evidence)
    source_template = _source_template_name(facility_code, configured_input=item["configured_input"])
    axis_evidence = {
        **axis_evidence,
        "ruling_slant_before_detection": ruling_slant,
        "line_extraction": line_evidence,
        "merge": merge_evidence,
        "target": target_evidence,
        "quad_estimate": quad_estimate,
    }
    details = [
        f"source_template={source_template}",
        f"target_rule={TARGET_RULE}",
        f"targets={target_evidence['region_count']} logical={target_evidence['logical_target_count']} cols={target_evidence['target_worksheet_cols']}",
        "quad markers: source on STEP1, mapped target corners on STEP2-STEP6",
    ]
    images = {
        "step1": _make_review_canvas(
            title="STEP1 original FAX + accepted 4 points",
            facility_code=facility_code,
            order_id=order_id,
            image=_bgr_to_rgb_image(step_images_np["step1"]),
            details=details,
        ),
        "step2": _make_review_canvas(
            title="STEP2 FAX rectified by accepted 4 points",
            facility_code=facility_code,
            order_id=order_id,
            image=_draw_quad_points(_bgr_to_rgb_image(step_images_np["step2"]), rectified_quad_points, prefix="Q"),
            details=details,
        ),
        "step3": _make_review_canvas(
            title="STEP3 extracted FAX lines on rectified FAX",
            facility_code=facility_code,
            order_id=order_id,
            image=_draw_quad_points(line_extraction, rectified_quad_points, prefix="Q"),
            details=details,
        ),
        "step4": _make_review_canvas(
            title="STEP4 final adopted axes only (green)",
            facility_code=facility_code,
            order_id=order_id,
            image=_draw_quad_points(axis_match_image, rectified_quad_points, prefix="Q"),
            details=details,
        ),
        "step5": _make_review_canvas(
            title="STEP5 rectified FAX + merge-aware green grid",
            facility_code=facility_code,
            order_id=order_id,
            image=_draw_quad_points(grid_overlay, rectified_quad_points, prefix="Q"),
            details=details,
        ),
        "step6": _make_review_canvas(
            title="STEP6 post-menu target cells: red centers, blue boxes",
            facility_code=facility_code,
            order_id=order_id,
            image=_draw_quad_points(target_overlay, rectified_quad_points, prefix="Q"),
            details=details,
        ),
    }
    case_dir = output_dir / f"{page:02d}_{facility_code}_{order_id}"
    case_dir.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, str] = {}
    for key, image in images.items():
        path = case_dir / f"{key}.png"
        image.save(path)
        outputs[key] = str(path)
    regions_path = case_dir / "target_regions.json"
    regions_path.write_text(json.dumps(target_regions, ensure_ascii=False, indent=2), encoding="utf-8")
    outputs["target_regions"] = str(regions_path)
    return (
        HakodateStepReviewResult(
            page=page,
            facility_code=facility_code,
            order_id=order_id,
            fax_pdf=str(item["fax_pdf"]),
            template_pdf=str(item["template_pdf"]),
            source_template=source_template,
            target_rule=TARGET_RULE,
            target_worksheet_cols=list(target_evidence["target_worksheet_cols"]),
            region_count=int(target_evidence["region_count"]),
            logical_target_count=int(target_evidence["logical_target_count"]),
            label_counts=dict(target_evidence["label_counts"]),
            axis_evidence=axis_evidence,
            outputs=outputs,
        ),
        images,
    )


def build_all_facility_hakodate_step_review_pdfs(
    *,
    manifest_path: Path,
    output_dir: Path,
    render_width: int = 1864,
) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = manifest.get("results") if isinstance(manifest, dict) else manifest
    if not isinstance(items, list):
        raise ValueError("manifest results are missing")
    output_dir.mkdir(parents=True, exist_ok=True)
    pages_by_step: dict[str, list[Image.Image]] = {f"step{idx}": [] for idx in range(1, 7)}
    results: list[dict[str, Any]] = []
    for item in items:
        from src.services import hakodate_cell_ocr_batch_service as batch
        page = captured_fax_template(item, str(item["facility_code"]))["page"]
        result, images = build_hakodate_step_review_for_manifest_item(
            item=item,
            page=page,
            output_dir=output_dir,
            render_width=render_width,
        )
        for key, image in images.items():
            pages_by_step[key].append(image)
        results.append(asdict(result))
    pdfs: dict[str, str] = {}
    names = {
        "step1": "step1_original_fax_accepted_quad_all14.pdf",
        "step2": "step2_rectified_fax_by_accepted_quad_all14.pdf",
        "step3": "step3_extracted_fax_lines_all14.pdf",
        "step4": "step4_final_adopted_axes_only_all14.pdf",
        "step5": "step5_rectified_merge_aware_grid_all14.pdf",
        "step6": "step6_post_menu_target_red_points_all14.pdf",
    }
    for key, pages in pages_by_step.items():
        pdf_path = output_dir / names[key]
        _write_pdf_from_pages(pages, pdf_path)
        pdfs[key] = str(pdf_path)
    summary = {
        "count": len(results),
        "target_rule": TARGET_RULE,
        "pdfs": pdfs,
        "results": results,
    }
    summary_path = output_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
