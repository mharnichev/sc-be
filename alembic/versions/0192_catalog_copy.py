"""Complete English catalog copy and remove obsolete Reuzel redirects."""

from alembic import op
import sqlalchemy as sa

revision = "0192_catalog_copy"
down_revision = "0191_catalog_cache_revision"
branch_labels = None
depends_on = None

# Compare the old value before writing so later editorial work wins.
COPY = (
    (
        "krem-dlia-teksturuvannia-volossia-uppercut-texture-cream-100g-817891025803",
        "short_description_en", None,
        "Uppercut Deluxe Texture Cream 100 g adds definition and flexible hold so you can reshape your hair throughout the day.",
    ),
    (
        "balzam-pislia-golinnia-proraso-after-shave-balm-sensitive-green-tea-100ml-8004395001071",
        "short_description_en", None,
        "Proraso Sensitive After Shave Balm 100 ml softens and moisturises sensitive skin after shaving with oat and green tea extracts.",
    ),
    (
        "pasta-reuzel-fiber-pomade-95-g-850064164008",
        "short_description_en", None,
        "Reuzel Fiber Pomade 95 g adds volume and separates strands. The water-based formula gives strong, flexible hold with a subtle shine.",
    ),
    (
        "pasta-reuzel-fiber-pomade-35-g-850064164268",
        "short_description_en", None,
        "Reuzel Fiber Pomade 35 g adds texture and volume in a compact tin. Restyle throughout the day with strong, flexible hold and a low shine.",
    ),
    (
        "krem-dlia-ukladannia-volossia-uppercut-control-cream-120-ml-817891025551",
        "short_description_en", None,
        "Uppercut Deluxe Control Cream 120 ml defines natural waves and curls with light hold and a natural finish.",
    ),
    (
        "shampun-american-crew-energizing-shampoo-conditioner-and-body-wash-ginger-tea-250ml-738678003398",
        "short_description_en", None,
        "American Crew Ginger + Tea 250 ml combines shampoo, conditioner and body wash in one bottle for a quick shower after the gym or on the go.",
    ),
    (
        "shampun-dlia-borodi-reuzel-refresh-no-rinse-beard-wash-100ml-850013332946",
        "short_description_en", 'Test 3345',
        "Refresh your beard between washes with Reuzel Refresh No Rinse Beard Wash 100 ml. Work it through your beard without water or rinsing.",
    ),
    (
        "shampun-dlia-borodi-reuzel-refresh-no-rinse-beard-wash-100ml-850013332946",
        "short_description", 'Тест 3345',
        "Reuzel Refresh No Rinse Beard Wash 100 мл освіжає бороду між миттям. Розподіліть засіб по бороді без води та змивання.",
    ),
)

CLAY_SLUGS = (
    "pomada-dlia-volossia-reuzel-clay-matte-pomade-95-g-850064164015",
    "glina-reuzel-matt-clay-35-g-850064164275",
)
OLD = "https://fjpomades.com/ua/product-guide-reuzel/"
NEW = "https://fjpomades.com/product-guide-reuzel/"


def _apply(reverse: bool) -> None:
    products = sa.table("products", *(sa.column(name) for name in (
        "slug", "short_description", "short_description_en", "description",
        "description_en", "updated_at", "content_updated_at",
    )))
    update = products.update().values(updated_at=sa.func.now(), content_updated_at=sa.func.now())
    for slug, field, before, after in COPY:
        if reverse:
            before, after = after, before
        op.execute(update.where(products.c.slug == slug, products.c[field] == before).values({field: after}))

    source, target = (NEW, OLD) if reverse else (OLD, NEW)
    for field in (products.c.description, products.c.description_en):
        op.execute(update.where(
            products.c.slug.in_(CLAY_SLUGS), field.contains(source),
        ).values({field: sa.func.replace(field, source, target)}))


def upgrade() -> None:
    _apply(False)


def downgrade() -> None:
    _apply(True)
