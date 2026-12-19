import asyncio
import json
from types import SimpleNamespace

from PIL import Image
import pytest

from app.core.config import settings
from app.services import published_product_media
from app.services.published_product_media import (
    _candidates, image_candidates, publish_variants, remove_variants, variant_directory,
)


def test_publish_only_complete_variants_and_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    _candidates.cache_clear()
    url = "/media/products/7/photo.webp"
    source = tmp_path / "products/7/photo.webp"
    source.parent.mkdir(parents=True)
    Image.new("RGB", (850, 1000), "blue").save(source)
    assert image_candidates([url]) == {}
    assert publish_variants(url, str(source), tmp_path)
    directory = variant_directory(url, tmp_path)
    assert json.loads((directory / "manifest.json").read_text())["variants"] == [160, 320, 640]
    for width in (160, 320, 640):
        with Image.open(directory / f"{width}.webp") as image:
            assert image.size == (width, round(1000 * width / 850))
    _candidates.cache_clear()
    candidates = image_candidates([url])[url]
    assert candidates == {"widths": [160, 320, 640], "original_width": 850, "version": 1}
    assert not publish_variants(url, str(source), tmp_path)
    remove_variants(source, tmp_path)
    _candidates.cache_clear()
    assert image_candidates([url]) == {}


def test_reject_private_or_mismatched_paths(tmp_path):
    source = tmp_path / "barbers/passports/photo.webp"
    source.parent.mkdir(parents=True)
    Image.new("RGB", (640, 640)).save(source)
    with pytest.raises(ValueError):
        publish_variants("/media/barbers/passports/photo.webp", str(source), tmp_path)
    with pytest.raises((OSError, ValueError)):
        publish_variants("/media/products/photo.webp", str(source), tmp_path)


def test_small_source_is_not_upscaled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    _candidates.cache_clear()
    source = tmp_path / "images/photo.png"
    source.parent.mkdir()
    Image.new("RGBA", (100, 100), (20, 40, 60, 100)).save(source)
    url = "/media/images/photo.png"
    assert publish_variants(url, str(source), tmp_path)
    assert image_candidates([url]) == {}


def test_large_source_has_a_high_density_variant(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    _candidates.cache_clear()
    source = tmp_path / "products/photo.webp"
    source.parent.mkdir(parents=True)
    Image.new("RGB", (1600, 800), "blue").save(source)
    url = "/media/products/photo.webp"
    assert publish_variants(url, str(source), tmp_path)
    directory = variant_directory(url, tmp_path)
    with Image.open(directory / "1440.webp") as image:
        assert image.size == (1440, 720)
    _candidates.cache_clear()
    assert image_candidates([url])[url] == {
        "widths": [160, 320, 640, 960, 1440], "original_width": 1600, "version": 1,
    }


def test_backfill_does_not_rescan_history_when_idle(monkeypatch):
    cursors, published = [], []
    row = SimpleNamespace(id=12, file_url="/media/products/photo.webp", file_path="/uploads/photo.webp")

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            cursors.append(statement.compile().params["id_1"])
            return SimpleNamespace(all=lambda: [row] if len(cursors) == 1 else [])

    async def idle(waiter, timeout):
        waiter.close()
        if len(cursors) >= 3:
            stopping.set()

    def publish(url, path, uploads):
        published.append(url)
        return False

    monkeypatch.setattr(published_product_media, "AsyncSessionLocal", Session)
    monkeypatch.setattr(published_product_media, "publish_variants", publish)
    monkeypatch.setattr(published_product_media.asyncio, "wait_for", idle)

    async def run():
        nonlocal stopping
        stopping = asyncio.Event()
        await published_product_media.product_publication_loop(stopping)

    stopping = None
    asyncio.run(run())
    assert cursors == [0, 12, 12]
    assert published == [row.file_url]
