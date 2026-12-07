"""Schema implementation for menu_service."""

from . import state as state
from .state import (
    MonthlyMenuIdentitySchemaError,
    _MENU_SCHEMA_LOCK,
    get_engine,
    inspect,
    require_canonical_identity_schema,
)


class MenuSchemaNotMigrated(RuntimeError):
    pass



def _menu_schema_missing_items(connection=None, *, inspection=None) -> list[str]:
    inspector = inspection if inspection is not None else inspect(get_engine() if connection is None else connection)
    tables = set(inspector.get_table_names())
    required: dict[str, set[str]] = {
        "menu_masters": {"condiments", "revision"},
        "menu_facility_overrides": {"menu_master_id", "facility_id"},
        "monthly_menu_items": {"menu_master_id", "master_resolution_mode", "bag_max_qty", "bag_max_unit"},
        "monthly_menu_entries": {"facility_override"},
    }
    missing: list[str] = []
    for table_name, required_columns in required.items():
        if table_name not in tables:
            missing.append(table_name)
            continue
        columns = {str(col.get("name") or "") for col in inspector.get_columns(table_name)}
        for column_name in sorted(required_columns - columns):
            missing.append(f"{table_name}.{column_name}")
    return missing



def _ensure_monthly_menu_item_identity_index(connection=None) -> None:
    inspector = inspect(get_engine() if connection is None else connection)
    if "monthly_menu_items" not in set(inspector.get_table_names()):
        return
    try:
        if connection is not None:
            require_canonical_identity_schema(connection)
        else:
            with get_engine().connect() as schema_connection:
                require_canonical_identity_schema(schema_connection)
    except MonthlyMenuIdentitySchemaError as exc:
        raise MenuSchemaNotMigrated(str(exc)) from None



def ensure_menu_schema(*, connection=None, inspection=None) -> None:
    pass
    if inspection is not None:
        from src.maintenance.formal_migration_schema import VerifiedCatalogInspection
        if not isinstance(inspection, VerifiedCatalogInspection) or inspection.engine is not get_engine() or connection is not None:
            raise ValueError('verified catalog must belong to the current startup engine')
        missing = _menu_schema_missing_items(inspection=inspection)
        if missing:
            raise MenuSchemaNotMigrated('menu schema is not migrated: ' + ', '.join(missing))
        # Canonical identity constraints were checked by require_formal_head.
        state._MENU_SCHEMA_INITIALIZED = True
        return
    if connection is not None:
        missing = _menu_schema_missing_items(connection)
        if missing:
            raise MenuSchemaNotMigrated(
                "menu schema is not migrated; run database migrations before boot: "
                + ", ".join(missing)
            )
        _ensure_monthly_menu_item_identity_index(connection)
        return
    if state._MENU_SCHEMA_INITIALIZED:
        return
    with _MENU_SCHEMA_LOCK:
        if state._MENU_SCHEMA_INITIALIZED:
            return
        missing = _menu_schema_missing_items()
        if missing:
            raise MenuSchemaNotMigrated(
                "menu schema is not migrated; run database migrations before boot: "
                + ", ".join(missing)
            )
        _ensure_monthly_menu_item_identity_index()
        state._MENU_SCHEMA_INITIALIZED = True
