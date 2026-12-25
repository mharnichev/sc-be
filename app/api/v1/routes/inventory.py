"""Admin-only inventory workflow endpoints."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.dependencies.auth import get_backoffice_staff, get_catalog_manager, get_current_admin_user, get_inventory_poster
from app.dependencies.common import PaginationDep
from app.models.admin_user import AdminUser
from app.services.browser_access_tokens import AdminPrincipal
from app.models.product import Product
from app.models.order import ProcurementStatus
from app.schemas.common import PaginatedResponse
from app.schemas.inventory import (
    BarcodeBindRequest,
    InventoryProductCreateRequest,
    InventoryPermissionUpdate,
    InventoryPermissionResponse,
    CountCreateRequest,
    CountItemUpsertRequest,
    CountResponse,
    InventoryMovementResponse,
    InventoryProductResponse,
    ManualOperationRequest,
    MarkOrderedRequest,
    ProcurementQueueItemResponse,
    ProductInventorySettingsUpdate,
    ReceiptCreateRequest,
    ReceiptItemCreateRequest,
    SupplierPurchasePriceBatch,
    SupplierPurchasePriceResult,
    ReceiptResponse, ReceiptPostRequest, ReceiptPaymentRequest,
    ReceiptItemUpdateRequest, ReceiptItemCorrectionRequest, ReceiptChangeRequest, ReceiptChangeResponse,
)
from app.services.inventory import inventory_service
from app.services.sales_access import restricted_master
from app.services.inventory_receipt_changes import mutate_receipt, pay_receipt, project_receipts
from app.models.inventory import InventoryDocumentStatus, InventoryReceipt, InventoryReceiptChange, InventoryReceiptItem
from sqlalchemy import func, select

from app.services.catalog_assembly import loaded_relationship, product_image_urls
from app.utils.customer_sessions import session_version


async def _lock_inventory_permission_accounts(
    user_id: int,
    principal: AdminUser | AdminPrincipal = Depends(get_current_admin_user),
    session: AsyncSession = Depends(get_db_session),
) -> AdminUser:
    principal_id = principal.id
    principal_version = session_version(principal)
    account_ids = sorted({principal_id, user_id})
    accounts = (
        await session.scalars(
            select(AdminUser)
            .where(AdminUser.id.in_(account_ids))
            .order_by(AdminUser.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    accounts_by_id = {account.id: account for account in accounts}
    actor = accounts_by_id.get(principal_id)
    if actor is None or not actor.is_active or session_version(actor) != principal_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )
    if not actor.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser permission is required")
    target = accounts_by_id.get(user_id)
    if target is None:
        raise _not_found("User not found")
    return target


def _inventory_product_response(
    product: Product, *, show_shop_price: bool = True, master: bool = False,
) -> InventoryProductResponse:
    urls = product_image_urls(product)
    fields = {"purchase_unit_cost": None, "created_by_user_id": None, "barcode_bound_by_user_id": None} if master else {}
    return InventoryProductResponse.model_validate(product).model_copy(update={
        **fields,
        "display_image_url": urls[0] if urls else None, "display_image_urls": urls,
        "barbershop_price": product.barbershop_price if show_shop_price or master else None,
        "effective_shop_price": product.effective_shop_price if show_shop_price else None,
    })


async def _inventory_write_response(
    session: AsyncSession, product: Product, actor: AdminUser,
) -> InventoryProductResponse:
    # Writes return a freshly loaded projection, not an unknown empty gallery.
    if not loaded_relationship(product, "images") or not loaded_relationship(product, "image_variants"):
        await session.refresh(product, attribute_names=["brand", "images", "image_variants"])
    return _inventory_product_response(product, show_shop_price=actor.is_superuser)


backoffice_router = APIRouter(dependencies=[Depends(get_current_admin_user)])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


def _not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


@backoffice_router.get("/stock", response_model=PaginatedResponse[InventoryProductResponse])
async def list_stock(
    pagination: PaginationDep,
    search: str | None = Query(default=None, max_length=255),
    session: AsyncSession = Depends(get_db_session),
    actor: AdminUser = Depends(get_current_admin_user),
) -> PaginatedResponse[InventoryProductResponse]:
    master = await restricted_master(session, actor)
    if master and not (actor.can_record_sales and actor.can_accept_qr_payments):
        raise HTTPException(403, "Sales and QR payment permissions required")
    items, total = await inventory_service.list_stock(
        session, page=pagination.page, page_size=pagination.page_size, search=search
    )
    return PaginatedResponse(total=total, page=pagination.page, page_size=pagination.page_size,
        items=[
            _inventory_product_response(item, show_shop_price=actor.is_superuser, master=master) for item in items
        ])


@backoffice_router.post("/supplier-purchase-prices", response_model=list[SupplierPurchasePriceResult])
async def update_supplier_purchase_prices(
    payload: SupplierPurchasePriceBatch,
    _: AdminUser = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> list[SupplierPurchasePriceResult]:
    posted_receipt = (
        select(InventoryReceiptItem.id)
        .join(InventoryReceipt)
        .where(
            InventoryReceiptItem.product_id == Product.id,
            InventoryReceipt.status == InventoryDocumentStatus.posted,
        )
        .exists()
    )
    stmt = (
        select(Product, posted_receipt.label("has_posted_receipt"))
        .where(Product.barcode.in_([row.barcode for row in payload.prices]))
        .order_by(Product.id)
    )
    if not payload.preview:
        stmt = stmt.with_for_update()
    products = {product.barcode: (product, received) for product, received in (await session.execute(stmt)).all()}
    results: list[SupplierPurchasePriceResult] = []
    for row in payload.prices:
        product, received = products.get(row.barcode, (None, False))
        result = SupplierPurchasePriceResult(**row.model_dump(), status="not_found")
        if product is not None:
            result.product_name = product.name
            result.available = product.available_quantity
            result.previous_purchase_unit_cost = product.current_purchase_unit_cost
            if not received:
                result.status = "no_posted_receipt"
            else:
                result.barbershop_price = (
                    product.barbershop_price_override or Product.barbershop_price_for_cost(row.purchase_unit_cost)
                )
                retail_price = product.recommended_retail_price
                result.recommended_retail_price = retail_price
                retail_changed = retail_price is not None and retail_price > 0 and product.effective_shop_price != retail_price
                if product.supplier_purchase_unit_cost == row.purchase_unit_cost and not retail_changed:
                    result.status = "unchanged"
                elif payload.preview:
                    result.status = "eligible"
                else:
                    product.supplier_purchase_unit_cost = row.purchase_unit_cost
                    if retail_changed:
                        product.shop_price = retail_price
                    result.status = "updated"
        results.append(result)
    if not payload.preview:
        await session.commit()
    return results


@backoffice_router.get("/products/barcode/{barcode}", response_model=InventoryProductResponse)
async def get_product_by_barcode(
    barcode: str,
    session: AsyncSession = Depends(get_db_session),
    actor: AdminUser = Depends(get_current_admin_user),
) -> InventoryProductResponse:
    master = await restricted_master(session, actor)
    if master and not (actor.can_record_sales and actor.can_accept_qr_payments):
        raise HTTPException(403, "Sales and QR payment permissions required")
    product = await inventory_service.get_product_by_barcode(session, barcode)
    if product is None:
        raise _not_found("Product not found")
    return _inventory_product_response(product, show_shop_price=actor.is_superuser, master=master)


@backoffice_router.post("/products", response_model=InventoryProductResponse, status_code=status.HTTP_201_CREATED)
async def create_product_card(
    payload: InventoryProductCreateRequest,
    idempotency_key: IdempotencyKey,
    current_user: AdminUser = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> InventoryProductResponse:
    product = await inventory_service.create_product_card(
        session, data=payload.model_dump(mode="json"), admin_user_id=current_user.id,
        idempotency_key=idempotency_key,
    )
    return await _inventory_write_response(session, product, current_user)


@backoffice_router.put("/products/{product_id}/barcode", response_model=InventoryProductResponse)
async def bind_product_barcode(
    product_id: int,
    payload: BarcodeBindRequest,
    current_user: AdminUser = Depends(get_catalog_manager),
    session: AsyncSession = Depends(get_db_session),
) -> InventoryProductResponse:
    product = await inventory_service.bind_barcode(session, product_id, payload.barcode, current_user.id)
    return await _inventory_write_response(session, product, current_user)


@backoffice_router.patch("/products/{product_id}/settings", response_model=InventoryProductResponse)
async def update_product_settings(
    product_id: int,
    payload: ProductInventorySettingsUpdate,
    current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session),
) -> InventoryProductResponse:
    product = await inventory_service.update_product_settings(
        session, product_id, barcode=payload.barcode, allow_backorder=payload.allow_backorder, admin_user_id=current_user.id
    )
    if product is None:
        raise _not_found("Product not found")
    return await _inventory_write_response(session, product, current_user)


@backoffice_router.get("/procurement", response_model=list[ProcurementQueueItemResponse], dependencies=[Depends(get_inventory_poster)])
async def list_procurement_queue(
    statuses: list[ProcurementStatus] | None = Query(default=None, alias="status"),
    session: AsyncSession = Depends(get_db_session),
) -> list[ProcurementQueueItemResponse]:
    return await inventory_service.list_procurement_queue(session, statuses)


@backoffice_router.post("/procurement/mark-ordered", status_code=status.HTTP_204_NO_CONTENT)
async def mark_procurement_ordered(
    payload: MarkOrderedRequest,
    current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    await inventory_service.mark_ordered(session, payload.order_item_ids, current_user.id)


@backoffice_router.post(
    "/receipts", response_model=ReceiptResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(get_backoffice_staff)],
)
async def create_receipt(
    payload: ReceiptCreateRequest,
    idempotency_key: IdempotencyKey,
    session: AsyncSession = Depends(get_db_session),
) -> ReceiptResponse:
    receipt = await inventory_service.create_receipt(
        session, reason=payload.reason, comment=payload.comment, idempotency_key=idempotency_key
    )
    return (await project_receipts(session, [receipt]))[0]


@backoffice_router.get("/receipts", response_model=PaginatedResponse[ReceiptResponse], dependencies=[Depends(get_backoffice_staff)])
async def list_receipts(
    pagination: PaginationDep,
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[ReceiptResponse]:
    items, total = await inventory_service.list_receipts(
        session, page=pagination.page, page_size=pagination.page_size,
    )
    return PaginatedResponse(total=total, page=pagination.page, page_size=pagination.page_size, items=await project_receipts(session, items))


@backoffice_router.get("/receipts/{receipt_id}", response_model=ReceiptResponse, dependencies=[Depends(get_backoffice_staff)])
async def get_receipt(receipt_id: int, session: AsyncSession = Depends(get_db_session)) -> ReceiptResponse:
    receipt = await inventory_service.get_receipt(session, receipt_id)
    if receipt is None:
        raise _not_found("Receipt not found")
    return (await project_receipts(session, [receipt]))[0]


@backoffice_router.post(
    "/receipts/{receipt_id}/items",
    dependencies=[Depends(get_backoffice_staff)],
    response_model=ReceiptResponse,
    description=(
        "Use a new Idempotency-Key for each intentional add or scanner event and reuse it only for retries "
        "of the same payload. A retry does not add quantity; its response shows the latest receipt, "
        "including subsequent scans or posting. Reusing the key with different data returns 409."
    ),
)
async def add_receipt_item(
    receipt_id: int,
    payload: ReceiptItemCreateRequest,
    idempotency_key: IdempotencyKey,
    session: AsyncSession = Depends(get_db_session),
) -> ReceiptResponse:
    if payload.product_id is None and payload.barcode is None:
        raise HTTPException(status_code=422, detail="product_id or barcode is required")
    receipt = await inventory_service.add_receipt_item(
        session, receipt_id, product_id=payload.product_id, barcode=payload.barcode,
        quantity=payload.quantity, purchase_unit_cost=payload.purchase_unit_cost,
        batch_number=payload.batch_number, expiration_date=payload.expiration_date,
        allocations=[allocation.model_dump() for allocation in payload.allocations],
        idempotency_key=idempotency_key,
    )
    return (await project_receipts(session, [receipt]))[0]


@backoffice_router.post("/receipts/{receipt_id}/post", response_model=ReceiptResponse)
async def post_receipt(
    receipt_id: int,
    idempotency_key: IdempotencyKey,
    payload: ReceiptPostRequest | None = None,
    current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session),
) -> ReceiptResponse:
    receipt = await inventory_service.post_receipt(
        session, receipt_id, current_user.id, idempotency_key,
        record_payment=payload.record_payment if payload else False,
        expected_revision=payload.expected_revision if payload else None,
    )
    return (await project_receipts(session, [receipt]))[0]


@backoffice_router.put("/receipts/{receipt_id}/payment", response_model=ReceiptResponse)
async def record_receipt_payment(
    receipt_id: int,
    payload: ReceiptPaymentRequest,
    current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session),
) -> ReceiptResponse:
    return await pay_receipt(session, receipt_id, payload, current_user.id)


async def _manual_operation(
    movement_type: str,
    payload: ManualOperationRequest,
    idempotency_key: str,
    current_user: AdminUser,
    session: AsyncSession,
) -> InventoryMovementResponse:
    product_id = payload.product_id
    if product_id is None:
        if payload.barcode is None:
            raise HTTPException(status_code=422, detail="product_id or barcode is required")
        product = await inventory_service.get_product_by_barcode(session, payload.barcode)
        if product is None:
            raise _not_found("Product not found")
        product_id = product.id
    return await inventory_service.manual_operation(
        session, movement_type=movement_type, product_id=product_id, quantity=payload.quantity,
        reason=payload.reason, admin_user_id=current_user.id, idempotency_key=idempotency_key,
        order_id=payload.order_id, order_item_id=payload.order_item_id,
    )


@backoffice_router.post("/operations/opening-balance", response_model=InventoryMovementResponse)
async def opening_balance(payload: ManualOperationRequest, idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)) -> InventoryMovementResponse:
    return await _manual_operation("opening_balance", payload, idempotency_key, current_user, session)


@backoffice_router.post("/operations/receipt", response_model=InventoryMovementResponse)
async def manual_receipt(payload: ManualOperationRequest, idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)) -> InventoryMovementResponse:
    return await _manual_operation("receipt", payload, idempotency_key, current_user, session)


@backoffice_router.post("/operations/customer-return", response_model=InventoryMovementResponse)
async def customer_return(payload: ManualOperationRequest, idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)) -> InventoryMovementResponse:
    return await _manual_operation("customer_return", payload, idempotency_key, current_user, session)


@backoffice_router.post("/operations/write-off", response_model=InventoryMovementResponse)
async def write_off(payload: ManualOperationRequest, idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)) -> InventoryMovementResponse:
    return await _manual_operation("write_off", payload, idempotency_key, current_user, session)


@backoffice_router.get("/products/{product_id}/movements", response_model=PaginatedResponse[InventoryMovementResponse], dependencies=[Depends(get_backoffice_staff)])
async def list_movements(product_id: int, pagination: PaginationDep, session: AsyncSession = Depends(get_db_session)) -> PaginatedResponse[InventoryMovementResponse]:
    items, total = await inventory_service.list_movements(
        session, product_id, page=pagination.page, page_size=pagination.page_size
    )
    return PaginatedResponse(total=total, page=pagination.page, page_size=pagination.page_size, items=items)


@backoffice_router.post("/counts", response_model=CountResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(get_inventory_poster)])
async def create_count(payload: CountCreateRequest, idempotency_key: IdempotencyKey, session: AsyncSession = Depends(get_db_session)) -> CountResponse:
    return await inventory_service.create_count(session, reason=payload.reason, idempotency_key=idempotency_key)


@backoffice_router.get("/counts/{count_id}", response_model=CountResponse, dependencies=[Depends(get_backoffice_staff)])
async def get_count(count_id: int, session: AsyncSession = Depends(get_db_session)) -> CountResponse:
    count = await inventory_service.get_count(session, count_id)
    if count is None:
        raise _not_found("Inventory count not found")
    return count


@backoffice_router.put("/counts/{count_id}/items", response_model=CountResponse, dependencies=[Depends(get_inventory_poster)])
async def set_count_item(count_id: int, payload: CountItemUpsertRequest, session: AsyncSession = Depends(get_db_session)) -> CountResponse:
    if payload.product_id is None and payload.barcode is None:
        raise HTTPException(status_code=422, detail="product_id or barcode is required")
    return await inventory_service.set_count_item(
        session, count_id, product_id=payload.product_id, barcode=payload.barcode,
        counted_quantity=payload.counted_quantity,
    )


@backoffice_router.post("/counts/{count_id}/post", response_model=CountResponse)
async def post_count(count_id: int, idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)) -> CountResponse:
    return await inventory_service.post_count(session, count_id, current_user.id, idempotency_key)


@backoffice_router.patch("/users/{user_id}/permissions", response_model=InventoryPermissionResponse)
async def update_inventory_permission(
    user_id: int,
    payload: InventoryPermissionUpdate,
    user: AdminUser = Depends(_lock_inventory_permission_accounts),
    session: AsyncSession = Depends(get_db_session),
) -> InventoryPermissionResponse:
    if user.can_post_inventory != payload.can_post_inventory:
        user.can_post_inventory = payload.can_post_inventory
        user.session_version = (user.session_version or 0) + 1
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return InventoryPermissionResponse(user_id=user.id, can_post_inventory=user.is_superuser or user.can_post_inventory)


@backoffice_router.put("/receipts/{receipt_id}/items/{item_id}", response_model=ReceiptResponse)
async def update_receipt_item(receipt_id: int, item_id: int, payload: ReceiptItemUpdateRequest,
    idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session)):
    receipt=await mutate_receipt(session,receipt_id,item_id,operation="draft_update",payload=payload,
                                 actor_id=current_user.id,idempotency_key=idempotency_key)
    return (await project_receipts(session,[receipt]))[0]


@backoffice_router.delete("/receipts/{receipt_id}/items/{item_id}", response_model=ReceiptResponse)
async def delete_receipt_item(receipt_id: int, item_id: int, payload: ReceiptChangeRequest,
    idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session)):
    receipt=await mutate_receipt(session,receipt_id,item_id,operation="draft_delete",payload=payload,
                                 actor_id=current_user.id,idempotency_key=idempotency_key)
    return (await project_receipts(session,[receipt]))[0]


@backoffice_router.post("/receipts/{receipt_id}/items/{item_id}/corrections", response_model=ReceiptResponse)
async def correct_receipt_item(receipt_id: int, item_id: int, payload: ReceiptItemCorrectionRequest,
    idempotency_key: IdempotencyKey, current_user: AdminUser = Depends(get_inventory_poster),
    session: AsyncSession = Depends(get_db_session)):
    receipt=await mutate_receipt(session,receipt_id,item_id,operation="posted_correction",payload=payload,
                                 actor_id=current_user.id,idempotency_key=idempotency_key)
    return (await project_receipts(session,[receipt]))[0]


@backoffice_router.get("/receipts/{receipt_id}/changes", response_model=PaginatedResponse[ReceiptChangeResponse])
async def receipt_changes(receipt_id: int, pagination: PaginationDep,
    current_user: AdminUser = Depends(get_inventory_poster), session: AsyncSession = Depends(get_db_session)):
    exists=(await session.execute(select(InventoryReceipt.id).where(InventoryReceipt.id==receipt_id).with_for_update(read=True))).scalar_one_or_none()
    if exists is None:
        raise _not_found('Receipt not found')
    stmt=select(InventoryReceiptChange).where(InventoryReceiptChange.receipt_id==receipt_id)
    total=(await session.scalar(select(func.count()).select_from(stmt.subquery()))) or 0
    rows=(await session.execute(stmt.order_by(InventoryReceiptChange.id).offset((pagination.page-1)*pagination.page_size)
                                .limit(pagination.page_size))).scalars().all()
    return PaginatedResponse(total=total,page=pagination.page,page_size=pagination.page_size,items=rows)
