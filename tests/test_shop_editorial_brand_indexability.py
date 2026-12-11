from types import SimpleNamespace

from app.api.v1.routes.shop_editorial import _brand_is_indexable


def brand(**changes):
    values = {
        "slug": "valid-brand",
        "is_indexable": True,
        "description": None,
        "description_uk": None,
        "description_en": None,
        "history_uk": None,
        "history_en": None,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_brand_page_indexability_uses_ukrainian_copy_and_trims_fallbacks():
    english_only = brand(
        description_uk="Короткий опис",
        description="Короткий опис",
        description_en="E" * 220,
    )
    whitespace_override = brand(
        description_uk=" \n ",
        description="U" * 170,
    )

    assert not _brand_is_indexable(english_only)
    assert _brand_is_indexable(whitespace_override)


def test_brand_page_sitemap_excludes_slugs_the_public_route_rejects():
    invalid_slug = brand(slug="бренд", description_uk="U" * 220)

    assert not _brand_is_indexable(invalid_slug)
