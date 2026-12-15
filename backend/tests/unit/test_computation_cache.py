from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from src.services import computation_cache as cache


def test_changed_inputs_corruption_and_concurrent_misses(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "cache.sqlite"))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE computation_cache(slot TEXT PRIMARY KEY, version TEXT, body BLOB, checksum TEXT)")
    calls = []
    barrier = Barrier(2)
    def render():
        calls.append(1)
        return b"result"
    def get():
        with Session(engine) as session, session.begin():
            barrier.wait()
            return cache.compute(session, cache.identity("xlsx/v1", 1, [1]), render)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: get(), range(2))) == [b"result"] * 2
    assert len(calls) == 1
    with Session(engine) as session, session.begin():
        key = cache.identity("xlsx/v1", 1, [2])
        assert cache.compute(session, key, render) == b"result"
        session.execute(text("UPDATE computation_cache SET body=:data"), {"data": b"wrong"})
        assert cache.compute(session, key, render) == b"result"
    assert len(calls) == 3
    engine.dispose()


def test_profile_sets_are_unordered_but_not_interchangeable_with_list_or_text():
    from datetime import date
    def key(value):
        return cache.identity("labels/v1", "order", {"options": value})
    assert key({"甲", "乙"}) == key({"乙", "甲"})
    assert key({"甲", "乙"}) != key(["乙", "甲"])
    assert key(date(2026, 1, 4)) != key("2026-01-04")
    assert key({1: "value"}) != key({"1": "value"})
