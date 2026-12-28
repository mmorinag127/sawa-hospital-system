"""Render recognition evidence without changing the source."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from PIL import Image, ImageDraw, ImageFont


def _load_overlay_font(size: int = 18) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
        "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            if Path(path).exists():
                return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _draw_text_safe(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    *,
    fill: tuple[int, int, int, int],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> None:
    try:
        draw.text(xy, text, fill=fill, font=font)
    except Exception:
        fallback = text.encode("ascii", "ignore").decode("ascii") or "?"
        draw.text(xy, fallback, fill=fill, font=font)


def draw_ocr_results_overlay(
    *,
    target_overlay: Image.Image,
    ocr_regions: list[dict[str, Any]],
) -> Image.Image:
    image = target_overlay.convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = _load_overlay_font(20)
    for region in ocr_regions:
        value = str(region.get("ocr_normalized") or region.get("ocr_text") or "").strip()
        if not value:
            continue
        box = region.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            continue
        x0, y0, x1, y1 = [int(round(float(value))) for value in box]
        if region.get("fax_call_id"):
            note = region.get("role") == "note"
            height, width = y1-y0, x1-x0
            size = max(10, min(23, int(height*.59)))
            limit = width * (.37 if note else .32)
            while True:
                face = _load_overlay_font(size)
                if size <= 15 or draw.textlength(value.splitlines()[0][:48], font=face) <= limit:
                    break
                size -= 1
            label = value.splitlines()[0][:48]
            clipped = label != value
            while label and draw.textlength(label + ("…" if clipped else ""), font=face) > limit:
                label, clipped = label[:-1], True
            if clipped:
                label += "…"
            draw.text((x1-5, y0+height*.43), label, font=face, anchor="rm", fill=(0,56,227,232))
            continue
        cx = int(round((x0 + x1) / 2.0))
        cy = int(round((y0 + y1) / 2.0))
        label = value[:12]
        try:
            text_box = draw.textbbox((0, 0), label, font=font)
            text_w = max(1, text_box[2] - text_box[0])
            text_h = max(1, text_box[3] - text_box[1])
        except Exception:
            text_w = 28
            text_h = 20
        tx0 = min(max(cx + 12, 0), max(0, image.width - text_w - 1))
        ty0 = min(max(cy - text_h - 8, 0), max(0, image.height - text_h - 1))
        _draw_text_safe(draw, (tx0, ty0), label, fill=(220, 0, 0, 255), font=font)
    return Image.alpha_composite(image, layer).convert("RGB")


def _accepted_header_intersection_points(axis_evidence: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(axis_evidence, dict):
        return []
    match = axis_evidence.get("header_intersection_x_match")
    if not isinstance(match, dict):
        return []
    points = match.get("header_intersection_points")
    if not isinstance(points, list):
        return []
    if not match.get("used"):
        return [point for point in points if isinstance(point, dict)]
    x_clusters = match.get("fax_x_clusters")
    y_clusters = match.get("fax_y_clusters")
    if not isinstance(x_clusters, list) or not isinstance(y_clusters, list):
        return [point for point in points if isinstance(point, dict)]

    accepted_x_point_indexes: set[int] = set()
    for cluster in x_clusters:
        if not isinstance(cluster, dict):
            continue
        for point_index in cluster.get("point_indexes") or []:
            try:
                accepted_x_point_indexes.add(int(point_index))
            except Exception:
                continue

    accepted_y_point_indexes: set[int] = set()
    for cluster in y_clusters:
        if not isinstance(cluster, dict):
            continue
        for point_index in cluster.get("point_indexes") or []:
            try:
                accepted_y_point_indexes.add(int(point_index))
            except Exception:
                continue

    accepted: list[dict[str, Any]] = []
    for index in sorted(accepted_x_point_indexes & accepted_y_point_indexes):
        if 0 <= index < len(points) and isinstance(points[index], dict):
            accepted.append(points[index])
    return accepted


def _draw_header_intersections_overlay(
    *,
    image: Image.Image,
    axis_evidence: dict[str, Any] | None,
) -> Image.Image:
    points = _accepted_header_intersection_points(axis_evidence)
    if not points:
        return image
    base = image.convert("RGBA")
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for point in points:
        try:
            x = int(round(float(point.get("x"))))
            y = int(round(float(point.get("y"))))
        except Exception:
            continue
        if not (0 <= x < base.width and 0 <= y < base.height):
            continue
        draw.ellipse((x - 7, y - 7, x + 7, y + 7), outline=(255, 145, 0, 255), width=3)
        draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(255, 145, 0, 255))
    return Image.alpha_composite(base, layer).convert("RGB")
