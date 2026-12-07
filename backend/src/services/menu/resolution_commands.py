"""Resolution commands implementation for menu_service."""

from . import state as state
from .state import (
    BytesIO,
    MenuMaster,
    _CONDIMENT_HEADERS,
    _normalize_menu_name,
    select,
    session_scope,
    uuid4,
)
from .schema import (
    ensure_menu_schema,
)
from .parsing import (
    _normalize_menu_value,
)
from .master_resolution import (
    _build_master_defaults,
    resolve_menu_defaults_in_session,
)


def resolve_menu_defaults(names: list[str], facility_id: str | None = None, *, session=None) -> dict[str, dict]:
    if session is not None:
        return resolve_menu_defaults_in_session(session, names, facility_id)[0]
    ensure_menu_schema()
    with session_scope() as session:
        defaults = _build_master_defaults(session, names, facility_id)
    resolved: dict[str, dict] = {}
    for name in names:
        normalized = _normalize_menu_name(name or "")
        resolved[name] = defaults.get(normalized, {})
    return resolved



def import_condiments(file_bytes: bytes, filename: str, sheet_name: str | None = None) -> dict:
    import pandas as pd

    ensure_menu_schema()
    if filename.lower().endswith(".csv"):
        raise ValueError("condiment import does not support csv")
    sheet = sheet_name or "主菜"
    try:
        workbook = pd.ExcelFile(BytesIO(file_bytes))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid menu file") from exc
    if sheet not in workbook.sheet_names:
        raise ValueError(f"sheet not found: {sheet}")
    df = pd.read_excel(workbook, sheet_name=sheet, header=None)
    if df.empty:
        raise ValueError("menu file is empty")
    # Locate header row by scanning for condiment labels
    header_row = None
    for idx in range(min(len(df), 20)):
        row_values = [str(v).strip() if v is not None else "" for v in df.iloc[idx].tolist()]
        if any(value in _CONDIMENT_HEADERS for value in row_values):
            header_row = idx
            break
    if header_row is None:
        raise ValueError("condiment header not found")

    condiment_columns: dict[int, str] = {}
    header_values = df.iloc[header_row].tolist()
    for col_idx, raw in enumerate(header_values):
        value = str(raw).strip() if raw is not None else ""
        if value in _CONDIMENT_HEADERS:
            condiment_columns[col_idx] = _CONDIMENT_HEADERS[value]
    if not condiment_columns:
        raise ValueError("condiment columns not found")

    condiment_map: dict[str, set[str]] = {}
    for row_idx in range(header_row + 1, len(df)):
        row = df.iloc[row_idx].tolist()
        for col_idx, label in condiment_columns.items():
            flag = row[col_idx] if col_idx < len(row) else None
            if str(flag).strip() != "○":
                continue
            menu_idx = None
            for left in range(col_idx - 1, -1, -1):
                candidate = _normalize_menu_value(row[left]) if left < len(row) else ""
                if candidate:
                    menu_idx = left
                    break
            if menu_idx is None:
                continue
            name = _normalize_menu_value(row[menu_idx])
            if not name:
                continue
            condiment_map.setdefault(name, set()).add(label)

    if not condiment_map:
        return {"updated": 0, "created": 0, "items": 0}

    updated = 0
    created = 0
    with session_scope() as session:
        for name, labels in condiment_map.items():
            normalized = _normalize_menu_name(name)
            master = (
                session.execute(select(MenuMaster).where(MenuMaster.normalized_name == normalized))
                .scalars()
                .first()
            )
            if not master:
                master = MenuMaster(
                    id=f"MNU{uuid4().hex[:8]}",
                    name=name,
                    normalized_name=normalized,
                )
                session.add(master)
                created += 1
            else:
                master.name = master.name or name
                updated += 1
            master.condiments = sorted(labels)
    return {"updated": updated, "created": created, "items": len(condiment_map)}
