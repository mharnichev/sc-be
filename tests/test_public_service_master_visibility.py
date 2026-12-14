"""Public catalog SQL must agree with guest master selection, not SEO visibility."""

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

from app.api.v1.routes import bookings
from app.models.booking import BarberService, BaseService, Master
from app.models.upload import Upload


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", [bookings.list_public_services, bookings.list_public_service_catalog])
async def test_public_offers_exclude_inactive_masters_but_keep_hidden_active_masters(endpoint, monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    for model in (Master, BaseService, BarberService):
        model.__table__.create(engine)

    async def no_promotions(session):
        return []

    monkeypatch.setattr(bookings, "list_public_catalog_promotions", no_promotions)
    try:
        with Session(engine) as session:
            base = BaseService(id=7, name="Стрижка", duration_minutes=60, price=800, is_active=True)
            session.add(base)
            for master_id, active, visible, price in [(1, True, True, 1200), (2, True, False, 800), (5, False, True, 700)]:
                master = Master(id=master_id, full_name=f"Barber {master_id}", is_active=active,
                                show_on_master_block=visible)
                session.add(BarberService(id=master_id, master=master, base_service=base,
                                         name="Стрижка", title_en="Haircut", duration_minutes=60,
                                         price=price, is_active=True))
            session.commit()

            class AsyncSessionAdapter:
                async def execute(self, statement):
                    return session.execute(statement)

            response = await endpoint(session=AsyncSessionAdapter())
            offers = ([offer for item in response for offer in item.barber_services]
                      if endpoint is bookings.list_public_service_catalog else response)
            assert {offer.barber_id for offer in offers} == {1, 2}
            assert min(offer.price for offer in offers) == 800
            assert session.get(Master, 5).is_active is False
            assert session.get(BarberService, 5).price == 700
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_public_master_and_catalog_reads_eager_load_relations_without_writes(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    for model in (Upload, Master, BaseService, BarberService):
        model.__table__.create(engine)

    async def no_promotions(session):
        return []

    monkeypatch.setattr(bookings, "list_public_catalog_promotions", no_promotions)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, statement, params, context, many: statements.append(statement))
    try:
        with Session(engine) as session:
            photo = Upload(file_name="photo.jpg", file_path="/photo.jpg", file_url="/photo.jpg")
            avatar = Upload(file_name="avatar.jpg", file_path="/avatar.jpg", file_url="/avatar.jpg")
            passport = Upload(file_name="passport.jpg", file_path="/passport.jpg", file_url="/passport.jpg")
            base = BaseService(id=7, name="Стрижка", duration_minutes=60, price=800, is_active=True)
            master = Master(
                id=1,
                full_name="Barber",
                is_active=True,
                photo_upload=photo,
                avatar_upload=avatar,
                passport_photo_upload=passport,
            )
            master.services = [
                BarberService(id=1, name="Стрижка", base_service=base, duration_minutes=60, price=800, is_active=True),
                BarberService(id=2, name="Archived", duration_minutes=30, price=500, is_active=False),
            ]
            session.add(master)
            session.commit()
            statements.clear()

            class AsyncSessionAdapter:
                async def execute(self, statement):
                    return session.execute(statement)

            public_masters = await bookings.list_public_masters(session=AsyncSessionAdapter())
            master_reads = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
            assert len(master_reads) == 2
            assert [item.id for item in public_masters[0].services] == [1]
            assert public_masters[0].photo.file_url == "/photo.jpg"
            assert public_masters[0].avatar.file_url == "/avatar.jpg"
            mapped_master = session.get(Master, 1)
            unloaded_master_relations = inspect(mapped_master).unloaded
            assert not {"photo_upload", "avatar_upload", "services"} & unloaded_master_relations
            assert "passport_photo_upload" in unloaded_master_relations

            before_flush = len(statements)
            session.flush()
            assert len(statements) == before_flush
            assert session.get(BarberService, 2) is not None

            statements.clear()
            catalog = await bookings.list_public_service_catalog(session=AsyncSessionAdapter())
            catalog_reads = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
            assert len(catalog_reads) == 1
            assert catalog[0].barber_services[0].barber_id == 1
            mapped_service = session.get(BarberService, 1)
            assert "base_service" not in inspect(mapped_service).unloaded
    finally:
        engine.dispose()
