from io import BytesIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageCms
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from app.api.v1.routes import barber_photos
from app.core.config import settings
from app.core.database import get_db_session
from app.models.booking import Master
from app.models.upload import Upload


@pytest.fixture
def photo(tmp_path, monkeypatch):
    folder = tmp_path / "barbers"
    folder.mkdir()
    path = folder / "barber-0123456789abcdef0123456789abcdef.png"
    url = f"/media/barbers/{path.name}"
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "upload_url_prefix", "/media")
    monkeypatch.setattr(barber_photos, "_variants", barber_photos.VariantCache())
    engine = create_engine(f"sqlite:///{tmp_path / 'photos.db'}")
    for model in (Upload, Master):
        model.__table__.create(engine)
    with Session(engine) as db:
        upload = Upload(id=1, file_name=path.name, file_path=str(path), file_url=url)
        db.add(Master(id=1, full_name="Barber", photo_upload=upload, photo_url=url, is_active=True))
        db.commit()

    class ReadSession:
        async def execute(self, query):
            with Session(engine) as db:
                return db.execute(query).freeze()()

        async def close(self):
            pass

    app = FastAPI()
    app.include_router(barber_photos.public_router)
    app.dependency_overrides[get_db_session] = ReadSession
    try:
        with TestClient(app) as client:
            yield client, path, url, engine
    finally:
        engine.dispose()


@pytest.mark.parametrize("width", [160, 480, 800])
def test_responsive_photo_matches_resized_pixels_and_profile(photo, width):
    client, path, url, _ = photo
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    image = Image.new("RGBA", (1760, 3129), (20, 40, 60, 127))
    image.save(path, icc_profile=profile)
    assert barber_photos.public_master_photo_widths([(url, url, str(path))]) == {url: 1760}
    response = client.get(f"/barber-photos/{path.name}", params={"width": width})
    assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    assert "no-transform" in response.headers["cache-control"]
    size = (width, round(image.height * width / image.width))
    with Image.open(BytesIO(response.content)) as resized:
        assert resized.size == size
        assert resized.info["icc_profile"] == profile
        assert resized.tobytes() == image.resize(size, Image.Resampling.LANCZOS, reducing_gap=3).tobytes()


def test_variant_checks_publication_before_cache_and_does_not_upscale(photo):
    client, path, _, engine = photo
    Image.new("RGB", (200, 300), "green").save(path)
    url = f"/barber-photos/{path.name}?width=800"
    response = client.get(url)
    assert response.status_code == 200
    with Image.open(BytesIO(response.content)) as resized:
        assert resized.size == (200, 300)
    assert client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
    head = client.head(url)
    assert head.status_code == 200 and not head.content
    assert int(head.headers["content-length"]) == len(response.content)
    assert client.get(url.replace("800", "900")).status_code == 422
    with engine.begin() as conn:
        conn.execute(update(Master).values(is_active=False))
    assert client.get(url).status_code == 404


def test_invalid_or_unrelated_uploads_are_omitted(photo):
    client, path, url, engine = photo
    path.write_bytes(b"broken")
    assert barber_photos.public_master_photo_widths([(url, url, str(path))]) == {}
    outside = path.parent.parent / path.name
    Image.new("RGB", (900, 600)).save(outside)
    with engine.begin() as conn:
        conn.execute(update(Upload).values(file_path=str(outside)))
    assert client.get(f"/barber-photos/{path.name}?width=480").status_code == 404
