"""Measure the page once for overlay and ink checks. No per-cell recognizer."""
import cv2
import fitz
import numpy as np
from PIL import Image

from src.services.hakodate_physical_menu_row_service import resolve_fax_menu_row_indexes


def _peaks(weights, minimum, gap):
    positions = np.flatnonzero(weights >= minimum)
    return [round(float(np.average(group, weights=weights[group])))
            for group in np.split(positions, np.flatnonzero(np.diff(positions) > gap) + 1) if group.size]


def measure(pdf, page, sheet, columns, layout):
    with fitz.open(stream=bytes(pdf), filetype="pdf") as doc:
        if len(doc) != 1 or page != 1:
            raise ValueError("fax_single_page_required")
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY)
    source = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
    if layout.get("rotation") == 180:
        source = cv2.rotate(source, cv2.ROTATE_180)
    binary = (source < 160).astype(np.uint8)
    shapes, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not shapes:
        raise ValueError("fax_table_outline_missing")
    contour = max(shapes, key=cv2.contourArea).reshape(-1, 2)
    corners = contour[np.argmin(contour @ np.array([[1,-1,-1,1],[1,1,-1,-1]]), axis=0)]
    if layout.get("quad") is not None:
        corners = np.asarray(layout["quad"], np.float32) * (pix.width / layout["render_width"])
    if not cv2.isContourConvex(corners) or cv2.contourArea(corners) < source.size * .25:
        raise ValueError("fax_table_outline_missing")
    transform = cv2.getPerspectiveTransform(corners.astype("float32"),
                                            np.float32([[0,0],[2400,0],[2400,2320],[0,2320]]))
    canvas = cv2.warpPerspective(source, transform, (2401,2321), borderValue=255)
    mask = (canvas < 160).astype(np.uint8)
    vertical = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((80,1),np.uint8))
    horizontal = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1,68),np.uint8))
    xs = [0] + [x for x in _peaks(vertical.sum(0), 500, 20) if 45 < x < 2355] + [2400]
    if layout.get("header_axis") is not None:
        xs = _axis(layout["header_axis"], "corrected_xs", 2400)
    if len(xs) != len(columns)+2:
        raise ValueError("fax_column_layout_review_required")
    if layout.get("row_axis") is not None:
        manual = layout["row_axis"]
        boundaries = manual["body_day_boundary_indexes"]
        edges = _axis(manual, "corrected_ys", 2320, count=boundaries[-1]+1)
        source = {"source": "operator_row_axis_override", "day_labels": manual["day_labels"]}
    else:
        source = {}
        # Fit the seven-day calendar to the observed page, independently of
        # how many days of this month's menu are populated. Only overlay and
        # ink checks use this fit. It never supplies an order quantity.
        from collections import Counter
        counts = Counter(key.split("__")[0] for key in sheet["physical_menu_row_ids"])
        if not counts or len(set(counts.values())) != 1:
            raise ValueError("fax_irregular_day_layout_review_required")
        per_day = next(iter(counts.values()))
        boundaries = [i*per_day for i in range(8)]
        menu = mask[:,xs[3]+10:xs[4]-10]
        lines = np.array(_peaks(menu.sum(1), menu.shape[1]*.35, 12))
        date = mask[:,10:xs[1]-10]
        date_lines = np.array(_peaks(date.sum(1), date.shape[1]*.55, 12))
        candidates = []
        for top in date_lines:
            if top < 25 or top > 200:
                continue
            centers = np.linspace(top,2320,boundaries[-1]+1)
            pitch = centers[1]-centers[0]
            distances = np.min(abs(centers[:,None]-lines),axis=1) if len(lines) else np.full(len(centers),np.inf)
            votes = np.min(abs(centers[boundaries,None]-date_lines),axis=1)
            if np.count_nonzero(votes < pitch*.4) >= 5 and np.mean(distances < pitch*.4) >= .68:
                candidates.append((np.median(distances)+np.median(votes), centers))
        if not candidates:
            raise ValueError("fax_day_layout_review_required")
        candidates.sort(key=lambda item:item[0])
        if len(candidates)>1 and candidates[1][0]-candidates[0][0]<1:
            raise ValueError("fax_day_layout_review_required")
        centers = candidates[0][1]
        edges = []
        for value in centers:
            nearby = lines[abs(lines-value)<(centers[1]-centers[0])*.35]
            edges.append(int(nearby[0]) if len(nearby)==1 else round(value))
    indexes = resolve_fax_menu_row_indexes(sheet, {"structural_match": {
        **source, "body_day_boundary_indexes": boundaries, "detected_body_band_count": len(edges)-1}})
    integral = cv2.integral(mask & ~(horizontal | vertical))
    boxes, ink = {}, {}
    for j, index in enumerate(indexes):
        for k in range(len(columns)-3):
            x, right = xs[k+4:k+6]
            y, bottom = edges[index:index+2]
            boxes[j,k] = [x,y,right,bottom]
            a,b,t,u = x+5,right-5,y+4,bottom-4
            ink[j,k] = int(integral[u,b]-integral[t,b]-integral[u,a]+integral[t,a])
    return Image.fromarray(canvas), boxes, ink

def _axis(decision, field, size, count=None):
    values = decision[field]
    space = decision["coordinate_space"]
    dimension = space["width" if field == "corrected_xs" else "height"]
    if (space.get("mode") != "template_canvas" or not isinstance(values, list) or len(values) < 2
            or not all(type(v) in (float,int) and 0 <= v <= dimension for v in values)
            or any(b <= a for a,b in zip(values, values[1:]))):
        raise ValueError("fax_axis_review_required")
    if count is not None:
        if not 2 <= count < len(values):
            raise ValueError("fax_axis_review_required")
        values = values[-count:]
    result = [round((v-values[0])*size/(values[-1]-values[0])) for v in values]
    if any(b-a <= 10 for a,b in zip(result,result[1:])):
        raise ValueError("fax_axis_review_required")
    return result
