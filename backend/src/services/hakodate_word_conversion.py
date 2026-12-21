"""Convert recognizer output without loading the OCR runtime."""
import json
from typing import Any


def _coerce_jsonable(value: object) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _coerce_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_coerce_jsonable(item) for item in value]
    if hasattr(value, "tolist"):
        try:
            return _coerce_jsonable(value.tolist())
        except Exception:
            pass
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    return str(value)


def _serialize_yomitoku_results(results: object) -> dict[str, Any] | None:
    if isinstance(results, dict):
        return _coerce_jsonable(results)
    for method_name, kwargs in (
        ("model_dump", {"mode": "python"}),
        ("model_dump", {}),
        ("to_dict", {}),
        ("dict", {}),
        ("to_json", {}),
        ("json", {}),
    ):
        method = getattr(results, method_name, None)
        if not callable(method):
            continue
        try:
            serialized = method(**kwargs)
        except TypeError:
            try:
                serialized = method()
            except Exception:
                continue
        except Exception:
            continue
        if isinstance(serialized, str):
            try:
                serialized = json.loads(serialized)
            except Exception:
                continue
        if isinstance(serialized, dict):
            return _coerce_jsonable(serialized)
    return None


def _normalize_yomitoku_box(box: object, *, width: int, height: int) -> list[float] | None:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    try:
        x0, y0, x1, y1 = [float(item) for item in box]
    except Exception:
        return None
    if max(abs(x0), abs(y0), abs(x1), abs(y1)) > 1.0:
        if width <= 0 or height <= 0:
            return None
        x0 /= float(width)
        x1 /= float(width)
        y0 /= float(height)
        y1 /= float(height)
    x0 = max(0.0, min(1.0, x0))
    x1 = max(0.0, min(1.0, x1))
    y0 = max(0.0, min(1.0, y0))
    y1 = max(0.0, min(1.0, y1))
    return [x0, y0, x1, y1]


def _center_from_yomitoku_points(points: object) -> tuple[float, float] | None:
    if not isinstance(points, list) or not points:
        return None
    xs: list[float] = []
    ys: list[float] = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            xs.append(float(point[0]))
            ys.append(float(point[1]))
        except Exception:
            continue
    if not xs or not ys:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _analysis_to_yomitoku_words(
    analysis: dict[str, Any] | None,
    *,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    if not isinstance(analysis, dict):
        return []
    raw_words = analysis.get("words")
    if not isinstance(raw_words, list):
        return []
    words: list[dict[str, Any]] = []
    for raw_word in raw_words:
        if not isinstance(raw_word, dict):
            continue
        text = str(raw_word.get("content") or raw_word.get("contents") or "").strip()
        if not text:
            continue
        box = _normalize_yomitoku_box(raw_word.get("box"), width=width, height=height)
        if box is not None:
            x_center = (box[0] + box[2]) / 2.0
            y_center = (box[1] + box[3]) / 2.0
        else:
            center = _center_from_yomitoku_points(raw_word.get("points"))
            if center is None or width <= 0 or height <= 0:
                continue
            x_center = center[0] / float(width)
            y_center = center[1] / float(height)
        words.append(
            {
                "text": text,
                "x": max(0.0, min(1.0, float(x_center))),
                "y": max(0.0, min(1.0, float(y_center))),
                "box": box,
            }
        )
    return words
