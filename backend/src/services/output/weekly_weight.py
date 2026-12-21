"""Weekly weight implementation for output_builder."""
from .state import Any

from . import state as state
from .state import (
    Path,
    Workbook,
    _WEEKLY_WEIGHT_DAYPART_SLOTS,
    _WEEKLY_WEIGHT_MERGED_RANGES,
    _WEEKLY_WEIGHT_REGULAR_DIETS,
    _WEEKLY_WEIGHT_SOFT_MIXER_DIETS,
    bucket_diet_type_for_aggregation,
    datetime,
    dt_date,
    load_workbook,
    local_directory,
    logger,
    math,
    order_service,
    re,
    timedelta,
    zipfile,
)
from .normalization import (
    _ensure_date,
    _format_number,
    _normalize_diet_key,
    _normalize_unit_type,
    _safe_qty,
)
from .menu_projection import (
    _normalize_output_daypart,
)
from .labels import (
    _prepare_output_context,
)


def _weekly_weight_start(target_date: dt_date) -> dt_date:
    return target_date - timedelta(days=(target_date.weekday() + 1) % 7)



def weekly_weight_period(
    target_date: dt_date | None = None, *, start: dt_date | None = None, end: dt_date | None = None,
) -> tuple[dt_date, dt_date]:
    if (start is None) != (end is None):
        raise ValueError("weekly_weight_period_pair_required")
    if start is not None:
        if (type(start) is not dt_date or type(end) is not dt_date or end < start
                or (end - start).days > 6 or _weekly_weight_start(start) != _weekly_weight_start(end)):
            raise ValueError("weekly_weight_period_invalid")
        if target_date is not None and (type(target_date) is not dt_date or not start <= target_date <= end):
            raise ValueError("weekly_weight_date_period_mismatch")
        return start, end
    if type(target_date) is not dt_date:
        raise ValueError("weekly_weight_date_required")
    week_start = _weekly_weight_start(target_date)
    return week_start, week_start + timedelta(days=6)



def _weekly_weight_sheet_title(week_start: dt_date, week_end: dt_date | None = None) -> str:
    if week_end is None:
        week_end = week_start + timedelta(days=6)
    return f"{week_start.month}月{week_start.day}日～{week_end.month}月{week_end.day}日"



def _weekly_weight_reference_layout_path() -> Path | None:
    relative_path = Path("input_example") / "2026.0512" / "May 10-16 2026 Weight.xlsx"
    for parent in Path(__file__).resolve().parents:
        candidate = parent / relative_path
        if candidate.exists():
            return candidate
    return None



def _normalize_weekly_weight_slot(value: Any) -> str:
    text = str(value or "").strip()
    compact = re.sub(r"\s+", "", text)
    if compact in {"副1", "副①", "副一", "副菜1", "副菜①", "副菜一"}:
        return "副①"
    if compact in {"副2", "副②", "副二", "副菜2", "副菜②", "副菜二"}:
        return "副②"
    if compact.upper() in {"主A", "主Ａ", "主菜A", "主菜Ａ"}:
        return "主Ａ"
    if compact in {"主", "主菜"}:
        return "主"
    raise ValueError("weekly_weight_category_unresolved")



def _weekly_weight_slot_for_line(line: dict) -> str:
    raw_daypart = str(line.get("daypart") or "").strip()
    daypart = {"朝": "朝", "朝食": "朝", "昼": "昼", "昼食": "昼", "夕": "夕", "夕食": "夕"}.get(raw_daypart)
    if daypart is None:
        raise ValueError("weekly_weight_daypart_unresolved")
    category = (line.get("parent_menu_category") if line.get("_derived_accessory_kind") == "separate_sauce"
                else line.get("menu_category"))
    slot = _normalize_weekly_weight_slot(category)
    if slot == "主":
        slot = {"朝": "副①", "昼": "主Ａ", "夕": "主"}[daypart]
    if slot not in dict(_WEEKLY_WEIGHT_DAYPART_SLOTS)[daypart]:
        raise ValueError("weekly_weight_slot_unsupported")
    return slot



def _weekly_weight_format_amount(amounts: dict[str, float]) -> Any:
    literal = amounts.get("__literal__") if isinstance(amounts, dict) else None
    if literal not in (None, ""):
        return literal
    if not amounts:
        return None
    main_unit = amounts.get("__main_unit__")
    main_count = amounts.get("__main_count__")
    garnish_amount = amounts.get("__garnish_amount__")
    if main_unit not in (None, "") and main_count not in (None, ""):
        main = f"{_format_number(float(main_count))}{main_unit}"
        try:
            garnish_value = float(garnish_amount)
        except (TypeError, ValueError):
            garnish_value = 0.0
        if math.isfinite(garnish_value) and garnish_value > 0:
            garnish_unit = str(amounts.get("__garnish_unit__") or "g")
            display_value = round(garnish_value / 1000, 1) if garnish_unit == "g" else garnish_value
            garnish_label = str(amounts.get("__garnish_label__") or "")
            separator = str(amounts.get("__garnish_separator__") or "、")
            return f"{main}{separator}{garnish_label}{_format_number(display_value)}"
        return main
    parts: list[str] = []
    separate = amounts.get("__separate_sauce__")
    for unit, raw_value in sorted(amounts.items(), key=lambda item: (bool(separate and item[0] == "g"), item[0])):
        if str(unit).startswith("__"):
            continue
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        if unit == "g":
            parts.append(round(value / 1000, 4 if separate else 1))
        else:
            parts.append(f"{_format_number(value)}{unit}")
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return "、".join(str(part) for part in parts)



def _weekly_weight_rule_garnish_label(menu_name: str, diet: str) -> tuple[str, str]:
    separator = "、" if diet in {"soft", "mixer", "soft_mixer"} else "＋"
    if "煮込みハンバーグ" in menu_name:
        return ("", "、") if diet in {"soft", "mixer", "soft_mixer"} else ("ソース", "＋")
    if "アジのちゃんちゃん焼き" in menu_name:
        return "野菜", separator
    if any(name in menu_name for name in ("鶏唐揚げ", "サバの塩焼き", "チキンカツ")):
        return "添", "、"
    return "", separator



def _weekly_weight_add_amount(target: dict[str, float], line: dict, quantity: float) -> None:
    if line.get("_derived_accessory_kind") == "separate_sauce":
        target["__separate_sauce__"] = True
    literal = line.get("actual_amount_label") or line.get("weekly_weight_amount_label")
    if literal not in (None, ""):
        target["__literal__"] = str(literal)
        return
    rule_amounts = order_service._daily_bag_rule_amounts(line, quantity)  # noqa: SLF001
    if rule_amounts:
        main_items = [(unit, value) for unit, value in rule_amounts.items() if unit != "g"]
        if main_items:
            main_unit, main_count = main_items[0]
            target["__main_unit__"] = str(main_unit)
            target["__main_count__"] = round(float(target.get("__main_count__", 0.0)) + float(main_count), 4)
            if "g" in rule_amounts:
                target["__garnish_unit__"] = "g"
                target["__garnish_amount__"] = round(float(target.get("__garnish_amount__", 0.0)) + float(rule_amounts["g"]), 4)
                garnish_label, separator = _weekly_weight_rule_garnish_label(
                    str(line.get("menu_name") or ""),
                    bucket_diet_type_for_aggregation(line.get("diet_type")) or "",
                )
                target["__garnish_label__"] = garnish_label
                target["__garnish_separator__"] = separator
            return
        for unit, amount in rule_amounts.items():
            target[unit] = round(target.get(unit, 0.0) + float(amount), 4)
        return
    unit = _normalize_unit_type(line.get("menu_unit_type") or line.get("actual_unit_type"))
    if not unit:
        return
    amount = None
    try:
        per_serving = line.get("menu_qty_per_serving")
        if per_serving is not None:
            per_value = float(per_serving)
            if math.isfinite(per_value) and per_value >= 0:
                amount = per_value * quantity
    except (TypeError, ValueError):
        amount = None
    if amount is None:
        try:
            actual_amount = float(line.get("actual_amount"))
            if math.isfinite(actual_amount) and actual_amount >= 0:
                amount = actual_amount
        except (TypeError, ValueError):
            amount = None
    if amount is not None:
        target[unit] = round(target.get(unit, 0.0) + float(amount), 4)



def _build_weekly_weight_workbook_shell(week_start: dt_date) -> Workbook:
    from openpyxl.cell.cell import MergedCell
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    reference_layout = _weekly_weight_reference_layout_path()
    if reference_layout is not None:
        workbook = load_workbook(reference_layout)
        ws = workbook.worksheets[0]
        ws.title = _weekly_weight_sheet_title(week_start)
        setattr(workbook, "_weekly_weight_reference_layout", True)
        for row_idx in range(11, 67):
            for col_idx in range(3, 10):
                cell = ws.cell(row=row_idx, column=col_idx)
                if not isinstance(cell, MergedCell):
                    cell.value = None
        return workbook

    workbook = Workbook()
    ws = workbook.active
    ws.title = _weekly_weight_sheet_title(week_start)
    for merged_range in _WEEKLY_WEIGHT_MERGED_RANGES:
        ws.merge_cells(merged_range)

    widths = {"A": 8.5, "B": 3.625, "C": 7.125, "D": 54.5, "E": 15.625, "F": 29.0, "G": 15.625, "H": 25.25, "I": 27.25, "J": 9.0}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    row_heights = {1: 20.65, 2: 35.85, 3: 35.85, 4: 35.85, 5: 35.85, 6: 35.85, 7: 18.75, 8: 15.6, 9: 18.75, 10: 8.65, 67: 34.5, 86: 18.0}
    for row_idx in range(11, 67):
        row_heights[row_idx] = 29.1
    for row_idx, height in row_heights.items():
        ws.row_dimensions[row_idx].height = height
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = 9
    ws.page_setup.scale = 40
    ws.page_margins.left = 0.2362204724409449
    ws.page_margins.right = 0.2362204724409449
    ws.page_margins.top = 0.35433070866141736
    ws.page_margins.bottom = 0.1968503937007874
    ws.page_margins.header = 0.31496062992125984
    ws.page_margins.footer = 0.31496062992125984
    ws.print_options.horizontalCentered = True
    ws.print_options.verticalCentered = True
    ws.print_area = "A1:I66"

    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="D9EAD3")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    for row_idx in range(7, 68):
        for col_idx in range(1, 10):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.border = border
            cell.alignment = left if col_idx in {4, 9} else center
    ws["A4"] = "各メニューの重量"
    ws["A4"].font = Font(size=14, bold=True)
    ws["A4"].alignment = center
    for col_idx, value in ((1, "日　付"), (2, "区　分"), (4, "献立"), (5, "常食"), (6, "重量(㎏）"), (7, "軟菜＋ミキサー"), (8, "重量(㎏）"), (9, "軟菜別メニュー")):
        cell = ws.cell(row=7, column=col_idx)
        cell.value = value
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = center
    ws.cell(row=86, column=9).value = None
    ws.cell(row=86, column=9).border = Border()
    return workbook



def _xml_escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )



def _patch_weekly_weight_package(path: Path, *, sheet_title: str) -> None:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="bin" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings"/><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/><Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/><Override PartName="/xl/calcChain.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"/><Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/><Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/><Override PartName="/xl/persons/person.xml" ContentType="application/vnd.ms-excel.person+xml"/></Types>"""
    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><fileVersion appName="xl" lastEdited="5" lowestEdited="7" rupBuild="9303"/><workbookPr/><bookViews><workbookView xWindow="2025" yWindow="-150" windowWidth="9630" windowHeight="11925" tabRatio="702"/></bookViews><sheets><sheet name="{_xml_escape(sheet_title)}" sheetId="8" r:id="rId1"/></sheets><definedNames><definedName name="aaa">#REF!</definedName><definedName name="ColumnTitle1">#REF!</definedName><definedName name="LastDay_Week">MAX(#REF!)</definedName><definedName name="LastDayOfMonth_Week">DAY(EOMONTH(DATE(#REF!,WkMonthNum,1),0))</definedName><definedName name="MoMonth">#REF!</definedName><definedName name="MoMonthNum">MONTH(DATEVALUE(MoMonth&amp;&quot;/1&quot;))</definedName><definedName name="MoWeek2">#REF!</definedName><definedName name="MoWeek3">#REF!</definedName><definedName name="MoWeek4">#REF!</definedName><definedName name="MoWeek5">#REF!</definedName><definedName name="MoYear">#REF!</definedName><definedName name="_xlnm.Print_Area" localSheetId="0">'{_xml_escape(sheet_title)}'!$A$1:$I$66</definedName><definedName name="WkMonth">#REF!</definedName><definedName name="WkMonthNum">MONTH(DATEVALUE(#REF!&amp;&quot;/1&quot;))</definedName><definedName name="WkMonthView">#REF!</definedName><definedName name="WkWeek">LEFT(RIGHT(#REF!,3),1)</definedName></definedNames><calcPr calcId="145621"/></workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId11" Type="http://schemas.microsoft.com/office/2017/10/relationships/person" Target="persons/person.xml"/><Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/calcChain" Target="calcChain.xml"/><Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>"""
    sheet_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings" Target="../printerSettings/printerSettings1.bin"/></Relationships>"""
    app_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>Microsoft Excel</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop><HeadingPairs><vt:vector size="4" baseType="variant"><vt:variant><vt:lpstr>ワークシート</vt:lpstr></vt:variant><vt:variant><vt:i4>1</vt:i4></vt:variant><vt:variant><vt:lpstr>名前付き一覧</vt:lpstr></vt:variant><vt:variant><vt:i4>1</vt:i4></vt:variant></vt:vector></HeadingPairs><TitlesOfParts><vt:vector size="2" baseType="lpstr"><vt:lpstr>{_xml_escape(sheet_title)}</vt:lpstr><vt:lpstr>'{_xml_escape(sheet_title)}'!Print_Area</vt:lpstr></vt:vector></TitlesOfParts><LinksUpToDate>false</LinksUpToDate><SharedDoc>false</SharedDoc><HyperlinksChanged>false</HyperlinksChanged><AppVersion>14.0300</AppVersion></Properties>"""
    calc_chain = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><c r="A19" i="8"/><c r="A27" i="8"/><c r="A35" i="8"/><c r="A43" i="8"/><c r="A51" i="8"/><c r="A59" i="8"/></calcChain>"""
    shared_strings = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="0" uniqueCount="0"/>"""
    person = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<personList xmlns="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata"><person displayName="PCUSER" id="{00000000-0000-0000-0000-000000000000}" userId="PCUSER"/></personList>"""
    printer_settings = bytes(4664)

    replacements = {
        "[Content_Types].xml": content_types.encode("utf-8"),
        "xl/workbook.xml": workbook_xml.encode("utf-8"),
        "xl/_rels/workbook.xml.rels": workbook_rels.encode("utf-8"),
        "xl/worksheets/_rels/sheet1.xml.rels": sheet_rels.encode("utf-8"),
        "docProps/app.xml": app_xml.encode("utf-8"),
        "xl/calcChain.xml": calc_chain.encode("utf-8"),
        "xl/sharedStrings.xml": shared_strings.encode("utf-8"),
        "xl/persons/person.xml": person.encode("utf-8"),
        "xl/printerSettings/printerSettings1.bin": printer_settings,
    }
    temp_path = path.with_suffix(".patched.xlsx")
    with zipfile.ZipFile(path, "r") as source, zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as target:
        written: set[str] = set()
        ordered_names = [
            "[Content_Types].xml",
            "_rels/.rels",
            "docProps/app.xml",
            "docProps/core.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/calcChain.xml",
            "xl/persons/person.xml",
            "xl/printerSettings/printerSettings1.bin",
            "xl/sharedStrings.xml",
            "xl/styles.xml",
            "xl/theme/theme1.xml",
            "xl/workbook.xml",
            "xl/worksheets/_rels/sheet1.xml.rels",
            "xl/worksheets/sheet1.xml",
        ]
        for name in ordered_names:
            data = replacements.get(name)
            if data is None:
                data = source.read(name)
            target.writestr(name, data)
            written.add(name)
        for name in source.namelist():
            if name not in written:
                target.writestr(name, source.read(name))
    temp_path.replace(path)



def _weekly_weight_collect_rows(
    target_date: dt_date | None, *, status: str | None = None,
    start: dt_date | None = None, end: dt_date | None = None,
) -> dict[tuple[dt_date, str, str], dict]:
    week_start, week_end = weekly_weight_period(target_date, start=start, end=end)
    rows: dict[tuple[dt_date, str, str], dict] = {}
    for offset in range((week_end - week_start).days + 1):
        current_date = week_start + timedelta(days=offset)
        for order_summary in order_service.list_orders_by_line_date(current_date, status=status):
            order_id = str(order_summary.get("id") or "").strip()
            if not order_id:
                continue
            ctx = _prepare_output_context_for_bundle(
                order_id,
                require_invoice=False,
                include_bags=False,
                include_ocr_menu_meta=False,
                include_expanded_copy=True,
            )
            for line in ctx.get("order_lines") or []:
                if _ensure_date(line.get("date")) != current_date:
                    continue
                quantity = _safe_qty(line, True)
                try:
                    quantity_value = float(quantity)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(quantity_value) or quantity_value <= 0:
                    continue
                daypart = _normalize_output_daypart(line.get("daypart"))
                slot = _weekly_weight_slot_for_line(line)
                row = rows.setdefault(
                    (current_date, daypart, slot),
                    {
                        "regular_menu": "",
                        "regular_quantity": 0.0,
                        "regular_amounts": {},
                        "soft_mixer_menu": "",
                        "soft_mixer_quantity": 0.0,
                        "soft_mixer_amounts": {},
                    },
                )
                diet = _normalize_diet_key(line.get("diet_type")) or ""
                menu_name = str(line.get("_separate_sauce_source") or line.get("menu_name") or "").strip()
                servings = 0 if line.get("_derived_accessory_kind") == "separate_sauce" else quantity_value
                if diet in _WEEKLY_WEIGHT_SOFT_MIXER_DIETS:
                    row["soft_mixer_menu"] = row["soft_mixer_menu"] or menu_name
                    row["soft_mixer_quantity"] = round(row["soft_mixer_quantity"] + servings, 4)
                    _weekly_weight_add_amount(row["soft_mixer_amounts"], line, quantity_value)
                elif diet in _WEEKLY_WEIGHT_REGULAR_DIETS or not diet:
                    row["regular_menu"] = row["regular_menu"] or menu_name
                    row["regular_quantity"] = round(row["regular_quantity"] + servings, 4)
                    _weekly_weight_add_amount(row["regular_amounts"], line, quantity_value)
    return rows



def build_weekly_weight_summary_workbook(
    target_date: dt_date | None = None, *, status: str | None = None,
    start: dt_date | None = None, end: dt_date | None = None,
) -> Path:
    week_start, week_end = weekly_weight_period(target_date, start=start, end=end)
    explicit_period = start is not None
    rows_by_key = (_weekly_weight_collect_rows(target_date, status=status, start=start, end=end)
                   if explicit_period else _weekly_weight_collect_rows(target_date, status=status))
    day_count = (week_end - week_start).days + 1
    render_keys = [
        (week_start + timedelta(days=offset), daypart, slot)
        for offset in range(day_count)
        for daypart, slots in _WEEKLY_WEIGHT_DAYPART_SLOTS
        for slot in slots
    ]
    if len(render_keys) != len(set(render_keys)) or set(rows_by_key) - set(render_keys):
        raise ValueError("weekly_weight_rows_unconsumed")
    remaining_keys = set(rows_by_key)
    workbook = _build_weekly_weight_workbook_shell(week_start)
    ws = workbook.worksheets[0]
    sheet_title = _weekly_weight_sheet_title(week_start, week_end)
    ws.title = sheet_title
    uses_reference_layout = bool(getattr(workbook, "_weekly_weight_reference_layout", False))
    if explicit_period:
        from openpyxl.cell.cell import MergedCell
        for row in ws.iter_rows(min_row=11, max_row=66, min_col=1, max_col=9):
            for cell in row:
                if not isinstance(cell, MergedCell):
                    cell.value = None
    row_idx = 11
    weekdays = ["(月)", "(火)", "（水）", "(木)", "(金)", "(土)", "（日）"]
    for offset in range(day_count):
        current_date = week_start + timedelta(days=offset)
        day_start = row_idx
        for daypart, slots in _WEEKLY_WEIGHT_DAYPART_SLOTS:
            part_start = row_idx
            for slot in slots:
                key = (current_date, daypart, slot)
                payload = rows_by_key.get(key, {})
                if key in rows_by_key:
                    remaining_keys.remove(key)
                ws.cell(row=row_idx, column=3).value = slot
                ws.cell(row=row_idx, column=4).value = payload.get("regular_menu") or payload.get("soft_mixer_menu") or None
                ws.cell(row=row_idx, column=5).value = payload.get("regular_quantity") if payload else None
                ws.cell(row=row_idx, column=6).value = _weekly_weight_format_amount(payload.get("regular_amounts") or {})
                ws.cell(row=row_idx, column=7).value = payload.get("soft_mixer_quantity") if payload else None
                ws.cell(row=row_idx, column=8).value = _weekly_weight_format_amount(payload.get("soft_mixer_amounts") or {})
                soft_menu = payload.get("soft_mixer_menu") or ""
                regular_menu = payload.get("regular_menu") or ""
                ws.cell(row=row_idx, column=9).value = soft_menu if soft_menu and soft_menu != regular_menu else None
                row_idx += 1
            if explicit_period or not uses_reference_layout:
                ws.cell(row=part_start, column=2).value = daypart
        if explicit_period or offset == 0 or not uses_reference_layout:
            ws.cell(row=day_start, column=1).value = datetime(current_date.year, current_date.month, current_date.day)
        if explicit_period or not uses_reference_layout:
            ws.cell(row=day_start + 5, column=1).value = weekdays[current_date.weekday()]
    if remaining_keys:
        raise ValueError("weekly_weight_rows_unconsumed")
    output_path = local_directory(state.OUTPUT_DIR) / f"{sheet_title} Weight.xlsx"
    workbook.save(output_path)
    try:
        _patch_weekly_weight_package(output_path, sheet_title=sheet_title)
    except Exception:
        if rows_by_key:
            raise
        logger.warning("weekly weight package patch failed for empty workbook; returning saved workbook")
    return output_path



def _prepare_output_context_for_bundle(
    order_id: str,
    *,
    include_bags: bool,
    include_ocr_menu_meta: bool,
    include_expanded_copy: bool,
    require_invoice: bool,
) -> dict:
    return _prepare_output_context(
        order_id,
        include_bags=include_bags,
        include_ocr_menu_meta=include_ocr_menu_meta,
        include_expanded_copy=include_expanded_copy,
        timings=None,
        require_invoice=require_invoice,
    )
