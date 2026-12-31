"""POS orchestration over the existing Mono and order ledgers."""
from datetime import UTC,date,datetime,time,timedelta
from uuid import UUID,uuid4
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text,Text,case,exists,func,or_,select
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import IntegrityError
from app.core.config import settings
from app.models.admin_user import AdminUser
from app.models.booking import Master
from app.models.brand import Brand
from app.models.order import Order,OrderItem,OrderStatus,OrderPayment,OrderHandover
from app.models.fiscal import FiscalDocument
from app.models.inventory import InventoryMovement, MovementType
from app.models.master_mono import MasterMonoCreateRequest, MasterMonoExpiredClosure
from app.models.master_mono_refund import MasterMonoRefund
from app.models.pos import POSCheckoutIntent
from app.models.product import Product
from app.schemas.order import POSOrderCreate,OrderHandoverCreate
from app.schemas.master_mono import MasterMonoCommand
from app.schemas.pos import (
    CART_MAX_ITEMS, CART_MAX_QUANTITY, CartCheckout, CartPromotion, CartQuote, CartQuoteItem, MySalesScope, MySalesSort,
)
from app.services.monobank_provider import MonobankError, invoice_payload, valid_invoice_text
from app.services import fiscal_automation,local_sales,master_mono,master_mono_close,sales_access
from app.services.order_documents import operation_key,claim_intent,digest,minor
from app.services.inventory import equivalent_upc_barcode
from app.services.catalog_assembly import product_image_urls
from app.services.order import snapshot_image_url
from app.services.shop_promotion import shop_promotion_service
from app.utils.shop_price_recommendation import MAX_PRICE


def fail(code,status=409,**fields):raise HTTPException(status,detail={'code':code,**fields})

def identifier(value):
    try:
        result=UUID(str(value))
        if result.version!=4:raise ValueError
        return str(result)
    except (ValueError,TypeError,AttributeError):fail('invalid_identifier',422)

async def seller(session,actor):
    current=await sales_access.current_admin_actor(session,actor)
    if not (current.is_superuser or current.can_record_sales and current.can_accept_qr_payments):fail('sale_permission_denied',403)
    return current

async def manager(session,actor):
    current=await sales_access.current_admin_actor(session,actor)
    if not current.is_superuser:fail('sale_permission_denied',403)
    return current

async def capabilities(session,actor):
    actor=await seller(session,actor)
    cash = local_sales.permitted(actor, inventory=not await sales_access.restricted_master(session, actor))
    enabled=local_sales.live_available(session)
    return dict(mode='mono_checkbox',currency='UAH',max_quantity=1,can_search=True,can_start=enabled,can_start_cash=cash,
        cart_limits={'max_items': CART_MAX_ITEMS, 'max_quantity': CART_MAX_QUANTITY},
        can_view_admin_sales=actor.is_superuser,automatic_reconciliation_enabled=settings.mono_checkbox_auto_enabled,
        poll_after_ms=max(10000,settings.mono_checkbox_poll_seconds*1000),blocking_reasons=[] if enabled else ['master_mono_disabled'])


def product_options():return (selectinload(Product.brand),selectinload(Product.images),selectinload(Product.image_variants))

async def offers(session, rows, actor):
    from app.services.catalog_visibility import CatalogVisibility
    if not rows:return []
    visibility=await CatalogVisibility.load(session)
    master = await sales_access.restricted_master(session, actor)
    prices = await shop_promotion_service.price_products(
        session, rows, category_parents=visibility.category_parents(), barbershop_pricing=master or "supplier",
    )
    result=[]
    for p in rows:
        amount=minor(prices[p.id].price)
        reasons=[]
        if not p.is_active:reasons.append('product_unavailable')
        if p.available_quantity<1:reasons.append('out_of_stock')
        if amount<=0:reasons.append('unsupported_zero_total_pos')
        if (master or p.supplier_purchase_unit_cost is not None) and prices[p.id].base_price > MAX_PRICE:
            reasons.append('cart_amount_unsupported')
        images = product_image_urls(p)
        result.append(dict(id=p.id,name=p.name,brand_name=p.brand.name if p.brand else None,sku=p.sku,barcode=p.barcode,
            image_url=next(iter(images), None), display_image_urls=images,
            variant_label=p.package_size or (f"{p.volume_ml} мл" if p.volume_ml else None),amount_minor=amount,currency='UAH',
            barbershop_price=str(p.barbershop_price) if master or actor.is_superuser else None,
            effective_shop_price=str(p.effective_shop_price) if actor.is_superuser else None,
            available_quantity=p.available_quantity,can_sell=not reasons,blocking_reasons=reasons))
    return result

async def product_offer(session, product_id, actor, *, lock=False):
    stmt=select(Product).where(Product.id==product_id).options(*product_options()).execution_options(populate_existing=True)
    if lock:stmt=stmt.with_for_update()
    row=await session.scalar(stmt)
    if not row or not row.is_active:fail('product_unavailable',404)
    return (await offers(session, [row], actor))[0]

async def cart_products(session, items, *, barbershop_pricing, lock=False):
    product_ids = [item.product_id for item in items]
    stmt = (
        select(Product)
        .where(Product.id.in_(product_ids))
        .order_by(Product.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    products = {product.id: product for product in (await session.scalars(stmt)).all()}
    subtotal = 0
    for item in items:
        product = products.get(item.product_id)
        if not product or not product.is_active:
            fail("product_unavailable", 404)
        if product.available_quantity < item.quantity:
            fail("out_of_stock")
        if not valid_invoice_text(product.name, 128):
            fail("master_mono_basket_invalid")
        base_price = product.effective_pos_price(barbershop_pricing=barbershop_pricing)
        subtotal += minor(base_price) * item.quantity
    # Order and line amounts are stored in NUMERIC(10,2).
    if subtotal > 9_999_999_999:
        fail("cart_amount_unsupported")
    return products


def price_cart(
    lines: list[CartQuoteItem], promo_code: str | None, promotion_id: int | None,
    *, options: list[dict] | None = None,
) -> CartQuote:
    lines = sorted(lines, key=lambda line: line.product_id)
    if promo_code and not any(line.promotion_code == promo_code for line in lines):
        fail("promo_not_applicable")
    if any(line.unit_minor <= 0 for line in lines):
        fail("unsupported_zero_total_pos", available_promotions=options or [])
    for line in lines:
        if line.promotion_id is not None:
            if line.promotion_code:
                line.discount_source = "promo_code"
            elif line.promotion_id == promotion_id:
                line.discount_source = "selected_promotion"
            else:
                line.discount_source = "automatic"
    subtotal = sum(line.subtotal_minor for line in lines)
    amount = sum(line.amount_minor for line in lines)
    return CartQuote(
        items=lines, subtotal_minor=subtotal, discount_minor=subtotal - amount,
        amount_minor=amount, applied_promo_code=promo_code, promotion_id=promotion_id,
        available_promotions=[CartPromotion.model_validate(option) for option in options or []],
        quote_revision=digest([promotion_id, [line.model_dump(mode="json") for line in lines]]),
    )


async def quote_cart(session, actor, payload):
    actor = await seller(session, actor)
    master = await sales_access.restricted_master(session, actor)
    products = await cart_products(session, payload.items, barbershop_pricing=master)
    try:
        prices = await shop_promotion_service.price_products(
            session, list(products.values()), promo_code=payload.promo_code,
            validate_code_usage=bool(payload.promo_code), pos_promotion_id=payload.promotion_id, barbershop_pricing=master or "supplier",
        )
    except HTTPException as error:
        if payload.promo_code and error.status_code == 400:
            fail("promo_not_applicable")
        raise
    lines = [
        CartQuoteItem(
            product_id=item.product_id, quantity=item.quantity,
            base_unit_minor=minor(prices[item.product_id].base_price),
            unit_minor=minor(prices[item.product_id].price),
            promotion_id=prices[item.product_id].promotion_id,
            promotion_name=prices[item.product_id].promotion_name,
            promotion_code=prices[item.product_id].promotion_code,
        )
        for item in payload.items
    ]
    options = await shop_promotion_service.pos_promotion_options(session, list(products.values()), barbershop_pricing=master or "supplier")
    return price_cart(lines, payload.promo_code, payload.promotion_id, options=options)


async def prepare_cart(session, actor, payload, prepare_key):
    master = await sales_access.restricted_master(session, actor)
    products = await cart_products(session, payload.items, barbershop_pricing=master, lock=True)
    try:
        prepared = await local_sales.prepare(
            session, actor,
            POSOrderCreate(items=[item.model_dump() for item in payload.items], promo_code=payload.promo_code),
            prepare_key, commit=False, cash=payload.cash_received_and_handed_over_minor is not None, intent_scope="pos-quick-prepare", pos_promotion_id=payload.promotion_id,
        )
    except HTTPException as error:
        if payload.promo_code and error.status_code == 400:
            fail("promo_not_applicable")
        raise
    order = await local_sales.load(session, prepared.id, relationships=(Order.items,))
    actual = price_cart([
        CartQuoteItem(
            product_id=item.product_id, quantity=item.quantity,
            base_unit_minor=minor(item.base_price), unit_minor=minor(item.price),
            promotion_id=item.shop_promotion_id, promotion_name=item.promotion_name,
            promotion_code=item.promotion_code,
        )
        for item in order.items
    ], payload.promo_code, payload.promotion_id)
    if actual.quote_revision != payload.quote_revision:
        options = await shop_promotion_service.pos_promotion_options(session, list(products.values()), barbershop_pricing=master or "supplier")
        actual.available_promotions = [CartPromotion.model_validate(option) for option in options]
        fail("price_changed", current_quote=actual.model_dump(mode="json"))
    if payload.cash_received_and_handed_over_minor is not None:
        if payload.cash_received_and_handed_over_minor != minor(order.total_amount):
            fail("cash_amount_mismatch")
        now = datetime.now(UTC)
        await local_sales.OrderService().update_status(session, order.id, OrderStatus.completed,
            admin_user_id=actor.id, profile_handover=True, commit=False)
        session.add(OrderPayment(order_id=order.id, amount_minor=minor(order.total_amount), method="cash",
            source="pos_cash", evidence="Cash received in full", operator_id=actor.id, simulation=False, created_at=now))
        session.add(OrderHandover(order_id=order.id, operator_id=actor.id, evidence="Goods handed over for cash",
            simulation=False, created_at=now))
        await session.flush()
        return order
    # Reject unsupported fiscal lines before persisting an order and reservation.
    basket, _policy = master_mono.basket_for(order)
    try:
        invoice_payload(str(payload.intent_id), minor(order.total_amount), basket)
    except MonobankError:
        fail("master_mono_basket_invalid")
    return order


async def products(session,actor,*,q='',page=1,page_size=20):
    actor = await seller(session,actor)
    stmt=select(Product).outerjoin(Brand).where(Product.is_active.is_(True))
    term=q.strip()
    ranking = []
    if term:
        fields = (Product.name, Product.name_en, Product.sku, Product.barcode, Brand.name)
        matches = [field.icontains(term, autoescape=True) for field in fields]
        priorities = [(Product.barcode == term, 0)]
        alternate = equivalent_upc_barcode(term)
        if alternate:
            matches.append(Product.barcode == alternate)
            priorities.append((Product.barcode == alternate, 1))
        priorities.append((or_(*(func.lower(field) == func.lower(term) for field in
                                (Product.sku, Product.name, Product.name_en))), 2))
        ranking.append(case(*priorities, else_=3))
        stmt = stmt.where(or_(*matches))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = (await session.scalars(stmt.options(*product_options())
            .order_by(*ranking, Product.name, Product.id).limit(page_size).offset((page-1)*page_size))).all()
    return dict(items=await offers(session, rows, actor),total=total,page=page,page_size=page_size)

async def employee(session,user_id):
    actor=await session.get(AdminUser,user_id)
    linked=await session.scalar(select(Master).where(Master.admin_user_id==user_id)) if actor and not actor.is_superuser else None
    return dict(user_id=user_id,master_id=linked.id if linked else None,
        display_name=linked.full_name if linked else f'Адміністратор #{user_id}' if actor and actor.is_superuser else f'Працівник #{user_id}')

async def capture_items(session,order):
    rows=(await session.scalars(select(Product).where(Product.id.in_([i.product_id for i in order.items])).options(*product_options()))).all()
    mapping={p.id:p for p in rows}
    return [dict(order_item_id=i.id,product_id=i.product_id,name=i.product_name or mapping[i.product_id].name,
        sku=i.product_sku,barcode=mapping[i.product_id].barcode,image_url=i.product_image_url or snapshot_image_url(mapping[i.product_id]),variant_label=i.product_variant or mapping[i.product_id].package_size or (f"{mapping[i.product_id].volume_ml} мл" if mapping[i.product_id].volume_ml else None)) for i in order.items]

async def root_for(session,actor_id,value,*,intent=False):
    val=identifier(value)
    row=await session.scalar(select(POSCheckoutIntent).where(POSCheckoutIntent.actor_id==actor_id,
        POSCheckoutIntent.intent_id==val if intent else POSCheckoutIntent.id==val))
    if not row:fail('checkout_not_found',404)
    return row

def checkout_status(order, mono, refund, *, expired_closed=False, quarantined=False):
    binding = order.__dict__.get("master_mono_binding")
    request = order.__dict__.get("master_mono_create_request")
    observations=order.__dict__.get('master_mono_observations',[])
    paid=master_mono.canonical_payment(order)
    receipt=master_mono.accepted_receipt(order)
    proof=observations[-1].proof.get('payment') if observations else None
    bank_status=None
    if binding and proof and master_mono.matching_identity(proof,binding) and proof.get('invoice_id')==binding.invoice_id:
        bank_status=proof.get('status')
    refunded = bool(refund and refund.bank_proof)
    refund_closed = bool(refunded and refund.receipt_id and order.status == OrderStatus.cancelled)
    if refund:
        mono.can_handover = False
        mono.blocking_reasons.append("master_mono_refund_closed" if refund_closed else "master_mono_refund_in_progress")
    if quarantined:
        payment_status = 'unknown'
        mono.blocking_reasons.append('master_mono_closed_conflict')
    elif expired_closed or mono.status == 'expired':payment_status='expired'
    elif 'master_mono_candidate_conflict' in mono.blocking_reasons:payment_status='unknown'
    elif refunded:payment_status='reversed'
    elif refund:payment_status='unknown'
    elif paid:payment_status='reversed' if bank_status=='reversed' else 'paid'
    elif bank_status in {'created','processing','hold','failure','expired','reversed'}:
        payment_status={'created':'pending','hold':'processing','failure':'failed'}.get(bank_status,bank_status)
    else:payment_status='pending' if binding and not observations and mono.payment_url else 'unknown' if request else 'not_started'
    receipt_status='requires_review' if quarantined or 'master_mono_candidate_conflict' in mono.blocking_reasons else 'accepted' if receipt else 'failed' if 'receipt_failed' in mono.status else 'requires_review' if 'conflict' in mono.status or 'proof_invalid' in mono.status else 'pending' if paid else 'not_requested'
    done=bool(order.status==OrderStatus.completed and len(order.handovers)==1 and not order.handovers[0].simulation and paid)
    uncertain=payment_status in {'unknown','failed','expired','reversed'} or receipt_status in {'failed','requires_review'}
    if done and refund:workflow='completed'
    elif uncertain:workflow='requires_review'
    elif done:workflow='completed'
    elif mono.can_handover:workflow='ready_to_handover'
    elif paid:workflow='paid_receipt_pending'
    elif payment_status=='processing':workflow='payment_processing'
    elif binding:workflow='awaiting_payment'
    else:workflow='prepared'
    return workflow, payment_status, receipt_status


async def project(session,order,root=None,*,history=False,actor=None,display=None):
    metadata=root.product_snapshot if root else await capture_items(session,order)
    snapshots={i['order_item_id']:i for i in metadata}
    items=[]
    for item in order.items:
        snap=snapshots[item.id]
        items.append({**{k:v for k,v in snap.items() if k!='order_item_id'},'quantity':item.quantity,
            'unit_minor':minor(item.price),'total_minor':minor(item.total_price if item.total_price is not None else item.price*item.quantity)})
    base = dict(checkout_id=root.id if root else None,intent_id=root.intent_id if root else None,
        order_id=order.id,order_status=order.status.value,revision=order.revision,created_at=order.created_at,
        employee=root.employee_snapshot if root else display or await employee(session,order.created_by_user_id),items=items,
        amount_minor=minor(order.total_amount),subtotal_minor=minor(order.subtotal_amount),
        discount_minor=minor(order.discount_amount),currency='UAH')
    if order.cash_completed:
        hand = order.handovers[0]
        return jsonable_encoder(dict(**base, status="completed",
            payment=dict(provider="cash", status="paid", invoice_id=None,
                         confirmed_at=order.payments[0].created_at, qr_payload=None),
            receipt=dict(issuer=None, status="not_requested", recorded_at=None, pdf_url=None),
            handover=dict(status="handed_over", actor_user_id=hand.operator_id, handed_over_at=hand.created_at),
            actions=dict(can_resume=False, can_refresh=False, can_handover=False,
                         can_recover_invoice=False, can_start_new=not history),
            invoice_recovery=None, poll_after_ms=0, blocking_reasons=[]))
    mono=master_mono.view(session,order)
    binding=order.__dict__.get('master_mono_binding');request=order.__dict__.get('master_mono_create_request')
    refund = await session.get(MasterMonoRefund, order.id) if binding else None
    refund_closed = bool(refund and refund.bank_proof and refund.receipt_id and order.status == OrderStatus.cancelled)
    paid = master_mono.canonical_payment(order)
    receipt = master_mono.accepted_receipt(order)
    expired_closed = False
    quarantined = False
    if order.status == OrderStatus.cancelled and request:
        expired_closed = await session.get(MasterMonoExpiredClosure, order.id) is not None
        quarantined = expired_closed and await master_mono.has_closed_conflict(session, order.id)
    workflow, payment_status, receipt_status = checkout_status(
        order, mono, refund, expired_closed=expired_closed, quarantined=quarantined,
    )
    captured = False
    if actor:
        captured = await master_mono.project_candidate_action(
            session, order, mono, owner=not history and actor.id == order.created_by_user_id,
        )
    recovery = None
    if request and not captured and not binding and not order.simulation and actor and order.status in {OrderStatus.pending, OrderStatus.confirmed}:
        may_recover = actor.is_superuser or (
            actor.can_manage_fiscal_settings and not await sales_access.restricted_master(session, actor)
        )
        if may_recover:
            recovery = dict(reference=request.reference, requested_at=request.created_at, can_attach=mono.enabled)
    actions=dict(can_verify_invoice=mono.can_verify_invoice,can_resume=bool(not history and mono.enabled and not request and not binding and workflow=='prepared'),
        can_refresh=bool(not history and mono.enabled and binding and order.status not in {OrderStatus.completed,OrderStatus.cancelled} and not refund),
        can_handover=bool(not history and mono.can_handover),
        can_recover_invoice=bool(not history and recovery and recovery['can_attach']),
        can_start_new=bool(not history and not quarantined and (workflow=='completed' or expired_closed or refund_closed)))
    actions["can_close"] = bool(not history and actor and can_check_close(order))
    if history:actions={key:False for key in actions}
    qr=mono.payment_url if not paid and payment_status=='pending' and mono.enabled else None
    hand=order.handovers[0] if order.handovers else None
    if history:
        base["refunded"] = bool(refund and refund.bank_proof)
    return jsonable_encoder(dict(**base,status=workflow,
        payment=dict(provider='monobank',status=payment_status,invoice_id=binding.invoice_id if binding else None,
            confirmed_at=order.master_mono_payment.created_at if paid else None,qr_payload=None if history else qr,
            payment_url_source=mono.payment_url_source if qr and not history else None,
            payment_url_expires_at=mono.payment_url_expires_at if qr and not history else None),
        receipt=dict(issuer='checkbox',status=receipt_status,recorded_at=receipt.created_at if receipt else None,
            pdf_url=mono.receipt_pdf_path if not history else None),
        handover=dict(status='handed_over' if hand else 'ready' if actions['can_handover'] else 'not_ready',
            actor_user_id=hand.operator_id if hand else None,handed_over_at=hand.created_at if hand else None),
        actions=actions,invoice_recovery=recovery,poll_after_ms=max(10000,settings.mono_checkbox_poll_seconds*1000),blocking_reasons=mono.blocking_reasons))

async def state(session,actor,checkout_id):
    actor=await seller(session,actor);root=await root_for(session,actor.id,checkout_id)
    relationships = (*master_mono.payment_relationships(root.order_id), Order.items)
    _, order = await master_mono.actor_order(session, actor, root.order_id, relationships=relationships)
    return await project(session,order,root,actor=actor)

async def by_intent(session,actor,intent_id):
    actor=await seller(session,actor);root=await root_for(session,actor.id,intent_id,intent=True)
    return await state(session,actor,root.id)

ACTIVE_PRIORITY = {"ready_to_handover": 0, "requires_review": 1, "paid_receipt_pending": 3}


async def active(session, actor, *, page=1, page_size=20, sort="newest", product_ids=()):
    actor = await seller(session, actor)
    stmt = select(POSCheckoutIntent.id).join(Order, Order.id == POSCheckoutIntent.order_id).where(
        POSCheckoutIntent.actor_id == actor.id,
        Order.created_by_user_id == actor.id,
        Order.channel == "backoffice_pos",
        Order.status.notin_([OrderStatus.completed, OrderStatus.cancelled]),
    )
    if product_ids:
        stmt = stmt.where(Order.items.any(OrderItem.product_id.in_(product_ids)))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    offset = (page - 1) * page_size
    ordered = stmt.order_by(POSCheckoutIntent.created_at.desc(), POSCheckoutIntent.id)
    if offset >= total:
        ids = []
    elif sort == "priority" and total > 1:
        candidates = ordered.add_columns(Order, MasterMonoRefund).outerjoin(
            MasterMonoRefund, MasterMonoRefund.order_id == Order.id,
        ).options(selectinload(Order.items))
        ranked = []
        for checkout_id, order, refund in await session.execute(candidates):
            workflow, _, _ = checkout_status(order, master_mono.view(session, order), refund)
            ranked.append((ACTIVE_PRIORITY.get(workflow, 2), checkout_id))
        ranked.sort(key=lambda row: row[0])
        ids = [checkout_id for _, checkout_id in ranked[offset:offset + page_size]]
    else:
        ids = (await session.scalars(ordered.limit(page_size).offset(offset))).all()
    return dict(items=[await state(session, actor, key) for key in ids], total=total, page=page, page_size=page_size)


async def ensure_started(session,actor,checkout_id,key):
    root=await root_for(session,actor.id,checkout_id)
    order = await local_sales.load(session, root.order_id, relationships=(Order.master_mono_create_request,))
    if order.status != OrderStatus.cancelled and not order.__dict__.get('master_mono_create_request'):
        await master_mono.start(session,actor,order.id,MasterMonoCommand(expected_revision=order.revision),key)
    return await state(session,actor,checkout_id)

async def create(session,actor,payload,key):
    actor_id=actor.id
    created=False
    try:
        actor=await seller(session,actor)
        actor_snapshot=sales_access.snapshot_admin_actor(actor)
        scope=operation_key(key,f'pos-quick-create:{actor_id}')
        cash = isinstance(payload, CartCheckout) and payload.cash_received_and_handed_over_minor is not None
        body_hash=digest(payload.model_dump(mode='json', exclude=set() if cash else {'cash_received_and_handed_over_minor'}))
        alias=await claim_intent(session,scope,body_hash)
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f'pos:{actor_id}:{payload.intent_id}',0))))
        root=await session.scalar(select(POSCheckoutIntent).where(POSCheckoutIntent.actor_id==actor_id,POSCheckoutIntent.intent_id==str(payload.intent_id)))
        if root:
            if root.payload_hash!=body_hash:fail('idempotency_conflict')
        else:
            if not cash and not local_sales.live_available(session):fail('master_mono_disabled')
            prepare_key = digest(['quick-pos-order', str(payload.intent_id)])
            if isinstance(payload, CartCheckout):
                order = await prepare_cart(session, actor, payload, prepare_key)
            else:
                offer=await product_offer(session, payload.product_id, actor, lock=True)
                if not offer['can_sell']:fail(offer['blocking_reasons'][0])
                prepared=await local_sales.prepare(session,actor,POSOrderCreate(items=[{'product_id':payload.product_id,'quantity':1}],simulation=False),
                    prepare_key,commit=False,expected_amount_minor=payload.expected_amount_minor,
                    intent_scope="pos-quick-prepare")
                order=await local_sales.load(session, prepared.id, relationships=(Order.items,))
            created=True
            root=POSCheckoutIntent(id=str(uuid4()),actor_id=actor_id,intent_id=str(payload.intent_id),order_id=order.id,
                payload_hash=body_hash,kind='quick',employee_snapshot=await employee(session,actor_id),
                product_snapshot=await capture_items(session,order),created_at=datetime.now(UTC))
            session.add(root);await session.flush()
            if cash:
                from app.services.master_rewards import accrue_pos_handover
                await accrue_pos_handover(session, await local_sales.load(session, order.id))
        if alias.order_id is not None and alias.order_id!=root.order_id:fail('idempotency_conflict')
        alias.order_id=root.order_id;alias.response_json={'pos_checkout_id':root.id}
        checkout_id=root.id
        await session.commit()
    except HTTPException as error:
        await session.rollback()
        if not isinstance(payload, CartCheckout) and isinstance(error.detail,dict) and error.detail.get('code')=='price_changed':
            actor = await seller(session, actor_snapshot)
            fail('price_changed', current_offer=await product_offer(session, payload.product_id, actor))
        if isinstance(error.detail,str) and error.detail.startswith('Insufficient stock'):fail('out_of_stock')
        raise
    except IntegrityError:
        await session.rollback();fail('idempotency_conflict')
    except Exception:
        await session.rollback();raise
    result = await state(session, actor_snapshot, checkout_id) if cash else await ensure_started(session,actor_snapshot,checkout_id,key)
    result["_created"]=created
    return result

async def resume(session,actor,checkout_id,payload,key):
    actor=await seller(session,actor);actor=sales_access.snapshot_admin_actor(actor);actor_id=actor.id;root=await root_for(session,actor_id,checkout_id)
    order_id=root.order_id
    await master_mono.start(session,actor,order_id,MasterMonoCommand(expected_revision=payload.expected_revision),key)
    return await state(session,actor,checkout_id)

async def verify_invoice(session, actor, checkout_id, payload, key):
    actor = await seller(session, actor)
    actor = sales_access.snapshot_admin_actor(actor)
    actor_id = actor.id
    root = await root_for(session, actor_id, checkout_id)
    await master_mono.verify_candidate(
        session, actor, root.order_id,
        MasterMonoCommand(expected_revision=payload.expected_revision), key,
    )
    return await state(session, actor, checkout_id)


async def refresh(session,actor,checkout_id,payload,key):
    actor=await seller(session,actor);actor=sales_access.snapshot_admin_actor(actor);actor_id=actor.id;root=await root_for(session,actor_id,checkout_id)
    await master_mono.refresh(session,actor,root.order_id,MasterMonoCommand(expected_revision=payload.expected_revision),key)
    return await state(session,actor,checkout_id)

def can_check_close(order):
    request = order.__dict__.get("master_mono_create_request")
    binding = order.__dict__.get("master_mono_binding")
    return bool(order.status in {OrderStatus.pending, OrderStatus.confirmed}
        and not order.simulation and not (order.payments or order.handovers or order.shipments or order.qr_payment_attempts)
        and not order.__dict__.get("master_mono_payment") and not order.__dict__.get("master_mono_receipt")
        and (not request or binding)
        and (not request or master_mono.candidate_terminal(request) != "master_mono_candidate_conflict"))


async def close_checkout(session, actor, checkout_id, payload, raw_key):
    """Release stock only for an undispatched checkout or a proven unpaid expiry."""
    actor_id = actor.id
    try:
        actor = await seller(session, actor)
        root = await root_for(session, actor_id, checkout_id)
        order_id = root.order_id
        actor_snapshot = sales_access.snapshot_admin_actor(actor)
        await session.rollback()
        await master_mono.lock_invoice_reconciliation(session, order_id)
        actor, order = await master_mono.actor_order(session, actor_snapshot, order_id, lock=True)
        key = operation_key(raw_key, f"pos-close:{actor_id}:{order_id}")
        intent = await claim_intent(session, key, digest(payload.model_dump(mode="json")))
        if intent.response_json is not None:
            return intent.response_json
        if order.revision != payload.expected_revision:
            fail("revision_conflict")
        if (not can_check_close(order) or await fiscal_automation.owner(session, order_id)
                or await session.scalar(select(FiscalDocument.id).where(FiscalDocument.order_id == order_id).limit(1))):
            fail("pos_close_ineligible")
        binding = order.__dict__.get("master_mono_binding")
        if binding:
            provider = master_mono.guard(session, binding)
            request = order.master_mono_create_request
            try:
                fiscal_requested_at = datetime.now(UTC)
                fiscal = await provider.get_fiscal_checks(binding.invoice_id)
                proof = await provider.inspect_invoice(binding.invoice_id, preserve_inflight=True)
            except MonobankError:
                fail("master_mono_close_verification_unavailable", 503)
            master_mono_close._check_evidence(request, binding.invoice_id, proof, fiscal)
            session.add(MasterMonoExpiredClosure(order_id=order_id, request_id=request.id, actor_id=actor_id,
                operation_key=key, expected_revision=payload.expected_revision, bank_evidence_id=proof["proof_hash"],
                proof=proof, fiscal_proof=fiscal, fiscal_requested_at=fiscal_requested_at, created_at=datetime.now(UTC)))
            await session.flush()
        closed = await local_sales.OrderService().update_status(
            session, order_id, OrderStatus.cancelled, admin_user_id=actor_id, commit=False)
        result = {"order_id": order_id, "revision": closed.revision, "order_status": "cancelled"}
        intent.order_id = order_id
        intent.response_json = result
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def handover(session,actor,checkout_id,payload,key):
    actor=await seller(session,actor);actor=sales_access.snapshot_admin_actor(actor);actor_id=actor.id;root=await root_for(session,actor_id,checkout_id)
    await local_sales.command(session,actor,root.order_id,
        OrderHandoverCreate(expected_revision=payload.expected_revision,evidence='pos_customer_handover'),key,handover=True)
    return await state(session,actor,checkout_id)

async def adopt(session,actor,payload,key):
    try:
        actor=await seller(session,actor);actor=sales_access.snapshot_admin_actor(actor);actor_id=actor.id
        alias=await claim_intent(session,operation_key(key,f'pos-quick-adopt:{actor_id}'),digest(payload.model_dump(mode='json')))
        _,order=await master_mono.actor_order(session,actor,payload.order_id,lock=True)
        request=order.__dict__.get('master_mono_create_request')
        if order.simulation or not request or request.authority!='provider' or request.transport!='https':fail('master_mono_request_required')
        existing=await session.scalar(select(POSCheckoutIntent).where(POSCheckoutIntent.order_id==order.id))
        if not existing:
            if await session.scalar(select(POSCheckoutIntent.id).where(POSCheckoutIntent.actor_id==actor_id,POSCheckoutIntent.intent_id==str(payload.intent_id))):fail('idempotency_conflict')
            existing=POSCheckoutIntent(id=str(uuid4()),actor_id=actor_id,intent_id=str(payload.intent_id),order_id=order.id,
                payload_hash=digest(payload.model_dump(mode='json')),kind='adopt',employee_snapshot=await employee(session,actor_id),
                product_snapshot=await capture_items(session,order),created_at=datetime.now(UTC))
            session.add(existing);await session.flush()
        if alias.order_id is not None and alias.order_id!=order.id:fail('idempotency_conflict')
        alias.order_id=order.id;alias.response_json={'pos_checkout_id':existing.id};checkout_id=existing.id
        await session.commit()
        return await state(session,actor,checkout_id)
    except IntegrityError:
        await session.rollback();fail('idempotency_conflict')
    except Exception:
        await session.rollback();raise


def history_query():
    real=exists(select(MasterMonoCreateRequest.id).where(MasterMonoCreateRequest.order_id==Order.id,
        MasterMonoCreateRequest.authority=='provider',MasterMonoCreateRequest.transport=='https'))
    return select(Order,POSCheckoutIntent).outerjoin(POSCheckoutIntent,POSCheckoutIntent.order_id==Order.id).where(
        Order.channel=='backoffice_pos',Order.simulation.is_(False),or_(POSCheckoutIntent.id.is_not(None),real))

def dates(stmt,date_from,date_to):
    if date_from and date_to and date_from>date_to:fail('invalid_period',422)
    if date_from:stmt=stmt.where(Order.created_at>=datetime.combine(date_from,time.min,ZoneInfo('Europe/Kyiv')))
    if date_to:
        if date_to==date.max:fail('invalid_period',422)
        stmt=stmt.where(Order.created_at<datetime.combine(date_to+timedelta(days=1),time.min,ZoneInfo('Europe/Kyiv')))
    return stmt

async def sales(session,actor,*,q='',employee_user_id=None,order_status=None,date_from=None,date_to=None,page=1,page_size=20):
    await manager(session,actor)
    stmt=dates(history_query(),date_from,date_to)
    if employee_user_id is not None:stmt=stmt.where(Order.created_by_user_id==employee_user_id)
    if order_status is not None:stmt=stmt.where(Order.status==OrderStatus(order_status))
    term=q.strip()
    if term:
        matches=[POSCheckoutIntent.employee_snapshot.cast(Text).icontains(term,autoescape=True),POSCheckoutIntent.product_snapshot.cast(Text).icontains(term,autoescape=True),
            exists(select(OrderItem.id).where(OrderItem.order_id==Order.id,or_(OrderItem.product_name.icontains(term,autoescape=True),OrderItem.product_sku.icontains(term,autoescape=True))))]
        if term.isdigit() and len(term)<=9:matches.append(Order.id==int(term))
        matches.append(exists(select(Master.id).where(Master.admin_user_id==Order.created_by_user_id,Master.full_name.icontains(term,autoescape=True))))
        stmt=stmt.where(or_(*matches))
    return await sales_page(session,stmt,page=page,page_size=page_size)


async def my_sales(session, actor, *, scope: MySalesScope = "all", sort: MySalesSort = "newest",
                   q="", date_from=None, date_to=None, order_status=None, page=1, page_size=20):
    actor = await seller(session, actor)
    stmt = history_query().where(
        Order.created_by_user_id == actor.id,
        or_(POSCheckoutIntent.id.is_(None), POSCheckoutIntent.actor_id == actor.id),
    )
    stmt = dates(stmt, date_from, date_to)
    if order_status is not None:
        stmt = stmt.where(Order.status == OrderStatus(order_status))
    if scope == "active":
        stmt = stmt.where(Order.status.not_in((OrderStatus.completed, OrderStatus.cancelled)))
    elif scope != "all":
        stmt = stmt.where(Order.status == OrderStatus(scope))

    term = q.strip()
    if term:
        product_match = exists(select(OrderItem.id).where(OrderItem.order_id == Order.id, or_(
            OrderItem.product_name.icontains(term, autoescape=True),
            OrderItem.product_sku.icontains(term, autoescape=True),
        )))
        if term.isascii() and term.isdecimal() and len(term) <= 10 and int(term) <= 2147483647:
            product_match = or_(product_match, Order.id == int(term))
        stmt = stmt.where(product_match)
    return await sales_page(session, stmt, page=page, page_size=page_size, sort=sort, own=True)


async def stock_outcomes(session, order_ids):
    """Group per-item ledger entries into one POS stock operation per sale."""
    movement = InventoryMovement
    rows = await session.execute(select(
        movement.order_id, movement.movement_type, movement.performed_by_user_id,
        func.max(movement.created_at).label("at"),
    ).where(movement.order_id.in_(order_ids), or_(
        (movement.movement_type == MovementType.reservation_release)
        & (movement.reserved_delta < 0) & (movement.on_hand_delta == 0),
        (movement.movement_type == MovementType.customer_return)
        & (movement.on_hand_delta > 0) & (movement.reserved_delta == 0),
    )).group_by(movement.order_id, movement.movement_type, movement.performed_by_user_id))
    return {row.order_id: row for row in rows}


def stock_label(row):
    if not row:
        return None
    return "goods_returned" if row.movement_type == MovementType.customer_return else "reserve_released"


async def sale_operations(session, order, stock):
    operations = []
    manual = None
    refund = await session.get(MasterMonoRefund, order.id)
    if refund and refund.bank_proof:
        operations.append(dict(kind="refunded", at=datetime.fromisoformat(refund.bank_proof["modified_at"]),
                               actor=await employee(session, refund.operator_id), reason=refund.reason,
                               external=refund.ext_ref is None))
    if order.status == OrderStatus.cancelled:
        manual = (await session.execute(text("""
            SELECT actor_id, created_at, reason FROM pos_manual_cancellations WHERE order_id=:id
        """), {"id": order.id})).one_or_none()
        expiry = await session.get(MasterMonoExpiredClosure, order.id)
        if manual or expiry:
            record = manual or expiry
            operations.append(dict(kind="cancelled", at=record.created_at,
                                   actor=await employee(session, record.actor_id),
                                   reason=manual.reason if manual else "Строк дії рахунку минув, оплату не отримано."))
        elif stock:
            operations.append(dict(kind="cancelled", at=stock.at,
                                   actor=await employee(session, stock.performed_by_user_id) if stock.performed_by_user_id else None,
                                   reason=refund.reason if refund else None))
    if stock_label(stock) == "goods_returned":
        operations.append(dict(kind="goods_returned", at=refund.received_at if refund and refund.received_at else stock.at,
                               actor=await employee(session, stock.performed_by_user_id) if stock.performed_by_user_id else None,
                               reason=refund.reason if refund else None))
    return sorted(operations, key=lambda op: op["at"]), manual.reason if manual else None


async def sales_page(session, stmt, *, page, page_size, sort: MySalesSort = "newest", own=False):
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    offset = (page - 1) * page_size
    if offset >= total:
        return dict(items=[], total=total, page=page, page_size=page_size)
    newest = (Order.created_at.desc(), Order.id.desc())
    ordering = {
        "newest": newest,
        "oldest": (Order.created_at.asc(), Order.id.asc()),
        "amount_desc": (Order.total_amount.desc(), *newest),
        "amount_asc": (Order.total_amount.asc(), *newest),
    }
    rows = (await session.execute(stmt.options(selectinload(Order.items))
        .order_by(*ordering[sort]).limit(page_size).offset(offset))).all()
    stock = await stock_outcomes(session, [order.id for order, _ in rows])
    result=[]
    for order,root in rows:
        view=await project(session,order,root,history=True)
        result.append({**{key:view[key] for key in ('order_id','checkout_id','intent_id','created_at','employee','items','amount_minor','currency','order_status','status')},
            'stock_outcome':stock_label(stock.get(order.id)), 'refunded':view.get('refunded', False),
            'payment_status':view['payment']['status'],'receipt_status':view['receipt']['status'],
            'handover_status':'ready' if own and view['status']=='ready_to_handover' else view['handover']['status'],
            'source':'quick_pos' if root and root.kind=='quick' else 'existing_mono_pos'})
    return dict(items=result,total=total,page=page,page_size=page_size)

async def sale_detail(session,actor,order_id):
    actor=await manager(session,actor)
    pair=(await session.execute(history_query().where(Order.id==order_id).options(selectinload(Order.items)))) .one_or_none()
    if not pair:fail('sale_not_found',404)
    order,root=pair
    view=await project(session,order,root,history=True,actor=actor)
    stock = (await stock_outcomes(session, [order_id])).get(order_id)
    view["stock_outcome"] = stock_label(stock)
    view["operations"], view["manual_cancel_reason"] = await sale_operations(session, order, stock)
    view['can_manual_cancel'] = bool(view['invoice_recovery'] and view['invoice_recovery']['can_attach']
                                     and await manual_cancel_allowed(session, order_id))
    view['can_check_expired_close'] = await master_mono_close.can_check_expired_close(session, actor, order)
    view['source']='quick_pos' if root and root.kind=='quick' else 'existing_mono_pos'
    view.update(payment_status=view['payment']['status'],receipt_status=view['receipt']['status'],handover_status=view['handover']['status'])
    return view


async def manual_cancel_allowed(session, order_id):
    return (await session.scalar(select(func.pos_manual_cancel_allowed(order_id)))
            and not await fiscal_automation.owner(session, order_id))


async def manual_cancel(session, actor, order_id, payload, raw_key):
    """Administrator attestation for an old unbound dispatch, never a bank expiry."""
    try:
        actor = await manager(session, actor)
        if not payload.reconciled:
            fail("manual_reconciliation_required", 422)
        actor_id = actor.id
        key = operation_key(raw_key, f"pos-manual-cancel:{actor_id}:{order_id}")
        await master_mono.lock_invoice_reconciliation(session, order_id)
        intent = await claim_intent(session, key, digest(payload.model_dump(mode="json")))
        if intent.response_json is not None:
            return intent.response_json
        _, order = await master_mono.actor_order(session, actor, order_id, manager=True)
        if order.revision != payload.expected_revision:
            fail("revision_conflict")
        if not await manual_cancel_allowed(session, order_id):
            fail("pos_close_ineligible")
        request = order.master_mono_create_request
        provider = master_mono.guard(session, request)
        # A statement match vetoes manual closure. Absence is NOT proof of nonpayment.
        try:
            candidates = await provider.invoice_candidates(
                request.reference, start=request.created_at - timedelta(minutes=10),
                end=min(datetime.now(UTC), request.created_at + timedelta(days=2)))
        except MonobankError:
            fail("master_mono_close_verification_unavailable", 503)
        if candidates:
            fail("pos_invoice_found")
        order = await master_mono_close._admin_order(session, actor, order_id)
        if order.revision != payload.expected_revision or not await manual_cancel_allowed(session, order_id):
            fail("pos_close_ineligible")
        master_mono.guard(session, order.master_mono_create_request)
        service = local_sales.OrderService()
        await service.validate_owned_reservations(session, order, order.items)
        await session.execute(text("""
            INSERT INTO pos_manual_cancellations
                (order_id, request_id, actor_id, expected_revision, reason, reconciled)
            VALUES (:order_id, :request_id, :actor_id, :expected_revision, :reason, :reconciled)
        """), dict(order_id=order_id, request_id=request.id, actor_id=actor_id, **payload.model_dump()))
        closed = await service.update_status(session, order_id, OrderStatus.cancelled,
                                             admin_user_id=actor_id, commit=False)
        result = dict(order_id=order_id, revision=closed.revision, order_status="cancelled")
        intent.order_id, intent.response_json = order_id, result
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise
