"""Versioned display projection; keep historical migration expressions immutable."""
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy import Text

from src.ocr_display_sql import JOB_KEYS, VERSION_KEYS, expression

class DisplayProjection(FunctionElement):
    type = Text()
    inherit_cache = True


@compiles(DisplayProjection)
@compiles(DisplayProjection, "postgresql")
def _postgres(_element, _compiler, **_kwargs):
    from src.models.ocr_metrics_v1 import PROGRESS_KEYS
    return expression("postgresql", progress_keys=PROGRESS_KEYS)


@compiles(DisplayProjection, "sqlite")
def _sqlite(_element, _compiler, **_kwargs):
    from src.models.ocr_metrics_v1 import PROGRESS_KEYS
    return expression("sqlite", progress_keys=PROGRESS_KEYS)
