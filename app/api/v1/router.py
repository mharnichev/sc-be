from fastapi import APIRouter

from app.api.v1.backoffice.router import router as backoffice_router
from app.api.v1.public.router import router as public_router

api_router = APIRouter()
api_router.include_router(public_router, prefix="/public")
api_router.include_router(backoffice_router, prefix="/backoffice")

from app.api.v1.routes import admin_telegram, shop_notice, attention, shop_delivery, master_notice

api_router.include_router(admin_telegram.router, prefix="/backoffice/admin-telegram")
api_router.include_router(shop_notice.router, prefix="/public")
api_router.include_router(attention.router, prefix="/backoffice/attention")
api_router.include_router(master_notice.router, prefix="/backoffice/attention/master")
api_router.include_router(shop_delivery.router, prefix="/backoffice/shop-notices")
