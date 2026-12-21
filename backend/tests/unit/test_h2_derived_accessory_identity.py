"""Synthetic components; recognition double, not customer/operator OCR proof."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src.db import session_scope
from src.models.order_output_artifact import OrderBaggingResult
from src.models.order import Order, OrderMenuSnapshot
from src.models.order_sheet_draft import OrderSheetDraft
from src.models.menu import MenuMaster, MenuRule, MonthlyMenu, MonthlyMenuEntry, MonthlyMenuItem
from src.services import (
    menu_service,
    order_serialization_service as serialization,
    order_workflow_v2_service as workflow,
    output_builder,
)
from tests.helpers.newnarrowbaggingfixture import accepted_bagging_order, selected_bagging_order


def test_repeated_enrichment_validates_parent_without_adopting_parent_identity():
    entry = {"menu_date": "2026-06-12", "daypart": "昼食", "slot_index": 0,
             "name": "親　添)ソース", "diet_type": "soft", "category": "主菜"}
    lines = output_builder._apply_garnish_lines([{
        "date": "2026-06-12", "daypart": "昼", "menu_name": entry["name"],
        "diet_type": "soft", "menu_category": "主菜", "quantity_original": 5,
        "source_row_index": 0, "source_col_index": 3,
    }])
    items = [{"name": "親", "category": "主菜", "qty_per_serving": 2, "unit_type": "count"},
             {"name": "ソース", "category": "主菜", "qty_per_serving": 12, "unit_type": "g"}]
    lines = output_builder._apply_menu_snapshot(lines, {
        "ソース": {"category": "主菜", "qty_per_serving": 99, "unit_type": "count"}})
    assert lines[1]["menu_category"] == "添え"
    assert "menu_qty_per_serving" not in lines[1]
    for _ in range(2):
        lines = output_builder._apply_menu_entry_overrides(lines, [entry])
        lines = output_builder._apply_menu_overrides(lines, items)
    assert [(line["menu_name"], line["menu_category"], line["quantity_original"]) for line in lines] == [
        ("親", "主菜", 5), ("ソース", "添え", 5)]
    assert lines[1]["parent_menu_name"] == "親"
    assert lines[1]["menu_qty_per_serving"] == 12
    assert lines[1]["menu_unit_type"] == "g"
    invalid = deepcopy(lines[1])
    invalid["parent_menu_name"] = "別の親"
    with pytest.raises(ValueError, match="derived_accessory_parent_unresolved"):
        output_builder._apply_menu_entry_overrides([invalid], [entry])
    invalid = deepcopy(lines[1])
    invalid["menu_category"] = "主菜"
    with pytest.raises(ValueError, match="derived_accessory_identity_unresolved"):
        output_builder._apply_menu_snapshot([invalid], {"ソース": {"category": "主菜"}})
    invalid = deepcopy(lines[1])
    invalid.pop("parent_menu_name")
    with pytest.raises(ValueError, match="derived_accessory_identity_unresolved"):
        output_builder._apply_menu_entry_overrides([invalid], [entry])


@pytest.mark.parametrize("kind", ["plain", "garnish", "condiment"])
def test_owned_receipt_components_keep_distinct_names_and_source_accounting(isolated_formal_schema, monkeypatch, tmp_path, kind):
    name = "親　添)ソース" if kind == "garnish" else "親"
    registered = accepted_bagging_order(monkeypatch, tmp_path, [{
        "date": "2026-10-07", "daypart": "昼", "menu_name": name,
        "diet_type": "regular", "area_id": "2F", "quantity_original": 5,
        "bag_type": "condiment" if kind == "condiment" else "normal",
    }], menu_qty_per_serving=2, menu_unit_type="count",
       accessory_masters={"ソース": {"qty_per_serving": 12, "unit_type": "g"}})
    with session_scope() as session:
        receipt = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == registered["id"])).scalar_one()
        candidate = deepcopy(receipt.payload_json["materialization_candidate"])
    lines = candidate["output_lines"]
    parent = next(line for line in lines if line["menu_name"] == "親")
    assert parent["quantity_original"] == 5
    assert parent["menu_qty_per_serving"] == 2
    bags = output_builder.build_bag_rows_for_outputs({"id": registered["id"]}, accepted_candidate=candidate)
    assert len([line for line in lines if line["menu_name"] == "親"]) == 1
    assert all(bag["quantity"] == 5 for bag in bags)
    assert all(len(bag["_source_refs"]) == 1 for bag in bags)
    if kind != "plain":
        child = next(line for line in lines if line["menu_name"] == "ソース")
        assert child["menu_category"] == "添え"
        assert child["parent_menu_name"] == "親"
        assert child["menu_qty_per_serving"] == 12
        assert child["menu_unit_type"] == "g"
    assert output_builder.build_order_lines_for_outputs({"id": registered["id"]}, accepted_candidate=candidate) == lines


def test_missing_accessory_amount_stops_owned_bagging_before_receipt(isolated_formal_schema, monkeypatch, tmp_path):
    registered, sheet = selected_bagging_order(monkeypatch, tmp_path, [{
        "date": "2026-10-07", "daypart": "昼", "menu_name": "親　添)未設定ソース",
        "diet_type": "regular", "area_id": "2F", "quantity_original": 5,
        "bag_type": "normal",
    }], menu_qty_per_serving=2, menu_unit_type="count")
    current, error = workflow.get_workflow_readonly(registered["id"])
    assert error is None, error
    saved, error = workflow.save_sheet(order_id=registered["id"], sheet=sheet, expected_revision=current["revision"])
    assert error is None, error
    with session_scope() as session:
        order = session.get(Order, registered["id"])
        draft = session.get(OrderSheetDraft, saved["saved_sheet"]["saved_sheet_id"])
        candidate = workflow._build_materialization_candidate_for_saved_sheet(session=session, order=order, saved_sheet=draft)
        resolution = workflow.candidate_menu_amount_resolution(order, candidate)
        mixed = workflow.candidate_menu_amount_resolution(order, {
            "lines": [*candidate["lines"],
                      dict(candidate["lines"][0], menu_name="別の主菜 添)未設定ソース"),
                      dict(candidate["lines"][0], menu_name="最後の副菜")],
        })
        assert [row["parent_menu_name"] for row in mixed["affected_lines"] if row.get("is_garnish")] == [
            "親　添)未設定ソース", "別の主菜 添)未設定ソース",
        ]
    assert resolution["status"] == "unresolved"
    assert resolution["blocker"] == "menu_amount_unresolved"
    assert [row["menu_name"] for row in resolution["affected_lines"]] == ["未設定ソース"]
    assert resolution["affected_lines"][0]["unresolved_fields"] == ["qty_per_serving", "unit_type"]

    result, error = workflow.run_bagging(registered["id"], expected_revision=saved["workflow"]["revision"])
    assert result == resolution
    assert error == "menu_amount_unresolved"
    assert result["affected_lines"][0]["parent_menu_name"] == "親　添)未設定ソース"
    assert result["affected_lines"][0]["is_garnish"] is True

    from fastapi import HTTPException
    from src.api.orders import _workflow_v2_or_404

    with pytest.raises(HTTPException) as caught:
        _workflow_v2_or_404((result, error))
    assert caught.value.status_code == 400
    assert caught.value.detail == {
        "error": error, "message": resolution["message"], "menu_amount_resolution": resolution,
    }
    with session_scope() as session:
        assert session.execute(select(OrderBaggingResult)).scalars().all() == []
        parent_item = session.execute(
            select(MonthlyMenuItem).where(
                MonthlyMenuItem.monthly_menu_id == "2026-10",
                MonthlyMenuItem.name == "親　添)未設定ソース",
            )
        ).scalars().first()
        assert parent_item is not None
        garnish_item_id = f"MMI_GARNISH_{parent_item.id}"

    resolved_check = menu_service.resolve_menu_master_check(
        "2026-10",
        garnish_item_id,
        {"action": "create", "name": "未設定ソース", "unit_type": "g", "qty_per_serving": 25, "category": "添え"},
    )
    assert resolved_check is not None and resolved_check["resolved"] is True
    with session_scope() as session:
        order = session.get(Order, registered["id"])
        draft = session.get(OrderSheetDraft, saved["saved_sheet"]["saved_sheet_id"])
        candidate = workflow._build_materialization_candidate_for_saved_sheet(session=session, order=order, saved_sheet=draft)
        assert workflow.candidate_menu_amount_resolution(order, candidate)["status"] == "resolved"
    state, error = workflow.get_workflow_readonly(registered["id"])
    assert error is None, error
    bagged, error = workflow.run_bagging(registered["id"], expected_revision=state["revision"])
    assert error is None, error
    child = next(line for line in bagged["bagging_result"]["materialization_candidate"]["output_lines"] if line["menu_name"] == "未設定ソース")
    assert (child["menu_category"], child["menu_qty_per_serving"], child["menu_unit_type"], child["quantity_original"]) == ("添え", 25.0, "g", 5)


@pytest.mark.parametrize("exact", [False, True])
def test_prefixed_garnish_master_preserves_child_name_and_amount(isolated_formal_schema, monkeypatch, tmp_path, exact):
    child = "ｴｽｶﾍﾞｯｼｭｿｰｽ"
    prefixed = "添)" + child
    masters = {prefixed: {"qty_per_serving": 40, "unit_type": "g"}}
    if exact:
        masters[child] = {"qty_per_serving": 15, "unit_type": "g"}
    registered = accepted_bagging_order(monkeypatch, tmp_path, [{
        "date": "2026-10-07", "daypart": "昼", "menu_name": "ｱｼﾞのｿﾃｰ " + prefixed,
        "diet_type": "regular", "area_id": "2F", "quantity_original": 5, "bag_type": "normal",
    }], menu_qty_per_serving=1, menu_unit_type="cut", accessory_masters=masters)
    with session_scope() as session:
        receipt = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == registered["id"])).scalar_one()
        candidate = deepcopy(receipt.payload_json["materialization_candidate"])
    line = next(item for item in candidate["output_lines"] if item["menu_name"] == child)
    assert (line["menu_qty_per_serving"], line["menu_unit_type"], line["quantity_original"]) == (15 if exact else 40, "g", 5)
    assert any(read["values"].get(prefixed, {}).get("qty_per_serving") == 40 for read in candidate["output_source_snapshot"]["defaults"])


def test_new_capture_uses_current_child_master_not_old_order_snapshot(isolated_formal_schema, monkeypatch, tmp_path):
    registered = accepted_bagging_order(monkeypatch, tmp_path, [{
        "date": "2026-10-07", "daypart": "昼", "menu_name": "親　添)ソース",
        "diet_type": "regular", "area_id": "2F", "quantity_original": 5, "bag_type": "normal",
    }], menu_qty_per_serving=2, menu_unit_type="count",
       accessory_masters={"ソース": {"qty_per_serving": 12, "unit_type": "g"}})
    with session_scope() as session:
        receipt = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == registered["id"])).scalar_one()
        old_id, old_digest, old_payload = receipt.id, receipt.payload_digest, deepcopy(receipt.payload_json)
        snapshot = session.execute(select(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id == registered["id"])).scalar_one_or_none()
        old_source = {"menu_items": {"ソース": {"qty_per_serving": 99, "unit_type": "count", "category": "主菜"}}}
        if snapshot is None:
            session.add(OrderMenuSnapshot(id="owned-old-snapshot", order_id=registered["id"], snapshot_json=old_source))
        else:
            snapshot.snapshot_json = old_source
        master = session.execute(select(MenuMaster).where(MenuMaster.name == "ソース")).scalar_one()
        master.qty_per_serving = 14
    state, error = workflow.get_workflow_readonly(registered["id"])
    assert error is None, error
    result, error = workflow.run_bagging(registered["id"], expected_revision=state["revision"])
    assert error is None, error
    candidate = result["bagging_result"]["materialization_candidate"]
    child = next(line for line in candidate["output_lines"] if line["menu_name"] == "ソース")
    assert (child["menu_category"], child["menu_qty_per_serving"], child["menu_unit_type"], child["quantity_original"]) == ("添え", 14, "g", 5)
    assert any(read["values"].get("ソース", {}).get("qty_per_serving") == 14 for read in candidate["output_source_snapshot"]["defaults"])
    bags = output_builder.build_bag_rows_for_outputs({"id": registered["id"]}, accepted_candidate=candidate)
    labels, _, _ = output_builder._build_label_rows(bags, {}, None)
    assert next(row for row in labels if row["商品名１"] == "親")["内容量"] == "10個"
    assert next(row for row in labels if row["商品名１"] == "ソース")["内容量"] == "70g"
    with session_scope() as session:
        receipt = session.get(OrderBaggingResult, old_id)
        assert (receipt.payload_json, receipt.payload_digest) == (old_payload, old_digest)
    old_lines = output_builder.build_order_lines_for_outputs({"id": registered["id"]}, accepted_candidate=old_payload["materialization_candidate"])
    assert next(line for line in old_lines if line["menu_name"] == "ソース")["menu_qty_per_serving"] == 12


@pytest.mark.parametrize("quantity,unit", [(None, "g"), (12, None), (True, "g"), (float("nan"), "g")])
def test_accessory_amount_has_no_implicit_quantity_or_unit(quantity, unit):
    with pytest.raises(ValueError, match="derived_accessory_amount_unresolved"):
        output_builder._apply_garnish_defaults([{"parent_menu_name": "親", "menu_name": "ソース",
            "menu_category": "添え", "menu_qty_per_serving": quantity, "menu_unit_type": unit}])


@pytest.mark.parametrize("reverse", [False, True])
def test_equal_best_monthly_sources_stop_without_id_tiebreaker(reverse):
    line = {"menu_name": "ソース", "menu_category": "添え", "diet_type": "soft", "daypart": "昼", "parent_menu_name": "親"}
    items = [{"id": "A", "name": "ソース", "daypart": "昼食", "category": "添え", "diet_type": "soft", "qty_per_serving": 12, "unit_type": "g"},
             {"id": "Z", "name": "ソース", "daypart": "昼食", "category": "添え", "diet_type": "soft", "qty_per_serving": 99, "unit_type": "count"}]
    if reverse:
        items.reverse()
    with pytest.raises(ValueError, match="monthly_menu_item_source_ambiguous"):
        output_builder._apply_menu_overrides([line], items)


def test_monthly_source_unique_and_differing_ranks_keep_existing_precedence():
    line = {"menu_name": "ソース", "menu_category": "添え", "diet_type": "soft", "daypart": "昼", "parent_menu_name": "親", "quantity_original": 5}
    exact = {"id": "A", "name": "ソース", "daypart": "昼食", "category": "添え", "diet_type": "soft", "qty_per_serving": 12, "unit_type": "g"}
    lower = {**exact, "id": "Z", "diet_type": "regular", "qty_per_serving": 99}
    unique = output_builder._apply_menu_overrides([line], [exact])
    assert output_builder._apply_menu_overrides([line], [lower, exact]) == unique
    assert output_builder._apply_menu_overrides([line], [exact, deepcopy(exact)]) == unique
    assert (unique[0]["menu_name"], unique[0]["quantity_original"], unique[0]["menu_qty_per_serving"], unique[0]["menu_unit_type"]) == ("ソース", 5, 12, "g")


def test_ambiguous_monthly_read_stops_actual_owned_bagging_without_new_receipt(isolated_formal_schema, monkeypatch, tmp_path):
    """Ambiguous-source read double; receipt setup and adoption guard are actual."""
    registered = accepted_bagging_order(monkeypatch, tmp_path, [{"date": "2026-10-07", "daypart": "昼", "menu_name": "親　添)ソース", "diet_type": "regular", "area_id": "2F", "quantity_original": 5, "bag_type": "normal"}], menu_qty_per_serving=2, menu_unit_type="count", accessory_masters={"ソース": {"qty_per_serving": 12, "unit_type": "g"}})
    with session_scope() as session:
        before = {row.id: (deepcopy(row.payload_json), row.payload_digest) for row in session.execute(select(OrderBaggingResult)).scalars()}
    actual = output_builder._collect_current_menu_items_for_week
    def ambiguous(week, facility):
        return [*actual(week, facility),
                {"id": "source-A", "name": "ソース", "daypart": "昼食", "category": "添え", "diet_type": "regular", "qty_per_serving": 12, "unit_type": "g"},
                {"id": "source-Z", "name": "ソース", "daypart": "昼食", "category": "添え", "diet_type": "regular", "qty_per_serving": 99, "unit_type": "count"}]
    monkeypatch.setattr(output_builder, "_collect_current_menu_items_for_week", ambiguous)
    state, error = workflow.get_workflow_readonly(registered["id"])
    assert error is None
    result, error = workflow.run_bagging(registered["id"], expected_revision=state["revision"])
    assert result is None
    assert error == "bagging_output_enrichment_failed"
    with session_scope() as session:
        assert {row.id: (row.payload_json, row.payload_digest) for row in session.execute(select(OrderBaggingResult)).scalars()} == before


def test_december_style_uploaded_garnishes_expose_only_unregistered_sauces_and_resolve_create_and_month_only(
    isolated_formal_schema,
):
    month_id = "2026-12"
    with session_scope() as session:
        session.add(MonthlyMenu(id=month_id, month_start=date(2026, 12, 1), filename="2026-12.xlsm"))
        session.add_all(
            [
                MenuMaster(
                    id="MM_TOFU",
                    name="豆腐ﾊﾝﾊﾞｰｸﾞ　添)おろしｿｰｽ",
                    normalized_name=menu_service._normalize_menu_name("豆腐ﾊﾝﾊﾞｰｸﾞ　添)おろしｿｰｽ"),
                    qty_per_serving=2,
                    unit_type="count",
                    bag_max_qty=20,
                    bag_max_unit="count",
                    category="主菜",
                ),
                MenuMaster(
                    id="MM_AJI_TOMATO",
                    name="ｱｼﾞのｿﾃｰ 添)ﾄﾏﾄｿｰｽ",
                    normalized_name=menu_service._normalize_menu_name("ｱｼﾞのｿﾃｰ 添)ﾄﾏﾄｿｰｽ"),
                    qty_per_serving=100,
                    unit_type="g",
                    category="主菜",
                ),
                MenuMaster(
                    id="MM_AJI_ESC",
                    name="ｱｼﾞのｿﾃｰ 添)ｴｽｶﾍﾞｯｼｭｿｰｽ",
                    normalized_name=menu_service._normalize_menu_name("ｱｼﾞのｿﾃｰ 添)ｴｽｶﾍﾞｯｼｭｿｰｽ"),
                    qty_per_serving=100,
                    unit_type="g",
                    category="主菜",
                ),
                MenuMaster(
                    id="MM_ESC_SAUCE",
                    name="添)ｴｽｶﾍﾞｯｼｭｿｰｽ",
                    normalized_name=menu_service._normalize_menu_name("添)ｴｽｶﾍﾞｯｼｭｿｰｽ"),
                    qty_per_serving=40,
                    unit_type="g",
                    category="添え",
                ),
                MenuMaster(
                    id="MM_SALMON",
                    name="ｻｰﾓﾝﾑﾆｴﾙ 添)ﾎｰﾚﾝ草",
                    normalized_name=menu_service._normalize_menu_name("ｻｰﾓﾝﾑﾆｴﾙ 添)ﾎｰﾚﾝ草"),
                    qty_per_serving=1,
                    unit_type="cut",
                    bag_max_qty=20,
                    bag_max_unit="cut",
                    category="主菜",
                ),
                MenuMaster(
                    id="MM_SPINACH",
                    name="ﾎｰﾚﾝ草",
                    normalized_name=menu_service._normalize_menu_name("ﾎｰﾚﾝ草"),
                    qty_per_serving=30,
                    unit_type="g",
                    category="添え",
                ),
            ]
        )
        specs = [
            ("MMI_TOFU", "MME_TOFU", date(2026, 12, 15), "昼食", "豆腐ﾊﾝﾊﾞｰｸﾞ　添)おろしｿｰｽ", "MM_TOFU", 2, "count", 20, "count"),
            ("MMI_TOMATO", "MME_TOMATO", date(2026, 12, 19), "夕食", "ｱｼﾞのｿﾃｰ 添)ﾄﾏﾄｿｰｽ", "MM_AJI_TOMATO", 100, "g", None, None),
            ("MMI_ESC", "MME_ESC", date(2026, 12, 7), "昼食", "ｱｼﾞのｿﾃｰ 添)ｴｽｶﾍﾞｯｼｭｿｰｽ", "MM_AJI_ESC", 100, "g", None, None),
            ("MMI_SALMON", "MME_SALMON", date(2026, 12, 10), "昼食", "ｻｰﾓﾝﾑﾆｴﾙ 添)ﾎｰﾚﾝ草", "MM_SALMON", 1, "cut", 20, "cut"),
        ]
        for item_id, entry_id, menu_date, daypart, name, master_id, qty, unit, bag_qty, bag_unit in specs:
            session.add(
                MonthlyMenuItem(
                    id=item_id,
                    monthly_menu_id=month_id,
                    menu_master_id=master_id,
                    name=name,
                    daypart=daypart,
                    category="主菜",
                    diet_type="regular",
                    qty_per_serving=qty,
                    unit_type=unit,
                    bag_max_qty=bag_qty,
                    bag_max_unit=bag_unit,
                )
            )
            session.add(
                MonthlyMenuEntry(
                    id=entry_id,
                    monthly_menu_id=month_id,
                    menu_date=menu_date,
                    daypart=daypart,
                    slot_index=0,
                    name=name,
                    category="主菜",
                    diet_type="regular",
                )
            )
        menu_service._register_month_revision(session, month_id)

    summaries = menu_service.get_menu_summaries([month_id])
    assert summaries[month_id]["item_count"] == 4

    snapshot = menu_service.get_monthly_editor_snapshot(month_id)
    unresolved_names = [issue["source_name"] for issue in snapshot["master_checks"]["issues"]]
    assert unresolved_names == ["おろしｿｰｽ", "ﾄﾏﾄｿｰｽ"]
    item_ids = {item["id"] for item in snapshot["items"]}
    for issue in snapshot["master_checks"]["issues"]:
        assert issue["item_id"] in item_ids

    order_probe = SimpleNamespace(
        week_code="2026-12@2026-12-14~2026-12-20",
        facility_code=None,
        lines=[
            SimpleNamespace(
                line_id="L1",
                menu_name="豆腐ﾊﾝﾊﾞｰｸﾞ　添)おろしｿｰｽ",
                daypart="昼食",
                diet_type="regular",
                date=date(2026, 12, 15),
                area_id="2F",
            ),
            SimpleNamespace(
                line_id="L2",
                menu_name="ｱｼﾞのｿﾃｰ 添)ﾄﾏﾄｿｰｽ",
                daypart="夕食",
                diet_type="regular",
                date=date(2026, 12, 19),
                area_id="2F",
            ),
        ],
    )
    unresolved = serialization.menu_amount_resolution(order_probe)
    assert unresolved["status"] == "unresolved"
    assert [row["menu_name"] for row in unresolved["affected_lines"]] == ["おろしｿｰｽ", "ﾄﾏﾄｿｰｽ"]

    oroshi_issue = next(issue for issue in snapshot["master_checks"]["issues"] if issue["source_name"] == "おろしｿｰｽ")
    assert oroshi_issue["is_garnish"] is True
    assert oroshi_issue["parent_menu_name"] == order_probe.lines[0].menu_name
    assert oroshi_issue["dates"] == ["2026-12-15"]
    assert oroshi_issue["suggested_patch"]["unit_type"] is None
    assert oroshi_issue["suggested_patch"]["qty_per_serving"] is None
    res1 = menu_service.monthly_editor_command(
        month_id,
        oroshi_issue["item_id"],
        {"action": "create", "name": "おろしｿｰｽ", "unit_type": "g", "qty_per_serving": 30, "category": "添え"},
        snapshot["revision"],
        action="master",
    )
    tomato_issue = next(issue for issue in res1["snapshot"]["master_checks"]["issues"] if issue["source_name"] == "ﾄﾏﾄｿｰｽ")
    res2 = menu_service.monthly_editor_command(
        month_id,
        tomato_issue["item_id"],
        {"action": "month_only", "name": "ﾄﾏﾄｿｰｽ", "unit_type": "g", "qty_per_serving": 35, "category": "添え"},
        res1["snapshot"]["revision"],
        action="master",
    )
    assert res2["snapshot"]["master_checks"]["issues"] == []
    assert serialization.menu_amount_resolution(order_probe)["status"] == "resolved"


def test_monthly_import_review_surfaces_unregistered_garnish_without_polluting_non_review_upload(
    isolated_formal_schema, monkeypatch
):
    with session_scope() as session:
        session.add(
            MenuMaster(
                id="MM_FISH_MAIN",
                name="白身魚ソテー　添)おろしｿｰｽ",
                normalized_name=menu_service._normalize_menu_name("白身魚ソテー　添)おろしｿｰｽ"),
                unit_type="g",
                qty_per_serving=100,
                category="主菜",
            )
        )

    def _parsed_menu(*_args, **_kwargs):
        return (
            date(2026, 12, 1),
            "常食",
            [{"name": "白身魚ソテー　添)おろしｿｰｽ", "daypart": "昼食", "category": "主菜", "diet_type": "regular"}],
            [{"menu_date": date(2026, 12, 15), "daypart": "昼食", "name": "白身魚ソテー　添)おろしｿｰｽ", "category": "主菜", "diet_type": "regular", "slot_index": 0}],
        )

    monkeypatch.setattr(menu_service, "_parse_monthly_menu", _parsed_menu)

    menu_service.create_menu("2026-12", b"dummy", "menu.xlsx", require_menu_master_review=False)
    with session_scope() as session:
        assert len(session.execute(select(MenuMaster)).scalars().all()) == 1
        assert len(session.execute(select(MonthlyMenuItem)).scalars().all()) == 1

    with pytest.raises(menu_service.MenuMasterResolutionRequired) as caught:
        menu_service.create_menu("2026-12", b"dummy", "menu.xlsx", require_menu_master_review=True)
    assert [issue["source_name"] for issue in caught.value.issues] == ["おろしｿｰｽ"]

    preview = menu_service.create_menu(
        "2026-12",
        b"dummy",
        "menu.xlsx",
        require_menu_master_review=True,
        preview=True,
        menu_master_resolutions=[
            {"source_name": "おろしｿｰｽ", "action": "create", "name": "おろしｿｰｽ", "unit_type": "g", "qty_per_serving": 25}
        ],
    )
    assert preview["issues"] == []
    assert preview["item_count"] == len(preview["items"])

    components = {"source_name": "おろしｿｰｽ", "action": "create",
                  "garnish_component_grams": {"daikon": 55, "ponzu": 6}}
    menu_service.create_menu("2026-12", b"dummy", "menu.xlsx",
                             require_menu_master_review=True, menu_master_resolutions=[components])
    menu_service.create_menu("2026-12", b"dummy", "menu.xlsx", require_menu_master_review=True,
                             menu_master_resolutions=[{**components, "garnish_component_grams": {"other": 65}}])
    with session_scope() as session:
        result = menu_service.resolve_garnish_amount_in_session(session, "おろしｿｰｽ")
        assert (result["qty_per_serving"], result["unit_type"]) == (61, "g")


@pytest.mark.parametrize("components", [{}, {"": 1}, {"valid": True}, {"valid": -1}, {"valid": float("nan")}])
def test_garnish_component_grams_reject_invalid_values(components):
    with pytest.raises(ValueError):
        menu_service._sum_garnish_component_grams(components)


def test_menu_rule_halfwidth_katakana_garnish_matches_fullwidth_pattern_end_to_end(
    isolated_formal_schema, monkeypatch, tmp_path
):
    with session_scope() as session:
        session.add(
            MenuRule(
                id="MRU_SAUCE_20G",
                rule_type="menu",
                match_type="contains",
                menu_pattern="ソース",
                category="添え",
                unit_type="g",
                qty_per_serving=20,
                priority=10,
                active=True,
            )
        )
    registered = accepted_bagging_order(
        monkeypatch,
        tmp_path,
        [
            {
                "date": "2026-12-15",
                "daypart": "昼",
                "menu_name": "豆腐ﾊﾝﾊﾞｰｸﾞ　添)おろしｿｰｽ",
                "diet_type": "regular",
                "area_id": "2F",
                "quantity_original": 4,
                "bag_type": "normal",
            }
        ],
        menu_qty_per_serving=2,
        menu_unit_type="count",
    )
    with session_scope() as session:
        receipt = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == registered["id"])).scalar_one()
        candidate = deepcopy(receipt.payload_json["materialization_candidate"])
    child = next(line for line in candidate["output_lines"] if line["menu_name"] == "おろしｿｰｽ")
    assert (child["menu_category"], child["menu_qty_per_serving"], child["menu_unit_type"], child["quantity_original"]) == ("添え", 20.0, "g", 4)


def test_same_unresolved_garnish_across_multiple_dayparts_diets_and_parents_keeps_all_guidance(
    isolated_formal_schema,
):
    from src.models.menu import MonthlyMenu, MonthlyMenuEntry
    from src.services import menu_service

    month_id = "2026-12"
    with session_scope() as session:
        session.add(MonthlyMenu(id=month_id, month_start=date(2026, 12, 1)))
        session.add_all(
            [
                MonthlyMenuEntry(
                    id="MME_KAREI",
                    monthly_menu_id=month_id,
                    menu_date=date(2026, 12, 15),
                    daypart="昼食",
                    slot_index=0,
                    name="カレイの味噌焼き 添）小松菜",
                    category="主菜",
                    diet_type="regular",
                ),
                MonthlyMenuEntry(
                    id="MME_SABA",
                    monthly_menu_id=month_id,
                    menu_date=date(2026, 12, 31),
                    daypart="夕食",
                    slot_index=0,
                    name="サバの照焼き 添)小松菜",
                    category="主菜",
                    diet_type="soft",
                ),
            ]
        )
        menu_service._register_month_revision(session, month_id)

    snapshot = menu_service.get_monthly_editor_snapshot(month_id)
    issues = snapshot["master_checks"]["issues"]
    assert len(issues) == 2
    observed = [
        (issue["parent_menu_name"], issue["dates"], issue["daypart"], issue["diet_type"])
        for issue in issues
    ]
    assert ("カレイの味噌焼き 添）小松菜", ["2026-12-15"], "昼食", "regular") in observed
    assert ("サバの照焼き 添)小松菜", ["2026-12-31"], "夕食", "soft") in observed
    assert len({issue["item_id"] for issue in issues}) == 2
    item_ids = {item["id"] for item in snapshot["items"]}
    assert all(issue["item_id"] in item_ids for issue in issues)

    res = menu_service.monthly_editor_command(
        month_id,
        issues[0]["item_id"],
        {"action": "create", "name": "小松菜", "unit_type": "g", "qty_per_serving": 30, "category": "添え"},
        snapshot["revision"],
        action="master",
    )
    assert res["snapshot"]["master_checks"]["issues"] == []

