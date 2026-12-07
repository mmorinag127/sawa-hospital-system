"""Masters implementation for menu_service."""

from . import state as state
from .state import (
    MenuMaster,
    _MENU_MASTER_SORT_COLUMNS,
    _normalize_menu_name,
    func,
    or_,
    select,
    session_scope,
    uuid4,
)
from .identity import (
    _coerce_float,
    _coerce_master_field_value,
    _normalize_temp_type,
)
from .schema import (
    ensure_menu_schema,
)
from .master_resolution import (
    MenuMasterRevisionConflict,
    _update_menu_master_in_session,
    serialize_menu_master,
)


def list_menu_masters(query: str | None = None, limit: int = 100) -> list[dict]:
    return list_menu_masters_page(query=query, limit=limit, include_total=False)["items"]



def list_menu_masters_page(
    query: str | None = None, limit: int = 100, offset: int = 0,
    sort: str = "name", order: str = "asc", after_id: str | None = None, before_id: str | None = None,
    include_total: bool = True,
) -> dict:
    ensure_menu_schema()
    normalized_limit = max(1, min(int(limit or 100), 1000))
    if offset < 0 or sort not in _MENU_MASTER_SORT_COLUMNS or order not in {"asc", "desc"}:
        raise ValueError("invalid menu master pagination or sort")
    if after_id is not None and before_id is not None:
        raise ValueError("menu_master_cursor_invalid")
    if offset and after_id is None and before_id is None:
        raise ValueError("menu_master_cursor_required")
    with session_scope() as session:
        stmt = select(MenuMaster)
        count_stmt = select(func.count()).select_from(MenuMaster)
        if query and query.strip():
            q = f"%{query.strip()}%"
            stmt = stmt.where(MenuMaster.name.ilike(q))
            count_stmt = count_stmt.where(MenuMaster.name.ilike(q))
        column = _MENU_MASTER_SORT_COLUMNS[sort]
        backwards = before_id is not None
        descending = (order == "desc") != backwards
        ordering = column.desc() if descending else column.asc()
        if after_id is not None or before_id is not None:
            cursor_query = select(MenuMaster).where(MenuMaster.id == (before_id if backwards else after_id))
            if query and query.strip():
                cursor_query = cursor_query.where(MenuMaster.name.ilike(f"%{query.strip()}%"))
            cursor = session.scalar(cursor_query)
            if cursor is None:
                raise ValueError("menu_master_cursor_invalid")
            value = getattr(cursor, sort)
            if value is None:
                if backwards:
                    stmt = stmt.where(or_(column.is_not(None), column.is_(None) & (MenuMaster.id < cursor.id)))
                else:
                    stmt = stmt.where(column.is_(None), MenuMaster.id > cursor.id)
            else:
                comparison = column < value if descending else column > value
                tie = MenuMaster.id < cursor.id if backwards else MenuMaster.id > cursor.id
                conditions = [comparison, (column == value) & tie]
                if not backwards:
                    conditions.append(column.is_(None))
                stmt = stmt.where(or_(*conditions))
        stmt = stmt.order_by(ordering.nullsfirst() if backwards else ordering.nullslast(),
                             MenuMaster.id.desc() if backwards else MenuMaster.id.asc()).limit(normalized_limit + 1)
        rows = session.execute(stmt).scalars().all()
        has_more = len(rows) > normalized_limit
        rows = rows[:normalized_limit]
        if backwards:
            rows.reverse()
        return {
            "items": [serialize_menu_master(row) for row in rows],
            "total": session.execute(count_stmt).scalar_one() if include_total else None,
            "offset": offset,
            "limit": normalized_limit,
            "next_after_id": rows[-1].id if rows and (backwards or has_more) else None,
            "previous_before_id": rows[0].id if rows and (has_more if backwards else offset > 0 or after_id is not None) else None,
        }



def get_menu_master(master_id: str) -> dict | None:
    ensure_menu_schema()
    with session_scope() as session:
        master = session.get(MenuMaster, master_id)
        return serialize_menu_master(master) if master else None



def create_menu_master(body: dict) -> dict:
    ensure_menu_schema()
    name = str(body.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")
    normalized = _normalize_menu_name(name)
    if not normalized:
        raise ValueError("name is required")
    with session_scope() as session:
        existing = (
            session.execute(select(MenuMaster).where(MenuMaster.normalized_name == normalized))
            .scalars()
            .first()
        )
        if existing:
            return serialize_menu_master(existing)
        master = MenuMaster(
            id=f"MNU{uuid4().hex[:8]}",
            name=name,
            normalized_name=normalized,
            unit_type=_coerce_master_field_value("unit_type", body.get("unit_type")),
            qty_per_serving=_coerce_float(body.get("qty_per_serving")),
            bag_max_qty=_coerce_float(body.get("bag_max_qty")),
            bag_max_unit=_coerce_master_field_value("bag_max_unit", body.get("bag_max_unit")),
            temp_type=_normalize_temp_type(body.get("temp_type")),
            daypart=_coerce_master_field_value("daypart", body.get("daypart")),
            category=body.get("category"),
            condiments=body.get("condiments") if isinstance(body.get("condiments"), list) else [],
        )
        session.add(master)
        session.flush()
        session.refresh(master)
        return serialize_menu_master(master)



def update_menu_master(master_id: str, body: dict) -> bool:
    return save_menu_master(master_id, body) is not None



def save_menu_master(master_id: str, body: dict, *, expected_revision: int | None = None) -> dict | None:
    """Shared save for API revision checks and existing internal ORM callers."""
    ensure_menu_schema()
    if not master_id:
        return None
    with session_scope() as session:
        master = session.get(MenuMaster, master_id)
        if not master:
            return None
        if expected_revision is not None and master.revision != expected_revision:
            raise MenuMasterRevisionConflict("menu master revision conflict; reload before saving")
        _update_menu_master_in_session(session, master, body)
        session.flush()
        session.refresh(master)
        return serialize_menu_master(master)
