from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.routes.customers import backoffice_router
from app.dependencies.auth import get_superuser


@pytest.mark.anyio
async def test_get_superuser_rejects_regular_admin_and_accepts_superuser():
    class Session:
        def __init__(self, principal):
            self.principal = principal

        async def scalar(self, _statement):
            return self.principal

    regular = SimpleNamespace(id=1, session_version=0, is_active=True, is_superuser=False)
    with pytest.raises(HTTPException) as exc_info:
        await get_superuser(regular, Session(regular))

    assert exc_info.value.status_code == 403

    administrator = SimpleNamespace(id=2, session_version=0, is_active=True, is_superuser=True)
    assert await get_superuser(administrator, Session(administrator)) is administrator


def test_customer_backoffice_pii_and_mutation_routes_require_superuser():
    expected = {
        ("GET", ""),
        ("GET", "/{customer_id}"),
        ("GET", "/{customer_id}/orders"),
        ("GET", "/{customer_id}/bookings"),
        ("GET", "/{customer_id}/stats"),
        ("POST", ""),
        ("PUT", "/{customer_id}"),
        ("DELETE", "/{customer_id}"),
    }
    routes = {
        (method, route.path): route
        for route in backoffice_router.routes
        for method in route.methods or ()
    }

    assert expected <= routes.keys()
    for route_key in expected:
        route = routes[route_key]
        assert any(dependency.call is get_superuser for dependency in route.dependant.dependencies), route_key
