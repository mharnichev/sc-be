import asyncio

from app.api.v1.routes.blog_editorial import list_public_sitemap_entries


class _MappingsResult:
    def mappings(self):
        return self

    def all(self):
        return [{"slug": "english-story", "modified_at": "2026-12-01T00:00:00Z"}]


class _Session:
    def __init__(self):
        self.statement = None

    async def execute(self, statement):
        self.statement = statement
        return _MappingsResult()


def test_english_blog_sitemap_query_requires_nonblank_translation_and_public_indexability():
    session = _Session()
    entries = asyncio.run(list_public_sitemap_entries(locale="en", session=session))
    sql = str(session.statement.compile(compile_kwargs={"literal_binds": True}))

    assert [entry.slug for entry in entries] == ["english-story"]
    assert "blog_editorial_posts.status = 'published'" in sql
    assert "blog_editorial_posts.is_noindex IS false" in sql
    for column in ("title_en", "summary_en", "body_en"):
        assert f"trim(blog_editorial_posts.{column}) != ''" in sql


def test_uk_blog_sitemap_keeps_its_existing_query_scope():
    session = _Session()
    asyncio.run(list_public_sitemap_entries(locale="uk", session=session))
    sql = str(session.statement.compile(compile_kwargs={"literal_binds": True}))

    assert "blog_editorial_posts.status = 'published'" in sql
    assert "blog_editorial_posts.is_noindex IS false" in sql
    assert "title_en" not in sql
