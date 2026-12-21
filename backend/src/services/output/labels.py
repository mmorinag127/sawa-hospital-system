"""Labels implementation for output_builder."""
from .state import Path
from .state import dt_date

from src.services.processing_rules import ProcessingRules
from . import state as state
from .state import (
    Alignment,
    Any,
    Border,
    BytesIO,
    DAILY_LABEL_MENU_ROWS,
    DAILY_LABEL_SHEET_BY_FACILITY_ID,
    STAFF_SEPARATED_CSV,
    DAILY_LABEL_SHEET_MAX_ROWS,
    DAILY_LABEL_SHEET_ORDER,
    DEFAULT_LABEL_FIELDS,
    Font,
    LEGACY_LABEL_FIELDS,
    PatternFill,
    Side,
    StringIO,
    Workbook,
    _LABEL_COMPARISON_KEY,
    csv,
    deepcopy,
    get_column_letter,
    local_directory,
    math,
    order_service,
    re,
    time,
    timedelta,
    uuid4,
)
from .normalization import (
    _accepted_output_candidate,
    _authored_quantity_signature,
    _build_area_alias_map,
    _build_label_details,
    _delivery_lines_have_structural_slots,
    _ensure_date,
    _extract_qty_and_unit,
    _format_amount,
    _format_jp_date,
    _format_number,
    _format_servings,
    _label_area_suffix,
    _normalize_area_id,
    _normalize_temp_label,
    _resolve_label_expiry_date,
)
from .menu_projection import (
    _normalize_daily_label_category_text,
    _normalize_menu_key,
    _normalize_output_daypart,
    build_order_lines_for_outputs,
)
from .bagging import (
    _apply_daily_label_facility_rules_to_bags,
    _build_final_label_bags,
    _daily_label_comparable_diet_types_for_facility,
    _daily_label_display_diet_key,
    _initial_saved_bag_rows,
    _label_config_with_receipt,
)
from .xlsx_package import (
    _safe_sheet_title,
)


def _daily_label_category_suffix_for_bag(bag: dict) -> str:
    diet_key = _daily_label_display_diet_key(bag)
    if diet_key == "regular_bag":
        return "袋分け"
    if not diet_key or diet_key in {"regular", "standard"}:
        return ""
    comparable_diets = _daily_label_comparable_diet_types_for_facility(bag, None)
    if diet_key not in comparable_diets:
        return ""
    return {
        "soft": "軟菜",
        "mixer": "ミキサー",
        "soft_mixer": "ミキサー",
        "daycare": "通所",
        "staff": "職員",
        "diabetes": "糖尿",
        "no_meat": "肉禁",
        "no_fish": "魚禁",
        "no_fried": "揚げ物禁",
        "forbidden_other": "禁",
        "sesame_allergy": "ごま禁",
    }.get(diet_key, "")



def capture_missing_label_comparison(configured: dict, facility_id: str, lines: list[dict]) -> dict | None:
    """Read display-only policy from the same canonical envelope captured for output."""
    if _LABEL_COMPARISON_KEY in configured["facility"] or not any(
        _daily_label_display_diet_key(line) not in {"", "regular", "standard", "regular_bag"} for line in lines
    ):
        return None
    envelope = configured.get("authored_source_envelope")
    if not isinstance(envelope, dict) or envelope.get("facility_id") != facility_id:
        return None
    from src.services import canonical_facility_store as canonical

    day = canonical.facility_change_today().isoformat()
    return _label_comparison_receipt({"facilities": [envelope]}, facility_id, day)



def _label_comparison_receipt(master: dict, facility_id: str, day: str) -> dict | None:
    from src.services import canonical_facility_store as canonical

    selected = canonical.resolve_facility_version(canonical.MasterSnapshot(master, "", "canonical_json"),
                                                  facility_id, day)
    config = selected["facility"]
    if _LABEL_COMPARISON_KEY not in config:
        return None
    return {"facility_id": facility_id, "effective_date": day, "version_id": selected["version"]["version_id"],
            _LABEL_COMPARISON_KEY: _daily_label_comparable_diet_types_for_facility(config, facility_id)}



def validate_output_label_comparison(receipt: dict) -> None:
    from src.services import canonical_facility_store as canonical

    current = _label_comparison_receipt(canonical.read_snapshot().master, receipt["facility_id"],
                                        receipt["effective_date"])
    if current != receipt:
        raise ValueError("bagging_source_changed")



def _append_daily_label_category_suffix(category: str, suffix: str) -> str:
    if not category or not suffix:
        return category
    if suffix in category:
        return category
    return f"{category}（{suffix}）"



def _label_category_for_bag(bag: dict, product_name: str, diet_type: str) -> str:
    category = str(bag.get("menu_category") or "").strip()
    category = _normalize_daily_label_category_text(category)
    suffix = _daily_label_category_suffix_for_bag(bag)
    if category in {"添え", "付属品"}:
        parent_category = _normalize_daily_label_category_text(
            bag.get("parent_menu_category")
            or bag.get("garnish_parent_category")
            or bag.get("accessory_parent_category")
            or ""
        )
        if parent_category.startswith("主菜") or parent_category.startswith("副菜"):
            category = f"{parent_category} 添え"
    if suffix and (category.startswith("主菜") or category.startswith("副菜")):
        category = _append_daily_label_category_suffix(category, suffix)
    return category



def _daily_label_display_product(product_name: str, diet_type: str) -> str:
    if diet_type not in {"mixer", "soft", "soft_mixer"}:
        return product_name
    replacements = {
        "ごぼうと竹輪の煮物": "竹輪の煮物",
        "さつま芋の天ぷら": "さつまいもレモン煮",
    }
    return replacements.get(product_name, product_name)



def _daily_label_amount_cell(amount: float | None, unit: str | None) -> Any:
    if amount is None:
        return ""
    return _format_amount(amount, unit)



def _is_daily_label_excluded_bag(bag: dict) -> bool:
    diet_key = _daily_label_display_diet_key(bag)
    return diet_key in {"no_meat", "no_fish", "no_fried", "forbidden_other", "forbidden"}



def _resolve_label_fields(label_profile: dict) -> tuple[list[str], str]:
    fields = label_profile.get("label_fields")
    if isinstance(fields, list) and any(field in LEGACY_LABEL_FIELDS for field in fields):
        return fields, "legacy"
    return list(DEFAULT_LABEL_FIELDS), "jp"



def _label_display_category(daypart: object, category: str) -> str:
    if _normalize_output_daypart(daypart) == "朝":
        return re.sub(r"^主菜(?=$|[\s（(])", "副菜①", category)
    return category



def _label_payload_legacy(bag: dict, label_profile: dict, facility_name: str | None) -> dict:
    fixed_text = label_profile.get("fixed_text", {})
    expiry_rule = label_profile.get("expiry_rule", "meal_date")
    expiry_date = bag.get("date")
    if expiry_rule == "meal_date" and expiry_date:
        expiry_value = _resolve_label_expiry_date(expiry_date, label_profile)
    else:
        expiry_value = _resolve_label_expiry_date(expiry_date, label_profile)
    menu_category = bag.get("menu_category")
    return {
        "facility_name": facility_name,
        "expiry_date": expiry_value,
        "storage_mode": label_profile.get("storage_mode"),
        "meal_slot": bag.get("daypart"),
        "menu_category": _label_display_category(bag.get("daypart"), menu_category) if menu_category else menu_category,
        "product_name": bag.get("menu_name"),
        "quantity": bag.get("quantity"),
        "details": _build_label_details(bag),
        "maker_info": fixed_text.get("maker_name"),
        "notice": fixed_text.get("notice"),
    }



def _label_payload_jp(bag: dict, label_profile: dict | None = None) -> dict:
    product_name = bag.get("menu_name") or ""
    expiry_value = _resolve_label_expiry_date(bag.get("date"), label_profile)
    raw_per_qty = bag.get("menu_qty_per_serving")
    raw_unit = bag.get("menu_unit_type")
    per_qty, unit = _extract_qty_and_unit(
        raw_per_qty,
        raw_unit,
    )
    if per_qty is not None and unit is None:
        raise ValueError("accepted_label_unit_required")
    servings = bag.get("quantity")
    total_qty = None
    if per_qty is not None and servings is not None:
        try:
            total_qty = float(per_qty) * float(servings)
        except Exception:
            total_qty = None
    diet_type = str(bag.get("diet_type") or "").strip()
    display_product_name = _daily_label_display_product(str(product_name), diet_type)
    menu_value = _label_category_for_bag(bag, str(product_name), diet_type)
    # 重複表示を避けるため、メニュー列は分類（主菜/副菜など）を優先して扱う。
    if menu_value and product_name and str(menu_value).strip() == str(product_name).strip():
        menu_value = ""
    total_amount = _daily_label_amount_cell(total_qty, unit)
    area_suffix = _label_area_suffix(bag.get("area_id"), bag.get("area_name"))
    time_value = str(bag.get("daypart") or "").strip()
    if area_suffix:
        time_value = f"{time_value}{area_suffix}".strip()
    source_refs = bag.get("_source_refs") or bag.get("source_refs") or []
    source_row_indexes: list[int] = []
    if isinstance(source_refs, list):
        for ref in source_refs:
            if not isinstance(ref, dict):
                continue
            try:
                source_row_indexes.append(int(ref.get("source_row_index")))
            except Exception:
                continue
    return {
        "呼び出し番号": "",
        "発行枚数": 1,
        "賞味期限": _format_jp_date(expiry_value),
        "時間": time_value,
        "メニュー": menu_value,
        "温・冷": _normalize_temp_label(bag.get("menu_temp_type")),
        "商品名１": display_product_name,
        "商品名２": "",
        "内容量": total_amount,
        "内容詳細": _daily_label_amount_cell(per_qty, unit),
        "": _format_servings(servings),
        "_sort_date": expiry_value.isoformat() if hasattr(expiry_value, "isoformat") else str(expiry_value or ""),
        "_sort_source_row": min(source_row_indexes) if source_row_indexes else None,
        "_sort_diet": _daily_label_display_diet_key(bag),
        "_sort_area": _normalize_area_id(bag.get("area_id")) or "",
    }



def _merge_label_rows(rows: list[dict], fields: list[str]) -> list[dict]:
    if not rows:
        return []
    rows = _split_daily_label_serving_rows(rows)
    group_fields = [field for field in fields if field not in {"呼び出し番号", "発行枚数"}]
    grouped: dict[tuple, dict] = {}
    counts: dict[tuple, int] = {}
    for row in rows:
        key = tuple(row.get(field, "") for field in group_fields)
        if key not in grouped:
            grouped[key] = dict(row)
            counts[key] = 0
        counts[key] += 1
    merged = []
    for key, row in grouped.items():
        row["発行枚数"] = counts.get(key, 1)
        merged.append(row)
    daypart_order = {"朝": 0, "昼": 1, "夕": 2}
    category_order = {
        "主菜": 0,
        "主菜（軟菜）": 1,
        "主菜（ミキサー）": 2,
        "副菜①": 3,
        "副菜①（軟菜）": 4,
        "副菜①（ミキサー）": 5,
        "副菜②": 6,
        "副菜②（軟菜）": 7,
        "副菜②（ミキサー）": 8,
        "副菜③": 9,
        "副菜③（軟菜）": 10,
        "副菜③（ミキサー）": 11,
        "副菜": 12,
        "副菜（軟菜）": 13,
        "副菜（ミキサー）": 14,
        "ソース": 15,
    }
    diet_order = {
        "": 0,
        "regular": 0,
        "regular_bag": 0,
        "standard": 0,
        "soft": 1,
        "soft_mixer": 1,
        "mixer": 2,
    }
    area_order = {"": 0, "X": 0, "2F": 1, "3F": 2}

    def split_time_text(value: Any) -> tuple[str, str]:
        text = str(value or "").strip()
        if not text:
            return "", ""
        daypart = text[:1]
        area = text[1:].strip(" 　")
        return daypart, area

    def normalize_category_for_sort(value: Any) -> str:
        text = str(value or "").strip()
        if text in category_order:
            return text
        if text.startswith("主菜"):
            if "ミキサー" in text:
                return "主菜（ミキサー）"
            if "軟菜" in text:
                return "主菜（軟菜）"
            return "主菜"
        if text.startswith("副菜①"):
            if "ミキサー" in text:
                return "副菜①（ミキサー）"
            if "軟菜" in text:
                return "副菜①（軟菜）"
            return "副菜①"
        if text.startswith("副菜②"):
            if "ミキサー" in text:
                return "副菜②（ミキサー）"
            if "軟菜" in text:
                return "副菜②（軟菜）"
            return "副菜②"
        if text.startswith("副菜③"):
            if "ミキサー" in text:
                return "副菜③（ミキサー）"
            if "軟菜" in text:
                return "副菜③（軟菜）"
            return "副菜③"
        if text.startswith("副菜"):
            if "ミキサー" in text:
                return "副菜（ミキサー）"
            if "軟菜" in text:
                return "副菜（軟菜）"
            return "副菜"
        return text

    def variant_for_sort(value: Any, explicit_diet: Any = None) -> str:
        diet = str(explicit_diet or "").strip()
        if diet:
            return diet
        text = str(value or "").strip()
        if "ミキサー" in text:
            return "mixer"
        if "軟菜" in text:
            return "soft"
        return "regular"

    def area_for_sort(row: dict, time_text: str) -> str:
        explicit = str(row.get("_sort_area") or "").strip()
        if explicit:
            return explicit
        _daypart, area = split_time_text(time_text)
        normalized = _normalize_area_id(area)
        return normalized or area

    def sort_key(row: dict) -> tuple:
        time_text = str(row.get("時間") or "")
        daypart, area = split_time_text(time_text)
        category = normalize_category_for_sort(row.get("メニュー"))
        variant = variant_for_sort(row.get("メニュー"), row.get("_sort_diet"))
        area_key = area_for_sort(row, time_text)
        try:
            source_row_sort = int(row.get("_sort_source_row"))
        except Exception:
            source_row_sort = 999999
        try:
            serving_sort = -float(row.get("") or 0)
        except Exception:
            serving_sort = 0
        return (
            row.get("_sort_date") or row.get("賞味期限", ""),
            daypart_order.get(daypart, 99),
            source_row_sort,
            category_order.get(category, 99),
            row.get("商品名１", ""),
            diet_order.get(variant, 50),
            area_order.get(area_key, 50),
            time_text,
            serving_sort,
        )

    merged.sort(
        key=sort_key
    )
    for row in merged:
        row["メニュー"] = _label_display_category(row.get("時間"), row.get("メニュー", ""))
        for key in list(row.keys()):
            if str(key).startswith("_sort_"):
                row.pop(key, None)
    return merged



def _daily_label_max_servings(row: dict) -> int | None:
    product = str(row.get("商品名１") or "")
    category = str(row.get("メニュー") or "")
    if "ミキサー" in category:
        return None
    if product in {"ごぼうと竹輪の煮物", "竹輪の煮物"}:
        return 20
    if product == "豚肉と白菜のすき煮":
        return 15
    if product == "さつま芋の天ぷら":
        return 10
    if product == "煮込みハンバーグ":
        return 10
    return None



def _split_daily_label_serving_rows(rows: list[dict]) -> list[dict]:
    split: list[dict] = []
    for row in rows:
        max_servings = _daily_label_max_servings(row)
        servings = row.get("")
        try:
            servings_value = float(servings)
        except Exception:
            split.append(row)
            continue
        if not max_servings or servings_value <= max_servings:
            split.append(row)
            continue
        detail_value = row.get("内容詳細")
        try:
            per_qty = float(detail_value)
        except Exception:
            match = re.search(r"[-+]?[0-9]*\.?[0-9]+", str(detail_value or ""))
            per_qty = float(match.group(0)) if match else None
        remaining = servings_value
        while remaining > 0:
            chunk = float(max_servings) if remaining > max_servings else remaining
            next_row = dict(row)
            next_row[""] = int(chunk) if chunk.is_integer() else chunk
            if per_qty is not None:
                total = per_qty * chunk
                next_row["内容量"] = f"{_format_number(total)}個" if "個" in str(detail_value or "") else total
            split.append(next_row)
            remaining -= chunk
    return split



def _write_label_csv(path: Path, labels: list[dict], label_fields: list[str]) -> None:
    fieldnames = label_fields or (list(labels[0].keys()) if labels else [])
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for label in labels:
        writer.writerow({key: label.get(key, "") for key in fieldnames})
    try:
        content = buffer.getvalue().encode("cp932")
    except UnicodeEncodeError as exc:
        invalid = []
        for character in dict.fromkeys(exc.object):
            try:
                character.encode("cp932")
            except UnicodeEncodeError:
                invalid.append(character)
        raise ValueError(f"MS932で表せない文字「{'」「'.join(invalid)}」があるため、CSVを出力できません。") from exc
    path.write_bytes(content)



def _build_label_rows(
    bags: list[dict],
    label_profile: dict,
    facility_name: str | None,
    *,
    separate_regular_staff: bool = False,
) -> tuple[list[dict], list[str], str]:
    label_fields, label_format = _resolve_label_fields(label_profile)
    if label_format == "legacy":
        labels = [
            _label_payload_legacy(bag, label_profile, facility_name)
            for bag in bags
            if not _is_daily_label_excluded_bag(bag)
        ]
        return labels, label_fields, label_format
    labels = [_label_payload_jp(bag, label_profile) for bag in bags if not _is_daily_label_excluded_bag(bag)]
    if separate_regular_staff:
        # 同じ印字内容の袋をまとめる前に、食種を印字項目に反映する。
        for label in labels:
            suffix = {"regular": "常食", "staff": "職員"}.get(label["_sort_diet"])
            if suffix:
                label["メニュー"] = _append_daily_label_category_suffix(label["メニュー"], suffix) or suffix
    merged = _merge_label_rows(labels, label_fields)
    return merged, label_fields, label_format



def _apply_daily_label_sheet_shape(ws, max_rows: int | None = None) -> None:
    thin = Side(style="thin", color="000000")
    hair = Side(style="hair", color="000000")
    header_fill = PatternFill("solid", fgColor="FFFF99")
    cold_fill = PatternFill("solid", fgColor="CCFFFF")
    warm_fill = PatternFill("solid", fgColor="FFCCFF")
    header_font = Font(name="ＭＳ Ｐゴシック", size=11, bold=False)
    body_font = Font(name="ＭＳ Ｐゴシック", size=11)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    for row_idx in range(1, (max_rows or ws.max_row) + 1):
        ws.row_dimensions[row_idx].height = 25.5
    if max_rows and ws.max_row < max_rows:
        for row_idx in range(ws.max_row + 1, max_rows + 1):
            ws.cell(row=row_idx, column=11, value="")
    ws.row_dimensions[1].height = 39
    for col_idx, width in enumerate([8.125, 6.5, 15.25, 6.375, 14.625, 10, 22.5, 13.75, 9, 12, 10], start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 80), min_col=1, max_col=11):
        for cell in row:
            cell.font = body_font
            cell.alignment = left if cell.column in {7, 8} else center
            if cell.row == 1:
                cell.font = header_font
                cell.fill = header_fill
            elif cell.column == 6 and str(cell.value or "") == "冷菜":
                cell.fill = cold_fill
            elif cell.column == 6 and str(cell.value or "") == "温菜":
                cell.fill = warm_fill
            cell.border = Border(
                left=thin if cell.column == 1 else hair,
                right=thin if cell.column == 11 else hair,
                top=thin if cell.row == 1 else hair,
                bottom=thin if cell.row in {1, ws.max_row} else hair,
            )



def _populate_daily_label_menu_sheet(ws, target_date: dt_date) -> None:
    ws.append(["製造日", "賞味期限", "時間", "メニュー", "温・冷", "商品名１", "商品名２", "内容詳細", "赤字は触らない", "", ""])
    manufacture_date = target_date - timedelta(days=4)
    for row_idx, (daypart, menu_category, temp, product_name, product_name2, detail) in enumerate(
        DAILY_LABEL_MENU_ROWS,
        start=2,
    ):
        ws.cell(row=row_idx, column=1, value=manufacture_date if row_idx == 2 else "")
        ws.cell(row=row_idx, column=2, value=target_date if row_idx == 2 else "")
        ws.cell(row=row_idx, column=3, value=daypart)
        ws.cell(row=row_idx, column=4, value=menu_category)
        ws.cell(row=row_idx, column=5, value=temp)
        ws.cell(row=row_idx, column=6, value=product_name)
        ws.cell(row=row_idx, column=7, value=product_name2)
        ws.cell(row=row_idx, column=8, value=detail)
    _apply_daily_label_sheet_shape(ws, DAILY_LABEL_SHEET_MAX_ROWS.get(ws.title))



def _populate_label_sheet(ws, fieldnames: list[str], rows: list[dict]) -> None:
    ws.append(fieldnames)
    for row in rows:
        ws.append([row.get(field, "") for field in fieldnames])
    _apply_daily_label_sheet_shape(ws)



def _daily_label_sheet_name(facility_code: str | None, facility_name: str | None) -> str:
    code = str(facility_code or "").strip()
    if code in DAILY_LABEL_SHEET_BY_FACILITY_ID:
        return DAILY_LABEL_SHEET_BY_FACILITY_ID[code]
    name = str(facility_name or code or "").strip()
    return name or "ラベル"



def _daily_label_group_sort_key(group: dict) -> tuple[int, str]:
    sheet_name = _daily_label_sheet_name(group.get("facility_code"), group.get("facility_name"))
    try:
        return DAILY_LABEL_SHEET_ORDER.index(sheet_name), sheet_name
    except ValueError:
        return len(DAILY_LABEL_SHEET_ORDER), sheet_name



def _daily_label_line_quantity(line: dict) -> tuple[Any, float | None]:
    qty = line.get("quantity_corrected")
    if qty is None:
        qty = line.get("quantity_original")
    if qty is None:
        return None, None
    if isinstance(qty, bool):
        raise ValueError("label_quantity_unresolved")
    try:
        value = float(qty)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("label_quantity_unresolved") from exc
    if not math.isfinite(value):
        raise ValueError("label_quantity_unresolved")
    return qty, value



def _line_to_label_bag(order_id: str, facility_code: str | None, line: dict) -> dict:
    qty, _ = _daily_label_line_quantity(line)
    if qty is None:
        raise ValueError("label_quantity_unresolved")
    return {
        "order_id": order_id,
        "facility": facility_code,
        "date": _ensure_date(line.get("date")),
        "daypart": line.get("daypart"),
        "menu_name": line.get("menu_name"),
        "menu_category": line.get("menu_category"),
        **({"parent_menu_category": line.get("parent_menu_category")}
           if line.get("_derived_accessory_kind") == "separate_sauce" else {}),
        "diet_type": line.get("diet_type"),
        "source_diet_type": line.get("source_diet_type"),
        "area_id": line.get("area_id"),
        "bag_type": line.get("bag_type"),
        "menu_unit_type": line.get("menu_unit_type"),
        "menu_qty_per_serving": line.get("menu_qty_per_serving"),
        "menu_temp_type": line.get("menu_temp_type"),
        "quantity": qty,
    }



def _append_zero_quantity_label_bags(group: dict, ctx: dict, target_date: dt_date) -> None:
    existing_keys = {
        (
            _ensure_date(bag.get("date")),
            bag.get("daypart"),
            bag.get("menu_name"),
            bag.get("diet_type"),
            bag.get("area_id"),
        )
        for bag in group.get("bags", [])
    }
    order_id = str(ctx.get("order_for_outputs", {}).get("id") or ctx.get("order", {}).get("id") or "")
    facility_code = str(ctx.get("order_for_outputs", {}).get("facility") or "").strip()
    pending_bags: list[dict] = []
    for line in ctx.get("order_lines", []):
        line_date = _ensure_date(line.get("date"))
        if line_date != target_date:
            continue
        _, qty_value = _daily_label_line_quantity(line)
        if qty_value is None or qty_value != 0:
            continue
        key = (
            line_date,
            line.get("daypart"),
            line.get("menu_name"),
            line.get("diet_type"),
            line.get("area_id"),
        )
        if key in existing_keys:
            continue
        zero_bag = _line_to_label_bag(order_id, facility_code, line)
        pending_bags.append(zero_bag)
        existing_keys.add(key)
    if pending_bags:
        pending_bags = _apply_daily_label_facility_rules_to_bags(
            pending_bags,
            group.get("facility_config") if isinstance(group.get("facility_config"), dict) else None,
            facility_code,
        )
        group.setdefault("bags", []).extend(pending_bags)



def _append_zero_quantity_label_bags_for_order_context(bags: list[dict], ctx: dict, target_date: dt_date) -> list[dict]:
    facility_config = ctx.get("facility_config") if isinstance(ctx.get("facility_config"), dict) else {}
    group = {
        "bags": list(bags),
        "facility_config": facility_config,
    }
    _append_zero_quantity_label_bags(group, ctx, target_date)
    return group.get("bags") or []



def _create_daily_labels_sheet(
    workbook,
    used_titles: set[str],
    *,
    title_seed: str,
    bags: list[dict],
    label_profile: dict,
    facility_name: str | None,
) -> str:
    labels, label_fields, _ = _build_label_rows(bags, label_profile, facility_name)
    if not labels:
        raise ValueError("label rows not found for target date")
    ws = workbook.create_sheet(title=_safe_sheet_title(title_seed, "ラベル", used_titles))
    _populate_label_sheet(ws, label_fields, labels)
    return ws.title



def _safe_output_filename(value: str, fallback: str) -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r'[\\/:*?"<>|]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or fallback



def _create_daily_label_workbook_bytes(
    *,
    target_date: dt_date,
    group: dict,
) -> tuple[bytes, str]:
    workbook = Workbook()
    workbook.remove(workbook.active)
    used_titles: set[str] = set()
    sheet_name = _create_daily_labels_sheet(
        workbook,
        used_titles,
        title_seed=_daily_label_sheet_name(group.get("facility_code"), group.get("facility_name")),
        bags=group["bags"],
        label_profile=group["label_profile"],
        facility_name=group["facility_config"].get("facility_name"),
    )
    buffer = BytesIO()
    workbook.save(buffer)
    facility_name = str(group.get("facility_name") or group.get("facility_code") or sheet_name or "facility").strip()
    filename = _safe_output_filename(f"{target_date.isoformat()}_{facility_name}_labels.xlsx", "daily_labels.xlsx")
    return buffer.getvalue(), filename



def _create_daily_label_csv_bytes(
    *,
    target_date: dt_date,
    group: dict,
) -> tuple[bytes, str]:
    labels, label_fields, _ = _build_label_rows(
        group["bags"],
        group["label_profile"],
        group["facility_config"].get("facility_name"),
        separate_regular_staff=group.get("facility_code") in STAFF_SEPARATED_CSV,
    )
    if not labels:
        raise ValueError("label rows not found for target date")
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=label_fields)
    writer.writeheader()
    for label in labels:
        writer.writerow({field: label.get(field, "") for field in label_fields})
    facility_name = str(group.get("facility_name") or group.get("facility_code") or "facility").strip()
    filename = _safe_output_filename(f"{target_date.isoformat()}_{facility_name}_labels.csv", "daily_labels.csv")
    try:
        return buffer.getvalue().encode("cp932"), filename
    except UnicodeEncodeError as exc:
        character = exc.object[exc.start]
        raise ValueError(
            f"{target_date.isoformat()}のラベルにMS932で表せない文字「{character}」が含まれています。"
            "元の文字を保持するには、同じ日付のラベルをExcel形式で出力してください。"
        ) from exc



def build_label_workbook_for_order(order_id: str, *, target_date: dt_date | None = None) -> tuple[Path, str]:
    ctx = _prepare_output_context(order_id, include_bags=True, include_ocr_menu_meta=False, require_invoice=False)
    bags = ctx.get("bags") or []
    if target_date is not None:
        bags = [bag for bag in bags if _ensure_date(bag.get("date")) == target_date]
        bags = _append_zero_quantity_label_bags_for_order_context(bags, ctx, target_date)
    if not bags:
        raise ValueError("label rows not found")
    facility_config = ctx.get("facility_config") or {}
    order_for_outputs = ctx.get("order_for_outputs") or ctx.get("order") or {}
    facility_code = str(order_for_outputs.get("facility") or "").strip()
    facility_name = str(facility_config.get("facility_name") or facility_code or "").strip()
    from src.services import computation_cache as cache
    from src.db import session_scope
    from io import BytesIO

    def render():
        workbook = Workbook()
        workbook.remove(workbook.active)
        _create_daily_labels_sheet(workbook, set(), title_seed=_daily_label_sheet_name(facility_code, facility_name),
                                   bags=bags, label_profile=ctx["label_profile"], facility_name=facility_name)
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()

    date_part = target_date.isoformat() if target_date else "all"
    title = facility_name or _safe_sheet_title(_daily_label_sheet_name(facility_code, facility_name), "ラベル", set())
    filename = _safe_output_filename(f"{date_part}_{title}_labels.xlsx", f"{order_id}_labels.xlsx")
    path = local_directory(state.OUTPUT_DIR) / f"{order_id}_labels_{date_part}_{uuid4().hex}.xlsx"
    key = cache.identity("labels/v1", f"{order_id}/{date_part}", [bags, ctx["label_profile"], facility_code, facility_name])
    with session_scope() as derived:
        content = cache.compute(derived, key, render)
    path.write_bytes(content)
    return path, filename



def build_label_csv_for_order(order_id: str, *, target_date: dt_date | None = None) -> tuple[Path, str]:
    ctx = _prepare_output_context(order_id, include_bags=True, include_ocr_menu_meta=False, require_invoice=False)
    bags = ctx.get("bags") or []
    if target_date is not None:
        bags = [bag for bag in bags if _ensure_date(bag.get("date")) == target_date]
        bags = _append_zero_quantity_label_bags_for_order_context(bags, ctx, target_date)
    if not bags:
        raise ValueError("label rows not found")
    facility_config = ctx.get("facility_config") or {}
    facility_name = str(facility_config.get("facility_name") or "").strip()
    labels, label_fields, _ = _build_label_rows(bags, ctx["label_profile"], facility_name)
    if not labels:
        raise ValueError("label rows not found")
    date_part = target_date.isoformat() if target_date else "all"
    filename = _safe_output_filename(f"{date_part}_{facility_name or order_id}_labels.csv", f"{order_id}_labels.csv")
    path = local_directory(state.OUTPUT_DIR) / f"{order_id}_labels_{date_part}_{uuid4().hex}.csv"
    _write_label_csv(path, labels, label_fields)
    return path, filename



def _resolve_captured_invoice_template(facility_config: dict, *, order_id=None, accepted_candidate=None) -> dict:
    from src.services.config_validator import _validate_invoice_columns

    template = facility_config.get("invoice_template")
    if order_id is not None:
        from src.services.invoice_column_correction_service import trial_invoice_template
        correction = trial_invoice_template(order_id, accepted_candidate)
        if correction is not None:
            template = correction
    if not isinstance(template, dict) or not isinstance(template.get("columns"), list) or not template["columns"]:
        raise ValueError("accepted_invoice_template_required")
    if not isinstance(template.get("template_uri"), str) or not template["template_uri"].strip():
        raise ValueError("accepted_invoice_template_required")
    errors = []
    _validate_invoice_columns(template["columns"], "invoice_template.columns", errors)
    if errors:
        raise ValueError("accepted_invoice_columns_invalid: " + "; ".join(errors))
    for column in template["columns"]:
        if column["source"] == "quantity":
            _authored_quantity_signature(column, _build_area_alias_map(facility_config))
    for key in ("template_uri", "sheet_name"):
        if key in template and template[key] is not None and (not isinstance(template[key], str) or not template[key].strip()):
            raise ValueError("accepted_invoice_" + key + "_invalid")
    if "include_menu_name" in template and type(template["include_menu_name"]) is not bool:
        raise ValueError("accepted_invoice_include_menu_name_invalid")
    return deepcopy(template)



def _prepare_output_context(
    order_id: str,
    *,
    include_bags: bool = True,
    include_ocr_menu_meta: bool = True,
    include_expanded_copy: bool = True,
    timings: dict[str, float] | None = None,
    original_adoption: dict | None = None,
    require_invoice: bool = True,
) -> dict:
    order_started = time.perf_counter()
    order = original_adoption["order"] if original_adoption is not None else order_service.get_order_for_output_read(order_id)
    if timings is not None:
        timings["prepare_get_order_ms"] = round((time.perf_counter() - order_started) * 1000, 1)
    if not order:
        raise ValueError("order not found")

    facility_id = order.get("facility")
    facility_started = time.perf_counter()
    accepted_candidate = original_adoption["candidate"] if original_adoption is not None else _accepted_output_candidate(order)
    imported = accepted_candidate.get("initial_saved_import") is not None
    if imported:
        include_ocr_menu_meta = False
    rules = ProcessingRules.captured(accepted_candidate.get("configured_input"), error="accepted output facility configuration missing")
    facility_config = rules.facility
    if timings is not None:
        timings["prepare_facility_config_ms"] = round((time.perf_counter() - facility_started) * 1000, 1)
    if not facility_config:
        raise ValueError("accepted output facility configuration missing")

    packaging_policy = rules.packaging
    label_profile = rules.labels
    invoice_template = _resolve_captured_invoice_template(facility_config, order_id=order_id,
        accepted_candidate=accepted_candidate) if require_invoice else None
    facility_config = _label_config_with_receipt(facility_config, accepted_candidate.get("label_comparison"))
    policy_started = time.perf_counter()
    quantity_rules = rules.quantities
    if timings is not None:
        timings["prepare_ingest_policy_ms"] = round((time.perf_counter() - policy_started) * 1000, 1)

    order_lines_started = time.perf_counter()
    order_lines = build_order_lines_for_outputs(
        order,
        include_expanded_copy=include_expanded_copy,
        timings=timings,
        accepted_candidate=accepted_candidate,
    )
    if timings is not None:
        timings["prepare_order_lines_ms"] = round((time.perf_counter() - order_lines_started) * 1000, 1)
    order_for_outputs = {**order, "lines": order_lines}
    week_value = (
        str(order.get("stored_week_value") or "").strip()
        or str(order.get("week_value") or "").strip()
        or str(order.get("persisted_week_value") or "").strip()
        or str(order.get("week") or "").strip()
        or str(order.get("week_code") or "").strip()
    )
    ocr_started = time.perf_counter()
    has_structural_slots = _delivery_lines_have_structural_slots(order_lines, quantity_rules)
    if include_ocr_menu_meta and not has_structural_slots:
        entries = accepted_candidate.get("output_ocr_menu_entries")
        if not isinstance(entries, list):
            raise ValueError("accepted OCR menu receipt missing")
        defaults = accepted_candidate.get("output_ocr_menu_defaults")
        if not isinstance(defaults, dict):
            raise ValueError("accepted OCR menu defaults receipt missing")
        by_menu = {}
        for entry in entries:
            by_menu.setdefault((_ensure_date(entry.get("date")), _normalize_menu_key(entry.get("menu_name"))), entry)
        ocr_menu_meta = {"entries": entries, "by_menu": by_menu, "entry_defaults": defaults, "issues": [issue for entry in entries for issue in entry.get("ocr_issues", [])], "review_required_count": sum(bool(entry.get("needs_review")) for entry in entries)}
    else:
        ocr_menu_meta = {"entries": [], "by_menu": {}, "entry_defaults": {}}
    if timings is not None:
        timings["prepare_ocr_menu_meta_ms"] = round((time.perf_counter() - ocr_started) * 1000, 1)
        timings["prepare_ocr_menu_meta_skipped"] = 1.0 if has_structural_slots else 0.0

    bags = []
    if include_bags:
        bags_started = time.perf_counter()
        bags = _initial_saved_bag_rows(accepted_candidate, native_dates=True) if imported else _build_final_label_bags(
            order_for_outputs,
            packaging_policy=packaging_policy,
            quantity_rules=quantity_rules,
            week_value=week_value,
            facility_id=facility_id,
            facility_config=facility_config,
        )
        if imported:
            # Bind display metadata on a copy, never rewrite accepted saved rows.
            bags = _apply_daily_label_facility_rules_to_bags(bags, facility_config, facility_id)
        if timings is not None:
            timings["prepare_bags_ms"] = round((time.perf_counter() - bags_started) * 1000, 1)
    return {
        "order": order,
        "accepted_candidate": accepted_candidate,
        "facility_config": facility_config,
        "label_profile": label_profile,
        "invoice_template": invoice_template,
        "quantity_rules": quantity_rules,
        "order_lines": order_lines,
        "order_for_outputs": order_for_outputs,
        "ocr_menu_meta": ocr_menu_meta,
        "bags": bags,
    }
