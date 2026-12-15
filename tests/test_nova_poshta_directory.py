"""Provider snapshot contracts, independent of network and database."""
from unittest.mock import AsyncMock

import pytest

from app.services.nova_poshta_directory import NovaPoshtaDirectory, normalize, truth


@pytest.fixture
def anyio_backend():
    return "asyncio"


def settlement(ref="settlement", name="Київ", **extra):
    return {"Ref": ref, "Description": name, "DescriptionRu": "Киев", "DescriptionTranslit": "Kyiv",
            "SettlementTypeDescription": "місто", "AreaDescription": "Київська", "RegionsDescription": "",
            "AddressDeliveryAllowed": "1", **extra}


def branch(ref="branch", settlement_ref="settlement", number="2", **extra):
    return {"Ref": ref, "SettlementRef": settlement_ref, "CityRef": "delivery-city", "Number": number,
            "Description": f"Відділення №{number}: вул. Хрещатик", "ShortAddress": "вул. Хрещатик",
            "WarehouseStatus": "Working", **extra}


def test_prepare_keeps_provider_references_distinct_and_filters_unavailable_points():
    cities, points = NovaPoshtaDirectory.prepare(
        [settlement(), settlement("village", SettlementTypeDescription="село", AddressDeliveryAllowed="0")],
        [branch(), branch("closed", WarehouseStatus="Closed"), branch("denied", DenyToSelect="1"),
         branch("locker", number="123", CategoryOfWarehouse="Postomat")],
    )
    assert cities[0]["ref"] == "settlement"
    assert cities[0]["city_ref"] == "delivery-city"
    assert cities[0]["popular_rank"] == 0
    assert cities[1]["popular_rank"] == 100
    assert cities[1]["delivery_available"] is False
    assert [item["ref"] for item in points] == ["branch", "locker"]
    assert points[1]["payload"]["type"] == "postomat"
    assert "киев" in cities[0]["search_text"] and "kyiv" in cities[0]["search_text"]


@pytest.mark.parametrize("value,expected", [(True, True), ("1", True), ("true", True), (False, False), ("0", False), ("false", False), (None, False)])
def test_provider_flags_do_not_use_python_string_truthiness(value, expected):
    assert truth(value) is expected


def test_normalization_handles_whitespace_case_and_apostrophe_variants():
    assert normalize("  КАМʼЯНЕЦЬ  Подільський ") == "кам'янець подільський"
    assert normalize("Кам’янець") == normalize("Кам'янець")


def test_snapshot_rejects_orphan_branches():
    with pytest.raises(ValueError, match="unknown settlement"):
        NovaPoshtaDirectory.prepare([settlement()], [branch(settlement_ref="other")])


@pytest.mark.anyio
async def test_pagination_collects_every_page_and_checks_total(monkeypatch):
    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        {"data": [{"Ref": "a"}], "info": {"totalCount": "2"}},
        {"data": [{"Ref": "b"}], "info": {"totalCount": "2"}},
    ])
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", AsyncMock())
    assert await service._pages("getWarehouses") == [{"Ref": "a"}, {"Ref": "b"}]
    assert service.provider._request_api.call_args.kwargs["method_properties"]["Page"] == "2"


@pytest.mark.anyio
@pytest.mark.parametrize("second,error", [([], "Incomplete"), ([{"Ref": "a"}], "Repeated")])
async def test_pagination_refuses_partial_or_repeated_snapshot(second, error, monkeypatch):
    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        {"data": [{"Ref": "a"}], "info": {"totalCount": 2}},
        {"data": second, "info": {"totalCount": 2}},
    ])
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", AsyncMock())
    with pytest.raises(ValueError, match=error):
        await service._pages("getSettlements")


@pytest.mark.anyio
async def test_pagination_retries_rate_limit_and_transient_failure_only(monkeypatch):
    from fastapi import HTTPException
    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        HTTPException(502, "To many requests"), HTTPException(503, "offline"),
        {"data": [{"Ref": "a"}], "info": {"totalCount": 1}},
    ])
    sleep = AsyncMock()
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", sleep)
    assert await service._pages("getSettlements") == [{"Ref": "a"}]
    assert [call.args[0] for call in sleep.await_args_list] == [120, 4]
    service.provider._request_api = AsyncMock(side_effect=HTTPException(502, "Invalid key"))
    with pytest.raises(HTTPException):
        await service._pages("getSettlements")
    assert service.provider._request_api.await_count == 1


def test_public_routes_validate_queries_and_return_stable_empty_contract(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.routes import delivery
    from app.core.database import get_db_session

    app = FastAPI()
    app.include_router(delivery.public_router)

    async def fake_session():
        yield object()

    app.dependency_overrides[get_db_session] = fake_session
    settlements = AsyncMock(return_value={"items": [], "cached": True, "updated_at": None, "stale": False})
    monkeypatch.setattr(delivery.directory, "settlements", settlements)
    client = TestClient(app)
    assert client.get("/np/settlements").json() == {"items": [], "cached": True, "updated_at": None, "stale": False}
    for params in ({"limit": 0}, {"limit": 51}, {"q": "x" * 121}):
        assert client.get("/np/settlements", params=params).status_code == 422
    ref = "00000000-0000-0000-0000-000000000000"
    for q in ("", "x", "  "):
        assert client.get("/np/streets", params={"settlement_ref": ref, "q": q}).status_code == 422
    assert client.get("/np/branches", params={"settlement_ref": "invalid"}).status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize("method,size", [("getSettlements", 1500), ("getWarehouses", 2000)])
async def test_directory_uses_small_fixed_pages_and_remembers_total(method, size, monkeypatch):
    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        {"data": [{"Ref": str(i)} for i in range(size)], "info": {"totalCount": str(size + 1)}},
        {"data": [{"Ref": str(size)}]},
    ])
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", AsyncMock())
    assert len(await service._pages(method)) == size + 1
    assert [call.kwargs["method_properties"] for call in service.provider._request_api.await_args_list] == [
        {"Page": "1", "Limit": str(size)}, {"Page": "2", "Limit": str(size)},
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("last", [
    {"data": []},
    {"data": [{"Ref": "b"}], "info": {"totalCount": 2}},
    {"data": [{"Ref": "b"}, {"Ref": "c"}, {"Ref": "d"}]},
])
async def test_directory_rejects_missing_rows_or_inconsistent_totals(last, monkeypatch):
    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        {"data": [{"Ref": "a"}], "info": {"totalCount": 3}}, last,
    ])
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", AsyncMock())
    with pytest.raises(ValueError):
        await service._pages("getSettlements")


@pytest.mark.anyio
@pytest.mark.parametrize("code,delays", [(429, [120]), (503, [2]), (401, [])])
async def test_directory_handles_real_http_status_without_logging_body(code, delays, monkeypatch, caplog):
    from io import BytesIO
    from urllib.error import HTTPError
    from unittest.mock import Mock
    from fastapi import HTTPException

    response = BytesIO(b'{"success":true,"data":[{"Ref":"a"}],"info":{"totalCount":1}}')
    fetch = Mock(side_effect=[HTTPError("https://example.invalid", code, "private-body", {}, None), response])
    monkeypatch.setattr("app.services.nova_poshta.urllib.request.urlopen", fetch)
    sleep = AsyncMock()
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", sleep)
    service = NovaPoshtaDirectory()
    if delays:
        assert await service._pages("getWarehouses") == [{"Ref": "a"}]
    else:
        with pytest.raises(HTTPException):
            await service._pages("getWarehouses")
    assert [call.args[0] for call in sleep.await_args_list] == delays
    assert "private-body" not in caplog.text


@pytest.mark.anyio
async def test_directory_retries_timeout_on_same_page_and_logs_safe_context(monkeypatch, caplog):
    from unittest.mock import Mock
    from fastapi import HTTPException

    fetch = Mock(side_effect=TimeoutError("private timeout details"))
    monkeypatch.setattr("app.services.nova_poshta.urllib.request.urlopen", fetch)
    sleep = AsyncMock()
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", sleep)
    with pytest.raises(HTTPException) as error:
        await NovaPoshtaDirectory()._pages("getSettlements")
    assert error.value.status_code == 503
    assert fetch.call_count == 5
    assert [call.args[0] for call in sleep.await_args_list] == [2, 4, 8, 16]
    assert "method=getSettlements page=1 attempts=5 status=503 cause=TimeoutError" in caplog.text
    assert "private timeout details" not in caplog.text


@pytest.mark.anyio
async def test_throttling_budget_is_shared_across_pages(monkeypatch):
    from fastapi import HTTPException

    service = NovaPoshtaDirectory()
    service.provider._request_api = AsyncMock(side_effect=[
        HTTPException(502, "Too many requests"),
        {"data": [{"Ref": "a"}], "info": {"totalCount": 2}},
        HTTPException(429), HTTPException(429), HTTPException(429),
    ])
    sleep = AsyncMock()
    monkeypatch.setattr("app.services.nova_poshta_directory.asyncio.sleep", sleep)
    with pytest.raises(HTTPException) as error:
        await service._pages("getSettlements")
    assert error.value.status_code == 429
    assert [call.args[0] for call in sleep.await_args_list] == [120, 5, 300, 600]
    calls = service.provider._request_api.await_args_list
    assert [call.kwargs["method_properties"]["Page"] for call in calls] == ["1", "1", "2", "2", "2"]
