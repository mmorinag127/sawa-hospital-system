"""Shared SQL cache. One replaceable result per operation, algorithm and resource."""
from datetime import date, time
from hashlib import sha256
import json

from sqlalchemy import inspect, text


def encode(value):
    def scalar(v):
        if isinstance(v, (date, time)):
            return v.isoformat()
        raise TypeError(type(v).__name__)
    return json.dumps(value, sort_keys=True, allow_nan=False, default=scalar,
                      ensure_ascii=False, separators=(",", ":")).encode()


def _dependency(value):
    # Tag containers and temporal values so sets, sequences, dates and raw
    # operator strings cannot alias each other. Sorting never mutates inputs.
    if isinstance(value, dict):
        return ["map", sorted(([_dependency(k), _dependency(v)] for k, v in value.items()),
                              key=lambda pair: encode(pair[0]))]
    if isinstance(value, (set, frozenset)):
        return ["set", sorted((_dependency(item) for item in value), key=encode)]
    if isinstance(value, (list, tuple)):
        return [type(value).__name__, [_dependency(item) for item in value]]
    if isinstance(value, (date, time)):
        return [type(value).__name__, value.isoformat()]
    return value


def identity(operation, resource, dependencies):
    return {"slot": operation + "/" + str(resource), "version": sha256(encode(_dependency(dependencies))).hexdigest()}


def available(session):
    return inspect(session.connection()).has_table("computation_cache")


def read(session, key):
    row = session.execute(text("SELECT body, checksum FROM computation_cache "
                               "WHERE slot=:slot AND version=:version"), key).first()
    if row is not None:
        body = bytes(row[0])
        if sha256(encode(key) + body).hexdigest() == row[1]:
            return body
    return None


def publish(session, key, body):
    checksum = sha256(encode(key) + body).hexdigest()
    session.execute(text("""INSERT INTO computation_cache(slot,version,body,checksum)
        VALUES (:slot,:version,:body,:checksum) ON CONFLICT(slot) DO UPDATE SET
        version=excluded.version, body=excluded.body, checksum=excluded.checksum"""),
        {**key, "body": body, "checksum": checksum})


def compute(session, key, build):
    """For an independent writable transaction. A failed build publishes nothing."""
    if not available(session):
        return build()
    result = read(session, key)
    if result is not None:
        return result
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:slot,0))"), key)
    else:
        session.execute(text("UPDATE computation_cache SET version=version WHERE slot=:slot"), key)
    result = read(session, key)
    if result is None:
        result = build()
        publish(session, key, result)
    return result
