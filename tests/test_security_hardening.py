import pytest
from app.config import Config, _DEFAULT_SECRET_KEY, _DEFAULT_JWT_SECRET_KEY
from app.extensions import db
from app.middlewares.rate_limit import reset_rate_limiter
from app.models.admin import Admin
from tests.test_admin_dataset import login_admin


def test_security_headers_present(client):
    """Memverifikasi header keamanan HTTP dasar terpasang pada endpoint publik dan admin."""
    for path in ("/health", "/admin/login"):
        res = client.get(path)
        assert res.headers.get("X-Content-Type-Options") == "nosniff"
        assert res.headers.get("X-Frame-Options") == "DENY"
        assert res.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"


def test_production_secret_validation():
    """Memverifikasi Config.validate_runtime_security menolak secret lemah atau default di produksi."""
    with pytest.raises(RuntimeError):
        Config.validate_runtime_security({
            "IS_PRODUCTION": True,
            "TESTING": False,
            "SECRET_KEY": _DEFAULT_SECRET_KEY,
            "JWT_SECRET_KEY": "B" * 40,
        })

    with pytest.raises(RuntimeError):
        Config.validate_runtime_security({
            "IS_PRODUCTION": True,
            "TESTING": False,
            "SECRET_KEY": "A" * 40,
            "JWT_SECRET_KEY": _DEFAULT_JWT_SECRET_KEY,
        })

    with pytest.raises(RuntimeError):
        Config.validate_runtime_security({
            "IS_PRODUCTION": True,
            "TESTING": False,
            "SECRET_KEY": "short-key",
            "JWT_SECRET_KEY": "C" * 40,
        })

    same_secret = "D" * 40
    with pytest.raises(RuntimeError):
        Config.validate_runtime_security({
            "IS_PRODUCTION": True,
            "TESTING": False,
            "SECRET_KEY": same_secret,
            "JWT_SECRET_KEY": same_secret,
        })

    # Tidak error jika kedua secret unik dan >= 32 karakter
    Config.validate_runtime_security({
        "IS_PRODUCTION": True,
        "TESTING": False,
        "SECRET_KEY": "E" * 40,
        "JWT_SECRET_KEY": "F" * 40,
    })


def test_auth_non_string_and_long_password_rejected(client):
    """Memverifikasi input non-string dan password > 72 karakter ditolak rapi dengan HTTP 400."""
    res_bad_type = client.post("/api/v1/auth/register", json={
        "full_name": 12345,
        "email": "valid@houseprice.id",
        "password": "ValidPassword123!",
        "confirm_password": "ValidPassword123!",
    })
    assert res_bad_type.status_code == 400

    res_long_pw = client.post("/api/v1/auth/register", json={
        "full_name": "Pengguna Panjang",
        "email": "longpw@houseprice.id",
        "password": "P" * 100,
        "confirm_password": "P" * 100,
    })
    assert res_long_pw.status_code == 400

    res_login_type = client.post("/api/v1/auth/login", json={
        "email": ["invalid"],
        "password": "Password123!",
    })
    assert res_login_type.status_code == 400


def test_rate_limiter_enforces_429(app, client):
    """Memverifikasi pembatasan frekuensi permintaan mengembalikan HTTP 429 dan Retry-After."""
    app.config["FORCE_RATELIMIT_IN_TESTS"] = True
    reset_rate_limiter()
    try:
        for _ in range(15):
            res = client.post("/api/v1/auth/login", json={})
            assert res.status_code == 400

        blocked = client.post("/api/v1/auth/login", json={})
        assert blocked.status_code == 429
        assert blocked.get_json()["error_code"] == "RATE_LIMIT_EXCEEDED"
        assert "Retry-After" in blocked.headers
    finally:
        app.config["FORCE_RATELIMIT_IN_TESTS"] = False
        reset_rate_limiter()


def test_payload_too_large_returns_413(app, client):
    """Memverifikasi payload API melebihi MAX_CONTENT_LENGTH ditolak dengan HTTP 413 JSON."""
    prev_limit = app.config.get("MAX_CONTENT_LENGTH")
    app.config["MAX_CONTENT_LENGTH"] = 64
    try:
        res = client.post(
            "/api/v1/auth/login",
            json={"email": "oversized_payload_check@houseprice.id", "password": "X" * 100},
        )
        assert res.status_code == 413
        assert res.get_json()["error_code"] == "PAYLOAD_TOO_LARGE"
    finally:
        app.config["MAX_CONTENT_LENGTH"] = prev_limit


def test_deactivated_admin_session_rejected(app, client):
    """Memverifikasi sesi admin yang dinonaktifkan di DB langsung ditolak pada request berikutnya."""
    login_admin(client)
    ok_res = client.get("/admin/dashboard")
    assert ok_res.status_code == 200

    with app.app_context():
        admin = Admin.query.filter_by(username="admin_hanif").first()
        assert admin is not None
        prev_active = admin.is_active
        admin.is_active = False
        db.session.commit()

    try:
        blocked_res = client.get("/admin/dashboard", follow_redirects=False)
        assert blocked_res.status_code == 302
        assert "/admin/login" in blocked_res.headers.get("Location", "")
    finally:
        with app.app_context():
            admin = Admin.query.filter_by(username="admin_hanif").first()
            if admin:
                admin.is_active = prev_active
                db.session.commit()
