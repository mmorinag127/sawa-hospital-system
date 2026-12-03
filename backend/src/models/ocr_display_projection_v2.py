"""Parse execution JSON once when maintaining the small display projection."""
from sqlalchemy import DDL, Text, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from src.ocr_display_sql import FUNCTION, PROGRESS_KEYS, expression, function_ddl, projection_ddl


def install_for_metadata(metadata):
    event.listen(metadata, "before_create", DDL(function_ddl()).execute_if(dialect="postgresql"))


class DisplayProjection(FunctionElement):
    type = Text()
    inherit_cache = True


@compiles(DisplayProjection)
@compiles(DisplayProjection, "postgresql")
def _postgres(_element, _compiler, **_kwargs):
    return f"{FUNCTION}(metrics, progress_metrics)"


@compiles(DisplayProjection, "sqlite")
def _sqlite(_element, _compiler, **_kwargs):
    return expression("sqlite", progress_keys=PROGRESS_KEYS)
