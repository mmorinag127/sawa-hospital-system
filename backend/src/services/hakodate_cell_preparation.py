"""Prepare OCR cells and reject destructive row dewarping."""
from __future__ import annotations

from typing import Any
import cv2
import numpy as np
from src.services import hakodate_ocr_evidence_service


def _dark_horizontal_band_score(
    image_bgr: np.ndarray,
    *,
    xs: list[float],
    ys: list[float],
) -> dict[str, float | int]:
    if image_bgr.size == 0:
        return {"row_count": 0, "max_ratio": 0.0, "thick_band_count": 0, "window_thick_band_count": 0}
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY) if image_bgr.ndim == 3 else image_bgr
    height, width = gray.shape[:2]
    x0 = max(0, min(width - 1, int(round(float(min(xs))))))
    x1 = min(width, max(x0 + 1, int(round(float(max(xs))))))
    y0 = max(0, min(height - 1, int(round(float(min(ys))))))
    y1 = min(height, max(y0 + 1, int(round(float(max(ys))))))
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return {"row_count": 0, "max_ratio": 0.0, "thick_band_count": 0, "window_thick_band_count": 0}

    def count_thick_bands(dark_ratio: np.ndarray, *, threshold: float) -> int:
        thick_rows = dark_ratio >= threshold
        count = 0
        run_length = 0
        for is_thick in thick_rows.tolist():
            if is_thick:
                run_length += 1
                continue
            if run_length >= 4:
                count += 1
            run_length = 0
        if run_length >= 4:
            count += 1
        return count

    dark_ratio = (roi < 80).sum(axis=1).astype(np.float32) / max(1, roi.shape[1])
    thick_band_count = count_thick_bands(dark_ratio, threshold=0.42)
    window_thick_band_count = 0
    max_window_ratio = 0.0
    window_count = min(12, max(1, roi.shape[1] // 80))
    window_edges = np.linspace(0, roi.shape[1], window_count + 1, dtype=np.int32)
    for left, right in zip(window_edges[:-1], window_edges[1:]):
        if right <= left:
            continue
        window = roi[:, int(left) : int(right)]
        if window.size == 0:
            continue
        window_ratio = (window < 80).sum(axis=1).astype(np.float32) / max(1, window.shape[1])
        max_window_ratio = max(max_window_ratio, float(window_ratio.max(initial=0.0)))
        window_thick_band_count += count_thick_bands(window_ratio, threshold=0.42)
    return {
        "row_count": int(roi.shape[0]),
        "max_ratio": round(float(dark_ratio.max(initial=0.0)), 4),
        "max_window_ratio": round(max_window_ratio, 4),
        "thick_band_count": int(thick_band_count),
        "window_thick_band_count": int(window_thick_band_count),
    }


def _reject_destructive_row_dewarp(
    *,
    source_bgr: np.ndarray,
    candidate_bgr: np.ndarray,
    xs: list[float],
    ys: list[float],
) -> dict[str, Any] | None:
    source_score = _dark_horizontal_band_score(source_bgr, xs=xs, ys=ys)
    candidate_score = _dark_horizontal_band_score(candidate_bgr, xs=xs, ys=ys)
    source_bands = int(source_score.get("thick_band_count") or 0)
    candidate_bands = int(candidate_score.get("thick_band_count") or 0)
    source_window_bands = int(source_score.get("window_thick_band_count") or 0)
    candidate_window_bands = int(candidate_score.get("window_thick_band_count") or 0)
    if candidate_bands >= source_bands + 2 or candidate_window_bands >= source_window_bands + 2:
        return {
            "reason": "row_dewarp_destructive_dark_band_rejected",
            "source_dark_band_score": source_score,
            "candidate_dark_band_score": candidate_score,
        }
    return None


def _normalize_digits(value: object) -> str:
    return hakodate_ocr_evidence_service.normalize_ocr_value(value)


def _safe_int_box(
    box: list[float],
    *,
    width: int,
    height: int,
    margin_ratio: float,
) -> tuple[int, int, int, int] | None:
    if not isinstance(box, list) or len(box) != 4:
        return None
    try:
        x0, y0, x1, y1 = [float(value) for value in box]
    except Exception:
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    margin_x = (x1 - x0) * max(0.0, min(margin_ratio, 0.35))
    margin_y = (y1 - y0) * max(0.0, min(margin_ratio, 0.35))
    ix0 = max(0, min(width, int(round(x0 + margin_x))))
    iy0 = max(0, min(height, int(round(y0 + margin_y))))
    ix1 = max(0, min(width, int(round(x1 - margin_x))))
    iy1 = max(0, min(height, int(round(y1 - margin_y))))
    if ix1 <= ix0 or iy1 <= iy0:
        return None
    return ix0, iy0, ix1, iy1


def _expanded_cell_box(
    box: list[float],
    *,
    width: int,
    height: int,
    pad_x_px: int,
    pad_y_px: int,
) -> tuple[int, int, int, int] | None:
    if not isinstance(box, list) or len(box) != 4:
        return None
    try:
        x0, y0, x1, y1 = [float(value) for value in box]
    except Exception:
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    pad_x = max(0, min(int(pad_x_px), 24))
    pad_y = max(0, min(int(pad_y_px), 24))
    ix0 = max(0, min(width, int(np.floor(x0 - pad_x))))
    iy0 = max(0, min(height, int(np.floor(y0 - pad_y))))
    ix1 = max(0, min(width, int(np.ceil(x1 + pad_x))))
    iy1 = max(0, min(height, int(np.ceil(y1 + pad_y))))
    if ix1 <= ix0 or iy1 <= iy0:
        return None
    return ix0, iy0, ix1, iy1


def _erase_known_cell_frame(
    gray: np.ndarray,
    *,
    cell_box: list[float],
    crop_box: tuple[int, int, int, int],
) -> np.ndarray:
    crop_x0, crop_y0, _crop_x1, _crop_y1 = crop_box
    x0, y0, x1, y1 = [float(value) for value in cell_box]
    rel_x0 = int(round(x0 - crop_x0))
    rel_y0 = int(round(y0 - crop_y0))
    rel_x1 = int(round(x1 - crop_x0))
    rel_y1 = int(round(y1 - crop_y0))
    height, width = gray.shape[:2]
    thickness = max(4, int(round(min(max(1, x1 - x0), max(1, y1 - y0)) * 0.075)))
    erased = gray.copy()

    def fill_rect(rx0: int, ry0: int, rx1: int, ry1: int) -> None:
        ax0 = max(0, min(width, rx0))
        ay0 = max(0, min(height, ry0))
        ax1 = max(0, min(width, rx1))
        ay1 = max(0, min(height, ry1))
        if ax1 > ax0 and ay1 > ay0:
            erased[ay0:ay1, ax0:ax1] = 255

    fill_rect(rel_x0 - thickness, rel_y0 - thickness, rel_x1 + thickness, rel_y0 + thickness)
    fill_rect(rel_x0 - thickness, rel_y1 - thickness, rel_x1 + thickness, rel_y1 + thickness)
    fill_rect(rel_x0 - thickness, rel_y0 - thickness, rel_x0 + thickness, rel_y1 + thickness)
    fill_rect(rel_x1 - thickness, rel_y0 - thickness, rel_x1 + thickness, rel_y1 + thickness)
    return erased


def _remove_small_noise_only(gray: np.ndarray) -> np.ndarray:
    _threshold, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    ink = 255 - binary
    num_labels, labels, stats, _centroids = cv2.connectedComponentsWithStats(ink, connectivity=8)
    cleaned = gray.copy()
    for label in range(1, num_labels):
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area < 5:
            cleaned[labels == label] = 255
    return cleaned
