"""State implementation for menu_service."""

from io import BytesIO


from contextlib import contextmanager, nullcontext


from numbers import Number


import hashlib


import json


import math


import os


from datetime import date, datetime, timezone


from decimal import Decimal


from pathlib import Path


from difflib import SequenceMatcher


import re


import unicodedata


import threading


from zoneinfo import ZoneInfo


from loguru import logger


from uuid import uuid4


from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import pandas as pd


from sqlalchemy import delete, select, inspect, or_, text, func


from src.db import session_scope, get_engine


from src.models.menu import (
    MonthlyMenu,
    MonthlyMenuItem,
    MonthlyMenuEntry,
    MenuMaster,
    MenuFacilityOverride,
    MenuRule,
    MonthlyMenuImport,
    MenuEditRevision,
)


from src.models.facility import Facility, FacilityConfig


from src.models.user import AuditLog


from src.services.notification_service import record_event


from src.services import menu_rule_service


from src.services import menu_edit_revision_service as menu_revision


from src.services.monthly_menu_identity_schema import (
    MonthlyMenuIdentitySchemaError,
    require_canonical_identity_schema,
)


from src.services.menu_vocabulary import (
    garnish_master_lookup_names,
    monthly_entry_diet_priority,
    normalize_diet_type,
    split_garnish_menu_name,
)


from src.services.menu_name_normalization import _MENU_TRANSLATION, _normalize_menu_name


from src.services.storage_service import load_bytes_from_uri


from src import staging_data


from src.services.staging_legacy_menu_archive import missing_legacy_menu_archive


MEAL_SLOT_TERMS = {
    "朝",
    "昼",
    "夕",
    "朝食",
    "昼食",
    "夕食",
    "朝アサ",
    "昼ヒル",
    "夕ユウ",
    "am",
    "pm",
}


HEADER_SKIP_TERMS = {
    "区分",
    "日付",
    "曜日",
    "日",
    "date",
    "day",
    "time",
    "時間帯",
}


SKIP_MENU_NAMES = {
    "ごはん",
    "ご飯",
    "ごはん半量",
    "ご飯半量",
}


_MASTER_FIELDS = (
    "unit_type",
    "qty_per_serving",
    "temp_type",
    "daypart",
    "category",
    "bag_max_qty",
    "bag_max_unit",
    "condiments",
)


_CONDIMENT_HEADERS = {
    "ｿｰｽ": "ソース",
    "ﾀﾙﾀﾙｿｰｽ": "タルタルソース",
    "ｹﾁｬｯﾌﾟ": "ケチャップ",
    "ﾏﾖﾈｰｽﾞ": "マヨネーズ",
    "マヨネーズ": "マヨネーズ",
}


_MENU_OVERRIDE_TAG_KEYS = ("menu_override_tags", "menu_tags")


_MENU_OVERRIDE_TAG_PREFIX = "TAG:"


_INVALID_PATCH_VALUE = object()


_MENU_SCHEMA_INITIALIZED = False


_MENU_SCHEMA_LOCK = threading.RLock()


_JST = ZoneInfo("Asia/Tokyo")


_REPAIRED_MENU_ITEM_ID_PREFIX = "MMI_REPAIR_"


_DERIVED_GARNISH_ITEM_ID_PREFIX = "MMI_GARNISH_"


_MENU_ENTRY_DAYPART_SORT_ORDER = {
    "朝": 0,
    "朝食": 0,
    "朝アサ": 0,
    "昼": 1,
    "昼食": 1,
    "昼ヒル": 1,
    "夕": 2,
    "夕食": 2,
    "夕ユウ": 2,
}


_TEMP_COLD_HINTS = (
    "サラダ",
    "マリネ",
    "酢の物",
    "酢",
    "和え",
    "ナムル",
    "コールスロー",
    "冷",
    "お浸し",
    "おひたし",
)


_TEMP_HOT_HINTS = (
    "煮",
    "焼",
    "揚",
    "炒",
    "チャップ",
    "フライ",
    "ソテー",
    "天ぷら",
    "スープ",
    "汁",
    "シチュー",
    "鍋",
    "カレー",
    "グラタン",
    "卵とじ",
    "オムレツ",
    "蒸",
)


_GRAM_UNIT_ALIASES = {"g", "ｇ", "gram", "grams"}


_CUT_UNIT_ALIASES = {"cut", "slice", "slices"}


_COUNT_UNIT_ALIASES = {"count", "piece", "pieces"}


_MENU_MASTER_SORT_COLUMNS = {
    "id": MenuMaster.id,
    "name": MenuMaster.name,
    "unit_type": MenuMaster.unit_type,
    "qty_per_serving": MenuMaster.qty_per_serving,
    "bag_max_qty": MenuMaster.bag_max_qty,
    "bag_max_unit": MenuMaster.bag_max_unit,
    "temp_type": MenuMaster.temp_type,
    "daypart": MenuMaster.daypart,
    "category": MenuMaster.category,
    "revision": MenuMaster.revision,
}
