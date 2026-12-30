import csv
from tests.helpers.owned_order import owned_registration  # noqa: F401
import pathlib
import sys
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import date as dt_date
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT))

from src.services import order_service, output_builder, total_service  # noqa: E402
from src.workers.ingest_mail_adapter import IngestEmailPayload  # noqa: E402


TARGET_DATE = dt_date(2026, 3, 22)


def _sawa_root() -> pathlib.Path:
    for parent in pathlib.Path(__file__).resolve().parents:
        candidate = parent / "input_example"
        if candidate.exists():
            return parent
    return ROOT.parent.parent


def _border_signature(border) -> tuple:
    return tuple(
        (
            side.style,
            side.color.type if side.color else None,
            side.color.rgb if side.color and side.color.type == "rgb" else None,
        )
        for side in (border.left, border.right, border.top, border.bottom)
    )


def _cell_excel_signature(cell) -> tuple:
    fill = cell.fill
    font = cell.font
    alignment = cell.alignment
    return (
        cell.value,
        cell.data_type,
        cell.number_format,
        _border_signature(cell.border),
        fill.fill_type,
        fill.fgColor.type,
        fill.fgColor.rgb if fill.fgColor.type == "rgb" else fill.fgColor.indexed,
        font.name,
        font.sz,
        font.bold,
        font.italic,
        font.color.type if font.color else None,
        font.color.rgb if font.color and font.color.type == "rgb" else None,
        alignment.horizontal,
        alignment.vertical,
        alignment.wrap_text,
        alignment.shrink_to_fit,
    )


def _dotted_table_border_cells(ws) -> list[str]:
    dotted_cells = []
    max_col = output_builder._daily_delivery_table_max_column(ws)  # noqa: SLF001
    for row_idx in range(12, min(ws.max_row, 19) + 1):
        for col_idx in range(1, max_col + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if isinstance(cell, MergedCell):
                continue
            border = cell.border
            if any(side.style == "dotted" for side in (border.left, border.right, border.top, border.bottom)):
                dotted_cells.append(cell.coordinate)
    return dotted_cells


def _dimension_signature(ws) -> tuple:
    return (
        tuple((key, item.width, item.hidden) for key, item in sorted(ws.column_dimensions.items())),
        tuple((key, item.height, item.hidden) for key, item in sorted(ws.row_dimensions.items())),
    )


def _page_signature(ws) -> tuple:
    def _rounded(value):
        return round(value, 10) if isinstance(value, float) else value

    return (
        ws.sheet_view.showGridLines,
        ws.freeze_panes,
        ws.page_setup.orientation,
        ws.page_setup.paperSize,
        ws.page_setup.scale,
        ws.page_setup.fitToWidth,
        ws.page_setup.fitToHeight,
        _rounded(ws.page_margins.left),
        _rounded(ws.page_margins.right),
        _rounded(ws.page_margins.top),
        _rounded(ws.page_margins.bottom),
        _rounded(ws.page_margins.header),
        _rounded(ws.page_margins.footer),
        ws.print_options.horizontalCentered,
        ws.print_options.verticalCentered,
        tuple(ws.print_area),
    )


def _make_context(order_id: str, facility_code: str, facility_name: str, menu_name: str) -> dict:
    return {
        "bags": [{"date": TARGET_DATE, "menu_name": menu_name}],
        "label_profile": {},
        "facility_config": {"facility_name": facility_name},
        "order_for_outputs": {"id": order_id, "facility": facility_code, "lines": []},
        "delivery_source_for_outputs": {"id": order_id, "facility": facility_code, "lines": []},
        "invoice_template": {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "メニュー", "source": "menu_name"},
                {"name": "常食", "source": "quantity"},
            ],
            "template_uri": None,
            "include_menu_name": True,
            "sheet_name": None,
        },
        "quantity_rules": {"zero_as_empty": True},
    }


def _declared_reference_groups(groups, *, area_id="2F"):
    """Pure workbook component: explicit physical column semantics, no OCR proof."""
    from copy import deepcopy
    groups = deepcopy(groups)
    columns = [
        {"name": label, "header": label, "source": "quantity", "diet_type": diet,
         "area_id": area_id, "column_index": index}
        for index, (label, diet) in enumerate([
            ("常食", "regular"), ("職員", "staff"), ("肉禁", "no_meat"),
            ("魚禁", "no_fish"), ("その他", "change_1")], 5)]
    for group in groups.values():
        group["invoice_template"] = {"columns": deepcopy(columns)}
        for context in group["contexts"]:
            context["ocr_menu_meta"] = None
    return groups


def _authored_weekday_reference(tmp_path, monkeypatch):
    """Explicit placeholder tests weekday rewriting, not a cached formula guess."""
    book = load_workbook(output_builder.DAILY_DELIVERY_REFERENCE_TEMPLATE)
    book.worksheets[0]["A17"] = "(月)"
    path = tmp_path / "authored-weekday-reference.xlsx"
    book.save(path)
    monkeypatch.setattr(output_builder, "DAILY_DELIVERY_REFERENCE_TEMPLATE", path)


def _owned_delivery_rows(monkeypatch, tmp_path, order, template, quantity_rules,
                         facility_config, _old_menu_meta, *, allow_ocr_menu_meta, declared_slots):
    """Real owned component; explicit monthly slots replace legacy row guessing."""
    from src.db import session_scope
    from src.models.menu import MonthlyMenuEntry, MonthlyMenuItem
    from src.services import menu_service
    from tests.helpers.newnarrowbaggingfixture import selected_bagging_order, accepted_bagging_order
    assert allow_ocr_menu_meta is False
    lines = [{**line, "date": str(line["date"]), "bag_type": "standard"}
             for line in order["lines"]]
    assert set(declared_slots) == {line["menu_name"] for line in lines}
    options = dict(facility_id=order["facility"], menu_qty_per_serving=1, menu_unit_type="g",
        menu_category="主菜", daily_label_comparable_diet_types=["regular"],
        physical_slot_indexes={name: spec[1] for name, spec in declared_slots.items()})
    original = selected_bagging_order(monkeypatch, tmp_path, lines, prepare_only=True, **options)
    with session_scope() as session:
        entries = session.query(MonthlyMenuEntry).filter_by(facility_override=order["facility"]).all()
        assert {entry.name for entry in entries} == set(declared_slots)
        for entry in entries:
            entry.category = declared_slots[entry.name][0]
        items = [(item.monthly_menu_id, item.id, item.name) for item in
                 session.query(MonthlyMenuItem).filter_by(facility_override=order["facility"]).all()]
    for month, item_id, name in items:
        assert menu_service.update_item(month, item_id, {"category": declared_slots[name][0]}) is True
    accepted = accepted_bagging_order(monkeypatch, tmp_path, lines,
        prepared_sources=True, prepared_original=original, **options)
    context = output_builder._prepare_output_context_for_bundle(accepted["id"],
        include_bags=False, include_ocr_menu_meta=True, include_expanded_copy=False, require_invoice=False)
    return output_builder._build_delivery_rows(context["order_for_outputs"], template,
        quantity_rules, context["facility_config"], context["ocr_menu_meta"], allow_ocr_menu_meta=True)


def test_write_delivery_note_blocks_when_template_uri_missing(tmp_path):
    with pytest.raises(ValueError, match="delivery_template_uri_required"):
        output_builder._write_delivery_note(
            tmp_path / "delivery.xlsx",
            [{"date": TARGET_DATE, "menu_name": "献立A"}],
            [{"name": "メニュー", "source": "menu_name"}],
            None,
            True,
        )


def test_build_outputs_download_path_does_not_write_canonical_rows(tmp_path, monkeypatch, isolated_formal_schema):
    import re
    import fitz
    from sqlalchemy import event, select
    from src import db
    from src.models.order_output_artifact import OrderBaggingResult
    from src.models.uploaded_pdf import UploadedPdf
    from tests.helpers.newnarrowbaggingfixture import accepted_bagging_order

    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    template = tmp_path / "synthetic-delivery.xlsx"
    workbook = Workbook()
    workbook.active.append(["日付", "区分", "献立", "常食common"])
    workbook.save(template)
    registered = accepted_bagging_order(monkeypatch, tmp_path, [{
        "date": TARGET_DATE.isoformat(), "daypart": "朝", "menu_name": "献立A",
        "diet_type": "regular", "area_id": "common", "quantity_original": 2,
        "bag_type": "standard",
    }], invoice_template={"template_uri": template.as_uri(), "include_menu_name": True,
        "columns": [
            {"name": "日付", "source": "date", "column_index": 1},
            {"name": "区分", "source": "daypart", "column_index": 2},
            {"name": "献立", "source": "menu_display", "column_index": 3},
            {"name": "常食common", "source": "quantity", "diet_type": "regular",
             "area_id": "common", "column_index": 4},
        ]}, daily_label_comparable_diet_types=["regular"])
    with db.session_scope() as session:
        artifact = session.execute(select(OrderBaggingResult).where(
            OrderBaggingResult.order_id == registered["id"])).scalar_one()
        lines = artifact.payload_json["materialization_candidate"]["lines"]
        assert len(lines) == 1
        assert lines[0]["quantity_original"] == 2
        assert lines[0]["quantity_corrected"] is None
        upload = session.execute(select(UploadedPdf)).scalar_one()
        with fitz.open(upload.storage_uri) as pdf:
            text = "".join(page.get_text() for page in pdf)
        # PDF extraction can insert spacing between positioned glyphs. Preserve
        # every declared character independently of that extraction whitespace.
        for value in ("2026-03-22", "朝", "献立A", "regular / common / 2", upload.facility_hint):
            assert "".join(value.split()) in "".join(text.split())
        with fitz.open(upload.storage_uri) as pdf:
            assert all(any(channel < 250 for channel in page.get_pixmap().samples) for page in pdf)

    def snapshot():
        with db.session_scope() as session:
            return {table.name: [dict(row) for row in session.execute(
                select(table).order_by(*table.primary_key.columns)).mappings()]
                for table in db.Base.metadata.sorted_tables}

    writes = []
    cache_writes = []
    def observe(_conn, _cursor, statement, _parameters, context, _executemany):
        if (context.isinsert or context.isupdate or context.isdelete
                or re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER|DROP|TRUNCATE)\b", statement, re.I)):
            if re.match(r"^(UPDATE computation_cache SET version=version WHERE slot=|INSERT INTO computation_cache\(slot,version,body,checksum\))", statement):
                cache_writes.append(_parameters[0])
            else:
                writes.append(statement)

    before = snapshot()
    event.listen(isolated_formal_schema, "before_cursor_execute", observe)
    try:
        outputs = {}
        for kind in ("labels", "delivery", "aggregate"):
            outputs.update(output_builder.build_output_preview(registered["id"], kind))
        assert snapshot() == before
        # The first render locks and publishes only the two derived file slots.
        assert sorted(cache_writes) == sorted(
            [f"{kind}/v1/{registered['id']}" for kind in ("delivery", "aggregate")] * 2
        )
        cache_writes.clear()
        for kind in ("delivery", "aggregate"):
            repeated = output_builder.build_output_preview(registered["id"], kind)
            for key, path in repeated.items():
                assert pathlib.Path(path).read_bytes() == pathlib.Path(outputs[key]).read_bytes()
        assert cache_writes == []
        assert snapshot() == before
        assert writes == []
    finally:
        event.remove(isolated_formal_schema, "before_cursor_execute", observe)

    assert pathlib.Path(outputs["labels"]).exists()
    assert pathlib.Path(outputs["delivery_note"]).exists()
    assert pathlib.Path(outputs["aggregate"]).exists()


def test_captured_invoice_refuses_missing_registration_without_deriving_columns():
    from copy import deepcopy
    configured = {"facility_name": "Authored invoice component",
        "fax_template": {"columns": [
            {"role": "quantity", "diet_type": "regular", "area_id": "X"},
            {"role": "quantity", "diet_type": "daycare", "area_id": "X"},
            {"role": "quantity", "diet_type": "staff", "area_id": "X"},
            {"role": "quantity", "diet_type": "no_fish", "area_id": "X"}]},
        "invoice_template": {"columns": [
            {"name": "日付", "source": "date"},
            {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
            {"name": "ミキサー2F", "source": "quantity", "diet_type": "mixer", "area_id": "2F"}],
            "include_menu_name": False}}
    before = deepcopy(configured)
    with pytest.raises(ValueError, match="^accepted_invoice_template_required$"):
        output_builder._resolve_captured_invoice_template(configured)
    assert configured == before
    assert [column["name"] for column in configured["invoice_template"]["columns"]] == [
        "日付", "常食2F", "ミキサー2F"]



def test_build_daily_output_bundle_labels_groups_orders_per_facility(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [
            {"id": "ORD-1", "facility": "FAC001"},
            {"id": "ORD-2", "facility": "FAC001"},
            {"id": "ORD-3", "facility": "FAC002"},
        ],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {
            "FAC001": {"facility_name": "そよかぜ"},
            "FAC002": {"facility_name": "大和なでしこ"},
        }.get(facility_code, {}),
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: {
            "ORD-1": _make_context("ORD-1", "FAC001", "そよかぜ", "献立A"),
            "ORD-2": _make_context("ORD-2", "FAC001", "そよかぜ", "献立B"),
            "ORD-3": _make_context("ORD-3", "FAC002", "大和なでしこ", "献立C"),
        }[order_id],
    )
    monkeypatch.setattr(
        output_builder,
        "_build_label_rows",
        lambda bags, label_profile, facility_name: (
            [{"メニュー": bag.get("menu_name") or ""} for bag in bags],
            ["メニュー"],
            "jp",
        ),
    )

    bundle_path, summary = output_builder.build_daily_output_bundle(
        TARGET_DATE,
        bundle_type="labels",
    )

    assert bundle_path.suffix == ".zip"
    assert summary["file_format"] == "zip"
    assert summary["success_orders"] == 2
    with zipfile.ZipFile(bundle_path) as archive:
        names = sorted(archive.namelist())
        assert names == ["2026-03-22_そよかぜ_labels.xlsx", "2026-03-22_大和なでしこ_labels.xlsx"]
        soyokaze = load_workbook(BytesIO(archive.read("2026-03-22_そよかぜ_labels.xlsx")))
        yamato = load_workbook(BytesIO(archive.read("2026-03-22_大和なでしこ_labels.xlsx")))
    assert soyokaze.sheetnames == ["そよかぜ"]
    assert yamato.sheetnames == ["大和なでしこ"]
    assert soyokaze["そよかぜ"].max_row == 3
    assert yamato["大和なでしこ"].max_row == 2
    assert soyokaze["そよかぜ"]["A2"].value == "献立A"
    assert soyokaze["そよかぜ"]["A3"].value == "献立B"
    assert yamato["大和なでしこ"]["A2"].value == "献立C"


def test_build_daily_output_bundle_label_csv_groups_orders_per_facility(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [
            {"id": "ORD-1", "facility": "FAC001"},
            {"id": "ORD-2", "facility": "FAC001"},
            {"id": "ORD-3", "facility": "FAC002"},
        ],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {
            "FAC001": {"facility_name": "そよかぜ"},
            "FAC002": {"facility_name": "大和なでしこ"},
        }.get(facility_code, {}),
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: {
            "ORD-1": _make_context("ORD-1", "FAC001", "そよかぜ", "献立A"),
            "ORD-2": _make_context("ORD-2", "FAC001", "そよかぜ", "献立B"),
            "ORD-3": _make_context("ORD-3", "FAC002", "大和なでしこ", "献立C"),
        }[order_id],
    )
    monkeypatch.setattr(
        output_builder,
        "_build_label_rows",
        lambda bags, label_profile, facility_name, *, separate_regular_staff: (
            [{"メニュー": bag.get("menu_name") or ""} for bag in bags],
            ["メニュー"],
            "jp",
        ),
    )

    bundle_path, summary = output_builder.build_daily_output_bundle(
        TARGET_DATE,
        bundle_type="labels_csv",
    )

    assert bundle_path.suffix == ".zip"
    assert summary["file_format"] == "zip"
    assert summary["success_orders"] == 2
    with zipfile.ZipFile(bundle_path) as archive:
        names = sorted(archive.namelist())
        assert names == ["2026-03-22_そよかぜ_labels.csv", "2026-03-22_大和なでしこ_labels.csv"]
        soyokaze_csv = archive.read("2026-03-22_そよかぜ_labels.csv").decode("cp932")
        yamato_csv = archive.read("2026-03-22_大和なでしこ_labels.csv").decode("cp932")
    assert list(csv.DictReader(soyokaze_csv.splitlines())) == [{"メニュー": "献立A"}, {"メニュー": "献立B"}]
    assert list(csv.DictReader(yamato_csv.splitlines())) == [{"メニュー": "献立C"}]


def test_daily_label_csv_zero_quantity_rows_keep_facility_diet_suffix(tmp_path, monkeypatch, isolated_formal_schema):
    from tests.helpers.newnarrowbaggingfixture import accepted_bagging_order
    from src.db import session_scope
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.services import order_workflow_v2_service as workflow
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    registered = accepted_bagging_order(monkeypatch, tmp_path, [
        {"date": TARGET_DATE.isoformat(), "daypart": "昼", "menu_name": "カレイの照焼き",
         "diet_type": diet, "area_id": "X", "quantity_original": 0, "bag_type": "standard"}
        for diet in ("soft", "regular_bag")
    ], facility_id="FAC00005", menu_category="主菜", menu_qty_per_serving=100,
        menu_unit_type="g", daily_label_comparable_diet_types=["soft", "regular_bag"], confirm=True)
    current, error = workflow.get_workflow_readonly(registered["id"])
    assert error is None
    with session_scope() as session:
        sheet = session.get(OrderSheetDraft, current["saved_sheet_id"]).draft_sheet_json
        assert sheet["fields"][-2:] == ["qty.soft_x", "qty.regular_bag_x"]
        assert sheet["rows"][0][-2:] == [0, 0]
    bundle_path, summary = output_builder.build_daily_output_bundle(TARGET_DATE, bundle_type="labels_csv")
    assert summary["success_orders"] == 1
    with zipfile.ZipFile(bundle_path) as archive:
        [csv_name] = archive.namelist()
        rows = list(csv.DictReader(archive.read(csv_name).decode("cp932").splitlines()))
    assert {row["メニュー"] for row in rows} == {"主菜（軟菜）", "主菜（袋分け）"}
    assert {row["内容量"] for row in rows} == {"0g"}
    assert {row[""] for row in rows} == {"0人前"}



def test_build_label_csv_for_order_filters_target_date(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, **kwargs: {
            "facility_config": {"facility_name": "春日苑"},
            "label_profile": {},
            "bags": [
                {
                    "facility": "FAC00003",
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_name": "当日メニュー",
                    "menu_category": "主菜",
                    "diet_type": "regular",
                    "area_id": "X",
                    "menu_unit_type": "g",
                    "menu_qty_per_serving": 100,
                    "quantity": 1,
                },
                {
                    "facility": "FAC00003",
                    "date": dt_date(2026, 3, 23),
                    "daypart": "昼",
                    "menu_name": "翌日メニュー",
                    "menu_category": "主菜",
                    "diet_type": "regular",
                    "area_id": "X",
                    "menu_unit_type": "g",
                    "menu_qty_per_serving": 100,
                    "quantity": 1,
                },
            ],
        },
    )

    path, filename = output_builder.build_label_csv_for_order("ORD-DAY", target_date=TARGET_DATE)

    content = path.read_text(encoding="cp932")
    assert filename.endswith("_labels.csv")
    assert "当日メニュー" in content
    assert "翌日メニュー" not in content


def test_build_label_csv_for_order_date_uses_daily_zero_quantity_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    facility_config = {
        "facility_name": "池袋病院",
        "daily_label_comparable_diet_types": ["soft", "regular_bag"],
    }
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, **kwargs: {
            "facility_config": facility_config,
            "label_profile": {},
            "bags": [],
            "order_lines": [
                {
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_name": "カレイの照焼き",
                    "menu_category": "主菜",
                    "diet_type": "soft",
                    "area_id": "X",
                    "quantity_original": 0,
                    "menu_unit_type": "g",
                    "menu_qty_per_serving": 100,
                    "menu_temp_type": "温菜",
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_name": "カレイの照焼き",
                    "menu_category": "主菜",
                    "diet_type": "regular_bag",
                    "area_id": "X",
                    "quantity_original": 0,
                    "menu_unit_type": "g",
                    "menu_qty_per_serving": 100,
                    "menu_temp_type": "温菜",
                },
            ],
            "order_for_outputs": {"id": order_id, "facility": "FAC00005", "lines": []},
        },
    )

    path, _filename = output_builder.build_label_csv_for_order("ORD-DAY", target_date=TARGET_DATE)

    rows = list(csv.DictReader(path.read_text(encoding="cp932").splitlines()))
    assert {row["メニュー"] for row in rows} == {"主菜（軟菜）", "主菜（袋分け）"}
    assert {row["内容量"] for row in rows} == {"0g"}
    assert {row[""] for row in rows} == {"0人前"}


def _selected_output(monkeypatch, tmp_path, engine, *, quantity=4, day=TARGET_DATE,
                     menu="current", daypart="朝", lines=None, **authored):
    from tests.helpers.newnarrowbaggingfixture import selected_bagging_order
    if lines is None:
        lines = [{"date": day.isoformat(), "daypart": daypart, "menu_name": menu,
                  "diet_type": "regular", "area_id": "X", "bag_type": "standard",
                  "quantity_original": quantity}]
    registered, sheet = selected_bagging_order(
        monkeypatch, tmp_path, lines, **{"facility_id": "FAC001",
            "daily_label_comparable_diet_types": ["regular"], **authored})
    return SimpleNamespace(id=registered["id"], root=tmp_path, engine=engine, sheet=sheet,
                           protected=tuple(p for p in tmp_path.rglob("*")
                                           if p.is_file() and "sqlite" not in p.name),
                           observations=[])


def _save_output(f, sheet, *, expected_sheet=None):
    from src.services import order_workflow_v2_service as workflow
    current, error = workflow.get_workflow_readonly(f.id)
    assert error is None
    saved, error = workflow.save_sheet(order_id=f.id, sheet=sheet,
                                      expected_revision=current["revision"])
    assert error is None, error
    assert saved["saved_sheet"]["sheet"] == (sheet if expected_sheet is None else expected_sheet)
    f.revision = saved["workflow"]["revision"]
    f.saved_id = saved["saved_sheet"]["saved_sheet_id"]
    return saved


def _bag_output(f):
    from src.services import order_workflow_v2_service as workflow
    bagging, error = workflow.run_bagging(f.id, expected_revision=f.revision)
    assert error is None, error
    f.revision = bagging["workflow"]["revision"]
    return bagging


@contextmanager
def _output_readonly(f):
    from tests.contract.test_orders_ocr_sheet_history_api import HistoryCase
    from tests.contract.test_saved_sheet_quantity_schema import unchanged_after_refusal
    with unchanged_after_refusal(f, None), HistoryCase.readonly(f):
        yield


def _assert_unaccepted_output(f, order):
    from unittest.mock import patch
    with patch.object(order_service, "_build_materialization_candidate_from_draft_record",
                      side_effect=AssertionError("reads must not reconstruct")) as materializer:
        with _output_readonly(f), pytest.raises(ValueError, match="saved-sheet acceptance receipt missing"):
            output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
        materializer.assert_not_called()


def test_build_order_lines_for_outputs_uses_newer_draft_materialization(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    from unittest.mock import patch
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=7, menu="draft")
    _save_output(f, f.sheet)
    _bag_output(f)
    order = order_service.get_order_by_id(f.id)
    order["lines"] = [{"date": TARGET_DATE, "daypart": "朝", "menu_name": "stale",
                      "diet_type": "regular", "area_id": "X", "quantity_original": 1}]
    before = deepcopy(order)
    with patch.object(order_service, "_build_materialization_candidate_from_draft_record",
                      side_effect=AssertionError("accepted reads must not reconstruct")) as materializer:
        with _output_readonly(f):
            lines = output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
        materializer.assert_not_called()
    assert [(line["menu_name"], line["quantity_original"]) for line in lines] == [("draft", 7)]
    assert order == before
    assert lines[0]["date"] == TARGET_DATE.isoformat()
    assert (lines[0]["diet_type"], lines[0]["area_id"]) == ("regular", "X")


def test_build_order_lines_for_outputs_does_not_force_materialization_for_apply_ready_only(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=3)
    order = order_service.get_order_by_id(f.id)
    order["lines"] = [{"date": TARGET_DATE, "daypart": "朝", "menu_name": "current",
                      "diet_type": "regular", "area_id": "X", "quantity_original": 3}]
    before = deepcopy(order)
    with _output_readonly(f), pytest.raises(ValueError, match="accepted saved sheet missing"):
        output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
    assert order == before
    _save_output(f, f.sheet)
    _assert_unaccepted_output(f, order)
    _bag_output(f)
    with _output_readonly(f):
        lines = output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
    assert [(line["menu_name"], line["quantity_original"]) for line in lines] == [("current", 3)]


def test_build_order_lines_for_outputs_blocks_when_newer_draft_cannot_materialize(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    from src.services import order_workflow_v2_service as workflow
    from tests.contract.test_saved_sheet_quantity_schema import unchanged_after_refusal
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema)
    f.sheet["rows"][0][-1] = "?"
    expected = deepcopy(f.sheet)
    expected["rows"][0][-1] = ""
    expected["quantity_ocr_review"] = [{
        "row_index": 0, "col_index": 3, "field": "qty.regular_x",
        "raw_text": "?", "confirmed_blank": False,
    }]
    _save_output(f, f.sheet, expected_sheet=expected)
    with unchanged_after_refusal(f, f.revision):
        result, error = workflow.run_bagging(f.id, expected_revision=f.revision)
    assert result is None
    assert error == "sheet_quantity_review_required"
    order = order_service.get_order_by_id(f.id)
    assert order["lines"] == []
    _assert_unaccepted_output(f, order)


def _accepted_materializer_read(monkeypatch, tmp_path, names, quantities, stale_lines, *, accessory_masters=None):
    from copy import deepcopy
    from src.db import session_scope
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.models.order_workflow_state import OrderWorkflowState
    from tests.helpers.materializer_acceptance import accepted_materializer

    draft_id, bagging = accepted_materializer(monkeypatch, tmp_path, names, quantities,
                                             accessory_masters=accessory_masters)
    order = {"id": "ORD-WF2", "facility": "FAC00003",
             "stored_week_value": "2026-06@2026-06-21~2026-06-27"}
    with session_scope() as session:
        state = session.get(OrderWorkflowState, order["id"])
        draft = session.get(OrderSheetDraft, draft_id)
        # A stale inline cache must not replace the accepted SQL artifact.
        meta = deepcopy(state.secondary_actions_json)
        meta["workflow_v2"]["bagging_result"] = {
            "materialization_candidate": {"lines": stale_lines}}
        state.secondary_actions_json = meta
        candidate = output_builder._workflow_v2_materialization_candidate(
            session, order, state, draft)
        assert candidate == bagging["bagging_result"]["materialization_candidate"]
        assert candidate["configured_input"]["facility"]["facility_id"] == "FAC00003"
        return candidate


def test_workflow_v2_materialization_rebuilds_incomplete_bagging_candidate(
    monkeypatch, tmp_path, isolated_formal_schema,
):
    candidate = _accepted_materializer_read(
        monkeypatch, tmp_path, ["new-1", "new-2"], [13, 14],
        [{"menu_name": "old"}],
    )
    assert [line["menu_name"] for line in candidate["lines"]] == ["new-1", "new-2"]


def test_workflow_v2_materialization_prefers_saved_sheet_over_stale_bagging_candidate(
    monkeypatch, tmp_path, isolated_formal_schema,
):
    candidate = _accepted_materializer_read(
        monkeypatch, tmp_path,
        ["サワラの幽庵焼き 添)ｻﾂﾏ芋", "茄子と揚げの田舎煮"], [13, 14],
        [{"menu_name": "old-main", "quantity": 1},
         {"menu_name": "old-side", "quantity": 1}],
        accessory_masters={"ｻﾂﾏ芋": {"qty_per_serving": 1, "unit_type": "g"}},
    )
    assert [line["menu_name"] for line in candidate["lines"]] == [
        "サワラの幽庵焼き 添)ｻﾂﾏ芋",
        "茄子と揚げの田舎煮",
    ]
    assert [line["quantity_original"] for line in candidate["lines"]] == [13, 14]
    assert all(line["quantity_corrected"] is None for line in candidate["lines"])


def _workflow_v2_session(monkeypatch, *, workflow, draft, lookup_error: Exception | None = None):
    class FakeSession:
        @property
        def no_autoflush(self):
            return nullcontext()

        def get(self, model, identity):
            if lookup_error is not None:
                raise lookup_error
            if model is output_builder.OrderWorkflowState:
                return workflow
            if model is output_builder.OrderSheetDraft:
                return draft
            return None

    @contextmanager
    def fake_session_scope():
        yield FakeSession()

    monkeypatch.setattr(output_builder, "session_scope", fake_session_scope)


def _persisted_workflow(
    state: str = "apply_ready",
    draft_id: str = "ODS-CANONICAL",
    template_version_id: str | None = "TV-1",
):
    return SimpleNamespace(
        order_id="ORD-CANONICAL",
        evidence_run_id=None,
        confirmed_snapshot_id=None,
        state=state,
        draft_id=draft_id,
        template_version_id=template_version_id,
        secondary_actions_json={},
    )


def _saved_draft(order_id: str = "ORD-CANONICAL", draft_id: str = "ODS-CANONICAL"):
    return SimpleNamespace(
        id=draft_id,
        order_id=order_id,
        template_version_id="TV-1",
        base_evidence_run_id=None,
        base_template_resolution_id=None,
        base_menu_snapshot_id=None,
        draft_sheet_json={"rows": [["saved"]]},
        draft_state="saved",
        blockers_json=[],
        warnings_json=[],
    )


def test_nonwriting_materialization_rebuilds_blank_weekly_menu_from_canonical_bootstrap(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    from hashlib import sha256
    from src.db import session_scope
    from src.models.order import Order
    from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.models.order_workflow_state import OrderWorkflowState
    from src.services import order_workflow_v2_service as workflow
    from tests.contract.test_saved_sheet_quantity_schema import unchanged_after_refusal
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema,
                         quantity=12, day=dt_date(2026, 5, 10), menu="献立A", daypart="昼")
    assert f.sheet["rows"] == [["2026-05-10", "昼", "献立A", 12]]
    with _output_readonly(f):
        selected, error = workflow.build_sheet_from_selected_ocr(f.id)
    assert error is None and selected is not None
    assert selected["sheet"]["rows"] == [["05/10", "昼", "献立A", "12"]]
    with _output_readonly(f), session_scope() as session:
        state = session.get(OrderWorkflowState, f.id)
        evidence = session.get(OrderOcrEvidenceRun, state.evidence_run_id)
        assert evidence.order_id == f.id
        original_receipt = evidence.payload_json["hakodate_repair_source_receipt"]["selected_pdf_receipt"]
        assert original_receipt["sha256"] == sha256(pathlib.Path(original_receipt["storage_uri"]).read_bytes()).hexdigest()
        assert evidence.payload_json["hakodate_canonical_pipeline"]["artifact_packet"]
    sheet = deepcopy(f.sheet)
    sheet["fields"][0] = "date_mmdd"
    sheet["rows"] = [["05/10", "昼", "献立A", 4]]
    _save_output(f, sheet)
    _bag_output(f)
    confirmed, error = workflow.final_confirm(f.id, expected_revision=f.revision)
    assert error is None, error
    original = order_service.get_order_by_id(f.id)
    assert [line["quantity_original"] for line in original["lines"]] == [4]
    original_lines = deepcopy(original["lines"])
    blank = deepcopy(sheet)
    blank["rows"][0][-1] = ""
    _save_output(f, blank)
    assert not hasattr(output_builder.order_service, "_build_canonical_bootstrap_sheet")
    with _output_readonly(f), session_scope() as session:
        candidate = workflow._build_materialization_candidate_for_saved_sheet(
            session=session, order=session.get(Order, f.id),
            saved_sheet=session.get(OrderSheetDraft, f.saved_id))
    assert candidate["error"] == "draft_lines_empty"
    assert candidate["lines"] == [] and candidate["line_count"] == 0
    with unchanged_after_refusal(f, f.revision):
        result, error = workflow.run_bagging(f.id, expected_revision=f.revision)
    assert result is None and error == "draft_lines_empty"
    _assert_unaccepted_output(f, original)
    assert original["lines"] == original_lines
    assert [line["quantity_original"] for line in original["lines"]] == [4]
    assert order_service.get_order_by_id(f.id)["lines"] == []
    with _output_readonly(f), session_scope() as session:
        assert session.get(OrderSheetDraft, f.saved_id).draft_sheet_json == blank
    assert blank["rows"] == [["05/10", "昼", "献立A", ""]]


def test_workflow_v2_lines_blocks_materializer_exception_with_persisted_draft(monkeypatch, tmp_path, isolated_formal_schema):
    from src.services import order_workflow_v2_service as workflow
    from tests.contract.test_saved_sheet_quantity_schema import unchanged_after_refusal
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema)
    _save_output(f, f.sheet)
    calls = []
    def crashed(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("rebuild crashed")
    with monkeypatch.context() as fault:
        fault.setattr(order_service, "_build_materialization_lines_from_sheet_rows", crashed)
        with unchanged_after_refusal(f, f.revision), pytest.raises(RuntimeError, match="rebuild crashed"):
            workflow.run_bagging(f.id, expected_revision=f.revision)
    assert len(calls) == 1
    assert calls[0]["rows_payload"] == f.sheet["rows"]
    assert calls[0]["template"]["columns"][-1]["diet_type"] == "regular"
    _assert_unaccepted_output(f, order_service.get_order_by_id(f.id))


def test_workflow_v2_lines_blocks_apply_ready_materializer_error_with_persisted_draft(monkeypatch, tmp_path, isolated_formal_schema):
    from src.db import session_scope
    from src.models.order import Order
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.services import order_workflow_v2_service as workflow
    from tests.contract.test_saved_sheet_quantity_schema import unchanged_after_refusal
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema)
    f.sheet["fields"][-1] = "qty.unknown_x"
    _save_output(f, f.sheet)
    with _output_readonly(f), session_scope() as session:
        candidate = workflow._build_materialization_candidate_for_saved_sheet(
            session=session, order=session.get(Order, f.id),
            saved_sheet=session.get(OrderSheetDraft, f.saved_id))
    assert candidate["error"] == "quantity_template_field_unknown"
    assert candidate["lines"] == [] and candidate["line_count"] == 0
    with unchanged_after_refusal(f, f.revision):
        result, error = workflow.run_bagging(f.id, expected_revision=f.revision)
    assert result is None and error == candidate["error"]
    assert f.sheet["rows"][0][-1] == 4
    _assert_unaccepted_output(f, order_service.get_order_by_id(f.id))


def test_workflow_v2_lines_blocks_mismatched_bagging_lineage_with_persisted_draft(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    from src.db import session_scope
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.models.order_workflow_state import OrderWorkflowState
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=4)
    _save_output(f, f.sheet)
    _bag_output(f)
    order = order_service.get_order_by_id(f.id)
    with _output_readonly(f):
        original_candidate = deepcopy(output_builder._accepted_output_candidate(order))
    older_saved_id = f.saved_id
    _save_output(f, f.sheet)
    assert f.saved_id != older_saved_id
    with _output_readonly(f), session_scope() as session:
        with pytest.raises(ValueError, match="output original saved sheet identity mismatch"):
            output_builder._validate_accepted_read_receipt(session, f.id,
                session.get(OrderWorkflowState, f.id), session.get(OrderSheetDraft, f.saved_id),
                original_candidate)
        with pytest.raises(ValueError, match="saved-sheet acceptance receipt missing"):
            output_builder._workflow_v2_lines_for_outputs(order, order["lines"])
    assert f.sheet["rows"][0][-1] == 4


def test_workflow_v2_lines_blocks_draft_order_mismatch_with_persisted_workflow(monkeypatch):
    order = {"id": "ORD-CANONICAL", "facility": "FAC001", "lines": [{"quantity_original": 4}]}
    _workflow_v2_session(
        monkeypatch,
        workflow=_persisted_workflow(),
        draft=_saved_draft(order_id="ORD-OTHER"),
    )

    with pytest.raises(ValueError, match="workflow-v2 saved sheet is missing"):
        output_builder._workflow_v2_lines_for_outputs(order, order["lines"])  # noqa: SLF001


def test_workflow_v2_lines_blocks_saved_sheet_template_mismatch(monkeypatch):
    order = {"id": "ORD-CANONICAL", "facility": "FAC001", "lines": [{"quantity_original": 4}]}
    workflow = _persisted_workflow()
    workflow.template_version_id = "TV-CURRENT"
    draft = _saved_draft()
    draft.template_version_id = "TV-OLD"
    _workflow_v2_session(monkeypatch, workflow=workflow, draft=draft)

    with pytest.raises(ValueError, match="template does not match workflow"):
        output_builder._workflow_v2_lines_for_outputs(order, order["lines"])  # noqa: SLF001


@pytest.mark.parametrize("workflow_template_version_id,draft_template_version_id", [(None, "TV-1"), ("TV-1", None)])
def test_workflow_v2_lines_blocks_missing_saved_sheet_template_version(
    monkeypatch,
    workflow_template_version_id,
    draft_template_version_id,
):
    order = {"id": "ORD-CANONICAL", "facility": "FAC001", "lines": [{"quantity_original": 4}]}
    draft = _saved_draft()
    draft.template_version_id = draft_template_version_id
    _workflow_v2_session(
        monkeypatch,
        workflow=_persisted_workflow(template_version_id=workflow_template_version_id),
        draft=draft,
    )

    with pytest.raises(ValueError, match="template version is required"):
        output_builder._workflow_v2_lines_for_outputs(order, order["lines"])  # noqa: SLF001


def test_workflow_v2_lines_keeps_confirmed_non_v2_raw_lines_when_workflow_is_absent(monkeypatch):
    order = {"id": "ORD-LEGACY", "lines": [{"menu_name": "legacy", "quantity_original": 3}]}
    _workflow_v2_session(monkeypatch, workflow=None, draft=None)

    assert output_builder._workflow_v2_lines_for_outputs(order, order["lines"]) is None  # noqa: SLF001


@pytest.mark.parametrize("state", ["confirmed", "apply_ready"])
def test_workflow_v2_lines_blocks_persisted_workflow_without_draft_regardless_of_state(monkeypatch, state):
    order = {"id": "ORD-CANONICAL", "lines": [{"menu_name": "old", "quantity_original": 4}]}
    _workflow_v2_session(monkeypatch, workflow=_persisted_workflow(state, draft_id=None), draft=None)

    with pytest.raises(ValueError, match="workflow-v2 saved sheet is missing"):
        output_builder._workflow_v2_lines_for_outputs(order, order["lines"])  # noqa: SLF001


def test_totals_blocks_persisted_workflow_without_draft_when_payload_omits_workflow_state(monkeypatch, tmp_path, isolated_formal_schema):
    from src.db import session_scope
    from src.models.order import Order, OrderLine
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=4)
    # Intentional inconsistent status, never a fake acceptance/confirmation receipt.
    with session_scope() as session:
        session.get(Order, f.id).status = "確定"
        session.add(OrderLine(id="daily-unaccepted-line", line_id="daily-unaccepted-line", order_id=f.id,
            date=TARGET_DATE, daypart="朝", menu_name="current", diet_type="regular",
            area_id="X", bag_type="standard", quantity_original=4))
    with _output_readonly(f), pytest.raises(ValueError, match="accepted saved sheet missing"):
        total_service.build_totals(None, None)


def test_workflow_v2_lines_blocks_missing_workflow_when_saved_sheet_is_required(monkeypatch):
    order = {"id": "ORD-REQUIRED", "lines": [{"menu_name": "old", "quantity_original": 4}]}
    _workflow_v2_session(monkeypatch, workflow=None, draft=None)

    with pytest.raises(ValueError, match="latest saved sheet is missing"):
        output_builder._workflow_v2_lines_for_outputs(  # noqa: SLF001
            order,
            order["lines"],
            require_saved_sheet=True,
        )


def test_build_order_lines_for_outputs_requires_saved_sheet_for_output_review_state(monkeypatch, tmp_path, isolated_formal_schema):
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=4)
    order = order_service.get_order_by_id(f.id)
    order["workflow_state"] = {"state": "output_review"}
    with _output_readonly(f), pytest.raises(ValueError, match="accepted saved sheet missing"):
        output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
    assert f.sheet["rows"][0][-1] == 4


def test_workflow_v2_lines_blocks_lookup_failure_instead_of_assuming_raw_lines_are_canonical(monkeypatch):
    order = {"id": "ORD-LOOKUP", "lines": [{"menu_name": "old", "quantity_original": 4}]}
    _workflow_v2_session(monkeypatch, workflow=None, draft=None, lookup_error=RuntimeError("database unavailable"))

    with pytest.raises(ValueError, match="workflow-v2 output state lookup failed: database unavailable"):
        output_builder._workflow_v2_lines_for_outputs(order, order["lines"])  # noqa: SLF001


def test_workflow_v2_lines_blocks_missing_order_id_when_saved_sheet_is_required():
    with pytest.raises(ValueError, match="cannot be resolved without an order id"):
        output_builder._workflow_v2_lines_for_outputs(  # noqa: SLF001
            {"lines": [{"quantity_original": 4}]},
            [{"quantity_original": 4}],
            require_saved_sheet=True,
        )


def test_build_order_lines_for_outputs_can_allow_stale_lines_for_audit(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema)
    _save_output(f, f.sheet)
    _bag_output(f)
    original = order_service.get_order_by_id(f.id)
    original["lines"] = [{"date": TARGET_DATE, "daypart": "朝", "menu_name": "current",
                         "diet_type": "regular", "area_id": "X", "quantity_original": 4}]
    before = deepcopy(original)
    blank = deepcopy(f.sheet)
    blank["rows"][0][-1] = ""
    _save_output(f, blank)
    _assert_unaccepted_output(f, original)
    assert original == before
    assert order_service.get_order_by_id(f.id)["lines"] == []


def test_build_order_lines_for_outputs_accepts_stale_lines_keyword_without_materializing(monkeypatch, tmp_path, isolated_formal_schema):
    from copy import deepcopy
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema)
    order = order_service.get_order_by_id(f.id)
    order["lines"] = [{"date": TARGET_DATE, "daypart": "朝", "menu_name": "current",
                      "diet_type": "regular", "area_id": "X", "quantity_original": 4}]
    before = deepcopy(order)
    with _output_readonly(f), pytest.raises(ValueError, match="accepted saved sheet missing"):
        output_builder.build_order_lines_for_outputs(order, include_expanded_copy=False)
    assert order == before
    assert order_service.get_order_by_id(f.id)["lines"] == []


def test_daily_bag_summary_keeps_expanded_copy_choice_separate_from_canonical_lines(monkeypatch, tmp_path, isolated_formal_schema):
    from src.services import order_workflow_v2_service as workflow
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, quantity=7, menu="canonical", daypart="昼")
    _save_output(f, f.sheet)
    _bag_output(f)
    confirmed, error = workflow.final_confirm(f.id, expected_revision=f.revision)
    assert error is None, error
    calls = []
    original_builder = output_builder.build_order_lines_for_outputs
    def observed(order, **kwargs):
        if "include_expanded_copy" in kwargs:
            calls.append(kwargs["include_expanded_copy"])
        return original_builder(order, **kwargs)
    monkeypatch.setattr(output_builder, "build_order_lines_for_outputs", observed)
    with _output_readonly(f):
        default_summary = order_service.get_daily_bag_summary(TARGET_DATE)
        legacy_summary = order_service.get_daily_bag_summary(TARGET_DATE, include_expanded_copy=False)
    assert calls == [True, False]
    assert default_summary["groups"] == legacy_summary["groups"]
    assert default_summary["groups"][0]["menu_name"] == "canonical"
    assert default_summary["groups"][0]["diet_groups"][0]["total_quantity"] == 7


def test_build_daily_output_bundle_delivery_groups_and_merges_quantities(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [
            {"id": "ORD-1", "facility": "FAC001"},
            {"id": "ORD-2", "facility": "FAC001"},
        ],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {"facility_name": "そよかぜ"},
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: _make_context(order_id, "FAC001", "そよかぜ", "献立A"),
    )
    monkeypatch.setattr(
        output_builder,
        "_build_delivery_rows",
        lambda order, template, quantity_rules, facility_config, menu_meta, *, allow_ocr_menu_meta: [
            {
                "date": TARGET_DATE,
                "daypart": "朝",
                "menu_category": "主菜",
                "menu_name": "献立A",
                "menu_display": "主菜 献立A",
                "_order_index": 1,
                "常食": 2 if order.get("id") == "ORD-1" else 3,
            }
        ],
    )

    def _fake_write_delivery_note(path, rows, columns, template_uri, include_menu_name, sheet_name=None, facility_name=None):
        workbook = Workbook()
        ws = workbook.active
        ws.title = "納品書"
        ws["A1"] = "メニュー"
        ws["B1"] = "常食"
        for index, row in enumerate(rows, start=2):
            ws.cell(row=index, column=1).value = row.get("menu_name")
            ws.cell(row=index, column=2).value = row.get("常食")
        workbook.save(path)

    monkeypatch.setattr(output_builder, "_write_delivery_note", _fake_write_delivery_note)

    bundle_path, summary = output_builder.build_daily_output_bundle(
        TARGET_DATE,
        bundle_type="delivery",
    )

    assert bundle_path.suffix == ".zip"
    assert summary["success_orders"] == 1
    with zipfile.ZipFile(bundle_path) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == 1
        name = archive.namelist()[0]
        assert TARGET_DATE.isoformat() in name and "そよかぜ" in name and name.endswith("_delivery.xlsx")
        workbook = load_workbook(BytesIO(archive.read(name)))
    assert workbook.sheetnames == ["納品書"]
    assert workbook["納品書"]["A2"].value == "献立A"
    assert workbook["納品書"]["B2"].value == 5


def test_build_daily_output_bundle_empty_orders_are_not_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [
            {"id": "ORD-1", "facility": "FAC001"},
            {"id": "ORD-2", "facility": "FAC002"},
        ],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {
            "FAC001": {"facility_name": "そよかぜ"},
            "FAC002": {"facility_name": "池袋"},
        }.get(facility_code, {}),
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: _make_context(
            order_id,
            "FAC001" if order_id == "ORD-1" else "FAC002",
            "そよかぜ" if order_id == "ORD-1" else "池袋",
            "献立A",
        ),
    )
    monkeypatch.setattr(
        output_builder,
        "_build_delivery_rows",
        lambda order, template, quantity_rules, facility_config, menu_meta, *, allow_ocr_menu_meta: [
            {
                "date": TARGET_DATE,
                "daypart": "朝",
                "menu_category": "主菜",
                "menu_name": "献立A",
                "menu_display": "主菜 献立A",
                "_order_index": 1,
                "常食": 2,
            }
        ]
        if order.get("id") == "ORD-1"
        else [],
    )

    def _fake_write_delivery_note(path, rows, columns, template_uri, include_menu_name, sheet_name=None, facility_name=None):
        workbook = Workbook()
        ws = workbook.active
        ws.title = "納品書"
        ws["A1"] = "メニュー"
        ws["A2"] = rows[0].get("menu_name") if rows else ""
        workbook.save(path)

    monkeypatch.setattr(output_builder, "_write_delivery_note", _fake_write_delivery_note)

    bundle_path, summary = output_builder.build_daily_output_bundle(
        TARGET_DATE,
        bundle_type="delivery",
    )

    assert bundle_path.suffix == ".zip"
    assert summary["success_orders"] == 1
    assert summary["empty_orders"] == 1
    assert summary["error_orders"] == 0
    assert [item["status"] for item in summary["items"]] == ["ok", "empty"]


@pytest.mark.parametrize("bundle_type", ["labels", "labels_csv", "delivery", "both"])
def test_daily_output_bundle_keeps_ok_empty_and_canonical_errors_separate(tmp_path, monkeypatch, bundle_type):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda *_args, **_kwargs: [
            {"id": "ORD-OK", "facility": "FAC-OK"},
            {"id": "ORD-EMPTY", "facility": "FAC-EMPTY"},
            {"id": "ORD-BLOCKED", "facility": "FAC-BLOCKED"},
        ],
    )

    def _context(order_id, **_kwargs):
        if order_id == "ORD-BLOCKED":
            raise ValueError("workflow-v2 saved sheet materialization failed")
        context = _make_context(order_id, f"FAC-{order_id.split('-')[1]}", order_id, "献立A")
        context["bags"] = context["bags"] if order_id == "ORD-OK" else []
        return context

    monkeypatch.setattr(output_builder, "_prepare_output_context", _context)
    monkeypatch.setattr(
        output_builder,
        "_build_delivery_rows",
        lambda order, *_args, **_kwargs: [
            {
                "date": TARGET_DATE,
                "daypart": "朝",
                "menu_category": "主菜",
                "menu_name": "献立A",
                "quantity": 7,
            }
        ] if order["id"] == "ORD-OK" else [],
    )
    monkeypatch.setattr(
        output_builder,
        "_create_daily_label_workbook_bytes",
        lambda **_kwargs: (b"label-workbook", "labels.xlsx"),
    )
    monkeypatch.setattr(
        output_builder,
        "_create_daily_label_csv_bytes",
        lambda **_kwargs: (b"label-csv", "labels.csv"),
    )

    def _create_labels_sheet(workbook, used_titles, *, title_seed, **_kwargs):
        worksheet = workbook.create_sheet(title=output_builder._safe_sheet_title(title_seed, "ラベル", used_titles))
        worksheet["A1"] = "labels"
        return worksheet.title

    written_quantities = []

    def _write_delivery_note(path, rows, *_args, **_kwargs):
        written_quantities.extend(row["quantity"] for row in rows)
        workbook = Workbook()
        workbook.active["A1"] = rows[0]["quantity"]
        workbook.save(path)

    monkeypatch.setattr(output_builder, "_create_daily_labels_sheet", _create_labels_sheet)
    monkeypatch.setattr(output_builder, "_write_delivery_note", _write_delivery_note)

    bundle_path, summary = output_builder.build_daily_output_bundle(TARGET_DATE, bundle_type=bundle_type)

    assert bundle_path.exists()
    assert summary["total_orders"] == 3
    assert summary["success_orders"] == 1
    assert summary["empty_orders"] == 1
    assert summary["error_orders"] == 1
    assert sorted(item["status"] for item in summary["items"]) == ["empty", "error", "ok"]
    assert next(item for item in summary["items"] if item["status"] == "ok")["files"]
    assert written_quantities == ([7] if bundle_type in {"delivery", "both"} else [])


@pytest.mark.parametrize("bundle_type", ["labels", "labels_csv", "delivery", "both"])
def test_daily_output_bundle_all_empty_keeps_existing_no_output_block(tmp_path, monkeypatch, bundle_type):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda *_args, **_kwargs: [{"id": "ORD-EMPTY", "facility": "FAC-EMPTY"}],
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda *_args, **_kwargs: {**_make_context("ORD-EMPTY", "FAC-EMPTY", "empty", "献立A"), "bags": []},
    )
    monkeypatch.setattr(output_builder, "_build_delivery_rows", lambda *_args, **_kwargs: [])

    with pytest.raises(ValueError, match="対象日の出力対象がありません"):
        output_builder.build_daily_output_bundle(TARGET_DATE, bundle_type=bundle_type)


def test_build_daily_output_bundle_both_preserves_separate_workbooks(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [{"id": "ORD-1", "facility": "FAC001"}],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {"facility_name": "そよかぜ"},
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: _make_context(order_id, "FAC001", "そよかぜ", "献立A"),
    )
    monkeypatch.setattr(
        output_builder,
        "_build_label_rows",
        lambda bags, label_profile, facility_name: (
            [{"メニュー": bag.get("menu_name") or ""} for bag in bags],
            ["メニュー"],
            "jp",
        ),
    )
    monkeypatch.setattr(
        output_builder,
        "_build_delivery_rows",
        lambda order, template, quantity_rules, facility_config, menu_meta, *, allow_ocr_menu_meta: [
            {
                "date": TARGET_DATE,
                "daypart": "朝",
                "menu_category": "主菜",
                "menu_name": "献立A",
                "menu_display": "主菜 献立A",
                "_order_index": 1,
                "常食": 2,
            }
        ],
    )

    def _fake_write_delivery_note(path, rows, columns, template_uri, include_menu_name, sheet_name=None, facility_name=None):
        workbook = Workbook()
        ws = workbook.active
        ws["A1"] = "メニュー"
        ws["A2"] = rows[0].get("menu_name") if rows else ""
        workbook.save(path)

    monkeypatch.setattr(output_builder, "_write_delivery_note", _fake_write_delivery_note)

    bundle_path, _ = output_builder.build_daily_output_bundle(
        TARGET_DATE,
        bundle_type="both",
    )

    assert bundle_path.suffix == ".zip"
    with zipfile.ZipFile(bundle_path) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert len(names) == 2
        assert all(TARGET_DATE.isoformat() in name and "そよかぜ" in name for name in names)
        delivery, = [name for name in names if name.endswith("_delivery.xlsx")]
        labels, = [name for name in names if name.endswith("_labels.xlsx")]
        delivery_book = load_workbook(BytesIO(archive.read(delivery)))
        label_book = load_workbook(BytesIO(archive.read(labels)))
    assert len(delivery_book.sheetnames) == len(label_book.sheetnames) == 1
    assert delivery_book.active["A2"].value == "献立A"
    assert label_book.active["A2"].value == "献立A"


def test_weekly_weight_collect_rows_preserves_raw_diabetes_and_matches_current_production_buckets(monkeypatch, tmp_path, isolated_formal_schema):
    target_date = dt_date(2026, 5, 12)
    source_lines = [
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "regular",
            "quantity_corrected": 402,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "daycare",
            "quantity_corrected": 36,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "staff",
            "quantity_corrected": 2,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "糖尿",
            "quantity_corrected": 5,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "no_meat",
            "quantity_corrected": 6,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "soft",
            "quantity_corrected": 28,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": target_date,
            "daypart": "昼",
            "menu_category": "主Ａ",
            "menu_name": "麻婆茄子",
            "diet_type": "mixer",
            "quantity_corrected": 21,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
    ]

    from copy import deepcopy
    from src.db import session_scope
    from src.models.order_sheet_draft import OrderSheetDraft
    from src.services import order_workflow_v2_service as workflow
    from tests.helpers.newnarrowbaggingfixture import accepted_bagging_order

    original = deepcopy(source_lines)
    lines = [{**line, "date": target_date.isoformat(),
        "diet_type": output_builder._normalize_delivery_diet_key(line["diet_type"]),
        "area_id": "X", "bag_type": "standard",
        "quantity_original": line["quantity_corrected"]} for line in source_lines]
    order = accepted_bagging_order(monkeypatch, tmp_path, lines, confirm=True,
        menu_category="主Ａ", menu_qty_per_serving=100, menu_unit_type="g",
        daily_label_comparable_diet_types=["regular", "daycare", "staff", "diabetes", "soft", "mixer"],
        physical_slot_indexes={"麻婆茄子": 0})
    current, error = workflow.get_workflow_readonly(order["id"])
    assert error is None
    with session_scope() as session:
        saved = deepcopy(session.get(OrderSheetDraft, current["saved_sheet_id"]).draft_sheet_json)
    quantities = dict(zip(saved["fields"][3:], saved["rows"][0][3:], strict=True))
    assert quantities["qty.diabetes_x"] == 5
    assert quantities["qty.no_meat_x"] == 6
    assert source_lines == original
    assert source_lines[3]["diet_type"] == "糖尿" and source_lines[3]["quantity_corrected"] == 5
    rows = output_builder._weekly_weight_collect_rows(target_date)
    payload = rows[(target_date, "昼", "主Ａ")]
    # Verified production SHA 9c16aa07 uses these same weekly aggregation buckets.
    assert payload["regular_quantity"] == 440
    assert payload["regular_amounts"] == {"g": 44000.0}
    assert payload["soft_mixer_quantity"] == 49
    assert payload["soft_mixer_amounts"] == {"g": 4900.0}
    with session_scope() as session:
        assert session.get(OrderSheetDraft, current["saved_sheet_id"]).draft_sheet_json == saved


def test_weekly_weight_workbook_uses_reference_layout_and_calculated_values(tmp_path, monkeypatch):
    sample_path = _sawa_root() / "input_example" / "2026.0512" / "May 10-16 2026 Weight.xlsx"
    target_date = dt_date(2026, 5, 12)
    rows_by_key = {
        (dt_date(2026, 5, 10), "朝", "副①"): {
            "regular_menu": "計算生成メニューA",
            "regular_quantity": 10,
            "regular_amounts": {"g": 1200},
            "soft_mixer_menu": "計算生成メニューA軟菜",
            "soft_mixer_quantity": 3,
            "soft_mixer_amounts": {"g": 240},
        },
        (dt_date(2026, 5, 10), "昼", "主Ａ"): {
            "regular_menu": "個数生成メニュー",
            "regular_quantity": 4,
            "regular_amounts": {"__literal__": "4個＋ソース0.2"},
            "soft_mixer_menu": "",
            "soft_mixer_quantity": 0,
            "soft_mixer_amounts": {},
        },
        (dt_date(2026, 5, 10), "夕", "主"): {
            "regular_menu": "煮込みハンバーグ",
            "regular_quantity": 430,
            "regular_amounts": {
                "__main_unit__": "個",
                "__main_count__": 430,
                "__garnish_unit__": "g",
                "__garnish_amount__": 17200,
                "__garnish_label__": "ソース",
                "__garnish_separator__": "＋",
            },
            "soft_mixer_menu": "煮込みハンバーグ",
            "soft_mixer_quantity": 49,
            "soft_mixer_amounts": {
                "__main_unit__": "個",
                "__main_count__": 49,
                "__garnish_unit__": "g",
                "__garnish_amount__": 1960,
                "__garnish_label__": "",
                "__garnish_separator__": "、",
            },
        },
    }

    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder,
        "_weekly_weight_collect_rows",
        lambda target_date, status=None: rows_by_key,
    )

    generated_path = output_builder.build_weekly_weight_summary_workbook(target_date)
    assert generated_path is not None
    generated_book = load_workbook(generated_path, data_only=False)
    sample_book_for_style = load_workbook(sample_path, data_only=False)
    generated_ws = generated_book.worksheets[0]
    sample_ws = sample_book_for_style.worksheets[0]

    assert generated_ws.title == sample_ws.title
    assert generated_ws.max_row == sample_ws.max_row
    assert generated_ws.max_column == sample_ws.max_column
    assert {str(item) for item in generated_ws.merged_cells.ranges} == {
        str(item) for item in sample_ws.merged_cells.ranges
    }
    assert _dimension_signature(generated_ws) == _dimension_signature(sample_ws)
    assert _page_signature(generated_ws) == _page_signature(sample_ws)
    assert generated_ws["D11"].value == "計算生成メニューA"
    assert generated_ws["E11"].value == 10
    assert generated_ws["F11"].value == 1.2
    assert generated_ws["G11"].value == 3
    assert generated_ws["H11"].value == 0.2
    assert generated_ws["I11"].value == "計算生成メニューA軟菜"
    assert generated_ws["D13"].value == "個数生成メニュー"
    assert generated_ws["E13"].value == 4
    assert generated_ws["F13"].value == "4個＋ソース0.2"
    assert generated_ws["D16"].value == "煮込みハンバーグ"
    assert generated_ws["E16"].value == 430
    assert generated_ws["F16"].value == "430個＋ソース17.2"
    assert generated_ws["G16"].value == 49
    assert generated_ws["H16"].value == "49個、2"


def test_weekly_weight_amount_rules_convert_piece_and_hidden_garnish_units():
    cases = [
        ("さつま芋の天ぷら", "regular", 422, "844個"),
        ("アジのちゃんちゃん焼き", "regular", 417, "1042.5切＋野菜16.7"),
        ("アジのちゃんちゃん焼き", "soft", 49, "98切、野菜2"),
        ("鶏唐揚げ", "regular", 410, "1230個、添12.3"),
        ("鶏唐揚げ", "soft", 49, "98個、添1.5"),
        ("サバの塩焼き", "regular", 417, "1042.5切、添12.5"),
        ("サバの塩焼き", "soft", 51, "102切、添1.5"),
        ("チキンカツ", "regular", 437, "437個、添13.1"),
        ("チキンカツ", "soft", 50, "50個、添1.5"),
        ("煮込みハンバーグ", "regular", 430, "430個＋ソース17.2"),
        ("煮込みハンバーグ", "soft", 49, "49個、2"),
    ]
    for menu_name, diet_type, quantity, expected in cases:
        amounts = {}
        output_builder._weekly_weight_add_amount(  # noqa: SLF001
            amounts,
            {
                "menu_name": menu_name,
                "diet_type": diet_type,
                "menu_unit_type": "g",
                "menu_qty_per_serving": 100,
            },
            quantity,
        )
        assert output_builder._weekly_weight_format_amount(amounts) == expected  # noqa: SLF001


def test_daily_bag_amount_rules_convert_piece_and_hidden_garnish_units():
    lines = [
        {
            "date": dt_date(2026, 5, 10),
            "daypart": "夕",
            "menu_name": "煮込みハンバーグ",
            "menu_category": "主菜",
            "diet_type": "regular",
            "area_id": "X",
            "quantity_corrected": 430,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": dt_date(2026, 5, 10),
            "daypart": "昼",
            "menu_name": "アジのちゃんちゃん焼き",
            "menu_category": "主菜",
            "diet_type": "soft",
            "area_id": "X",
            "quantity_corrected": 49,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
        {
            "date": dt_date(2026, 5, 10),
            "daypart": "夕",
            "menu_name": "チキンカツ",
            "menu_category": "主菜",
            "diet_type": "regular",
            "area_id": "X",
            "quantity_corrected": 437,
            "menu_unit_type": "g",
            "menu_qty_per_serving": 100,
        },
    ]
    stats = order_service._build_daily_bag_amount_stats(lines)  # noqa: SLF001

    def per_serving(menu_name: str, diet_type: str) -> dict:
        key = order_service._build_non_condiment_amount_key(  # noqa: SLF001
            dt_date(2026, 5, 10),
            "夕" if menu_name != "アジのちゃんちゃん焼き" else "昼",
            menu_name,
            diet_type,
            "X",
        )
        return stats["per_serving_by_group"][key]

    assert per_serving("煮込みハンバーグ", "regular") == {"個": 1.0, "g": 40.0}
    assert per_serving("アジのちゃんちゃん焼き", "soft") == {"切": 2.0, "g": 40.0}
    assert per_serving("チキンカツ", "regular") == {"個": 1.0, "g": 30.0}


def test_build_daily_output_bundle_raises_when_no_rows_for_target_date(tmp_path, monkeypatch):
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        output_builder.order_service,
        "list_orders_by_line_date",
        lambda target_date, status=None: [{"id": "ORD-1", "facility": "FAC001"}],
    )
    monkeypatch.setattr(
        output_builder.config_service,
        "get_facility_config",
        lambda facility_code: {"facility_name": "そよかぜ"},
    )
    monkeypatch.setattr(
        output_builder,
        "_prepare_output_context",
        lambda order_id, *, include_bags, include_ocr_menu_meta, include_expanded_copy, timings, require_invoice: _make_context(order_id, "FAC001", "そよかぜ", "献立A"),
    )
    monkeypatch.setattr(
        output_builder,
        "_build_label_rows",
        lambda bags, label_profile, facility_name: ([], ["メニュー"], "jp"),
    )

    try:
        output_builder.build_daily_output_bundle(TARGET_DATE, bundle_type="labels")
    except ValueError as exc:
        assert str(exc).startswith("対象日の出力対象がありません")
    else:
        raise AssertionError("ValueError was not raised")


def test_reference_daily_delivery_materializes_static_formula_labels(tmp_path, monkeypatch):
    _authored_weekday_reference(tmp_path, monkeypatch)
    grouped_outputs = {
        "FAC00013": {
            "facility_code": "FAC00013",
            "facility_name": "いこいの森",
            "invoice_template": {},
            "contexts": [{"order_for_outputs": {"id": "authored-evening-labels", "facility": "FAC00013",
                "lines": [{"date": dt_date(2026, 5, 10), "daypart": "夕", "menu_name": menu,
                    "menu_category": category, "diet_type": "regular", "area_id": "2F", "quantity_original": 0}
                    for menu, category in [("煮込みハンバーグ", "主"), ("ジャーマンポテト", "副①"),
                                           ("ほうれん草の和え物", "副②")]]},
                "quantity_rules": {"zero_as_empty": False}, "facility_config": {"facility_name": "いこいの森"}}],
        }
    }
    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=dt_date(2026, 5, 10),
        grouped_outputs=_declared_reference_groups(grouped_outputs),
    )
    output_path = tmp_path / "delivery.xlsx"
    workbook.save(output_path)

    saved = load_workbook(output_path, data_only=False)
    ws = saved["いこいの森"]

    assert ws["A17"].value == "(日)"
    assert ws["D17"].value == "主 煮込みハンバーグ"
    assert ws["D18"].value == "副① ジャーマンポテト"
    assert ws["D19"].value == "副② ほうれん草の和え物"


def test_reference_daily_delivery_rewrites_static_menu_cells_for_target_date(tmp_path, monkeypatch):
    _authored_weekday_reference(tmp_path, monkeypatch)
    grouped_outputs = {
        "AUTHORED-YAMASHIRO": {
            "facility_code": "AUTHORED-YAMASHIRO",
            "facility_name": "山城",
            "invoice_template": {},
            "contexts": [
                {
                    "order_for_outputs": {
                        "id": "ORD-menu-static",
                        "facility": "AUTHORED-YAMASHIRO",
                        "lines": [
                            {
                                "date": dt_date(2026, 5, 26),
                                "daypart": "朝",
                                "menu_category": "副①",
                                "menu_name": "厚揚げと竹輪の煮物",
                                "diet_type": "regular",
                                "quantity_original": 15,
                            }
                        ],
                    },
                    "quantity_rules": {"zero_as_empty": True},
                    "facility_config": {"facility_name": "アイテラス"},
                    "ocr_menu_meta": {},
                }
            ],
        }
    }
    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=dt_date(2026, 5, 26),
        grouped_outputs=_declared_reference_groups(grouped_outputs, area_id=None),
    )
    output_path = tmp_path / "delivery.xlsx"
    workbook.save(output_path)

    saved = load_workbook(output_path, data_only=False)
    assert saved["山城"]["A12"].value.date() == dt_date(2026, 5, 26)
    assert saved["山城"]["D12"].value == "副① 厚揚げと竹輪の煮物"
    assert saved["山城"]["A17"].value == "(火)"


def test_menu_master_defaults_fill_missing_temperature(monkeypatch):
    monkeypatch.setattr(
        output_builder.menu_service,
        "resolve_menu_defaults",
        lambda menu_names, facility_id: {
            "ポークチャップ": {
                "unit_type": "g",
                "qty_per_serving": 100,
                "temp_type": "温菜",
                "category": "主菜",
            }
        },
    )

    rows = output_builder._apply_menu_master_defaults(  # noqa: SLF001
        [{"date": TARGET_DATE, "daypart": "昼", "menu_name": "ポークチャップ", "menu_category": "主菜"}],
        "FAC00009",
    )

    assert rows[0]["menu_temp_type"] == "温菜"
    assert rows[0]["menu_qty_per_serving"] == 100
    assert rows[0]["menu_unit_type"] == "g"


def test_reference_daily_delivery_preserves_table_borders(tmp_path):
    grouped_outputs = {
        "AUTHORED-FUREAI": {
            "facility_code": "AUTHORED-FUREAI",
            "facility_name": "ふれあいの丘",
            "invoice_template": {},
            "contexts": [],
        }
    }
    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=dt_date(2026, 5, 10),
        grouped_outputs=_declared_reference_groups(grouped_outputs),
    )
    output_path = tmp_path / "delivery.xlsx"
    output_builder._save_reference_daily_delivery_workbook_preserving_template_package(  # noqa: SLF001
        workbook,
        output_path,
    )

    actual = load_workbook(output_path, data_only=False)
    for sheet_name in actual.sheetnames:
        assert sheet_name in actual.sheetnames
        actual_ws = actual[sheet_name]
        dotted_cells = _dotted_table_border_cells(actual_ws)
        assert not dotted_cells, (
            f"{sheet_name} daily delivery table must not keep dotted borders: {dotted_cells}"
        )


def test_reference_daily_delivery_template_is_single_blank_sheet():
    workbook = load_workbook(output_builder.DAILY_DELIVERY_REFERENCE_TEMPLATE, data_only=False)

    assert workbook.sheetnames == ["テンプレート"]
    ws = workbook["テンプレート"]
    formulas = []
    populated_dynamic_cells = []
    junk_cells = []
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            if isinstance(cell.value, str) and cell.value.startswith("="):
                formulas.append(cell.coordinate)
            if cell.value in {"v", "V", "√", "✓", "./", " ", "　"}:
                junk_cells.append(cell.coordinate)
            if 12 <= cell.row <= 19 and (
                cell.column == 1 or cell.column == 4 or cell.column >= 5
            ) and cell.value not in (None, ""):
                populated_dynamic_cells.append(cell.coordinate)

    assert formulas == []
    assert junk_cells == []
    assert populated_dynamic_cells == []
    assert ws["A4"].value in (None, "")
    assert {
        ws.cell(row=19, column=col_idx).border.bottom.style
        for col_idx in range(1, ws.max_column + 1)
        if not isinstance(ws.cell(row=19, column=col_idx), MergedCell)
    } == {"medium"}
    assert ws["A17"].border.bottom.style == "medium"
    assert ws["B17"].border.bottom.style == "medium"
    assert {
        ws.cell(row=20, column=col_idx).border.top.style
        for col_idx in range(1, 12)
    } == {None}


def test_reference_daily_delivery_writing_values_does_not_change_template_borders(tmp_path):
    template = load_workbook(output_builder.DAILY_DELIVERY_REFERENCE_TEMPLATE, data_only=False)
    before_ws = template["テンプレート"]
    before = {
        cell.coordinate: _border_signature(cell.border)
        for row in before_ws.iter_rows(min_row=12, max_row=19)
        for cell in row
        if not isinstance(cell, MergedCell)
    }

    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=TARGET_DATE,
        grouped_outputs=_declared_reference_groups({
            "FAC00009": {
                "facility_code": "FAC00009",
                "facility_name": "グループホームそよかぜ",
                "invoice_template": {},
                "contexts": [
                    {
                        "order_for_outputs": {
                            "id": "ORD-border",
                            "facility": "FAC00009",
                            "lines": [
                                {
                                    "date": TARGET_DATE,
                                    "daypart": "朝",
                                    "menu_category": "副①",
                                    "menu_name": "献立A",
                                    "diet_type": "regular",
                                    "quantity_original": 3,
                                }
                            ],
                        },
                        "quantity_rules": {"zero_as_empty": True},
                        "facility_config": {"facility_name": "グループホームそよかぜ"},
                        "ocr_menu_meta": {},
                    }
                ],
            }
        }, area_id=None),
    )
    output_path = tmp_path / "delivery.xlsx"
    workbook.save(output_path)
    saved = load_workbook(output_path, data_only=False)
    ws = saved["そよかぜ"]
    after = {
        cell.coordinate: _border_signature(cell.border)
        for row in ws.iter_rows(min_row=12, max_row=19)
        for cell in row
        if not isinstance(cell, MergedCell)
    }

    assert after == before
    assert ws["E12"].value == 3


def test_delivery_slot_assignment_does_not_cross_daypart_when_template_section_is_full():
    assignments = output_builder._assign_delivery_rows_to_slots(  # noqa: SLF001
        [
            {"daypart": "朝", "menu_category": "副①", "menu_name": "朝副1", "_order_index": 1},
            {"daypart": "朝", "menu_category": "副②", "menu_name": "朝副2", "_order_index": 2},
            {"daypart": "朝", "menu_category": "主", "menu_name": "朝主", "_order_index": 3},
        ],
        [12, 13, 14, 15, 16, 17, 18, 19],
        {
            ("朝", "副1"): 12,
            ("朝", "副2"): 13,
            ("昼", "主a"): 14,
            ("昼", "副1"): 15,
            ("昼", "副2"): 16,
            ("夕", "主"): 17,
            ("夕", "副1"): 18,
            ("夕", "副2"): 19,
        },
        {"副1": [12, 15, 18], "副2": [13, 16, 19], "主": [17], "主a": [14]},
        {
            "朝": {"副1": [12], "副2": [13]},
            "昼": {"主a": [14], "副1": [15], "副2": [16]},
            "夕": {"主": [17], "副1": [18], "副2": [19]},
        },
        {"朝": [12, 13], "昼": [14, 15, 16], "夕": [17, 18, 19]},
    )

    assert assignments[12]["menu_name"] == "朝副1"
    assert assignments[13]["menu_name"] == "朝副2"
    assert 17 not in assignments


def test_reference_daily_delivery_writes_excel_readable_workbook(tmp_path):
    grouped_outputs = {
        "AUTHORED-FUREAI": {
            "facility_code": "AUTHORED-FUREAI",
            "facility_name": "ふれあいの丘",
            "invoice_template": {},
            "contexts": [],
        }
    }
    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=dt_date(2026, 5, 10),
        grouped_outputs=_declared_reference_groups(grouped_outputs),
    )
    output_path = tmp_path / "delivery.xlsx"
    output_builder._save_reference_daily_delivery_workbook_preserving_template_package(  # noqa: SLF001
        workbook,
        output_path,
    )

    saved = load_workbook(output_path, data_only=False)
    assert "ふれあいの丘" in saved.sheetnames


def test_daily_label_jp_keeps_units_servings_and_facility_floor_suffix():
    rows, fields, label_format = output_builder._build_label_rows(  # noqa: SLF001
        [
            {
                "facility": "FAC00009",
                "date": TARGET_DATE,
                "daypart": "朝",
                "menu_name": "ごぼうと竹輪の煮物",
                "menu_category": "副菜①",
                "diet_type": "regular",
                "area_id": "2F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 70,
                "menu_temp_type": "温菜",
                "quantity": 3,
                "area_name": "２階",
            }
        ],
        {},
        "グループホームそよかぜ",
    )

    assert label_format == "jp"
    assert fields[-1] == ""
    assert rows[0]["時間"] == "朝２階"
    assert rows[0]["内容量"] == "210g"
    assert rows[0]["内容詳細"] == "70g"
    assert rows[0][""] == "3人前"


def test_daily_label_jp_sorts_floor_rows_by_menu_before_floor():
    rows, fields, label_format = output_builder._build_label_rows(  # noqa: SLF001
        [
            {
                "facility": "FAC00008",
                "date": TARGET_DATE,
                "daypart": "夕",
                "menu_name": "れんこんの甘辛煮",
                "menu_category": "副菜",
                "diet_type": "soft",
                "area_id": "2F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 40,
                "menu_temp_type": "温菜",
                "quantity": 9,
                "daily_label_comparable_diet_types": ["soft"],
                "area_name": "２階",
            },
            {
                "facility": "FAC00008",
                "date": TARGET_DATE,
                "daypart": "夕",
                "menu_name": "鶏すき焼き風",
                "menu_category": "主菜",
                "diet_type": "soft",
                "area_id": "2F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 100,
                "menu_temp_type": "温菜",
                "quantity": 9,
                "daily_label_comparable_diet_types": ["soft"],
                "area_name": "２階",
            },
            {
                "facility": "FAC00008",
                "date": TARGET_DATE,
                "daypart": "夕",
                "menu_name": "鶏すき焼き風",
                "menu_category": "主菜",
                "diet_type": "soft",
                "area_id": "3F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 100,
                "menu_temp_type": "温菜",
                "quantity": 6,
                "daily_label_comparable_diet_types": ["soft"],
                "area_name": "３階",
            },
            {
                "facility": "FAC00008",
                "date": TARGET_DATE,
                "daypart": "夕",
                "menu_name": "れんこんの甘辛煮",
                "menu_category": "副菜",
                "diet_type": "soft",
                "area_id": "3F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 40,
                "menu_temp_type": "温菜",
                "quantity": 6,
                "daily_label_comparable_diet_types": ["soft"],
                "area_name": "３階",
            },
        ],
        {},
        "佐古グループホーム",
    )

    assert label_format == "jp"
    assert fields[-1] == ""
    assert [(row["商品名１"], row["時間"]) for row in rows] == [
        ("鶏すき焼き風", "夕２階"),
        ("鶏すき焼き風", "夕３階"),
        ("れんこんの甘辛煮", "夕２階"),
        ("れんこんの甘辛煮", "夕３階"),
    ]


def test_daily_label_jp_excludes_forbidden_diets():
    rows, _fields, _label_format = output_builder._build_label_rows(  # noqa: SLF001
        [
            {
                "facility": "FAC00009",
                "date": TARGET_DATE,
                "daypart": "昼",
                "menu_name": "豚肉と白菜のすき煮",
                "menu_category": "主菜",
                "diet_type": "no_fish",
                "area_id": "2F",
                "menu_unit_type": "g",
                "menu_qty_per_serving": 100,
                "menu_temp_type": "温菜",
                "quantity": 1,
            }
        ],
        {},
        "グループホームそよかぜ",
    )

    assert rows == []


def test_delivery_rows_use_reference_slot_labels_and_order_for_html(monkeypatch, tmp_path, isolated_formal_schema):
    rows = _owned_delivery_rows(  # Explicit dated authored slots, never row-order inference.
        monkeypatch, tmp_path,
        {
            "id": "ORD-slots",
            "facility": "FAC00009",
            "lines": [
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "主菜",
                    "menu_name": "ジャーマンポテト",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "主菜",
                    "menu_name": "煮込みハンバーグ",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "副菜",
                    "menu_name": "ほうれん草の和え物",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "豚肉と白菜のすき煮",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "さつま芋の天ぷら",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
            ],
        },
        {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "献立区分", "source": "menu_category"},
                {"name": "メニュー名", "source": "menu_name"},
                {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
            ]
        },
        {"zero_as_empty": True},
        {"facility_name": "グループホームそよかぜ"},
        {},
        allow_ocr_menu_meta=False,
        declared_slots={"豚肉と白菜のすき煮": ("主Ａ", 0), "さつま芋の天ぷら": ("副①", 1), "煮込みハンバーグ": ("主", 0), "ジャーマンポテト": ("副①", 1), "ほうれん草の和え物": ("副②", 2)},
    )

    assert [(row["daypart"], row["menu_category"], row["menu_name"]) for row in rows] == [
        ("昼", "主Ａ", "豚肉と白菜のすき煮"),
        ("昼", "副①", "さつま芋の天ぷら"),
        ("夕", "主", "煮込みハンバーグ"),
        ("夕", "副①", "ジャーマンポテト"),
        ("夕", "副②", "ほうれん草の和え物"),
    ]


def test_delivery_rows_use_four_lunch_reference_slots_for_event_food(monkeypatch, tmp_path, isolated_formal_schema):
    rows = _owned_delivery_rows(  # Explicit dated authored slots, never row-order inference.
        monkeypatch, tmp_path,
        {
            "id": "ORD-20260921-event-lunch",
            "facility": "FAC00009",
            "lines": [
                {
                    "date": "2026-09-21",
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "行事食主菜",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": "2026-09-21",
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "行事食副菜一",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": "2026-09-21",
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "行事食副菜二",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
                {
                    "date": "2026-09-21",
                    "daypart": "昼",
                    "menu_category": "副菜",
                    "menu_name": "行事食副菜三",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 3,
                },
            ],
        },
        {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "献立区分", "source": "menu_category"},
                {"name": "メニュー名", "source": "menu_name"},
                {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
            ]
        },
        {"zero_as_empty": True},
        {"facility_name": "グループホームそよかぜ"},
        {},
        allow_ocr_menu_meta=False,
        declared_slots={"行事食主菜": ("主Ａ", 0), "行事食副菜一": ("副①", 1), "行事食副菜二": ("副②", 2), "行事食副菜三": ("副③", 3)},
    )

    assert [(row["menu_category"], row["menu_name"]) for row in rows] == [
        ("主Ａ", "行事食主菜"),
        ("副①", "行事食副菜一"),
        ("副②", "行事食副菜二"),
        ("副③", "行事食副菜三"),
    ]


def test_delivery_rows_use_reference_slots_when_source_categories_are_raw(monkeypatch, tmp_path, isolated_formal_schema):
    lines = []
    for index, (daypart, category, menu_name) in enumerate(
        [
            ("朝", "主", "厚揚げと竹輪の煮物"),
            ("朝", "副菜", "ほうれん草のお浸し"),
            ("昼", "主Ａ", "ポークチャップ"),
            ("昼", "副菜", "マカロニソテー"),
            ("昼", "副菜", "胡瓜のサラダ"),
            ("夕", "主", "オムレツのカニ玉風"),
            ("夕", "主", "さつま芋の煮物"),
            ("夕", "副菜", "三色ナムル"),
        ]
    ):
        lines.append(
            {
                "date": TARGET_DATE,
                "daypart": daypart,
                "menu_category": category,
                "menu_name": menu_name,
                "diet_type": "regular",
                "area_id": "2F",
                "quantity_original": 3,
            }
        )

    rows = _owned_delivery_rows(  # Explicit dated authored slots, never row-order inference.
        monkeypatch, tmp_path,
        {"id": "ORD-raw-slots", "facility": "FAC00008", "lines": lines},
        {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "献立区分", "source": "menu_category"},
                {"name": "メニュー名", "source": "menu_name"},
                {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
            ]
        },
        {"zero_as_empty": True},
        {"facility_name": "佐古"},
        {},
        allow_ocr_menu_meta=False,
        declared_slots={"厚揚げと竹輪の煮物": ("副①", 0), "ほうれん草のお浸し": ("副②", 1), "ポークチャップ": ("主Ａ", 0), "マカロニソテー": ("副①", 1), "胡瓜のサラダ": ("副②", 2), "オムレツのカニ玉風": ("主", 0), "さつま芋の煮物": ("副①", 1), "三色ナムル": ("副②", 2)},
    )

    assert [(row["daypart"], row["menu_category"], row["menu_name"]) for row in rows] == [
        ("朝", "副①", "厚揚げと竹輪の煮物"),
        ("朝", "副②", "ほうれん草のお浸し"),
        ("昼", "主Ａ", "ポークチャップ"),
        ("昼", "副①", "マカロニソテー"),
        ("昼", "副②", "胡瓜のサラダ"),
        ("夕", "主", "オムレツのカニ玉風"),
        ("夕", "副①", "さつま芋の煮物"),
        ("夕", "副②", "三色ナムル"),
    ]


def test_delivery_rows_show_condiment_next_to_main_menu(monkeypatch):
    monkeypatch.setattr(
        output_builder.menu_service,
        "resolve_menu_defaults",
        lambda menu_names, facility_id: pytest.fail("captured entry_defaults must not reread current defaults"),
    )

    rows = output_builder._build_delivery_rows(  # noqa: SLF001
        {
            "id": "ORD-condiment",
            "facility": "FAC00009",
            "lines": [
                {
                    "date": TARGET_DATE,
                    "daypart": "昼",
                    "menu_category": "主Ａ",
                    "menu_name": "主菜A",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 1,
                }
            ],
        },
        {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "メニュー名", "source": "menu_display"},
                {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
            ]
        },
        {"zero_as_empty": True},
        {"facility_name": "グループホームそよかぜ"},
        {"entry_defaults": {"主菜A": {"condiments": ["キャベツ"]}}},
        allow_ocr_menu_meta=False,
    )

    assert rows[0]["menu_display"] == "主Ａ 主菜A 添）キャベツ"
    assert len(rows) == 1
    assert rows[0]["note"] == "添え1"


def test_delivery_rows_put_hidden_sauce_and_manual_note_in_remarks(monkeypatch):
    monkeypatch.setattr(output_builder.menu_service, "resolve_menu_defaults",
                        lambda menu_names, facility_id: pytest.fail("captured entry_defaults must not reread current defaults"))

    rows = output_builder._build_delivery_rows(  # noqa: SLF001
        {
            "id": "ORD-sauce-note",
            "facility": "FAC00009",
            "lines": [
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "主",
                    "menu_name": "白身魚フライ 添)キャベツ",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 7,
                    "change_note": "青魚1",
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "主",
                    "menu_name": "白身魚フライ",
                    "diet_type": "regular",
                    "area_id": "3F",
                    "quantity_original": 3,
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "添え",
                    "menu_name": "ソース",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 7,
                    "bag_type": "condiment",
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "副①",
                    "menu_name": "キャベツ",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 7,
                    "parent_menu_name": "白身魚フライ",
                    "parent_menu_category": "主",
                },
                {
                    "date": TARGET_DATE,
                    "daypart": "夕",
                    "menu_category": "副①",
                    "menu_name": "キャベツ",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "quantity_original": 7,
                },
            ],
        },
        {
            "columns": [
                {"name": "日付", "source": "date"},
                {"name": "区分", "source": "daypart"},
                {"name": "メニュー名", "source": "menu_display"},
                {"name": "常食2F", "source": "quantity", "diet_type": "regular", "area_id": "2F"},
                {"name": "常食3F", "source": "quantity", "diet_type": "regular", "area_id": "3F"},
                {"name": "備考欄", "source": "note"},
            ]
        },
        {"zero_as_empty": True},
        {"facility_name": "グループホームそよかぜ"},
        {"entry_defaults": {}},
        allow_ocr_menu_meta=False,
    )

    assert len(rows) == 1
    assert rows[0]["menu_name"] == "白身魚フライ"
    assert rows[0]["menu_display"] == "主 白身魚フライ 添)キャベツ 添）ソース"
    assert rows[0]["note"] == "青魚1、添え10、ソース10"


def test_authored_delivery_template_uses_display_menu_name(tmp_path):
    physical = tmp_path / "authored-menu-display.xlsx"
    book = Workbook()
    book.active.append(["メニュー名", "常食"])
    book.save(physical)
    template = output_builder._resolve_captured_invoice_template(
        {
            "invoice_template": {
                "template_uri": physical.as_uri(),
                "include_menu_name": True,
                "columns": [
                        {"name": "メニュー名", "source": "menu_display"},
                        {
                            "name": "regular_x",
                            "header": "常食",
                            "source": "quantity",
                            "diet_type": "regular",
                            "area_id": "X",
                        }
                ]
            }
        },
    )

    menu_column = next(col for col in template["columns"] if col["name"] == "メニュー名")

    assert menu_column["source"] == "menu_display"
    assert template["include_menu_name"] is True


def test_daily_label_regular_bag_keeps_bag_split_suffix():
    rows, _fields, _label_format = output_builder._build_label_rows(  # noqa: SLF001
        [
            {
                "facility": "FAC00005",
                "date": TARGET_DATE,
                "daypart": "昼",
                "menu_name": "玉子焼き",
                "menu_category": "主菜",
                "diet_type": "soft",
                "area_id": "X",
                "menu_unit_type": "個",
                "menu_qty_per_serving": 1,
                "menu_temp_type": "温菜",
                "quantity": 2,
                "daily_label_comparable_diet_types": ["soft", "regular_bag"],
            },
            {
                "facility": "FAC00005",
                "date": TARGET_DATE,
                "daypart": "昼",
                "menu_name": "玉子焼き",
                "menu_category": "主菜",
                "diet_type": "regular_bag",
                "area_id": "X",
                "menu_unit_type": "個",
                "menu_qty_per_serving": 1,
                "menu_temp_type": "温菜",
                "quantity": 3,
                "daily_label_comparable_diet_types": ["soft", "regular_bag"],
            },
        ],
        {},
        "池袋病院",
    )

    categories = {row["メニュー"] for row in rows}
    assert "主菜（軟菜）" in categories
    assert "主菜（袋分け）" in categories


def test_label_bags_apply_monthly_bag_max_before_splitting(monkeypatch, tmp_path, isolated_formal_schema):
    from src.db import session_scope
    from src.models.menu import MonthlyMenuItem
    from src.services import menu_service
    from tests.helpers.newnarrowbaggingfixture import selected_bagging_order, accepted_bagging_order
    lines = [{"date": TARGET_DATE.isoformat(), "daypart": "昼", "menu_name": "サワラの幽庵焼き",
        "menu_category": "主菜", "diet_type": "regular", "area_id": "X",
        "quantity_original": 25, "bag_type": "standard"}]
    options = dict(facility_id="FAC00003", menu_qty_per_serving=1, menu_unit_type="切",
                   menu_category="主菜", daily_label_comparable_diet_types=["regular"],
                   physical_slot_indexes={"サワラの幽庵焼き": 0})
    original = selected_bagging_order(monkeypatch, tmp_path, lines, prepare_only=True, **options)
    with session_scope() as session:
        item = session.query(MonthlyMenuItem).filter_by(
            monthly_menu_id="2026-03", name="サワラの幽庵焼き", facility_override="FAC00003",
            diet_type="regular").one()
        item_id = item.id
    assert menu_service.update_item("2026-03", item_id, {"bag_max_qty": 9, "bag_max_unit": "切"}) is True
    order = accepted_bagging_order(monkeypatch, tmp_path, lines,
        prepared_sources=True, prepared_original=original, confirm=True, **options)
    bags = output_builder.build_bag_rows_for_outputs(order)
    assert [bag["quantity"] for bag in bags] == [9, 9, 7]
    assert all(bag["menu_bag_max_qty"] == 9 for bag in bags)


def test_reference_daily_delivery_removes_static_artifacts(tmp_path):
    workbook = output_builder._create_reference_daily_delivery_workbook(  # noqa: SLF001
        target_date=dt_date(2026, 5, 10),
        grouped_outputs=_declared_reference_groups({
            "AUTHORED-YAMASHIRO": {"facility_code": "AUTHORED-YAMASHIRO", "facility_name": "山城", "contexts": []},
            "FAC00005": {"facility_code": "FAC00005", "facility_name": "池袋病院", "contexts": []},
        }),
    )
    output_path = tmp_path / "delivery.xlsx"
    output_builder._save_reference_daily_delivery_workbook_preserving_template_package(  # noqa: SLF001
        workbook,
        output_path,
    )

    saved = load_workbook(output_path, data_only=False)
    assert saved["山城"]["C27"].value is None
    for ws in saved.worksheets:
        for col_idx in range(1, ws.max_column + 1):
            assert ws.cell(row=20, column=col_idx).value in (None, ""), (
                f"{ws.title}!{ws.cell(row=20, column=col_idx).coordinate} must not contain static artifacts"
            )
    for row_idx in range(12, 20):
        assert saved["池袋病院"].cell(row=row_idx, column=5).value is None
        assert saved["池袋病院"].cell(row=row_idx, column=6).value is None


def test_daily_output_both_bundle_keeps_authored_delivery_workbook_and_label_rows(tmp_path, monkeypatch, isolated_formal_schema):
    from src.services import order_workflow_v2_service as workflow
    monkeypatch.setattr(output_builder, "OUTPUT_DIR", tmp_path / "output")
    lines = [{"date": TARGET_DATE.isoformat(), "daypart": "朝", "menu_category": "副①",
              "menu_name": "ごぼうと竹輪の煮物", "diet_type": diet, "area_id": "2F",
              "quantity_original": quantity, "bag_type": "standard", "menu_unit_type": "g",
              "menu_qty_per_serving": 70, "menu_temp_type": "温菜"}
             for diet, quantity in (("regular", 3), ("no_fish", 1))]
    f = _selected_output(monkeypatch, tmp_path, isolated_formal_schema, lines=lines,
                         facility_id="FAC00009", facility_name="グループホームそよかぜ",
                         menu_category="副①", menu_qty_per_serving=70, menu_unit_type="g",
                         menu_temp_type="温菜", area_names={"2F": "２階"})
    _save_output(f, f.sheet)
    bagging = _bag_output(f)
    candidate = bagging["bagging_result"]["materialization_candidate"]
    assert f.sheet["rows"][0][-2:] == [3, 1]
    assert f.sheet["fields"][-2:] == ["qty.regular_2f", "qty.no_fish_2f"]
    # Forbidden diets remain saved; existing aggregation excludes them.
    assert [(line["diet_type"], line["quantity_original"]) for line in candidate["lines"]] == [("regular", 3)]
    confirmed, error = workflow.final_confirm(f.id, expected_revision=f.revision)
    assert error is None, error
    assert order_service.get_order_by_id(f.id)["status"] == "確定"
    output_path, manifest = output_builder.build_daily_output_bundle(TARGET_DATE, bundle_type="both", status="確定")
    assert manifest["success_orders"] == 1
    assert manifest["file_format"] == "zip"
    with zipfile.ZipFile(output_path) as archive:
        delivery_files = [name for name in archive.namelist() if name.endswith("_delivery.xlsx")]
        label_files = [name for name in archive.namelist() if name.endswith("_labels.xlsx")]
        assert len(delivery_files) == len(label_files) == 1
        assert set(archive.namelist()) == set(delivery_files + label_files)
        delivery = load_workbook(BytesIO(archive.read(delivery_files[0])), data_only=False)
        saved = load_workbook(BytesIO(archive.read(label_files[0])), data_only=False)
    assert delivery.sheetnames == ["component-invoice"]
    assert [cell.value for cell in delivery.active[1]] == [
        "日付", "区分", "献立", "qty.regular_2F", "qty.no_fish_2F"]
    assert delivery.active["D2"].value == 3
    assert saved.sheetnames == ["そよかぜ"]
    label_ws = saved["そよかぜ"]
    assert label_ws["D2"].value == "朝２階"
    assert label_ws["E2"].value == "副菜①"
    assert label_ws["I2"].value == "210g"
    assert label_ws["J2"].value == "70g"
    assert label_ws["K2"].value == "3人前"


def test_saved_sheet_quantity_index_does_not_let_no_fish_overwrite_regular_columns():
    fields = [
        "date_mmdd",
        "daypart",
        "menu",
        "qty.regular_2f",
        "qty.regular_3f",
        "qty.soft_2f",
        "qty.mixer_3f",
        "qty.no_fish_regular_3f",
    ]

    assert order_service._quantity_meta_from_field("qty.no_fish_regular_3f") == ("no_fish", "3F")  # noqa: SLF001
    assert order_service._quantity_meta_from_field("qty.no_meat_regular_2f") == ("no_meat", "2F")  # noqa: SLF001

    quantity_index = order_service._build_sheet_quantity_index(  # noqa: SLF001
        fields, include_excluded=False,
        template={"columns": [
            {"index": 0, "role": "date", "name": "date_mmdd"},
            {"index": 1, "role": "daypart", "name": "daypart"},
            {"index": 2, "role": "menu_name", "name": "menu"},
            {"index": 3, "role": "quantity", "name": "qty.regular_2f", "diet_type": "regular", "area_id": "2F"},
            {"index": 4, "role": "quantity", "name": "qty.regular_3f", "diet_type": "regular", "area_id": "3F"},
            {"index": 5, "role": "quantity", "name": "qty.soft_2f", "diet_type": "soft", "area_id": "2F"},
            {"index": 6, "role": "quantity", "name": "qty.mixer_3f", "diet_type": "mixer", "area_id": "3F"},
            {"index": 7, "role": "quantity", "name": "qty.no_fish_regular_3f", "diet_type": "no_fish", "area_id": "3F", "name_locked": True},
        ]},
    )

    assert quantity_index[("regular", "2F")] == 3
    assert quantity_index[("regular", "3F")] == 4
    assert quantity_index[("soft", "2F")] == 5
    assert quantity_index[("mixer", "3F")] == 6
    assert ("no_fish", "3F") not in quantity_index


def test_saved_sheet_materialization_ignores_excluded_diet_columns_without_overwriting_regular():
    fields = [
        "date_mmdd",
        "daypart",
        "menu",
        "qty.regular_2f",
        "qty.regular_3f",
        "qty.soft_2f",
        "qty.mixer_3f",
        "qty.no_fish_regular_3f",
    ]
    rows = [["06/21", "昼", "サワラの幽庵焼き 添)ｻﾂﾏ芋", "7", "6", "4", "3", "1"]]

    lines = order_service._build_materialization_lines_from_sheet_rows(  # noqa: SLF001
        fields=fields,
        rows_payload=rows,
        received_at=datetime(2026, 6, 12, 9, 0, 0),
        existing_week_code="2026-06@2026-06-21~2026-06-27",
        date_policy={"week_id_policy": {"date_format": "MM/DD"}},
        template={"columns": [
            {"index": 0, "role": "date", "name": "date_mmdd"},
            {"index": 1, "role": "daypart", "name": "daypart"},
            {"index": 2, "role": "menu_name", "name": "menu"},
            {"index": 3, "role": "quantity", "name": "qty.regular_2f", "diet_type": "regular", "area_id": "2F"},
            {"index": 4, "role": "quantity", "name": "qty.regular_3f", "diet_type": "regular", "area_id": "3F"},
            {"index": 5, "role": "quantity", "name": "qty.soft_2f", "diet_type": "soft", "area_id": "2F"},
            {"index": 6, "role": "quantity", "name": "qty.mixer_3f", "diet_type": "mixer", "area_id": "3F"},
            {"index": 7, "role": "quantity", "name": "qty.no_fish_regular_3f", "diet_type": "no_fish", "area_id": "3F", "name_locked": True},
        ]},
    )

    by_source = {line["source_field"]: line for line in lines}
    assert set(by_source) == {"qty.regular_2f", "qty.regular_3f", "qty.soft_2f", "qty.mixer_3f"}
    assert by_source["qty.regular_2f"]["quantity_original"] == 7
    assert by_source["qty.regular_3f"]["quantity_original"] == 6
    assert by_source["qty.soft_2f"]["quantity_original"] == 4
    assert by_source["qty.mixer_3f"]["quantity_original"] == 3
    assert all(line["menu_name"] == "サワラの幽庵焼き 添)ｻﾂﾏ芋" for line in lines)


def test_saved_sheet_materialization_keeps_date_for_menu_name_field():
    fields = [
        "date",
        "daypart",
        "menu_name",
        "qty.regular_2f",
        "qty.regular_3f",
        "qty.soft_2f",
        "qty.soft_3f",
        "qty.mixer_2f",
        "qty.mixer_3f",
        "remarks",
    ]
    rows = [["2026-07-13", "夕", "チキン南蛮　添）ｷｬﾍﾞﾂ", "4", "5", "3", "3", "2", "2", ""]]

    lines = order_service._build_materialization_lines_from_sheet_rows(  # noqa: SLF001
        fields=fields,
        rows_payload=rows,
        received_at=datetime(2026, 7, 7, 9, 0, 0),
        existing_week_code="2026-07@2026-07-12~2026-07-18",
        date_policy={"week_id_policy": {"date_format": "MM/DD"}},
        template={"columns": [
            {"index": 0, "role": "date", "name": "date"},
            {"index": 1, "role": "daypart", "name": "daypart"},
            {"index": 2, "role": "menu_name", "name": "menu_name"},
            {"index": 3, "role": "quantity", "name": "qty.regular_2f", "diet_type": "regular", "area_id": "2F"},
            {"index": 4, "role": "quantity", "name": "qty.regular_3f", "diet_type": "regular", "area_id": "3F"},
            {"index": 5, "role": "quantity", "name": "qty.soft_2f", "diet_type": "soft", "area_id": "2F"},
            {"index": 6, "role": "quantity", "name": "qty.soft_3f", "diet_type": "soft", "area_id": "3F"},
            {"index": 7, "role": "quantity", "name": "qty.mixer_2f", "diet_type": "mixer", "area_id": "2F"},
            {"index": 8, "role": "quantity", "name": "qty.mixer_3f", "diet_type": "mixer", "area_id": "3F"},
            {"index": 9, "role": "remarks", "name": "remarks"},
        ]},
    )

    assert len(lines) == 6
    assert {line["date"].isoformat() for line in lines} == {"2026-07-13"}
    assert {line["source_row_index"] for line in lines} == {0}
    assert {line["source_field"] for line in lines} == {
        "qty.regular_2f",
        "qty.regular_3f",
        "qty.soft_2f",
        "qty.soft_3f",
        "qty.mixer_2f",
        "qty.mixer_3f",
    }
    assert all(line["menu_name"] == "チキン南蛮　添）ｷｬﾍﾞﾂ" for line in lines)


def test_daily_bundle_blocks_embedding_templated_delivery_workbook(tmp_path):
    template_path = tmp_path / "delivery_template.xlsx"
    workbook = Workbook()
    workbook.active.title = "Template"
    workbook.save(template_path)

    try:
        output_builder._create_daily_delivery_sheet(  # noqa: SLF001
            Workbook(),
            set(),
            title_seed="delivery",
            rows=[{"date": dt_date(2026, 5, 10), "menu_name": "A"}],
            invoice_template={
                "template_uri": template_path.as_uri(),
                "columns": [{"name": "メニュー", "source": "menu_name", "column_index": 1}],
            },
            facility_name="施設",
            order_id="ORD-test",
        )
    except ValueError as exc:
        assert str(exc) == "templated delivery notes cannot be embedded into a rebuilt daily bundle workbook"
    else:
        raise AssertionError("templated delivery embedding should be blocked")


def test_list_orders_by_line_date_returns_latest_upload_first(owned_registration):
    from src.db import session_scope
    from src.models.menu import MenuMaster, MonthlyMenu, MonthlyMenuEntry, MonthlyMenuItem
    from src.services import menu_service
    target = dt_date(2026, 6, 7)
    # Explicit authored recipe/physical menu before either formal registration.
    with session_scope() as session:
        session.add(MonthlyMenu(id="2026-06", month_start=dt_date(2026, 6, 1)))
        session.add(MenuMaster(id="daily-list-menu", name="Menu", normalized_name=menu_service._normalize_menu_name("Menu"),
            qty_per_serving=40, unit_type="g", category="主"))
        session.flush()
        for facility in ("FAC00008", "FAC00009"):
            session.add(MonthlyMenuEntry(id="daily-list-entry-" + facility,
                monthly_menu_id="2026-06", menu_date=target, daypart="朝", name="Menu",
                diet_type="regular", category="主", slot_index=0, facility_override=facility))
            session.add(MonthlyMenuItem(id="daily-list-item-" + facility,
                monthly_menu_id="2026-06", menu_master_id="daily-list-menu", name="Menu",
                diet_type="regular", daypart="朝", category="主", facility_override=facility,
                qty_per_serving=40, unit_type="g", master_resolution_mode="manual"))

    def create_order(message_id: str, received_at: datetime, facility_id: str) -> dict:
        return owned_registration(
            message_id=message_id, facility_id=facility_id, received_at=received_at,
            week="2026-06@2026-06-07~2026-06-07", effective_date="2026-06-07",
            lines=[
                {
                    "date": target.isoformat(),
                    "daypart": "朝",
                    "menu_name": "Menu",
                    "diet_type": "regular",
                    "area_id": "2F",
                    "bag_type": "standard",
                    "quantity_original": 1,
                }
            ],
        )

    older = create_order("daily-date-order-older", datetime(2026, 6, 1, 9, 0, 0), "FAC00008")
    newer = create_order("daily-date-order-newer", datetime(2026, 6, 1, 10, 0, 0), "FAC00009")

    rows = order_service.list_orders_by_line_date(target)

    assert [row["id"] for row in rows[:2]] == [newer["id"], older["id"]]


def test_sakura_csv_separates_staff_before_counting_identical_labels():
    from io import StringIO
    from src.services.output.labels import _build_label_rows, _create_daily_label_csv_bytes

    bag = dict(date=TARGET_DATE, daypart="昼", menu_category="主菜", menu_name="焼魚",
               diet_type="regular", quantity=2, menu_unit_type="g", menu_qty_per_serving=80,
               daily_label_comparable_diet_types=[])
    bags = [bag, bag.copy(), dict(bag, source_diet_type="staff")]
    group = dict(bags=bags, label_profile={}, facility_config={})

    def rows(code):
        data, _ = _create_daily_label_csv_bytes(target_date=TARGET_DATE, group=dict(group, facility_code=code))
        return list(csv.DictReader(StringIO(data.decode("cp932"))))

    sakura = rows("FAC00014")
    assert sorted((r["メニュー"], r["発行枚数"]) for r in sakura) == [
        ("主菜（常食）", "2"), ("主菜（職員）", "1")
    ]
    other = rows("FAC00003")
    assert [(r["メニュー"], r["発行枚数"]) for r in other] == [("主菜", "3")]
    excel_rows, _, _ = _build_label_rows(bags, {}, "湘南さくら病院")
    assert [(r["メニュー"], r["発行枚数"]) for r in excel_rows] == [("主菜", 3)]

def test_cross_month_range_preserves_daily_merge_and_uses_one_query(monkeypatch):
    from datetime import datetime, timedelta
    from contextlib import nullcontext
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import Session
    from src.models.order import Order, OrderLine
    from src.services.orders import repository

    engine = create_engine("sqlite://")
    Order.__table__.create(engine)
    OrderLine.__table__.create(engine)
    first = datetime(2026, 6, 28)
    with Session(engine) as session:
        for i, days in enumerate(([0, 3, 3], [0, 6], [6], [7])):
            key = f"period-{i}"
            session.add(Order(id=key, message_id=key, document_uri=key, received_at=first + timedelta(hours=i),
                              status="確定", facility_code=str(i)))
            for j, day in enumerate(days):
                session.add(OrderLine(id=f"{key}-{j}", order_id=key, date=first.date() + timedelta(days=day)))
        session.commit()
        monkeypatch.setattr(repository, "session_scope", lambda: nullcontext(session))
        monkeypatch.setattr(repository, "serialize_order_summary", lambda row: {"id": row.id})
        sql = []
        event.listen(engine, "before_cursor_execute", lambda *args: sql.append(args[2]))
        rows = repository.list_orders_by_line_date(first.date(), end_date=first.date() + timedelta(days=6), status="確定")
        assert len(sql) == 1
        assert repository.output_order_dates(first.date(), first.date() + timedelta(days=6)) == {
            "period-0": {first.date(), first.date() + timedelta(days=3)},
            "period-1": {first.date(), first.date() + timedelta(days=6)},
            "period-2": {first.date() + timedelta(days=6)},
        }
        assert len(sql) == 2
        assert [(row["id"], row["line_count"]) for row in rows] == [("period-1", 1), ("period-0", 2), ("period-2", 1)]
        assert repository.list_orders_by_line_date(first.date(), facility_id="0") == [{"id": "period-0", "line_count": 1}]
        assert repository.list_orders_by_line_date(first.date(), status="未確定") == []
