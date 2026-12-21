"""Real FK and transaction boundaries for pre-dependent inserts."""
import warnings

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session, registry

from src.services.ingest_delivery_successor_service import insert_before_dependents


@pytest.mark.parametrize('failure', ['duplicate', 'exception', None])
def test_owner_is_visible_before_dependent_without_flushing_unrelated_changes(tmp_path, failure):
    engine = sa.create_engine('sqlite:///' + str(tmp_path / 'order.sqlite'))
    mapping = registry()
    owner = sa.Table('owner', mapping.metadata, sa.Column('id', sa.Integer, primary_key=True))
    dependent = sa.Table('dependent', mapping.metadata, sa.Column('owner_id', sa.ForeignKey(owner.c.id)))
    class Owner:
        pass
    mapping.map_imperatively(Owner, owner)
    with engine.connect() as connection:
        connection.exec_driver_sql('PRAGMA foreign_keys=ON')
        mapping.metadata.create_all(connection)
        connection.commit()
        with warnings.catch_warnings(), Session(connection, autoflush=False) as session:
            warnings.simplefilter('error', sa.exc.SADeprecationWarning)
            pending = Owner(id=2)
            session.add(pending)
            insert_before_dependents(session, Owner(id=1))
            assert session.get(Owner, 1, populate_existing=True).id == 1
            assert pending in session.new
            assert session.execute(sa.select(owner.c.id)).scalars().all() == [1]
            session.execute(dependent.insert().values(owner_id=1))
            if failure == 'duplicate':
                with pytest.raises(sa.exc.IntegrityError):
                    insert_before_dependents(session, Owner(id=1))
                session.rollback()
            elif failure == 'exception':
                with pytest.raises(RuntimeError):
                    try:
                        raise RuntimeError('after dependent insert')
                    finally:
                        session.rollback()
            else:
                session.commit()
    with engine.connect() as reader:
        assert reader.execute(sa.select(owner.c.id).order_by(owner.c.id)).scalars().all() == ([] if failure else [1, 2])
        assert reader.execute(sa.select(dependent.c.owner_id)).scalars().all() == ([] if failure else [1])
    engine.dispose()
