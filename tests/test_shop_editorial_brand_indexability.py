from types import SimpleNamespace

from app.api.v1.routes.shop_editorial import (
    _brand_has_english_translation,
    _brand_is_indexable,
    _page_has_english_translation,
)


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


def test_english_brand_sitemap_requires_authored_english_copy():
    complete = brand(description_en="E" * 160)
    partial = brand(description_en="E" * 159, history_uk="U" * 200)
    html_copy = brand(description_en="<p>" + "E" * 160 + "</p>")

    assert _brand_has_english_translation(complete)
    assert not _brand_has_english_translation(partial)
    assert _brand_has_english_translation(html_copy)


def test_english_editorial_sitemap_requires_complete_meaningful_translation():
    complete = SimpleNamespace(title_en="Title", intro_en="Intro", content_en="C" * 160)
    missing_content = SimpleNamespace(title_en="Title", intro_en="Intro", content_en=" ")
    partial_copy = SimpleNamespace(title_en="Title", intro_en="I" * 80, content_en="C" * 79)

    assert _page_has_english_translation(complete)
    assert not _page_has_english_translation(missing_content)
    assert not _page_has_english_translation(partial_copy)
