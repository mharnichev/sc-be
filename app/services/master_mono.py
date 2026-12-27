"""Durable live POS invoice dispatch and GET-only payment/receipt reconciliation."""
import base64
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import settings
from app.models.admin_user import AdminUser
from app.models.master_mono import MasterMonoBinding as Binding, MasterMonoPayment as Payment, MasterMonoReceipt as Receipt, MasterMonoObservation as Observation, MasterMonoArtifact as Artifact, MasterMonoCreateRequest as CreateRequest
from app.models.master_mono import (
    MasterMonoCandidateConflict, MasterMonoCandidateExpiry, MasterMonoClosedConflict, MasterMonoCreateCandidate,
)
from app.models.order import Order, OrderIntent, OrderPayment, OrderStatus
from app.models.shop_sales import ShopOperationAudit
from app.schemas.master_mono import MasterMonoCommand, MasterMonoState
from app.services import local_sales, sales_access, shop_mono_checkbox as direct
from app.services.monobank_provider import MASTER_PAYMENT_URL_SOURCE
from app.services.order_documents import claim_intent, digest, minor, operation_key


logger = logging.getLogger(__name__)

def fail(code, message, status=409):
    raise HTTPException(status, {"code": code, "message": message})


async def lock_invoice_reconciliation(session, order_id):
    # Serialize bank reads for recovery and close without holding inventory row locks over I/O.
    await session.execute(select(func.pg_advisory_xact_lock(150, order_id)))


async def actor_order(session, actor, order_id, *, lock=False, manager=False, check_test=True, relationships=None):
    actor = await sales_access.current_admin_actor(session, actor)
    if not (actor.is_superuser or (actor.can_manage_fiscal_settings if manager else actor.can_record_sales and actor.can_accept_qr_payments)):
        raise HTTPException(403, "Sales and QR payment permissions required")
    order = await local_sales.load(session, order_id, lock=lock, relationships=relationships)
    if manager:
        await sales_access.deny_master(session, actor)
    else:
        await sales_access.own_sale(session, actor, order)
    if order.channel != "backoffice_pos" or (not manager and order.created_by_user_id != actor.id):
        raise HTTPException(404, "Order not found")
    if check_test and not order.simulation and order.payment_method != "cash" and gateway().test_only:
        await direct.sales.require_test_database(session, "master_mono_test_unsafe")
    return actor, order


class MasterBankConfig:
    """Map current master settings without selecting a fiscal strategy for Shop."""
    shop_mono_checkbox_enabled = True

    def __getattr__(self, name):
        if name == "shop_monobank_token":
            token = settings.master_monobank_token
            return token if token is not None and token.get_secret_value() else settings.shop_monobank_token
        source = {
            "shop_monobank_profile": "master_monobank_profile",
            "shop_monobank_live_transport_enabled": "master_monobank_live_transport_enabled",
            "master_mono_enabled": "master_mono_enabled",
            "master_mono_webhook_url": "master_mono_webhook_url",
            "master_mono_webhook_public_key": "master_mono_webhook_public_key",
            "master_mono_invoice_create_enabled": "master_mono_invoice_create_enabled",
            "master_mono_checkbox_link_confirmed": "master_mono_checkbox_link_confirmed",
            "app_env": "app_env",
        }.get(name)
        if source is None:
            raise AttributeError(name)
        return getattr(settings, source)


def gateway(binding=None, *, transport=None):
    """Keep the merchant private while rechecking live settings before bank I/O."""
    from app.services.monobank_provider import MonobankGateway
    return MonobankGateway(MasterBankConfig(), transport=transport, create_capability="master")


def fiscal_policy():
    policy = settings.master_mono_fiscal_policy
    if (not isinstance(policy, dict) or set(policy) != {"id", "tax_codes", "unit"}
            or not isinstance(policy["id"], str) or not policy["id"].strip() or len(policy["id"]) > 64
            or policy["unit"] != "шт." or not isinstance(policy["tax_codes"], list)
            or not 1 <= len(policy["tax_codes"]) <= 10
            or any(type(c) is not int or not 0 <= c <= 99 for c in policy["tax_codes"])
            or len(set(policy["tax_codes"])) != len(policy["tax_codes"])):
        fail("master_mono_fiscal_policy_required", "Approve an explicit fiscal tax and unit policy before checkout")
    return deepcopy(policy)


def guard(session, binding=None, *, create=False):
    provider = gateway()
    if create and settings.master_mono_webhook_url:
        from app.services.master_mono_webhook import callback_url
        if not callback_url(settings.master_mono_webhook_url, settings.master_mono_webhook_public_key):
            fail("monobank_webhook_configuration_invalid", "Check the configured Mono webhook URL and public key")
    if (not settings.master_mono_enabled or not settings.master_mono_checkbox_link_confirmed
            or not provider.available or not provider.external_checkbox
            or provider.profile.get("environment") != "production"
            or create and not settings.master_mono_invoice_create_enabled):
        fail("master_mono_disabled", "Enable and verify the production mono to Checkbox checkout configuration")
    if not provider.test_only and settings.app_env not in {"production", "staging"}:
        fail("master_mono_disabled", "HTTPS checkout requires a production or staging application environment")
    if provider.test_only and (type(provider.transport) is not httpx.MockTransport
            or not local_sales.test_database_url(session)):
        fail("master_mono_test_unsafe", "Injected provider transport requires an isolated test database")
    if binding and (binding.profile != provider.profile or binding.profile_hash != digest(provider.profile)
            or binding.authority != ("test" if provider.test_only else "provider")
            or binding.transport != ("mock_http" if provider.test_only else "https")):
        fail("master_mono_profile_conflict", "Reload the original pinned payment profile")
    fiscal_policy()
    return provider


def basket_for(order):
    policy = fiscal_policy()
    lines = sorted(order.items, key=lambda i: i.id)
    if not lines or any(type(i.quantity) is not int or i.quantity <= 0 or i.quantity_from_stock != i.quantity
            or i.quantity_to_order or i.quantity_received_for_order for i in lines):
        fail("master_mono_stock_required", "Only fully reserved goods without procurement can be charged")
    weights = [minor(i.total_price if i.total_price is not None else i.price * i.quantity) for i in lines]
    amount, gross = minor(order.total_amount), sum(weights)
    if amount <= 0 or gross < amount or any(w <= 0 for w in weights):
        fail("master_mono_amount_invalid", "The server basket must have a positive supported total")
    allocated = [amount * weight // gross for weight in weights]
    for index in sorted(range(len(lines)), key=lambda n: (-(amount * weights[n] % gross), lines[n].id))[:amount-sum(allocated)]:
        allocated[index] += 1
    basket = []
    for item, total in zip(lines, allocated):
        each, remainder = divmod(total, item.quantity)
        if each <= 0 or not item.product_name or len(item.product_name) > 128:
            fail("master_mono_basket_invalid", "Goods need supported names and positive unit prices")
        for quantity, price in ((item.quantity-remainder, each), (remainder, each+1)):
            if quantity:
                basket.append(dict(name=item.product_name, qty=quantity, sum=price, total=quantity*price,
                    code=str(item.product_id), unit=policy["unit"], tax=policy["tax_codes"]))
    if len(basket) > 200:
        fail("master_mono_basket_invalid", "The fiscal basket exceeds the supported item count")
    return basket, policy


def canonical_payment(order):
    binding = order.__dict__.get("master_mono_binding")
    evidence = order.__dict__.get("master_mono_payment")
    if not binding or not evidence or len(order.payments) != 1:
        return None
    payment = order.payments[0]
    if (order.channel != "backoffice_pos" or order.simulation or not binding.create_request_id or binding.order_id != order.id
            or binding.operator_id != order.created_by_user_id or binding.amount_minor != minor(order.total_amount)
            or binding.profile_hash != digest(binding.profile) or (binding.authority, binding.transport) not in {( "test", "mock_http"), ("provider", "https")}
            or payment.id != evidence.payment_id or evidence.binding_id != binding.id or evidence.order_id != order.id
            or payment.operator_id != binding.operator_id or payment.amount_minor != binding.amount_minor
            or payment.simulation or payment.source != "master_mono_provider" or payment.method != "card"
            or payment.evidence != binding.invoice_id or evidence.proof_hash != digest(evidence.proof)
            or not direct.invoice_valid(evidence.proof, binding, binding.invoice_id)):
        return None
    return payment


def dated_invoice(proof, binding):
    try:
        created = datetime.fromisoformat(proof["created_at"])
        accepted = datetime.fromisoformat(proof["accepted_at"])
        bound = binding.created_at.replace(tzinfo=UTC) if binding.created_at.tzinfo is None else binding.created_at
        return (created.tzinfo is not None and accepted.tzinfo is not None
            and bound - timedelta(seconds=30) <= created <= accepted <= datetime.now(UTC) + timedelta(seconds=30))
    except (KeyError, TypeError, ValueError):
        return False


def accepted_receipt(order):
    binding = order.__dict__.get("master_mono_binding")
    receipt = order.__dict__.get("master_mono_receipt")
    observations = order.__dict__.get("master_mono_observations", [])
    payment = canonical_payment(order)
    if not payment or not receipt or not observations:
        return None
    latest = observations[-1]
    if (receipt.order_id != order.id or receipt.binding_id != binding.id or receipt.payment_id != payment.id
            or receipt.proof_hash != digest(receipt.proof) or latest.status != "accepted"
            or latest.proof_hash != digest(latest.proof)
            or not direct.invoice_valid(latest.proof.get("payment"), binding, binding.invoice_id)
            or not dated_invoice(latest.proof.get("payment"), binding)):
        return None
    status, check = direct.check_proof(receipt.proof, binding, binding.invoice_id)
    observed_status, observed_check = direct.check_proof(latest.proof.get("fiscal"), binding, binding.invoice_id)
    if status != "accepted" or observed_status != "accepted" or check["id"] != receipt.receipt_id or observed_check["id"] != receipt.receipt_id:
        return None
    return receipt


def pdf_bytes(receipt):
    encoded = receipt.proof["checks"][0].get("file") if receipt else None
    artifact = receipt.__dict__.get("artifact") if receipt else None
    if not encoded and artifact and artifact.proof_hash == digest(artifact.proof):
        encoded = artifact.proof["checks"][0].get("file")
    if not encoded:
        return None
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return None
    return content if len(content) <= 1_000_000 and content.startswith(b"%PDF-") else None


def uses_captured_invoice(binding):
    return bool(binding and "validity_seconds" in (binding.create_proof or {}))


def candidate_terminal(request):
    if request and request.__dict__.get("candidate_conflict"):
        return "master_mono_candidate_conflict"
    if request and request.__dict__.get("candidate_expiry"):
        return "master_mono_candidate_expired"
    return None


def view(session, order):
    binding = order.__dict__.get("master_mono_binding")
    request = order.__dict__.get("master_mono_create_request")
    observations = order.__dict__.get("master_mono_observations", [])
    receipt = accepted_receipt(order)
    paid = canonical_payment(order) is not None
    status = "accepted" if receipt else observations[-1].status if observations else "waiting" if binding else "creation_unknown" if request else "not_started"
    if status == "accepted" and not receipt:
        status = "master_mono_proof_invalid"
    reasons = []
    if order.status == OrderStatus.cancelled:
        status = "cancelled"
        reasons.append("master_mono_sale_closed")
    if order.simulation:
        reasons.append("legacy_simulation")
    try:
        guard(session, binding or request, create=not (binding or request))
    except HTTPException as error:
        reasons.append(error.detail["code"])
    terminal = candidate_terminal(request)
    if terminal and order.status != OrderStatus.cancelled:
        status = "expired" if terminal == "master_mono_candidate_expired" else "reconciliation_required"
        reasons.append(terminal)
    enabled = not reasons
    creation_proof = (binding.create_proof or {}) if binding else {}
    recovery_not_payable = bool(
        creation_proof.get("status") not in (None, "created") or creation_proof.get("has_cancellations")
    )
    if recovery_not_payable and not observations:
        reasons.append("master_mono_recovery_verification_required")
    if not receipt and (binding or request):
        reasons.append(status)
    if not (binding or request) and (order.payments or order.handovers or order.shipments or order.qr_payment_attempts
            or order.status in {OrderStatus.completed, OrderStatus.cancelled}):
        reasons.append("master_mono_checkout_owned")
        enabled = False
    fresh = bool(observations and (datetime.now(UTC) - observations[-1].created_at.replace(tzinfo=UTC)).total_seconds() <= 30)
    if receipt and not fresh:
        reasons.append("master_mono_observation_stale")
    payment_url = binding.page_url if binding and not order.simulation and not recovery_not_payable else None
    source = creation_proof.get("payment_url_source")
    deadline = None
    if source == MASTER_PAYMENT_URL_SOURCE:
        deadline = datetime.fromisoformat(creation_proof["created_at"]) + timedelta(seconds=creation_proof["validity_seconds"])
        if not (enabled and status in {"waiting", "created"} and not order.payments
                and order.status in {OrderStatus.pending, OrderStatus.confirmed} and datetime.now(UTC) < deadline):
            payment_url = None
    return MasterMonoState(enabled=enabled, order_id=order.id, revision=order.revision, paid=paid,
        receipt_accepted=bool(receipt), status=status, amount_minor=minor(order.total_amount),
        invoice_id=binding.invoice_id if binding and not order.simulation else None,
        payment_url=payment_url, payment_url_source=source if payment_url else None,
        payment_url_expires_at=deadline if payment_url else None,
        receipt_pdf_path=f"/api/v1/backoffice/master-mono/orders/{order.id}/receipt/pdf" if pdf_bytes(receipt) else None,
        can_handover=bool(receipt and not reasons and not order.handovers and order.status not in {OrderStatus.completed, OrderStatus.cancelled}),
        blocking_reasons=list(dict.fromkeys(reasons)))


def candidate_order_eligible(order):
    return (not order.simulation and order.status in {OrderStatus.pending, OrderStatus.confirmed}
        and not (order.payments or order.handovers or order.shipments or order.qr_payment_attempts))


async def project_candidate_action(session, order, result, *, owner=True):
    request = order.__dict__.get("master_mono_create_request")
    if not request or order.__dict__.get("master_mono_binding") or not candidate_order_eligible(order):
        return False
    if await session.get(MasterMonoCreateCandidate, request.id) is None:
        return False
    result.can_verify_invoice = bool(owner and result.enabled)
    return True


def payment_relationships(order_id):
    # Each reload re-evaluates the latest observation after the row lock or flush.
    # Keep the binding, candidate terminal evidence and receipt artifact intact.
    latest = (select(Observation.id).where(Observation.order_id == order_id)
              .order_by(Observation.id.desc()).limit(1).correlate(None).scalar_subquery())
    return (
        Order.master_mono_create_request, Order.master_mono_binding, Order.master_mono_payment,
        Order.master_mono_receipt, Order.master_mono_observations.and_(Observation.id == latest),
        Order.payments, Order.handovers, Order.shipments, Order.qr_payment_attempts,
    )


async def read(session, actor, order_id):
    _, order = await actor_order(session, actor, order_id, relationships=payment_relationships(order_id))
    result = view(session, order)
    if order.status == OrderStatus.cancelled and await has_closed_conflict(session, order_id):
        result.status = "reconciliation_required"
        result.blocking_reasons.append("master_mono_closed_conflict")
    if not order.__dict__.get("master_mono_binding"):
        from app.models.fiscal import FiscalDocument
        from app.services.fiscal_automation import owner
        if await owner(session,order.id) or await session.scalar(select(FiscalDocument.id).where(FiscalDocument.order_id==order.id)):
            result.enabled = False
            result.blocking_reasons.append("master_mono_issuer_conflict")
    await project_candidate_action(session, order, result)
    return result


async def has_closed_conflict(session, order_id):
    return await session.scalar(select(
        select(MasterMonoClosedConflict.order_id).where(MasterMonoClosedConflict.order_id == order_id).exists()
    ))


async def previous(session, key, request_hash):
    intent = await session.get(OrderIntent, key)
    if intent and intent.payload_hash != request_hash:
        fail("idempotency_conflict", "Key belongs to another checkout request")
    return MasterMonoState.model_validate(intent.response_json) if intent and intent.response_json else None


def command_snapshot(result):
    snapshot = result.model_dump(mode="json")
    if result.payment_url_source == MASTER_PAYMENT_URL_SOURCE:
        snapshot.update(payment_url=None, payment_url_expires_at=None)
    return snapshot


def binding_for(request, proof):
    return Binding(order_id=request.order_id, operator_id=request.operator_id, invoice_id=proof["invoice_id"],
        reference=request.reference, amount_minor=request.amount_minor, profile_id=request.profile_id,
        profile_hash=request.profile_hash, profile=request.profile, authority=request.authority,
        transport=request.transport, created_at=request.created_at, create_request_id=request.id,
        page_url=proof.get("page_url"), create_proof=proof)


def matching_identity(proof, request):
    return bool(isinstance(proof, dict) and proof.get("verified") is True
        and proof.get("reference") == request.reference and proof.get("amount_minor") == request.amount_minor
        and proof.get("currency") == "UAH" and proof.get("profile_id") == request.profile_id
        and proof.get("merchant_id") == request.profile["merchant_id"] and proof.get("authority") == request.authority
        and proof.get("transport") == request.transport
        and proof.get("proof_hash") == digest({k:v for k,v in proof.items() if k != "proof_hash"}))


async def candidate_order(session, actor, order_id, *, lock=False, check_test=True):
    actor, order = await actor_order(session, actor, order_id, lock=lock, check_test=check_test)
    request = order.__dict__.get("master_mono_create_request")
    if not request or request.operator_id != actor.id or (request.authority, request.transport) != ("provider", "https"):
        fail("master_mono_candidate_required", "Verify the original live invoice")
    return order, request


async def require_candidate_eligibility(session, order):
    from app.models.fiscal import FiscalDocument
    from app.services.fiscal_automation import owner

    if (not candidate_order_eligible(order) or await owner(session, order.id)
            or await session.scalar(select(FiscalDocument.id).where(FiscalDocument.order_id == order.id).limit(1))):
        fail("master_mono_checkout_owned", "This sale cannot verify a captured invoice")


async def capture_candidate(session, order_id, request_id, proof):
    from app.services.monobank_provider import master_returned_page_url
    from app.services.order_archive_payments import is_owner_archived

    await lock_invoice_reconciliation(session, order_id)
    order = await local_sales.load(session, order_id, lock=True)
    archived = await is_owner_archived(session, order)
    if not archived:
        await require_candidate_eligibility(session, order)
    request = order.__dict__.get("master_mono_create_request")
    # A response from the already-authorized dispatch remains evidence after a role or flag change.
    if (not request or request.id != request_id or order.__dict__.get("master_mono_binding")
            or (request.authority, request.transport) != ("provider", "https")
            or proof.get("payment_url_source") != MASTER_PAYMENT_URL_SOURCE or not matching_identity(proof, request)):
        fail("master_mono_candidate_conflict", "The original invoice dispatch changed")
    invoice_id = proof["invoice_id"]
    page_url = master_returned_page_url(invoice_id, proof["page_url"], bank_selected=True)
    validity = proof.get("validity_seconds")
    if type(validity) is not int or not 60 <= validity <= 86400:
        fail("master_mono_candidate_conflict", "The original invoice validity is unavailable")
    if archived:
        # 0151 keeps its live candidate table open-sale-only. Preserve the
        # already dispatched invoice identity without exposing its payment URL.
        key = digest(["owner-archive-pos-invoice", request_id])
        if not await session.scalar(select(ShopOperationAudit.id).where(ShopOperationAudit.request_key == key)):
            session.add(ShopOperationAudit(order_id=order_id, operator_id=request.operator_id,
                operation="owner_cancel_pos_invoice", request_key=key,
                facts={"request_id": request_id, "invoice_id": invoice_id, "create_proof_hash": proof["proof_hash"]},
                created_at=datetime.now(UTC)))
            order.revision += 1
        await session.commit()
        return False
    session.add(MasterMonoCreateCandidate(request_id=request_id, invoice_id=invoice_id,
        page_url=page_url, validity_seconds=validity, captured_at=datetime.now(UTC)))
    await session.commit()
    return True


def candidate_matches(proof, request, candidate):
    return (matching_identity(proof, request) and dated_recovery(proof, request)
        and proof.get("invoice_id") == candidate.invoice_id
        and datetime.fromisoformat(proof["created_at"]) <= candidate.captured_at + timedelta(seconds=30))


def candidate_identity_mismatches(proof, request, candidate):
    checks = {
        "invoice_id": proof["invoice_id"] == candidate.invoice_id,
        "reference": proof["reference"] == request.reference,
        "amount": proof["amount_minor"] == request.amount_minor,
        "currency": proof["currency"] == "UAH",
        "merchant": proof["merchant_id"] == request.profile["merchant_id"],
        "profile": proof["profile_id"] == request.profile_id,
        "authority": (proof["authority"], proof["transport"]) == (request.authority, request.transport),
        "timing": dated_recovery(proof, request)
            and datetime.fromisoformat(proof["created_at"]) <= candidate.captured_at + timedelta(seconds=30),
    }
    return [key for key, matches in checks.items() if not matches] or ["proof_integrity"]


def record_candidate_conflict(session, request, proof, reason, *, candidate=None, fiscal=None):
    # Keep only normalized reconciliation facts. An unrelated reference or invoice ID
    # may be sensitive and must never be attributed to the original sale.
    evidence = {key: proof[key] for key in (
        "status", "amount_minor", "currency_code", "final_amount_minor", "has_cancellations",
        "created_at", "modified_at", "observed_at",
    )}
    evidence.update(
        source="mono_authenticated_status_v1",
        reason=reason,
        identity="mismatch" if reason == "identity_mismatch" else "matched",
        identity_mismatches=candidate_identity_mismatches(proof, request, candidate) if candidate else [],
        status_proof_hash=proof["proof_hash"],
        fiscal_proof_hash=fiscal["proof_hash"] if fiscal else None,
        fiscal_check_count=len(fiscal["checks"]) if fiscal else None,
    )
    session.add(MasterMonoCandidateConflict(request_id=request.id, observed_at=datetime.now(UTC),
        evidence=evidence, evidence_hash=digest(evidence)))


def observe_candidate_terminal(session, order, request, proof):
    """Record monotonic terminal evidence. A clean expiry never releases stock."""
    status = proof["status"]
    binding = order.__dict__.get("master_mono_binding")
    paid_seen = bool(order.payments or binding and (binding.create_proof or {}).get("status") == "success")
    expired = (status == "expired" and not proof["has_cancellations"]
        and proof["final_amount_minor"] in (None, 0) and not paid_seen)
    terminal = candidate_terminal(request)
    if terminal == "master_mono_candidate_conflict":
        return terminal, False
    reason = None
    if proof["has_cancellations"]:
        reason = "cancellation_evidence"
    elif status == "reversed":
        reason = "reversed"
    elif status == "success" and proof["final_amount_minor"] != request.amount_minor:
        reason = "amount_conflict"
    elif terminal and not expired:
        reason = "after_expiry"
    elif paid_seen and status != "success":
        reason = "after_payment"
    elif status == "expired" and not expired:
        reason = "expiry_amount_conflict"
    if reason:
        record_candidate_conflict(session, request, proof, reason)
        return "master_mono_candidate_conflict", True
    if expired:
        if not terminal:
            session.add(MasterMonoCandidateExpiry(request_id=request.id, proof=proof, observed_at=datetime.now(UTC)))
        return "master_mono_candidate_expired", not terminal
    return None, False


async def reject_candidate_terminal(session, order, intent, code, changed):
    if changed:
        order.revision += 1
    intent.order_id, intent.response_json = order.id, {"candidate_terminal": code}
    await session.commit()
    fail(code, "The original invoice requires reconciliation")


async def verify_candidate(session, actor, order_id, payload, raw_key):
    """Verify the stored candidate via Mono GETs and bind it once; never create."""
    from app.services.monobank_provider import MonobankError

    actor_id = actor.id
    try:
        actor, _ = await actor_order(session, actor, order_id)
        actor_snapshot = sales_access.snapshot_admin_actor(actor)
        await session.rollback()
        # Acquire the same reconciliation lock used by manager recovery and audited closure.
        await lock_invoice_reconciliation(session, order_id)
        order, request = await candidate_order(session, actor_snapshot, order_id)
        candidate = await session.get(MasterMonoCreateCandidate, request.id)
        if not candidate:
            fail("master_mono_candidate_required", "The original invoice response is unavailable")
        key = operation_key(raw_key, f"master-mono-verify-invoice:{actor_id}:{order_id}")
        request_hash = digest(payload.model_dump(mode="json"))
        intent = await claim_intent(session, key, request_hash)
        binding = order.__dict__.get("master_mono_binding")
        if intent.response_json and "candidate_terminal" in intent.response_json:
            fail(candidate_terminal(request) or intent.response_json["candidate_terminal"],
                "The original invoice requires reconciliation")
        if binding and binding.invoice_id == candidate.invoice_id and intent.response_json == {"verified_original_invoice": True}:
            result = view(session, order)
            await session.rollback()
            return result
        if binding or order.revision != payload.expected_revision:
            fail("revision_conflict", "Reload the same sale")
        await require_candidate_eligibility(session, order)
        provider = guard(session, request)
        if candidate_terminal(request) == "master_mono_candidate_conflict":
            fail("master_mono_candidate_conflict", "The original invoice requires manual reconciliation")
        invoice_id, request_id = candidate.invoice_id, request.id
        try:
            proof = await provider.inspect_invoice(invoice_id, preserve_inflight=True)
        except MonobankError as error:
            if error.code in {"monobank_proof_invalid", "monobank_profile_mismatch"}:
                fail("master_mono_candidate_unverified", "Mono did not return valid invoice proof")
            fail("master_mono_candidate_unavailable", "Could not verify the original invoice", status=503)

        order, request = await candidate_order(
            session, actor_snapshot, order_id, lock=True, check_test=False,
        )
        await require_candidate_eligibility(session, order)
        if request.id != request_id or order.revision != payload.expected_revision or order.__dict__.get("master_mono_binding"):
            fail("revision_conflict", "Reload the same sale")
        if not fresh_create_observation(proof):
            fail("master_mono_create_verification_stale", "Verify the original invoice again")
        if not candidate_matches(proof, request, candidate):
            record_candidate_conflict(session, request, proof, "identity_mismatch", candidate=candidate)
            await reject_candidate_terminal(session, order, intent, "master_mono_candidate_conflict", True)
        terminal, changed = observe_candidate_terminal(session, order, request, proof)
        if terminal:
            await reject_candidate_terminal(session, order, intent, terminal, changed)
        guard(session, request)
        status = proof["status"]
        deadline = datetime.fromisoformat(proof["created_at"]) + timedelta(seconds=candidate.validity_seconds)
        if status == "failure" or status == "created" and datetime.now(UTC) >= deadline:
            fail("master_mono_candidate_not_payable", "The original invoice requires manual reconciliation")
        await local_sales.OrderService().validate_owned_reservations(session, order, order.items)
        if not fresh_create_observation(proof):
            fail("master_mono_create_verification_stale", "Verify the original invoice again")
        proof.update(dispatch_request_id=request_id, validity_seconds=candidate.validity_seconds)
        if status == "created":
            page_url = await session.scalar(select(MasterMonoCreateCandidate.page_url)
                .where(MasterMonoCreateCandidate.request_id == request_id))
            proof.update(page_url=page_url, returned_page_verified=True, payment_url_source=MASTER_PAYMENT_URL_SOURCE)
        proof["proof_hash"] = digest({key: value for key, value in proof.items() if key != "proof_hash"})
        session.add(binding_for(request, proof))
        order.revision += 1
        intent.order_id, intent.response_json = order_id, {"verified_original_invoice": True}
        await session.flush()
        result = view(session, await local_sales.load(session, order_id))
        await session.commit()
        return result
    except DBAPIError as error:
        await session.rollback()
        if getattr(error.orig, "sqlstate", None) in {"23505", "P0001"}:
            fail("master_mono_candidate_conflict", "The original invoice requires manual reconciliation")
        fail("master_mono_candidate_unavailable", "Could not verify the original invoice", status=503)
    except Exception:
        await session.rollback()
        raise


async def start(session, actor, order_id, payload, raw_key):
    from app.services.monobank_provider import invoice_payload, MonobankError
    relationships = (*payment_relationships(order_id), Order.items)
    try:
        actor, order = await actor_order(session, actor, order_id, lock=True, relationships=relationships)
        actor_snapshot = sales_access.snapshot_admin_actor(actor)
        provider = guard(session, order.__dict__.get("master_mono_binding") or order.__dict__.get("master_mono_create_request"))
        if order.simulation:
            fail("legacy_simulation", "Historical simulated sales cannot be charged")
        key = operation_key(raw_key, f"master-mono-start:{actor.id}:{order_id}")
        request_hash = digest(payload.model_dump(mode="json"))
        await previous(session, key, request_hash)
        # Every key, browser retry and process restart returns this same durable owner.
        if order.__dict__.get("master_mono_create_request"):
            result = view(session, order)
            await project_candidate_action(session, order, result)
            return result
        guard(session, create=True)
        if order.revision != payload.expected_revision:
            fail("revision_conflict", "Reload the sale")
        if (order.__dict__.get("master_mono_binding") or order.payments or order.handovers or order.shipments
                or order.qr_payment_attempts or order.status not in {OrderStatus.pending, OrderStatus.confirmed}):
            fail("master_mono_checkout_owned", "Recover the existing sale checkout")
        from app.models.fiscal import FiscalDocument
        from app.services.fiscal_automation import owner
        if await owner(session, order.id) or await session.scalar(select(FiscalDocument.id).where(FiscalDocument.order_id == order.id)):
            fail("master_mono_issuer_conflict", "Another fiscal strategy already owns this sale")
        await local_sales.OrderService().validate_owned_reservations(session, order, order.items)
        basket, policy = basket_for(order)
        reference = str(uuid4())
        invoice_payload(reference, minor(order.total_amount), basket)
        intent = await claim_intent(session, key, request_hash)
        request = CreateRequest(order_id=order.id, operator_id=actor.id, reference=reference,
            amount_minor=minor(order.total_amount), profile_id=provider.profile["id"], profile_hash=digest(provider.profile),
            profile=provider.profile, authority="test" if provider.test_only else "provider",
            transport="mock_http" if provider.test_only else "https", basket=basket, basket_hash=digest(basket),
            policy=policy, created_at=datetime.now(UTC))
        session.add(request)
        order.revision += 1
        await session.flush()
        request_id, actor_id, dispatch_revision = request.id, actor.id, order.revision
        intent.order_id = order_id
        await session.commit()  # Dispatch claim is durable before the only POST; no business locks cross I/O.
        stage = "create_preflight"
        invoice_candidate = None
        returned_page_url = None
        url_rejection = None
        url_shape = None
        candidate_verified = False
        try:
            async def before_dispatch():
                nonlocal stage
                stage = "before_dispatch"
                _, current = await actor_order(session, actor_snapshot, order_id, lock=True, relationships=relationships)
                current_request = current.__dict__.get("master_mono_create_request")
                guard(session, current_request, create=True)
                if (not current_request or current_request.id != request_id
                        or current.__dict__.get("master_mono_binding") or current.payments or current.handovers
                        or current.status not in {OrderStatus.pending, OrderStatus.confirmed}):
                    fail("master_mono_checkout_owned", "Recover the same checkout")
                await local_sales.OrderService().validate_owned_reservations(session, current, current.items)
                await session.rollback()  # No locks span the following provider POST.
                stage = "pre_post_guard"
            try:
                proof = await provider.create_invoice(reference, request.amount_minor, basket, before_dispatch=before_dispatch)
            except MonobankError as error:
                if error.stage != "create_response_url" or not error.invoice_candidate:
                    raise
                # A 200 response contained an ID but no trusted payment URL. A
                # separate status GET can establish identity without a second POST.
                invoice_candidate = error.invoice_candidate
                returned_page_url = error.returned_page_url
                url_rejection = error.url_rejection
                url_shape = error.url_shape
                stage = "create_url_verification"
                proof = await provider.inspect_invoice(invoice_candidate)
            else:
                if proof.get("payment_url_source") == MASTER_PAYMENT_URL_SOURCE:
                    stage = "capture_create_response"
                    if not await capture_candidate(session, order_id, request_id, proof):
                        _, archived = await actor_order(session, actor_snapshot, order_id, relationships=relationships)
                        return view(session, archived)
                    stage = "create_url_verification"
                    return await verify_candidate(session, actor_snapshot, order_id,
                        MasterMonoCommand(expected_revision=dispatch_revision), raw_key)
            stage = "create_url_verification" if invoice_candidate is not None else "binding_proof"
            request = await session.get(CreateRequest, request_id)
            if not matching_identity(proof, request):
                raise MonobankError("monobank_proof_invalid")
            if invoice_candidate is not None:
                if proof.get("invoice_id") != invoice_candidate or not dated_recovery(proof, request):
                    raise MonobankError("monobank_proof_invalid", stage="create_url_verification")
                candidate_verified = True
                if returned_page_url is None:
                    raise MonobankError("monobank_invoice_create_unknown", stage="create_response_url", http_status=200)
                # Keep the legacy isolated test contract.
                proof = {**proof, "page_url": returned_page_url, "returned_page_verified": True}
                proof["proof_hash"] = digest({key: value for key, value in proof.items() if key != "proof_hash"})
            elif request.authority == "provider" or proof.get("page_url") != "https://pay.mbnk.biz/" + proof.get("invoice_id", ""):
                raise MonobankError("monobank_proof_invalid")
        except Exception as error:
            # Keep the one-shot fence. Log only internal categories, never the bank payload or URL.
            provider_error = error if isinstance(error, MonobankError) else None
            code = provider_error.code if provider_error else type(error).__name__
            if isinstance(error, HTTPException) and isinstance(error.detail, dict):
                code = error.detail.get("code", code)
            diagnostic = {
                "stage": (provider_error.stage or stage) if provider_error else stage,
                "code": code,
                "http_status": provider_error.http_status if provider_error else None,
                "provider_code": provider_error.provider_code if provider_error else None,
            }
            if url_rejection is not None:
                diagnostic["url_rejection"] = url_rejection
            if url_shape is not None:
                diagnostic["url_shape"] = url_shape
            logger.warning(
                "pos_mono_create_failed order_id=%s request_id=%s stage=%s code=%s http_status=%s provider_code=%s url_rejection=%s",
                order_id, request_id, diagnostic["stage"], diagnostic["code"],
                diagnostic["http_status"], diagnostic["provider_code"], url_rejection,
            )
            await session.rollback()
            _, order = await actor_order(session, actor_snapshot, order_id, lock=True, relationships=relationships)
            result = view(session, order)
            await project_candidate_action(session, order, result)
            intent = await claim_intent(session, key, request_hash)
            # Record diagnostics on the existing command row. The immutable dispatch
            # request and its one-shot semantics do not depend on this snapshot.
            if invoice_candidate is not None:
                diagnostic["invoice_candidate"] = invoice_candidate
                diagnostic["candidate_identity_verified"] = candidate_verified
            intent.response_json = {**command_snapshot(result), "dispatch_failure": diagnostic}
            await session.commit()
            return result
        _, order = await actor_order(session, actor_snapshot, order_id, lock=True, relationships=relationships)
        if not order.__dict__.get("master_mono_binding"):
            request = await session.get(CreateRequest, request_id)
            guard(session, request)
            session.add(binding_for(request, proof))
            order.revision += 1
            await session.flush()
        result = view(session, await local_sales.load(session, order_id, relationships=relationships))
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def recover(session, actor, order_id, payload, raw_key):
    """Managers may attach an existing exact bank invoice; this path never POSTs."""
    from app.services.monobank_provider import MonobankError

    try:
        actor, order = await actor_order(session, actor, order_id, lock=True, manager=True)
        actor_snapshot = sales_access.snapshot_admin_actor(actor)
        actor_id = actor.id
        if order.status == OrderStatus.cancelled:
            fail("master_mono_sale_closed", "This sale has been closed")
        request = order.__dict__.get("master_mono_create_request")
        if order.simulation or not request:
            fail("master_mono_request_required", "Recover a durable live invoice request")
        provider = guard(session, request)
        key = operation_key(raw_key, f"master-mono-recover:{actor.id}:{order_id}")
        request_hash = digest(payload.model_dump(mode="json"))
        await previous(session, key, request_hash)
        binding = order.__dict__.get("master_mono_binding")
        if await session.get(MasterMonoCreateCandidate, request.id):
            fail("master_mono_captured_candidate_owned", "Verify the original captured invoice with the sale owner")
        if binding:
            if binding.invoice_id != payload.invoice_id:
                fail("master_mono_identity_conflict", "The invoice is already bound")
            return view(session, order)
        if order.revision != payload.expected_revision:
            fail("revision_conflict", "Reload the sale")
        request_id = request.id
        await session.rollback()
        await lock_invoice_reconciliation(session, order_id)
        if await session.scalar(select(Order.status).where(Order.id == order_id)) == OrderStatus.cancelled:
            fail("master_mono_sale_closed", "This sale has been closed")
        if await session.get(MasterMonoCreateCandidate, request_id):
            fail("master_mono_captured_candidate_owned", "Verify the original captured invoice with the sale owner")
        try:
            proof = await provider.inspect_invoice(payload.invoice_id)
        except MonobankError as error:
            if error.code == "monobank_proof_invalid":
                fail("master_mono_recovery_mismatch", "The bank did not return valid invoice proof")
            if error.code == "monobank_not_found":
                fail("master_mono_recovery_invoice_not_found", "The bank did not find the supplied invoice", status=404)
            fail("master_mono_recovery_unavailable", "Could not verify the existing bank invoice", status=503)
        request = await session.get(CreateRequest, request_id)
        if not matching_identity(proof, request) or not dated_recovery(proof, request):
            fail("master_mono_recovery_mismatch", "The existing invoice must match reference, amount, merchant and creation time")
        if proof.get("status") == "created" and not proof.get("has_cancellations"):
            # Inspection does not supply a URL. Never let concurrent recovery
            # replace the in-flight create response with a synthesized payable link.
            fail("master_mono_recovery_url_required", "The bank status does not establish the payment page URL")
        _, order = await actor_order(session, actor_snapshot, order_id, lock=True, manager=True)
        guard(session, request)
        binding = order.__dict__.get("master_mono_binding")
        replay = await previous(session, key, request_hash)
        if replay and binding and binding.invoice_id == payload.invoice_id:
            return view(session, order)
        if binding or order.revision != payload.expected_revision:
            fail("revision_conflict", "Reload the sale after concurrent recovery")
        intent = await claim_intent(session, key, request_hash)
        session.add(binding_for(request, proof))
        order.revision += 1
        await session.flush()
        result = view(session, await local_sales.load(session, order_id))
        intent.order_id, intent.response_json = order_id, result.model_dump(mode="json")
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


def fresh_create_observation(proof):
    return datetime.fromisoformat(proof["observed_at"]) >= datetime.now(UTC) - timedelta(seconds=30)


def dated_recovery(proof, request):
    try:
        created, observed = datetime.fromisoformat(proof["created_at"]), datetime.fromisoformat(proof["observed_at"])
        bound = request.created_at.replace(tzinfo=UTC)
        return (created.tzinfo is not None and observed.tzinfo is not None
            and bound - timedelta(seconds=30) <= created <= bound + timedelta(minutes=15)
            and created <= observed <= datetime.now(UTC) + timedelta(seconds=30))
    except (KeyError, TypeError, ValueError):
        return False


async def archived_invoice(session, order, request):
    binding = order.master_mono_binding
    if binding:
        return binding.invoice_id, None
    candidate = await session.get(MasterMonoCreateCandidate, request.id)
    if candidate:
        return candidate.invoice_id, candidate.captured_at
    audit = await session.scalar(select(ShopOperationAudit).where(
        ShopOperationAudit.order_id == order.id, ShopOperationAudit.operator_id == request.operator_id,
        ShopOperationAudit.operation == "owner_cancel_pos_invoice",
        ShopOperationAudit.request_key == digest(["owner-archive-pos-invoice", request.id]),
    ))
    if audit and audit.facts.get("request_id") == request.id:
        return audit.facts.get("invoice_id"), audit.created_at
    return None, None


async def record_payment(session, order, binding, proof, now):
    if order.payments:
        fail("master_mono_payment_conflict", "Existing payment belongs to another checkout")
    payment = OrderPayment(order_id=order.id, operator_id=binding.operator_id, amount_minor=binding.amount_minor,
        source="master_mono_provider", method="card", evidence=binding.invoice_id, simulation=False, created_at=now)
    session.add(payment)
    await session.flush()
    evidence = Payment(order_id=order.id, binding_id=binding.id, payment_id=payment.id,
        proof=proof, proof_hash=digest(proof), created_at=now)
    session.add(evidence)
    return evidence


async def refresh_archived(session, actor, order_id):
    """Reconcile known POS invoices after owner archive using GET only."""
    from app.services.order_archive_payments import is_owner_archived

    actor, order = await actor_order(session, actor, order_id)
    actor_snapshot = sales_access.snapshot_admin_actor(actor)
    request = order.master_mono_create_request
    if not request or order.payments or not await is_owner_archived(session, order):
        return
    invoice, captured_at = await archived_invoice(session, order, request)
    if not invoice:
        return
    key = digest(["owner-cancel-late-pos-payment", request.id, invoice])
    if await session.scalar(select(ShopOperationAudit.id).where(ShopOperationAudit.request_key == key)):
        return
    provider = guard(session, request)
    actor_id, request_id = actor.id, request.id
    await session.rollback()
    proof = await provider.inspect_invoice(invoice)
    if proof["status"] != "success":
        return

    actor, order = await actor_order(session, actor_snapshot, order_id, lock=True)
    if order.payments or not await is_owner_archived(session, order):
        return
    request = order.master_mono_create_request
    if not request or request.id != request_id or await archived_invoice(session, order, request) != (invoice, captured_at):
        fail("master_mono_identity_conflict", "The original archived invoice changed")
    guard(session, request)
    if (not matching_identity(proof, request) or not dated_recovery(proof, request)
            or proof["invoice_id"] != invoice or proof["has_cancellations"]
            or proof["final_amount_minor"] != request.amount_minor
            or captured_at and datetime.fromisoformat(proof["created_at"]) > captured_at + timedelta(seconds=30)):
        fail("master_mono_proof_invalid", "Late payment proof does not match the original POS invoice")
    if await session.scalar(select(ShopOperationAudit.id).where(ShopOperationAudit.request_key == key)):
        return
    proof["accepted_at"] = proof["modified_at"]
    proof["proof_hash"] = digest({k: v for k, v in proof.items() if k != "proof_hash"})
    now = datetime.now(UTC)
    binding = order.master_mono_binding
    if binding and not candidate_terminal(request):
        if not direct.invoice_valid(proof, binding, invoice) or not dated_invoice(proof, binding):
            fail("master_mono_proof_invalid", "Late payment proof does not match the bound POS invoice")
        await record_payment(session, order, binding, proof, now)
    session.add(ShopOperationAudit(order_id=order_id, operator_id=actor_id, operation="owner_cancel_late_payment",
        request_key=key, facts={"request_id": request.id, "intent_id": None, "invoice_id": invoice, "proof": proof,
            "channel": "backoffice_pos"}, created_at=now))
    order.revision += 1
    await session.commit()
    logger.info("owner_cancel_late_payment_verified order_id=%d", order_id)


async def refresh(session, actor, order_id, payload, raw_key):
    relationships = payment_relationships(order_id)
    from app.services.monobank_provider import MonobankError
    try:
        actor, order = await actor_order(session, actor, order_id, relationships=relationships)
        actor_snapshot = sales_access.snapshot_admin_actor(actor)
        actor_id = actor.id
        binding = order.__dict__.get("master_mono_binding")
        if not binding:
            fail("master_mono_binding_required", "Create the invoice first")
        captured = uses_captured_invoice(binding)
        if captured:
            await session.rollback()
            await lock_invoice_reconciliation(session, order_id)
            actor, order = await actor_order(session, actor_snapshot, order_id, relationships=relationships)
            binding = order.master_mono_binding
        request = order.__dict__.get("master_mono_create_request")
        key = operation_key(raw_key, f"master-mono-refresh:{actor_id}:{order_id}")
        request_hash = digest(payload.model_dump(mode="json"))
        replay = await previous(session, key, request_hash)
        if replay:
            return view(session, order) if captured or replay.payment_url_source == MASTER_PAYMENT_URL_SOURCE else replay
        if captured and (candidate_terminal(request) == "master_mono_candidate_conflict"
                or order.status in {OrderStatus.cancelled, OrderStatus.completed}):
            return view(session, order)
        candidate = await session.get(MasterMonoCreateCandidate, request.id) if captured else None
        provider = guard(session, binding)
        if order.revision != payload.expected_revision:
            fail("revision_conflict", "Reload the same sale")
        invoice_id, reference, amount = binding.invoice_id, binding.reference, binding.amount_minor
        if not captured:
            await session.rollback()
        payment_proof = fiscal_proof = None
        try:
            if captured:
                payment_proof = await provider.inspect_invoice(invoice_id, preserve_inflight=True)
                checked = candidate_matches(payment_proof, request, candidate)
                safe_paid = (checked and not candidate_terminal(request) and not payment_proof["has_cancellations"]
                    and payment_proof["final_amount_minor"] == amount)
            else:
                payment_proof = await provider.get_invoice(invoice_id, reference=reference, amount_minor=amount)
                safe_paid = True
            status = payment_proof["status"]
            if status == "success" and safe_paid:
                fiscal_proof = await provider.get_fiscal_checks(invoice_id)
        except MonobankError as error:
            status = error.code
        actor, order = await actor_order(session, actor_snapshot, order_id, lock=True, check_test=not captured,
                                         relationships=relationships)
        binding = order.master_mono_binding
        replay = await previous(session, key, request_hash)
        if replay:
            return view(session, order) if captured or replay.payment_url_source == MASTER_PAYMENT_URL_SOURCE else replay
        if order.revision != payload.expected_revision or binding.invoice_id != invoice_id:
            fail("revision_conflict", "Reload the same sale after concurrent refresh")
        intent = await claim_intent(session, key, request_hash)
        now = datetime.now(UTC)
        if captured:
            request = order.master_mono_create_request
            terminal = candidate_terminal(request)
            changed = False
            if payment_proof and fresh_create_observation(payment_proof):
                if not candidate_matches(payment_proof, request, candidate):
                    record_candidate_conflict(session, request, payment_proof, "identity_mismatch", candidate=candidate)
                    terminal, changed = "master_mono_candidate_conflict", True
                else:
                    terminal, changed = observe_candidate_terminal(session, order, request, payment_proof)
                    if not terminal:
                        payment_proof["accepted_at"] = payment_proof["modified_at"] if status == "success" else None
                        payment_proof["proof_hash"] = digest({k: v for k, v in payment_proof.items() if k != "proof_hash"})
            else:
                payment_proof = None
                status = "monobank_unavailable"
            if terminal:
                if changed:
                    order.revision += 1
                await session.flush()
                result = view(session, await local_sales.load(session, order_id, relationships=relationships))
                intent.order_id, intent.response_json = order_id, command_snapshot(result)
                await session.commit()
                return result
        guard(session, binding)
        if direct.invoice_valid(payment_proof, binding, invoice_id) and dated_invoice(payment_proof, binding):
            evidence = order.__dict__.get("master_mono_payment")
            if not evidence:
                evidence = await record_payment(session, order, binding, payment_proof, now)
                order.payment_method = "card"
                await session.flush()
                order = await local_sales.load(session, order_id, relationships=relationships)
            if not canonical_payment(order):
                fail("master_mono_payment_conflict", "The original payment proof is invalid")
            if fiscal_proof:
                status, check = direct.check_proof(fiscal_proof, binding, invoice_id)
                receipt = order.__dict__.get("master_mono_receipt")
                if status == "accepted" and receipt and receipt.receipt_id != check["id"]:
                    status = "mono_checkbox_receipt_conflict"
                elif status == "accepted" and not receipt:
                    receipt = Receipt(order_id=order.id, binding_id=binding.id, payment_id=evidence.payment_id,
                        receipt_id=check["id"], proof=fiscal_proof, proof_hash=digest(fiscal_proof), created_at=now)
                    session.add(receipt)
                    await session.flush()
                if (status == "accepted" and receipt and check.get("file") and not pdf_bytes(receipt)
                        and not receipt.__dict__.get("artifact")):
                    session.add(Artifact(order_id=order.id, receipt_id=receipt.id, proof=fiscal_proof,
                        proof_hash=digest(fiscal_proof), created_at=now))
            elif status == "success":
                status = "mono_checkbox_receipt_pending"
        elif payment_proof and status == "success":
            status = "master_mono_proof_invalid"
        observed_fiscal = deepcopy(fiscal_proof)
        if observed_fiscal:
            for check in observed_fiscal["checks"]:
                if check.get("file"):
                    check["file_sha256"] = sha256(check.pop("file").encode()).hexdigest()
            observed_fiscal["proof_hash"] = digest({k:v for k,v in observed_fiscal.items() if k != "proof_hash"})
        proof = {"payment":payment_proof, "fiscal":observed_fiscal}
        session.add(Observation(order_id=order.id, status=status, proof=proof, proof_hash=digest(proof), created_at=now))
        order.revision += 1
        await session.flush()
        order = await local_sales.load(session, order_id, relationships=relationships)
        result = view(session, order)
        intent.order_id, intent.response_json = order_id, command_snapshot(result)
        guard(session, binding)
        await session.commit()
        return result
    except IntegrityError:
        await session.rollback()
        fail("master_mono_identity_conflict", "Invoice or receipt already belongs to another checkout")
    except Exception:
        await session.rollback()
        raise


async def validate_handover(session, actor, order):
    actor, order = await actor_order(session, actor, order.id)
    from app.models.master_mono_refund import MasterMonoRefund
    if await session.get(MasterMonoRefund, order.id):
        fail("master_mono_refund_in_progress", "A refund owns this order")
    guard(session, order.master_mono_binding)
    observations = order.__dict__.get("master_mono_observations", [])
    if (order.created_by_user_id != actor.id or candidate_terminal(order.master_mono_create_request)
            or not accepted_receipt(order) or not observations
            or (datetime.now(UTC) - observations[-1].created_at.replace(tzinfo=UTC)).total_seconds() > 30):
        fail("master_mono_receipt_required", "The exact payment and latest accepted external receipt are required")


async def download_pdf(session, actor, order_id):
    _, order = await actor_order(session, actor, order_id)
    guard(session, order.__dict__.get("master_mono_binding"))
    receipt = accepted_receipt(order)
    content = pdf_bytes(receipt)
    if not content:
        fail("master_mono_pdf_unavailable", "No accepted external receipt PDF is available", 404)
    return receipt.receipt_id, content

