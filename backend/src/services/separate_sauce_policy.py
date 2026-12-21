"""Approved facilities and per-serving portions for separately packed sauces."""

SEPARATE_SAUCE_FACILITIES = frozenset({"FAC00004", "FAC00014"})
SEPARATE_SAUCE_SPECS = {
    "豆腐ハンバーグ和風あん": ("豆腐ハンバーグ", "count", 2.0, "和風あん", "g", 40.0),
    "オムレツミートソース": ("オムレツ", "count", 1.0, "ミートソース", "g", 40.0),
    "オムレツの野菜あん": ("オムレツ", "count", 1.0, "野菜あん", "g", 40.0),
    "オムレツのカニ玉風": ("オムレツ", "count", 1.0, "カニ玉あん", "g", 40.0),
    "煮込みハンバーグ": ("ハンバーグ", "count", 1.0, "煮込みソース", "g", 40.0),
}


def separate_sauce_parts(menu_pattern):
    spec = SEPARATE_SAUCE_SPECS.get(menu_pattern)
    return {"main": spec[:3], "sauce": spec[3:]} if spec is not None else {}


def matches_serving_quantity(value, expected):
    return type(value) in (int, float) and float(value) == expected
