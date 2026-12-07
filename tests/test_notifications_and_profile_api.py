import uuid
import pytest
from app.extensions import db
from app.models.notification import Notification

def get_auth_token(client, email=None, password="Password123!"):
    """Helper untuk mendaftarkan dan me-login-kan user pengujian."""
    if email is None:
        email = f"user_{uuid.uuid4().hex[:8]}@test.com"
    
    register_payload = {
        "full_name": "Test Profile User",
        "email": email,
        "password": password,
        "confirm_password": password,
        "phone_number": "08123456789"
    }
    reg_res = client.post("/api/v1/auth/register", json=register_payload)
    assert reg_res.status_code == 201

    login_res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login_res.status_code == 200
    token = login_res.get_json()["data"]["access_token"]
    user_id = login_res.get_json()["data"]["user"]["id"]
    return token, user_id, email


# ============================================================================
# TEST SUITE: USER PROFILE, FCM TOKEN & LOGOUT
# ============================================================================

def test_update_profile_info(client):
    """Memverifikasi pembaruan data profil nama dan nomor telepon."""
    token, _, _ = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    update_payload = {
        "full_name": "Budi Santoso Updated",
        "phone_number": "089876543210"
    }
    response = client.put("/api/v1/auth/profile", json=update_payload, headers=headers)
    assert response.status_code == 200
    data = response.get_json()
    assert data["status"] == "success"
    assert data["data"]["full_name"] == "Budi Santoso Updated"
    assert data["data"]["phone_number"] == "089876543210"


def test_register_returns_phone_and_profile_validation(client):
    """Memverifikasi phone_number muncul saat register dan validasi PUT /profile konsisten (BE-05)."""
    email = f"profile_{uuid.uuid4().hex[:8]}@test.com"
    reg_res = client.post("/api/v1/auth/register", json={
        "full_name": "Valid User Name",
        "email": email,
        "password": "Password123!",
        "confirm_password": "Password123!",
        "phone_number": "08123456789"
    })
    assert reg_res.status_code == 201
    assert reg_res.get_json()["data"]["phone_number"] == "08123456789"

    login_res = client.post("/api/v1/auth/login", json={"email": email, "password": "Password123!"})
    token = login_res.get_json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    res_blank = client.put("/api/v1/auth/profile", json={"full_name": "   "}, headers=headers)
    assert res_blank.status_code == 400
    assert res_blank.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"

    res_short = client.put("/api/v1/auth/profile", json={"full_name": "AB"}, headers=headers)
    assert res_short.status_code == 400
    assert res_short.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"

    res_bad_phone = client.put("/api/v1/auth/profile", json={"phone_number": "not-a-phone"}, headers=headers)
    assert res_bad_phone.status_code == 400
    assert res_bad_phone.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"

    res_clear_phone = client.put("/api/v1/auth/profile", json={"phone_number": ""}, headers=headers)
    assert res_clear_phone.status_code == 200
    assert res_clear_phone.get_json()["data"]["phone_number"] is None


def test_update_password_flow(client):
    """Memverifikasi alur penggantian kata sandi (sukses, sandi lama salah, sandi baru pendek)."""
    old_pass = "OldPassword123!"
    token, _, email = get_auth_token(client, password=old_pass)
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Sandi lama salah -> 400
    wrong_payload = {
        "current_password": "WrongCurrentPassword!",
        "new_password": "NewValidPassword456!"
    }
    res_wrong = client.put("/api/v1/auth/profile", json=wrong_payload, headers=headers)
    assert res_wrong.status_code == 400
    assert res_wrong.get_json()["error_code"] == "INVALID_CREDENTIALS"

    # 2. Sandi baru kurang dari 8 karakter -> 400
    short_payload = {
        "current_password": old_pass,
        "new_password": "short"
    }
    res_short = client.put("/api/v1/auth/profile", json=short_payload, headers=headers)
    assert res_short.status_code == 400
    assert res_short.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"

    # 3. Sukses ganti kata sandi baru
    new_pass = "NewValidPassword456!"
    valid_payload = {
        "current_password": old_pass,
        "new_password": new_pass
    }
    res_valid = client.put("/api/v1/auth/profile", json=valid_payload, headers=headers)
    assert res_valid.status_code == 200

    # 3b. Token lama wajib dicabut setelah penggantian kata sandi (TOKEN_REVOKED)
    old_token_res = client.get("/api/v1/auth/me", headers=headers)
    assert old_token_res.status_code == 401
    assert old_token_res.get_json().get("error_code") == "TOKEN_REVOKED"

    # 4. Verifikasi login dengan kata sandi baru dan akses /me dengan token baru
    login_new = client.post("/api/v1/auth/login", json={"email": email, "password": new_pass})
    assert login_new.status_code == 200
    new_token = login_new.get_json()["data"]["access_token"]
    new_token_res = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_token}"})
    assert new_token_res.status_code == 200


def test_fcm_token_sync(client):
    """Memverifikasi sinkronisasi FCM token perangkat pengguna."""
    token, _, _ = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    # Sukses sinkronisasi
    res = client.post("/api/v1/auth/fcm-token", json={"fcm_token": "fcm_sample_token_xyz_123"}, headers=headers)
    assert res.status_code == 200
    assert res.get_json()["status"] == "success"

    # Gagal tanpa field fcm_token
    res_empty = client.post("/api/v1/auth/fcm-token", json={}, headers=headers)
    assert res_empty.status_code == 400
    assert res_empty.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"


def test_auth_logout(client):
    """Memverifikasi POST /api/v1/auth/logout mencabut token lama via token_version (BE-08)."""
    password = "Password123!"
    token, _, email = get_auth_token(client, password=password)
    headers = {"Authorization": f"Bearer {token}"}

    res = client.post("/api/v1/auth/logout", headers=headers)
    assert res.status_code == 200
    assert res.get_json()["status"] == "success"

    # Token lama harus ditolak karena token_version telah dinaikkan
    revoked_res = client.get("/api/v1/auth/me", headers=headers)
    assert revoked_res.status_code == 401
    revoked_json = revoked_res.get_json()
    assert revoked_json["status"] == "error"
    assert revoked_json["error_code"] == "TOKEN_REVOKED"

    # Login ulang menghasilkan token baru dengan token_version terbaru
    relogin = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert relogin.status_code == 200
    new_token = relogin.get_json()["data"]["access_token"]
    me_res = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_token}"})
    assert me_res.status_code == 200


# ============================================================================
# TEST SUITE: IN-APP NOTIFICATIONS
# ============================================================================

def test_get_notifications_and_mark_as_read(client, app):
    """
    Memverifikasi pengambilan daftar notifikasi pengguna (dengan unread_count),
    penandaan notifikasi telah dibaca, dan isolasi notifikasi antar-user.
    """
    token_a, user_a_id, _ = get_auth_token(client)
    headers_a = {"Authorization": f"Bearer {token_a}"}

    # Buat 2 notifikasi dummy untuk user A di DB
    with app.app_context():
        notif1 = Notification(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_a_id),
            title="Tren Pasar Jakarta Selatan",
            message="Harga rata-rata properti di Tebet naik 2.5%",
            type="MARKET_TREND",
            is_read=False
        )
        notif2 = Notification(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_a_id),
            title="Model Baru Diaktifkan",
            message="Model regresi v1.0.0 siap digunakan",
            type="SYSTEM",
            is_read=False
        )
        db.session.add_all([notif1, notif2])
        db.session.commit()
        notif1_id = str(notif1.id)

    # 1. Ambil notifikasi User A (1 welcome notif + 2 notif dummy = 3)
    get_res = client.get("/api/v1/notifications", headers=headers_a)
    assert get_res.status_code == 200
    data = get_res.get_json()["data"]
    assert data["unread_count"] == 3
    assert len(data["items"]) == 3
    titles = {item["title"] for item in data["items"]}
    assert {
        "Selamat Datang di HousePrice!",
        "Tren Pasar Jakarta Selatan",
        "Model Baru Diaktifkan",
    }.issubset(titles)

    # 2. Tandai notif1 sebagai telah dibaca
    read_res = client.patch(f"/api/v1/notifications/{notif1_id}/read", headers=headers_a)
    assert read_res.status_code == 200
    assert read_res.get_json()["status"] == "success"

    # 3. Verifikasi unread_count berkurang menjadi 2
    get_res_after = client.get("/api/v1/notifications", headers=headers_a)
    assert get_res_after.status_code == 200
    assert get_res_after.get_json()["data"]["unread_count"] == 2

    # 4. User B mencoba menandai notif milik User A -> 404 (RESOURCE_NOT_FOUND)
    token_b, _, _ = get_auth_token(client)
    headers_b = {"Authorization": f"Bearer {token_b}"}
    read_res_other = client.patch(f"/api/v1/notifications/{notif1_id}/read", headers=headers_b)
    assert read_res_other.status_code == 404
    assert read_res_other.get_json()["error_code"] == "RESOURCE_NOT_FOUND"


def test_notifications_unauthorized(client):
    """Memverifikasi akses notifikasi tanpa token ditolak (401)."""
    res = client.get("/api/v1/notifications")
    assert res.status_code == 401
    assert res.get_json()["status"] == "error"


def test_notifications_unread_only_and_read_all(client, app):
    """Memverifikasi filter ?unread_only=true dan endpoint PATCH /notifications/read-all (BE-03)."""
    token, user_id, _ = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    # Pengguna baru memiliki 1 notifikasi welcome; tambahkan 1 lagi
    with app.app_context():
        extra_notif = Notification(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            title="Pembaruan Dataset",
            message="Dataset properti DKI Jakarta telah diperbarui",
            type="MARKET_UPDATE",
            is_read=False,
        )
        db.session.add(extra_notif)
        db.session.commit()

    res_unread = client.get("/api/v1/notifications?unread_only=true", headers=headers)
    assert res_unread.status_code == 200
    unread_data = res_unread.get_json()["data"]
    assert unread_data["unread_count"] == 2
    assert len(unread_data["items"]) == 2

    res_read_all = client.patch("/api/v1/notifications/read-all", headers=headers)
    assert res_read_all.status_code == 200
    read_all_json = res_read_all.get_json()
    assert read_all_json["status"] == "success"
    assert read_all_json["data"]["updated_count"] == 2

    res_unread_after = client.get("/api/v1/notifications?unread_only=true", headers=headers)
    assert res_unread_after.status_code == 200
    assert res_unread_after.get_json()["data"]["unread_count"] == 0
    assert res_unread_after.get_json()["data"]["items"] == []

    res_all_after = client.get("/api/v1/notifications", headers=headers)
    assert res_all_after.status_code == 200
    all_items = res_all_after.get_json()["data"]["items"]
    assert len(all_items) == 2
    assert all(item["is_read"] is True for item in all_items)


# ============================================================================
# TEST SUITE: FCM PUSH DISPATCH
# ============================================================================

def test_fcm_dispatch_on_user_notification_and_stale_cleanup(client, app, monkeypatch):
    """Memverifikasi dispatch FCM ke satu user dan pembersihan token usang (UnregisteredError)."""
    from app.models.user import User
    from app.services.fcm_service import FcmPushService
    from app.services.notification_service import NotificationService

    token, user_id, _ = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    sync_res = client.post(
        "/api/v1/auth/fcm-token",
        json={"fcm_token": "device_token_user_1"},
        headers=headers,
    )
    assert sync_res.status_code == 200

    recorded_calls = []
    next_result = (True, False)

    def fake_send_to_token(*, token, title, body, data=None, force=False):
        recorded_calls.append(
            {
                "token": token,
                "title": title,
                "body": body,
                "data": data,
            }
        )
        return next_result

    monkeypatch.setattr(FcmPushService, "send_to_token", staticmethod(fake_send_to_token))

    with app.app_context():
        ok = NotificationService.safe_create_notification(
            user_id=uuid.UUID(user_id),
            title="Estimasi Selesai",
            message="Estimasi harga rumah untuk Tebet telah selesai.",
            notif_type="SYSTEM",
        )
        assert ok is True
        assert len(recorded_calls) == 1
        assert recorded_calls[0]["token"] == "device_token_user_1"
        assert recorded_calls[0]["title"] == "Estimasi Selesai"
        assert recorded_calls[0]["data"]["type"] == "SYSTEM"
        assert recorded_calls[0]["data"]["route"] == "/notification"

        user_after_ok = db.session.get(User, uuid.UUID(user_id))
        assert user_after_ok.fcm_token == "device_token_user_1"

        next_result = (False, True)
        ok_second = NotificationService.safe_create_notification(
            user_id=uuid.UUID(user_id),
            title="Update Kedua",
            message="Pengujian pembersihan token FCM yang sudah usang.",
            notif_type="MARKET_UPDATE",
        )
        assert ok_second is True
        db.session.expire_all()
        user_after_stale = db.session.get(User, uuid.UUID(user_id))
        assert user_after_stale.fcm_token is None


def test_fcm_dispatch_on_broadcast_notification(client, app, monkeypatch):
    """Memverifikasi multicast broadcast FCM hanya ke user aktif dan membersihkan token usang."""
    from app.models.user import User
    from app.services.fcm_service import FcmPushService
    from app.services.notification_service import NotificationService

    token_ok, user_ok_id, _ = get_auth_token(client)
    token_stale, user_stale_id, _ = get_auth_token(client)
    token_inactive, user_inactive_id, _ = get_auth_token(client)

    suffix = uuid.uuid4().hex[:8]
    tok_ok = f"fcm_active_ok_{suffix}"
    tok_stale = f"fcm_active_stale_{suffix}"
    tok_inactive = f"fcm_inactive_user_{suffix}"

    assert client.post(
        "/api/v1/auth/fcm-token",
        json={"fcm_token": tok_ok},
        headers={"Authorization": f"Bearer {token_ok}"},
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/fcm-token",
        json={"fcm_token": tok_stale},
        headers={"Authorization": f"Bearer {token_stale}"},
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/fcm-token",
        json={"fcm_token": tok_inactive},
        headers={"Authorization": f"Bearer {token_inactive}"},
    ).status_code == 200

    with app.app_context():
        inactive_user = db.session.get(User, uuid.UUID(user_inactive_id))
        inactive_user.is_active = False
        db.session.commit()

    multicast_calls = []

    def fake_send_to_tokens(*, tokens, title, body, data=None, force=False):
        multicast_calls.append(
            {
                "tokens": list(tokens),
                "title": title,
                "body": body,
                "data": data,
            }
        )
        return {
            "sent": 1,
            "failed": 1,
            "unregistered_tokens": [tok_stale],
        }

    monkeypatch.setattr(FcmPushService, "send_to_tokens", staticmethod(fake_send_to_tokens))

    with app.app_context():
        count = NotificationService.safe_broadcast_notification(
            title="Pembaruan Pasar Properti",
            message="Indeks harga rumah DKI Jakarta Q4 telah diperbarui.",
            notif_type="MARKET_TREND",
        )
        assert count >= 2
        assert len(multicast_calls) == 1
        sent_tokens = set(multicast_calls[0]["tokens"])
        assert {tok_ok, tok_stale}.issubset(sent_tokens)
        assert tok_inactive not in sent_tokens
        assert multicast_calls[0]["data"]["type"] == "MARKET_TREND"
        assert multicast_calls[0]["data"]["route"] == "/notification"

        db.session.expire_all()
        assert db.session.get(User, uuid.UUID(user_ok_id)).fcm_token == tok_ok
        assert db.session.get(User, uuid.UUID(user_stale_id)).fcm_token is None


