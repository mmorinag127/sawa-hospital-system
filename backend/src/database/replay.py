import os
from collections import OrderedDict
from threading import RLock
from contextlib import contextmanager
from sqlalchemy import create_engine
from src import staging_data


_replay_engines = OrderedDict()
_replay_engine_lock = RLock()


def _create_replay_engine(uri, engine_kwargs):
    options = dict(engine_kwargs)
    if not uri.startswith("sqlite"):
        # Replay targets must not each retain the control database's larger
        # worker pool. Each of two concurrent OCR deliveries holds a delivery
        # mutex and a slot lock while opening a separate progress transaction.
        # Only transient connections cover the extra two checkouts per request.
        worker = os.getenv("K_SERVICE") == "worker-stg" and staging_data.staging_runtime()
        size = int(os.getenv("DB_REPLAY_POOL_SIZE", "2"))
        overflow = int(os.getenv("DB_REPLAY_MAX_OVERFLOW", "4" if worker else "0"))
        if size < 1 or overflow < 0:
            raise ValueError("DB_REPLAY_POOL_SIZE must be positive and DB_REPLAY_MAX_OVERFLOW nonnegative")
        options.update(pool_size=size, max_overflow=overflow)
    selected = create_engine(uri, **options)
    from src.maintenance.formal_migration_schema import require_formal_head
    try:
        with selected.connect() as connection:
            require_formal_head(connection)
    except Exception:
        selected.dispose()
        raise staging_data.DatasetUnavailable("staging_dataset_schema_not_ready") from None
    return selected


def _replay_engine(uri, engine_kwargs, create=None):
    with _replay_engine_lock:
        if uri in _replay_engines:
            _replay_engines.move_to_end(uri)
            return _replay_engines[uri]
        selected = create(uri) if create is not None else _create_replay_engine(uri, engine_kwargs)
        _replay_engines[uri] = selected
        while len(_replay_engines) > 4:
            _, retired = _replay_engines.popitem(last=False)
            retired.dispose()
        return selected


def resolve_engine(default_uri, connect_args, engine_kwargs, default_engine, replay_engine=None):
    if staging_data.current_dataset() == "test":
        return default_engine
    uri = current_database_uri(default_uri)
    return replay_engine(uri) if replay_engine is not None else _replay_engine(uri, engine_kwargs)


def get_engine(default_uri, connect_args, engine_kwargs, default_engine, replay_engine=None):
    return resolve_engine(default_uri, connect_args, engine_kwargs, default_engine, replay_engine)


def current_database_uri(default_uri):
    return staging_data.database_uri(default_uri, "order")


@contextmanager
def control_session_scope(session_scope_fn):
    with staging_data.dataset_context("test"):
        with session_scope_fn() as session:
            yield session
