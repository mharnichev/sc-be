from pathlib import Path

from PIL import Image

from app.core.config import settings
from app.services.published_barber_media import published_master_metadata, publish_files, source_for

PHOTO = "barber-0123456789abcdef0123456789abcdef.png"
AVATAR = "avatar-abcdef0123456789abcdef0123456789.webp"


def make_image(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1000, 1200), "blue").save(path)
    return path


def test_publish_variants_and_revoke(tmp_path):
    photo = make_image(tmp_path / "barbers" / PHOTO)
    avatar = make_image(tmp_path / "barbers" / "avatars" / AVATAR)
    entries = [(f"/media/barbers/{PHOTO}", str(photo)), (f"/media/barbers/avatars/{AVATAR}", str(avatar))]
    publish_files(entries, tmp_path)
    root = tmp_path / ".published-media"
    assert (root / "original/media/barbers" / PHOTO).read_bytes() == photo.read_bytes()
    assert (root / "original/media/barbers/avatars" / AVATAR).is_file()
    for width in (160, 480, 800, 1200):
        with Image.open(root / "variants" / PHOTO / f"{width}.webp") as image:
            actual_width = min(width, 1000)
            assert image.size == (actual_width, round(1200 * actual_width / 1000))
    with Image.open(root / "variants" / AVATAR / "160.webp") as image:
        assert image.size == (160, 192)
    revision = root / "barbers.revision"
    previous = revision.read_bytes()
    publish_files(entries, tmp_path)
    assert revision.read_bytes() == previous
    publish_files(entries[1:], tmp_path)
    assert revision.read_bytes() != previous
    assert not (root / "original/media/barbers" / PHOTO).exists()
    assert not (root / "variants" / PHOTO / "160.webp").exists()
    assert (root / "original/media/barbers/avatars" / AVATAR).exists()
    publish_files([], tmp_path)
    assert not (root / "original/media/barbers/avatars" / AVATAR).exists()


def test_never_publish_documents_or_unrelated_paths(tmp_path):
    passport = make_image(tmp_path / "barbers/passports" / PHOTO)
    photo = make_image(tmp_path / "barbers" / PHOTO)
    assert source_for(f"/media/barbers/passports/{PHOTO}", str(passport), tmp_path) is None
    assert source_for(f"/media/barbers/{PHOTO}", str(passport), tmp_path) is None
    publish_files([(f"/media/barbers/passports/{PHOTO}", str(passport))], tmp_path)
    assert not (tmp_path / ".published-media/original").exists()
    assert source_for(f"/media/barbers/{PHOTO}", str(photo), tmp_path) == photo


def test_advertise_only_published_variants(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    photo = make_image(tmp_path / "barbers" / PHOTO)
    avatar = make_image(tmp_path / "barbers/avatars" / AVATAR)
    photo_url = f"/media/barbers/{PHOTO}"
    avatar_url = f"/media/barbers/avatars/{AVATAR}"
    photos = [(photo_url, photo_url, str(photo))]
    avatars = [(avatar_url, avatar_url, str(avatar))]
    assert published_master_metadata(photos, avatars) == ({}, {})
    publish_files([(photo_url, str(photo)), (avatar_url, str(avatar))], tmp_path)
    assert published_master_metadata(photos, avatars) == (
        {photo_url: 1000}, {avatar_url: f"/media/display/v2/barbers/avatars/{AVATAR}/160.webp"},
    )
    assert published_master_metadata([(photo_url, None, None)], [(avatar_url, None, None)]) == (
        {photo_url: 1000}, {avatar_url: f"/media/display/v2/barbers/avatars/{AVATAR}/160.webp"},
    )
    (tmp_path / ".published-media/variants" / PHOTO / "800.webp").unlink()
    assert published_master_metadata(photos, avatars)[0] == {}
