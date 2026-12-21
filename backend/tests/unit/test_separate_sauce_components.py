from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from runpy import run_path

import pytest

from src.services.config_validator import validate_facility_config, validate_facility_master
from src.services.orders import daily_outputs as daily
from src.services.output import bagging, delivery, labels, menu_projection as projection, weekly_weight as weekly

ROOT = Path(__file__).resolve().parents[3]
MASTER = json.loads((ROOT / "backend/src/data/facility_master.template.json").read_text())
CONFIG = {f["facility_id"]: f for f in MASTER["facilities"]}
DAY = date(2026, 5, 12)
DISHES = [
    ("豆腐ハンバーグ和風あん", "豆腐ハンバーグ", 2, "和風あん"),
    ("豆腐ﾊﾝﾊﾞｰｸﾞ和風あん", "豆腐ハンバーグ", 2, "和風あん"),
    ("オムレツミートソース", "オムレツ", 1, "ミートソース"),
    ("オムレツの野菜あん", "オムレツ", 1, "野菜あん"),
    ("オムレツのカニ玉風", "オムレツ", 1, "カニ玉あん"),
    ("煮込みハンバーグ", "ハンバーグ", 1, "煮込みソース"),
]


def source(name):
    return dict(date=DAY, daypart="昼", menu_category="主菜", menu_name=name,
                diet_type="regular", source_diet_type="regular", area_id="A", source_row_index=4,
                quantity_corrected=3, menu_unit_type="g", menu_bag_max_qty=1500,
                menu_bag_max_unit="g", menu_qty_per_serving=120, actual_amount_label="stale")


@pytest.mark.parametrize("fid", ["FAC00004", "FAC00014"])
@pytest.mark.parametrize("name,main,n,sauce", DISHES)
def test_outputs(monkeypatch, fid, name, main, n, sauce):
    original = source(name)
    original["condiments"] = [sauce]
    before = deepcopy(original)
    lines = projection._apply_bagging_exceptions([original], CONFIG[fid])
    assert original == before
    assert projection._apply_bagging_exceptions(lines, CONFIG[fid]) == lines
    lines = projection._apply_condiment_lines(lines)
    lines = projection._apply_garnish_parent_categories(lines)
    monkeypatch.setattr(projection, "_read_captured_menu_defaults",
                        lambda *args: {main: {"category": "副菜1"}, sauce: {"condiments": ["重複"]}})
    lines = projection._apply_menu_master_defaults(lines, fid)
    assert not lines[1]["condiments"] and lines[0]["menu_category"] == "主菜"
    lines = projection._apply_garnish_defaults(lines)
    lines = projection._apply_label_meal_slot_categories(lines)
    projection._apply_bag_size_defaults(lines, [{"unit": "g", "max_qty": 800}])
    assert [line["menu_name"] for line in lines] == [main, sauce]
    assert "menu_bag_max_qty" not in lines[0] and "menu_bag_max_unit" not in lines[0]
    assert lines[1]["menu_bag_max_qty"] == 800
    assert lines[1]["parent_menu_name"] == main
    assert lines[1]["source_row_index"] == 4
    order = dict(id="test", facility=fid, lines=lines)
    bags = bagging._build_bags(order, {}, {})
    assert [b["bag_type"] for b in bags] == ["standard", "standard"]
    rows = [labels._label_payload_jp(dict(b, area_name="テスト棟")) for b in bags]
    assert [r["内容量"] for r in rows] == [f"{3*n}個", "120g"]
    assert rows[1]["メニュー"] == "主菜 添え"
    stats = daily._build_daily_bag_amount_stats(lines)
    assert [daily._resolve_daily_bag_amount_totals(b, stats) for b in bags] == [{"個": 3*n}, {"g": 120}]
    template = {"columns": [dict(source="quantity", name="食数", diet_type="regular")]}
    meta = {"entries": [dict(date=DAY, daypart="昼", name=name, category="主菜")], "entry_defaults": {}}
    invoice = delivery._build_delivery_rows(order, template, {}, menu_meta=meta)
    assert [(r["menu_name"], r["食数"]) for r in invoice] == [(name, 3)]
    monkeypatch.setattr(weekly.order_service, "list_orders_by_line_date", lambda *a, **kw: [{"id": "test"}])
    monkeypatch.setattr(weekly, "_prepare_output_context_for_bundle", lambda *a, **kw: {"order_lines": lines})
    row, = weekly._weekly_weight_collect_rows(DAY, start=DAY, end=DAY).values()
    assert row["regular_quantity"] == 3
    assert weekly._weekly_weight_format_amount(row["regular_amounts"]) == f"{3*n}個、0.12"
    many = [dict(original, area_id=area, diet_type=diet, source_diet_type=diet)
            for area in ("A", "B") for diet in ("regular", "soft")]
    order["lines"] = projection._apply_bagging_exceptions(many, CONFIG[fid])
    assert len(bagging._build_bags(order, {"split_key": ["date"]}, {})) == 8


def test_other_facility_and_legacy():
    lines = [source(d[0]) for d in DISHES]
    assert projection._apply_bagging_exceptions(lines, CONFIG["FAC00003"]) == lines
    copied = dict(CONFIG["FAC00004"], facility_id="FAC00003")
    assert projection._apply_bagging_exceptions(lines, copied) == lines
    assert daily._daily_bag_rule_amounts(lines[-1], 3) == {"個": 3, "g": 120}


@pytest.mark.parametrize("key,value", [
    ("menu_pattern", ""), ("menu_pattern", "ハンバーグ"), ("match_type", "prefix"),
    ("match_type", "contains"), ("match_type", "regex"), ("match_type", None), ("diet_types", []), ("diet_types", [""]),
    ("daypart", 3), ("main", None), ("sauce", {}), ("main.qty_per_serving", False),
    ("main.qty_per_serving", 1.0), ("sauce.qty_per_serving", 50.0),
    ("main.unit_type", "g"), ("sauce.unit_type", "count"),
    ("main.menu_name", "別主菜"), ("sauce.menu_name", "別ソース"),
    ("main.menu_name", "豆腐 ハンバーグ"), ("sauce.menu_name", "和風 あん"),
    ("sauce.qty_per_serving", float("inf")), ("main.bag_max_qty", 0), ("sauce.unit_type", "kg"),
    ("main.menu_name", " "), ("sauce.temp_type", 3), ("main.bag_max_unit", "foo"),
])
def test_validation(key, value):
    rule = deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])
    config = {"facility_id": "FAC00004", "bagging_exceptions": [rule]}
    assert not validate_facility_config(config)["errors"]
    if "." in key:
        part, field = key.split(".")
        rule[part][field] = value
    else:
        rule[key] = value
    assert validate_facility_config(config)["errors"]
    assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [config]})["errors"])


def test_allowlist_blocks_non_target_facility_match_type_and_menu():
    rule = deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])
    for bad_facility in ("FAC00003", None):
        cfg = {"bagging_exceptions": [rule]}
        if bad_facility is not None:
            cfg["facility_id"] = bad_facility
        assert any("bagging_exceptions" in e for e in validate_facility_config(cfg)["errors"])
        assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [cfg]})["errors"])
    other = source("鶏の照り焼き")
    partial = source("ハンバーグ")
    rule_missing_match = deepcopy(rule)
    rule_missing_match.pop("match_type")
    bad_cfg = {"facility_id": "FAC00004", "bagging_exceptions": [rule_missing_match]}
    assert any("bagging_exceptions" in e for e in validate_facility_config(bad_cfg)["errors"])
    assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [bad_cfg]})["errors"])
    target_line = source(rule["menu_pattern"])
    assert projection._apply_bagging_exceptions([target_line], bad_cfg) == [target_line]
    for bad_rule in (
        dict(rule, match_type="contains", menu_pattern="ハンバーグ"),
        dict(rule, match_type="regex", menu_pattern=".*"),
        dict(rule, menu_pattern="鶏の照り焼き"),
        dict(rule, menu_pattern="ハンバーグ"),
    ):
        cfg = dict(facility_id="FAC00004", bagging_exceptions=[bad_rule])
        assert projection._apply_bagging_exceptions([other, partial], cfg) == [other, partial]
    for mutated_part, field, value in (
        ("sauce", "qty_per_serving", 50.0),
        ("main", "qty_per_serving", 1.0),
        ("main", "unit_type", "g"),
        ("sauce", "unit_type", "count"),
        ("sauce", "menu_name", "別ソース"),
        ("main", "menu_name", "別主菜"),
        ("sauce", "menu_name", "和風 あん"),
        ("main", "menu_name", "豆腐 ハンバーグ"),
    ):
        bad_spec_rule = deepcopy(rule)
        bad_spec_rule[mutated_part][field] = value
        cfg = dict(facility_id="FAC00004", bagging_exceptions=[bad_spec_rule])
        assert projection._apply_bagging_exceptions([target_line], cfg) == [target_line]
    assert not projection._exception_applies(rule, target_line)
    assert not projection._exception_applies(rule, target_line, {"facility_id": "FAC00003"})
    assert not projection._exception_applies(rule, dict(target_line, facility_id="FAC00003"))
    assert projection._exception_applies(rule, target_line, {"facility_id": "FAC00004"})
    assert not projection._exception_applies(
        rule, dict(target_line, facility_id="FAC00003"), {"facility_id": "FAC00004"}
    )
    assert not projection._exception_applies(
        rule, dict(target_line, facility="FAC00003"), {"facility_id": "FAC00004"}
    )
    assert not projection._exception_applies(
        rule, dict(target_line, facility_id="FAC00014"), {"facility_id": "FAC00004"}
    )
    assert projection._apply_bagging_exceptions(
        [dict(target_line, facility_id="FAC00003")], CONFIG["FAC00004"]
    ) == [dict(target_line, facility_id="FAC00003")]


def test_filters_and_custom_sauce():
    rule = deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])
    rule.update(diet_types=["regular"], category="主菜", daypart="昼")
    rule["sauce"].update(category="ソース", bag_max_qty=500, temp_type="cold")
    config = dict(facility_id="FAC00004", bagging_exceptions=[rule])
    line = source(rule["menu_pattern"])
    for excluded in [dict(line, diet_type="soft"), dict(line, _exclude_from_outputs=True),
                     dict(line, menu_name=line["menu_name"] + "追加")]:
        assert projection._apply_bagging_exceptions([excluded], config) == [excluded]
    _, sauce = projection._apply_label_meal_slot_categories(projection._apply_bagging_exceptions([line], config))
    assert projection._derived_accessory(sauce)
    assert sauce["menu_temp_type"] == "cold" and sauce["menu_bag_max_qty"] == 500


def test_snapshot_patch(tmp_path):
    patch = run_path(str(ROOT / "scripts/apply_hada_facility_bagging_rules.py"))["patch_snapshot"]
    assert patch(MASTER) == MASTER
    original = {"facility_id": "FAC00014", "config_json": {"bagging_exceptions": [{"type": "quantity_multiplier"}]}}
    updated = patch(original)
    assert len(updated["config_json"]["bagging_exceptions"]) == 6
    assert patch(updated) == updated
    assert patch(dict(original, facility_id="FAC00003")) == dict(original, facility_id="FAC00003")
    stale = {
        "facility_id": "FAC00014",
        "config_json": {
            "bagging_exceptions": [
                {"type": "quantity_multiplier"},
                {"type": "separate_sauce_components", "menu_pattern": "オムレツミートソース"},
                {"type": "separate_sauce_components", "match_type": "contains", "menu_pattern": "ハンバーグ"},
                {"type": "separate_sauce_components", "match_type": "regex", "menu_pattern": ".*"},
                {"type": "separate_sauce_components", "match_type": "exact", "menu_pattern": "鶏の照り焼き"},
            ]
        },
    }
    cleaned = patch(stale)
    exceptions = cleaned["config_json"]["bagging_exceptions"]
    assert len(exceptions) == 6
    assert exceptions[0] == {"type": "quantity_multiplier"}
    assert all(r.get("match_type") == "exact" for r in exceptions[1:])
    with pytest.raises(ValueError):
        patch(
            {
                "facility_id": "FAC00003",
                "config_json": {
                    "bagging_exceptions": [deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])]
                },
            }
        )
    versioned_stale = {
        "facility_id": "FAC00014",
        "config_json": {},
        "versions": [
            {
                "facility": {
                    "bagging_exceptions": [
                        {"type": "separate_sauce_components", "match_type": "contains", "menu_pattern": "ハンバーグ"},
                    ]
                }
            }
        ],
    }
    versioned_cleaned = patch(versioned_stale)
    v_ex = versioned_cleaned["versions"][0]["facility"]["bagging_exceptions"]
    assert len(v_ex) == 5 and all(r.get("match_type") == "exact" for r in v_ex)
    bad_version_cfg = {
        "facility_id": "FAC00003",
        "facility_name": "別施設",
        "versions": [{"facility": {"bagging_exceptions": [deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])]}}],
    }
    with pytest.raises(ValueError):
        patch(bad_version_cfg)
    assert any("bagging_exceptions" in e for e in validate_facility_config(bad_version_cfg)["errors"])
    assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [bad_version_cfg]})["errors"])
    conflicting_version_cfg = {
        "facility_id": "FAC00003",
        "facility_name": "別施設",
        "versions": [
            {
                "facility": {
                    "facility_id": "FAC00004",
                    "bagging_exceptions": [deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])],
                }
            }
        ],
    }
    with pytest.raises(ValueError):
        patch(conflicting_version_cfg)
    assert any("bagging_exceptions" in e for e in validate_facility_config(conflicting_version_cfg)["errors"])
    assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [conflicting_version_cfg]})["errors"])
    null_child_id_cfg = {
        "facility_id": "FAC00014",
        "facility_name": "さくら病院",
        "versions": [
            {
                "facility": {
                    "facility_id": None,
                    "bagging_exceptions": [deepcopy(CONFIG["FAC00014"]["bagging_exceptions"][0])],
                }
            }
        ],
    }
    with pytest.raises(ValueError):
        patch(null_child_id_cfg)
    assert any("bagging_exceptions" in e for e in validate_facility_config(null_child_id_cfg)["errors"])
    assert any("bagging_exceptions" in e for e in validate_facility_master({"facilities": [null_child_id_cfg]})["errors"])
    with pytest.raises(ValueError):
        patch(
            {
                "facility_id": "FAC00003",
                "config_json": {},
                "bagging_exceptions": [deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])],
            }
        )
    both_layers = patch(
        {
            "facility_id": "FAC00014",
            "config_json": {},
            "bagging_exceptions": [
                {"type": "separate_sauce_components", "match_type": "contains", "menu_pattern": "ハンバーグ"}
            ],
        }
    )
    assert len(both_layers["config_json"]["bagging_exceptions"]) == 5
    assert len(both_layers["bagging_exceptions"]) == 5
    assert all(r.get("match_type") == "exact" for r in both_layers["config_json"]["bagging_exceptions"])
    assert all(r.get("match_type") == "exact" for r in both_layers["bagging_exceptions"])
    for parent_id, child_id in (("FAC00014", None), ("FAC00003", "FAC00004")):
        with pytest.raises(ValueError):
            patch(
                {
                    "facility_id": parent_id,
                    "versions": [{"facility": {"facility_id": child_id, "config_json": {}}}],
                }
            )
    bad_template_missing_match = deepcopy(MASTER)
    for fac in bad_template_missing_match["facilities"]:
        if fac["facility_id"] == "FAC00004":
            fac["bagging_exceptions"][0].pop("match_type")
    tpl1 = tmp_path / "missing_match.json"
    tpl1.write_text(json.dumps(bad_template_missing_match, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        patch({"facility_id": "FAC00004", "config_json": {}}, template_path=tpl1)

    bad_template_qty = deepcopy(MASTER)
    for fac in bad_template_qty["facilities"]:
        if fac["facility_id"] == "FAC00014":
            fac["bagging_exceptions"][0]["sauce"]["qty_per_serving"] = 50.0
    tpl2 = tmp_path / "bad_qty.json"
    tpl2.write_text(json.dumps(bad_template_qty, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        patch({"facility_id": "FAC00014", "config_json": {}}, template_path=tpl2)

    bad_template_count = deepcopy(MASTER)
    for fac in bad_template_count["facilities"]:
        if fac["facility_id"] == "FAC00004":
            fac["bagging_exceptions"].pop()
    tpl3 = tmp_path / "bad_count.json"
    tpl3.write_text(json.dumps(bad_template_count, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        patch({"facility_id": "FAC00004", "config_json": {}}, template_path=tpl3)

    bad_template_other_fac = deepcopy(MASTER)
    other_rule = deepcopy(CONFIG["FAC00004"]["bagging_exceptions"][0])
    for fac in bad_template_other_fac["facilities"]:
        if fac["facility_id"] == "FAC00003":
            fac["bagging_exceptions"] = [other_rule]
            break
    tpl4 = tmp_path / "bad_other_fac.json"
    tpl4.write_text(json.dumps(bad_template_other_fac, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        patch({"facility_id": "FAC00004", "config_json": {}}, template_path=tpl4)

    bad_template_version = deepcopy(MASTER)
    for fac in bad_template_version["facilities"]:
        if fac["facility_id"] == "FAC00004":
            fac["versions"] = [
                {
                    "facility": {
                        "bagging_exceptions": [
                            {"type": "separate_sauce_components", "match_type": "contains", "menu_pattern": "ハンバーグ"}
                        ]
                    }
                }
            ]
            break
    tpl5 = tmp_path / "bad_version.json"
    tpl5.write_text(json.dumps(bad_template_version, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        patch({"facility_id": "FAC00004", "config_json": {}}, template_path=tpl5)


@pytest.mark.parametrize("fid", ["FAC00004", "FAC00014"])
def test_later_broth_limits_only_listed_gram_dishes(fid):
    config = dict(CONFIG[fid], later_broth_menus=["指定品"])
    lines = [source("指定品") for _ in range(7)] + [source("指定品A")]
    lines[1]["menu_bag_max_qty"] = 800
    lines[2]["menu_unit_type"] = "count"
    lines[3]["facility_id"] = "FAC00099"
    lines[4]["menu_bag_max_qty"] = None
    lines[5]["bag_type"] = "condiment"
    lines[6]["menu_bag_max_unit"] = "cut"
    before = deepcopy(lines)
    projection._limit_later_broth_bags(lines, CONFIG[fid], fid)
    projection._limit_later_broth_bags(lines, config, "FAC00099")
    assert lines == before
    projection._limit_later_broth_bags(lines, config, fid)
    assert [line["menu_bag_max_qty"] for line in lines] == [
        1000, 800, 1500, 1500, 1000, 1500, 1500, 1500]
