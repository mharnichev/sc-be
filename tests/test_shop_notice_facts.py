"""Exercise the payment and Checkbox admission boundaries without provider access."""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import shop_checkbox as checkbox, shop_payments as payments


@pytest.fixture
def events(monkeypatch):
    outbox = SimpleNamespace(record=AsyncMock())
    monkeypatch.setitem(sys.modules, "app.services.shop_notice", outbox)
    return outbox.record


@pytest.mark.anyio
@pytest.mark.parametrize("authority,test_context,paid,expected", [
    ("manual", False, True, True),
    ("provider", False, True, True),
    ("manual", True, True, False),
    ("test", False, True, False),
    ("provider", False, False, False),
    ("none", False, True, False),
])
async def test_payment_requires_canonical_live_fact(events, authority, test_context, paid, expected):
    session = object()
    state = SimpleNamespace(order_id=7, payment=object() if paid else None,
                            authority=authority, test_context=test_context)
    await payments._notify_payment(session, state)
    if expected:
        events.assert_awaited_once_with(session, 7, "paid")
    else:
        events.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("authority,kind,status,replay,expected", [
    ("provider", "sale", "DONE", False, True),
    ("provider", "sale", "PENDING", False, False),
    ("provider", "sale", "DONE", True, False),
    ("provider", "return", "DONE", False, False),
    ("test", "sale", "DONE", False, False),
])
async def test_checkbox_only_first_live_verified_sale(events, authority, kind, status, replay, expected):
    identity = dict(organization_id="org", register_id="register", cashier_id="cashier")
    snapshot = dict(**identity, amount_minor=15000, related_receipt_id=None)
    row = SimpleNamespace(profile=identity, revision=1)
    op = SimpleNamespace(id=3, order_id=7, authority=authority, transport="https", revision=1,
                         snapshot=snapshot, snapshot_hash=checkbox.digest(snapshot), kind=kind,
                         shift_id="shift", provider_uuid="receipt", status="unknown")
    proof = dict(**snapshot, verified=True, accepted=status == "DONE", status=status,
                 authority=authority, transport=op.transport, resource="receipt", id="receipt",
                 snapshot_hash=op.snapshot_hash, kind=kind, shift_id=op.shift_id,
                 fiscal_code="synthetic", currency="UAH", is_sent_dps=authority == "provider")
    existing = checkbox.Acceptance(operation_id=3) if replay else None
    session = MagicMock()
    session.get = AsyncMock(return_value=existing)
    session.flush = AsyncMock()

    async def refresh(operation, attrs):
        operation.acceptance = existing or next(
            call.args[0] for call in session.add.call_args_list
            if isinstance(call.args[0], checkbox.Acceptance)
        )

    session.refresh = AsyncMock(side_effect=refresh)
    await checkbox.apply_proof(session, SimpleNamespace(id=8), row, op, proof)
    assert op.status == ("accepted" if status == "DONE" else "pending")
    if expected:
        events.assert_awaited_once_with(session, 7, "receipt")
    else:
        events.assert_not_awaited()
    session.commit.assert_not_called()


@pytest.mark.anyio
async def test_pickup_expiry_only_once_on_real_physical_handover(monkeypatch):
    from datetime import datetime, UTC
    from app.services import shop_notice, shop_sales

    link = SimpleNamespace(expires_at=None)
    find_link = AsyncMock(return_value=link)
    monkeypatch.setattr(shop_notice, "locked", find_link)
    fact = SimpleNamespace(kind="nova_poshta", authority="production",
                           created_at=datetime(2028, 1, 31, 12, tzinfo=UTC))
    result = SimpleNamespace(order_id=7, authority="provider", fulfillment=fact)
    session = object()
    await shop_sales._pickup_received(session, result)
    fact.kind, fact.authority = "pickup", "test"
    await shop_sales._pickup_received(session, result)
    find_link.assert_not_awaited()
    fact.authority = "production"
    await shop_sales._pickup_received(session, result)
    find_link.assert_awaited_once_with(session, 7)
    fact.created_at = datetime(2028, 2, 1, 12, tzinfo=UTC)
    await shop_sales._pickup_received(session, result)
    assert link.expires_at == datetime(2028, 2, 29, 12, tzinfo=UTC)
