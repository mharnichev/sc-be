import asyncio
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.v1.routes import (
    barber_photos,
    blog,
    blog_editorial,
    booking_funnel,
    booking_alternatives,
    booking_recovery,
    bookings,
    master_registration,
    brands,
    categories,
    customers,
    customer_activity,
    delivery,
    feedback,
    health,
    local_editorial,
    master_mono,
    messaging,
    telegram_mini_app,
    orders,
    products,
    reviews,
    repeat_booking,
    seo_sitemap,
    shop_editorial,
    shop_online_payment,
    shop_promotions,
    site_redirects,
    waitlist,
    waitlist_offers,
)
from app.dependencies.shop_input import guard_shop_input


async def page_read_deadline(request: Request) -> AsyncIterator[None]:
    # Leave room for the API response before the 5s Nuxt deadline. Cancelling
    # here also releases database connections and catalogue locks on slow reads.
    if request.method not in {"GET", "HEAD"}:
        yield
        return

    deadline = asyncio.timeout(4.5)
    try:
        async with deadline:
            yield
    except TimeoutError:
        if not deadline.expired():
            raise
        raise HTTPException(
            status_code=503,
            detail="Temporarily unavailable",
            headers={"Cache-Control": "no-store", "Retry-After": "30"},
        ) from None


_page_reads = [Depends(page_read_deadline, scope="function")]
router = APIRouter(dependencies=[Depends(guard_shop_input)])
router.include_router(shop_online_payment.public_router, tags=["public:shop-online-payment"])

router.include_router(master_mono.public_router, tags=["public:master-mono"])
router.include_router(health.public_router, tags=["public:health"])
router.include_router(barber_photos.public_router, dependencies=_page_reads, tags=["public:barber-photos"])
router.include_router(
    products.public_router, prefix="/products", tags=["public:products"],
    dependencies=_page_reads,
)
router.include_router(
    categories.public_router, prefix="/categories", tags=["public:categories"],
    dependencies=_page_reads,
)
router.include_router(seo_sitemap.public_router, dependencies=_page_reads, tags=["public:seo-sitemap"])
router.include_router(site_redirects.public_router, tags=["public:seo-redirects"])
router.include_router(brands.public_router, dependencies=_page_reads, prefix="/brands", tags=["public:brands"])
router.include_router(
    shop_editorial.public_router, prefix="/shop-editorial", tags=["public:shop-editorial"],
    dependencies=_page_reads,
)
router.include_router(orders.public_router, prefix="/orders", tags=["public:orders"])
router.include_router(
    shop_promotions.public_router,
    prefix="/shop-promotions",
    tags=["public:shop-promotions"],
)
router.include_router(delivery.public_router, prefix="/delivery", tags=["public:delivery"])
router.include_router(feedback.public_router, prefix="/feedback", tags=["public:feedback"])
router.include_router(customers.public_router, prefix="/customers", tags=["public:customers"])
router.include_router(customer_activity.public_router, tags=["public:customer-activity"])
router.include_router(bookings.public_router, tags=["public:booking"])
router.include_router(booking_funnel.public_router, tags=["public:booking-funnel"])
router.include_router(booking_alternatives.public_router, tags=["public:booking-recovery"])
router.include_router(booking_recovery.public_router, tags=["public:booking-recovery"])
router.include_router(waitlist.public_router, tags=["public:waitlist"])
router.include_router(waitlist_offers.public_router, tags=["public:waitlist"])
router.include_router(reviews.public_router, prefix="/reviews", tags=["public:reviews"])
router.include_router(repeat_booking.public_router, tags=["public:repeat-booking"])
router.include_router(telegram_mini_app.router)
router.include_router(messaging.public_router, tags=["public:messaging"])
router.include_router(blog.public_router, prefix="/blog", tags=["public:blog"])
router.include_router(
    blog_editorial.public_router, prefix="/blog-editorial", tags=["public:blog-editorial"],
    dependencies=_page_reads,
)
router.include_router(
    local_editorial.public_router, prefix="/local-editorial", tags=["public:local-editorial"],
    dependencies=_page_reads,
)

router.include_router(orders.documents_router, prefix="/order-documents", tags=["public:order-documents"])

from app.api.v1.routes import fiscal_returns
router.include_router(fiscal_returns.public_router, tags=['mock:fiscal-returns'])

from app.api.v1.routes import checkout_reminders
router.include_router(checkout_reminders.public_router, tags=["public:checkout-reminders"])

router.include_router(master_registration.public_router, tags=["public:master-registration"])
