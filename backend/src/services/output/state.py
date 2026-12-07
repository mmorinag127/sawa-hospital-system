"""State implementation for output_builder."""

import csv


import os


import json


import math


import calendar


import re


import time


import zipfile


from contextlib import nullcontext


from copy import deepcopy


from copy import copy


from datetime import date as dt_date, datetime, timedelta


from io import BytesIO, StringIO


from pathlib import Path


from typing import Dict, Any


from xml.etree import ElementTree as ET


from xml.parsers import expat


from xml.sax.saxutils import escape as xml_escape


from uuid import uuid4


from sqlalchemy import select


from loguru import logger


from openpyxl import Workbook, load_workbook


from openpyxl.cell.cell import MergedCell


from openpyxl.cell._writer import write_cell


from openpyxl.styles import Alignment, Border, Font, PatternFill, Side


from openpyxl.styles.stylesheet import Stylesheet, write_stylesheet


from openpyxl.styles.numbers import BUILTIN_FORMATS


from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries


from openpyxl.xml.functions import xmlfile, tostring as openpyxl_tostring


from src.db import session_scope


from src.staging_data import local_directory


from src.models.order import Order


from src.models.output import Bag, LabelRow, DeliveryNote, ManufacturingAggregateRow


from src.models.order_output_artifact import OrderBaggingResult, OrderOutputBundle


from src.models.order_sheet_draft import OrderSheetDraft


from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun


from src.models.order_workflow_state import OrderWorkflowState


from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot


from src.models.facility_template_version import FacilityTemplateVersion


from src.services.order_service import get_order_by_id, get_order_menu_snapshot


from src.services import (
    config_service,
    facility_template_version_service,
    menu_service,
    menu_rule_service,
    order_service,
    daily_output_override_service,
    order_output_artifact_service,
)


from src.services.menu_vocabulary import (
    GARNISH_SPLIT_RE,
    bucket_diet_type_for_aggregation,
    garnish_master_lookup_names,
    monthly_entry_diet_priority,
    split_garnish_menu_name,
)


from src.services.menu_name_normalization import _normalize_menu_name


from src.services.storage_service import load_bytes_from_uri


OUTPUT_DIR = Path(os.getenv("ORDERS_OUTPUT_DIR", "/tmp/orders-outputs"))


DATA_DIR = Path(__file__).resolve().parents[2] / "data"


DAILY_DELIVERY_REFERENCE_TEMPLATE = DATA_DIR / "delivery_note_templates" / "daily_delivery_note_reference.xlsx"


_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


_XLSX_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


_XLSX_CONTENT_TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


ET.register_namespace("", _XLSX_MAIN_NS)


ET.register_namespace("r", _XLSX_REL_NS)


DAILY_DELIVERY_SHEET_BY_FACILITY_ID = {
    "FAC00001": "大和なでしこ",
    "FAC00002": "なごみ",
    "FAC00003": "春日苑",
    "FAC00004": "ふれあいの丘",
    "FAC00005": "池袋病院",
    "FAC00006": "アイテラス",
    "FAC00007": "百々家",
    "FAC00008": "佐古",
    "FAC00009": "そよかぜ",
    "FAC00010": "山城",
    "FAC00011": "四万十ピア",
    "FAC00012": "グランフォレスト",
    "FAC00013": "いこいの森",
    "FAC00014": "さくら",
    "FAC00015": "四万十ピア",
    "FAC00016": "いこいの森",
    "FAC636208": "長生苑",
}


DAILY_LABEL_SHEET_BY_FACILITY_ID = {
    "FAC00001": "大和なでしこ",
    "FAC00002": "なごみ",
    "FAC00003": "春日苑",
    "FAC00004": "ふれあいの丘",
    "FAC00005": "池袋病院",
    "FAC00006": "藍TERRACE",
    "FAC00007": "百々家",
    "FAC00008": "佐古グループホーム",
    "FAC00009": "そよかぜ",
    "FAC00010": "山城グループホーム",
    "FAC00012": "グランフォレスト",
    "FAC00014": "湘南さくら病院",
    "FAC00015": "四万十ピア",
    "FAC00016": "いこいの森",
    "FAC636208": "ケアホーム長生苑",
}


DAILY_LABEL_SHEET_ORDER = [
    "メニュー",
    "藍TERRACE",
    "百々家",
    "池袋病院",
    "大和なでしこ",
    "春日苑",
    "四万十ピア",
    "山城グループホーム",
    "佐古グループホーム",
    "なごみ",
    "いこいの森",
    "そよかぜ",
    "グランフォレスト",
    "ふれあいの丘",
    "湘南さくら病院",
    "ケアホーム長生苑",
]


_EXPANDED_CELL_COPY_ENABLED_CACHE: dict[tuple[str, str], bool] = {}


DEFAULT_LABEL_FIELDS = [
    "呼び出し番号",
    "発行枚数",
    "賞味期限",
    "時間",
    "メニュー",
    "温・冷",
    "商品名１",
    "商品名２",
    "内容量",
    "内容詳細",
    "",
]


LEGACY_LABEL_FIELDS = {
    "facility_name",
    "expiry_date",
    "storage_mode",
    "meal_slot",
    "menu_category",
    "product_name",
    "quantity",
    "details",
    "maker_info",
    "notice",
}


_GARNISH_SPLIT_RE = GARNISH_SPLIT_RE


DAILY_LABEL_SHEET_MAX_ROWS = {
    "メニュー": 603,
    "藍TERRACE": 627,
    "百々家": 622,
    "池袋病院": 619,
    "大和なでしこ": 623,
    "春日苑": 620,
    "四万十ピア": 623,
    "山城グループホーム": 622,
    "佐古グループホーム": 607,
    "なごみ": 623,
    "いこいの森": 619,
    "そよかぜ": 637,
    "グランフォレスト": 622,
    "ふれあいの丘": 629,
    "湘南さくら病院": 627,
    "ケアホーム長生苑": 621,
}


DAILY_LABEL_MENU_ROWS = [
    ("朝", "副菜①", "温菜", "ごぼうと竹輪の煮物", "", 70),
    ("朝", "副菜②", "冷菜", "いんげんの味噌和え", "", 40),
    ("昼", "主菜", "温菜", "豚肉と白菜のすき煮", "", 100),
    ("昼", "副菜①", "温菜", "", "", 40),
    ("昼", "副菜①", "温菜", "さつま芋の天ぷら", "", "2個"),
    ("昼", "副菜②", "冷菜", "ﾌﾞﾛｯｺﾘｰのちりめん和え", "", 40),
    ("夕", "主菜", "温菜", "煮込みハンバーグ", "", 100),
    ("夕", "ソース", "温菜", "", "", 50),
    ("夕", "副菜①", "温菜", "ジャーマンポテト", "", 40),
    ("夕", "副菜②", "冷菜", "ほうれん草の和え物", "", 40),
]


_AREA_TRANSLATION = str.maketrans("０１２３４５６７８９ｆＦ", "0123456789fF")


_LABEL_COMPARISON_KEY = "daily_label_comparable_diet_types"


_WEEKLY_WEIGHT_DAYPART_SLOTS = [
    ("朝", ["副①", "副②"]),
    ("昼", ["主Ａ", "副①", "副②"]),
    ("夕", ["主", "副①", "副②"]),
]


_WEEKLY_WEIGHT_REGULAR_DIETS = {"regular", "regular_bag", "staff", "daycare", "1600kcal"}


_WEEKLY_WEIGHT_SOFT_MIXER_DIETS = {"soft", "mixer", "soft_mixer"}


_WEEKLY_WEIGHT_MERGED_RANGES = [
    "A2:D2",
    "A3:E3",
    "A4:E5",
    "A7:A10",
    "B7:C10",
    "D7:D10",
    "E7:E10",
    "F7:F10",
    "G7:G10",
    "H7:H10",
    "I7:I10",
    "A11:A15",
    "B11:B12",
    "B13:B15",
    "A16:A18",
    "B16:B18",
    "A19:A23",
    "B19:B20",
    "B21:B23",
    "A24:A26",
    "B24:B26",
    "A27:A31",
    "B27:B28",
    "B29:B31",
    "A32:A34",
    "B32:B34",
    "A35:A39",
    "B35:B36",
    "B37:B39",
    "A40:A42",
    "B40:B42",
    "A43:A47",
    "B43:B44",
    "B45:B47",
    "A48:A50",
    "B48:B50",
    "A51:A55",
    "B51:B52",
    "B53:B55",
    "A56:A58",
    "B56:B58",
    "A59:A63",
    "B59:B60",
    "B61:B63",
    "A64:A66",
    "B64:B66",
    "A67:C67",
    "E67:H67",
]
