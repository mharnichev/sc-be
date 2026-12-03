"""Public catalog SQL must agree with guest master selection, not SEO visibility."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.routes import bookings
from app.models.booking import BarberService, BaseService, Master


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
