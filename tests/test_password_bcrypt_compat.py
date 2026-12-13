import hashlib

import bcrypt
import pytest
from pydantic import ValidationError

from app.core.security import get_password_hash, get_registration_password_hash, verify_password
from app.schemas.booking import MasterCreate


def test_existing_passlib_hash():
    stored = "$2b$04$ibICSoNSmmf4dg80L78FAubjCZlt47bWF1EPe5UuLiTLNpMF7j2TO"
    assert verify_password("old-password", stored)
    assert not verify_password("wrong", stored)


def test_long_password_preserves_utf8_suffix():
    prefix = "я" * 36
    stored = "bcrypt_sha256$" + bcrypt.hashpw(
        hashlib.sha256((prefix + "a").encode()).hexdigest().encode(), bcrypt.gensalt(rounds=4)
    ).decode()
    assert verify_password(prefix + "a", stored)
    assert not verify_password(prefix + "b", stored)


def test_new_password_limit_counts_bytes():
    password = "я" * 36
    assert verify_password(password, get_password_hash(password))
    assert MasterCreate(full_name="Example", password=password).password == password
    with pytest.raises(ValueError, match="72"):
        get_password_hash(password + "x")
    with pytest.raises(ValidationError, match="72"):
        MasterCreate(full_name="Example", password=password + "x")


def test_master_password_error_does_not_echo_input(monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies.auth import get_current_admin_user
    from app.main import app

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: object())
    password = "sensitive-marker" + "я" * 30
    response = TestClient(app).post(
        "/api/v1/backoffice/masters", json={"full_name": "Example", "password": password}
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "password"]
    assert "sensitive-marker" not in response.text


def test_existing_passlib_registration():
    stored = "$bcrypt-sha256$v=2,t=2b,r=12$1SxBtfWI4MQXflg9K.Oduu$q/vNZqtGeNA87N0WXSccssBwqr4/0Pq"
    assert verify_password("synthetic-only", stored)
    assert not verify_password("wrong", stored)



def test_registration_keeps_passlib_format_and_checks_full_input():
    password = "я" * 36
    stored = get_registration_password_hash(password)
    assert stored.startswith("$bcrypt-sha256$v=2,t=2b,r=12$")
    assert verify_password(password, stored)
    assert not verify_password(password + "x", stored)
    with pytest.raises(ValueError):
        get_registration_password_hash(password + "x")
