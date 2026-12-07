import re
import logging
from flask import Blueprint, request, jsonify, current_app
from app.extensions import db, bcrypt
from app.models.user import User
from app.utils.jwt_helper import generate_access_token
from app.middlewares.auth_guard import token_required
from app.middlewares.rate_limit import rate_limit
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)
auth_bp = Blueprint("auth", __name__)

def _normalize_phone_number(raw_phone):
    """Menormalisasi dan memvalidasi nomor telepon opsional (maks. 20 karakter)."""
    if raw_phone is None:
        return None, None
    if not isinstance(raw_phone, str):
        return None, "Format 'phone_number' harus berupa teks string"
    cleaned = raw_phone.strip()
    if not cleaned:
        return None, None
    if len(cleaned) > 20:
        return None, "Nomor telepon maksimal 20 karakter"
    if not re.match(r"^[0-9+\-\s()]+$", cleaned):
        return None, "Format nomor telepon hanya boleh berisi angka atau simbol +, -, (), spasi"
    return cleaned, None


def _validate_optional_fcm_token(raw_token):
    """Memvalidasi fcm_token opsional agar bertipe string dan maksimal 512 karakter."""
    if raw_token is None:
        return None, None
    if not isinstance(raw_token, str):
        return None, "Format 'fcm_token' harus berupa teks string"
    cleaned = raw_token.strip()
    if not cleaned:
        return None, None
    if len(cleaned) > 512:
        return None, "Panjang 'fcm_token' maksimal 512 karakter"
    return cleaned, None


@auth_bp.route("/register", methods=["POST"])
@rate_limit(limit=10, window_seconds=3600, key_prefix="auth_register", methods=("POST",))
def register():
    raw_data = request.get_json(silent=True)
    data = raw_data if isinstance(raw_data, dict) else {}

    raw_full_name = data.get("full_name")
    raw_email = data.get("email")
    raw_password = data.get("password")
    raw_confirm = data.get("confirm_password")

    if any(
        val is not None and not isinstance(val, str)
        for val in (raw_full_name, raw_email, raw_password, raw_confirm)
    ):
        return jsonify({
            "status": "error",
            "message": "Field full_name, email, password, dan confirm_password harus berupa teks string",
        }), 400

    full_name = (raw_full_name or "").strip()
    email = (raw_email or "").strip().lower()
    password = raw_password or ""
    confirm_password = raw_confirm or ""
    phone_number, phone_err = _normalize_phone_number(data.get("phone_number"))
    fcm_token, fcm_err = _validate_optional_fcm_token(data.get("fcm_token"))

    # Validasi input batas minimal & skema
    if not full_name or len(full_name) < 3 or len(full_name) > 100:
        return jsonify({"status": "error", "message": "Nama lengkap harus antara 3 hingga 100 karakter"}), 400
    if not email or len(email) > 100 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return jsonify({"status": "error", "message": "Format alamat email tidak valid"}), 400
    if phone_err:
        return jsonify({"status": "error", "message": phone_err}), 400
    if fcm_err:
        return jsonify({"status": "error", "message": fcm_err}), 400
    if not password or len(password) < 8:
        return jsonify({"status": "error", "message": "Kata sandi minimal 8 karakter"}), 400
    if len(password) > 72:
        return jsonify({"status": "error", "message": "Kata sandi maksimal 72 karakter"}), 400
    if not confirm_password:
        return jsonify({"status": "error", "message": "Konfirmasi kata sandi wajib diisi"}), 400
    if password != confirm_password:
        return jsonify({"status": "error", "message": "Kata sandi dan konfirmasi kata sandi tidak cocok"}), 400

    # Cek duplikasi email
    if User.query.filter_by(email=email).first():
        return jsonify({"status": "error", "message": "Email sudah terdaftar"}), 409

    # Enkripsi kata sandi menggunakan Bcrypt (12 rounds)
    hashed_password = bcrypt.generate_password_hash(password, rounds=12).decode("utf-8")

    new_user = User(
        full_name=full_name,
        email=email,
        password_hash=hashed_password,
        phone_number=phone_number,
        fcm_token=fcm_token
    )

    try:
        db.session.add(new_user)
        db.session.flush()
        welcome_title = "Selamat Datang di HousePrice!"
        welcome_message = (
            f"Halo {new_user.full_name}, akun Anda siap digunakan untuk "
            "estimasi harga rumah, cek kewajaran, dan simulasi KPR."
        )
        NotificationService.create_notification(
            user_id=new_user.id,
            title=welcome_title,
            message=welcome_message,
            notif_type="SYSTEM",
            commit=False,
        )
        db.session.commit()
        if new_user.fcm_token:
            NotificationService.dispatch_push_to_user(
                user_id=new_user.id,
                title=welcome_title,
                message=welcome_message,
                notif_type="SYSTEM",
            )
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mendaftarkan akun pengguna baru")
        return jsonify({"status": "error", "message": "Terjadi kesalahan internal saat mendaftarkan akun"}), 500

    return jsonify({
        "status": "success",
        "message": "Registrasi akun berhasil",
        "data": {
            "id": str(new_user.id),
            "full_name": new_user.full_name,
            "email": new_user.email,
            "phone_number": new_user.phone_number,
            "created_at": new_user.created_at.isoformat()
        }
    }), 201


@auth_bp.route("/login", methods=["POST"])
@rate_limit(limit=15, window_seconds=60, key_prefix="auth_login", methods=("POST",))
def login():
    raw_data = request.get_json(silent=True)
    data = raw_data if isinstance(raw_data, dict) else {}

    raw_email = data.get("email")
    raw_password = data.get("password")
    if (raw_email is not None and not isinstance(raw_email, str)) or (
        raw_password is not None and not isinstance(raw_password, str)
    ):
        return jsonify({"status": "error", "message": "Email dan kata sandi wajib berupa teks yang valid"}), 400

    email = (raw_email or "").strip().lower()
    password = raw_password or ""

    if not email or not password:
        return jsonify({"status": "error", "message": "Email dan kata sandi wajib diisi"}), 400
    if len(password) > 72:
        return jsonify({"status": "error", "message": "Email atau kata sandi salah"}), 401

    user = User.query.filter_by(email=email).first()

    # Verifikasi keberadaan akun dan kecocokan hash sandi
    if not user or not bcrypt.check_password_hash(user.password_hash, password):
        return jsonify({"status": "error", "message": "Email atau kata sandi salah"}), 401

    if not user.is_active:
        return jsonify({"status": "error", "message": "Akun Anda telah dinonaktifkan"}), 403

    # Perbarui fcm_token hanya jika valid (string <= 512 karakter)
    fcm_token, fcm_err = _validate_optional_fcm_token(data.get("fcm_token"))
    if fcm_token and not fcm_err:
        user.fcm_token = fcm_token
        db.session.commit()

    token = generate_access_token(user)
    expires_in = int(current_app.config["JWT_ACCESS_TOKEN_EXPIRES"].total_seconds())

    return jsonify({
        "status": "success",
        "message": "Login berhasil",
        "data": {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": expires_in,
            "user": {
                "id": str(user.id),
                "full_name": user.full_name,
                "email": user.email,
                "phone_number": user.phone_number
            }
        }
    }), 200


@auth_bp.route("/me", methods=["GET"])
@token_required
def get_current_user_profile(current_user):
    return jsonify({
        "status": "success",
        "message": "Profil pengguna berhasil dimuat",
        "data": {
            "id": str(current_user.id),
            "full_name": current_user.full_name,
            "email": current_user.email,
            "phone_number": current_user.phone_number,
            "created_at": current_user.created_at.isoformat()
        }
    }), 200


@auth_bp.route("/profile", methods=["PUT"], strict_slashes=False)
@token_required
def update_profile(current_user):
    payload = request.get_json(silent=True) or {}
    full_name = payload.get("full_name")
    phone_number = payload.get("phone_number")
    current_password = payload.get("current_password")
    new_password = payload.get("new_password")

    # Jika ingin mengganti kata sandi
    if "new_password" in payload and new_password is not None and new_password != "":
        if not isinstance(new_password, str):
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": "Kata sandi baru harus berupa teks string",
                "details": ["Field 'new_password' harus berupa teks string"]
            }), 400

        if not current_password or not isinstance(current_password, str):
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": "Kata sandi saat ini (current_password) wajib diisi untuk mengubah kata sandi baru",
                "details": ["Field 'current_password' tidak boleh kosong jika 'new_password' diisi"]
            }), 400

        if len(current_password) > 72 or not bcrypt.check_password_hash(current_user.password_hash, current_password):
            return jsonify({
                "status": "error",
                "error_code": "INVALID_CREDENTIALS",
                "message": "Kata sandi lama tidak sesuai",
                "details": ["Kata sandi saat ini yang Anda masukkan salah"]
            }), 400

        if len(new_password) < 8 or len(new_password) > 72:
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": "Kata sandi baru harus antara 8 hingga 72 karakter",
                "details": ["Panjang 'new_password' harus antara 8 dan 72 karakter"]
            }), 400

        current_user.password_hash = bcrypt.generate_password_hash(new_password, rounds=12).decode("utf-8")
        # Cabut seluruh token JWT lama agar perangkat sebelumnya wajib login ulang
        current_user.token_version = int(current_user.token_version or 1) + 1

    if "full_name" in payload and full_name is not None:
        if not isinstance(full_name, str):
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": "Nama lengkap harus berupa teks string",
                "details": ["Field 'full_name' harus berupa teks string"]
            }), 400
        cleaned_name = full_name.strip()
        if len(cleaned_name) < 3 or len(cleaned_name) > 100:
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": "Nama lengkap harus antara 3 hingga 100 karakter",
                "details": ["Panjang 'full_name' harus antara 3 dan 100 karakter"]
            }), 400
        current_user.full_name = cleaned_name

    if "phone_number" in payload:
        cleaned_phone, phone_err = _normalize_phone_number(phone_number)
        if phone_err:
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": phone_err,
                "details": [phone_err]
            }), 400
        current_user.phone_number = cleaned_phone

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Gagal memperbarui profil pengguna")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal memperbarui profil pengguna",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500

    return jsonify({
        "status": "success",
        "message": "Profil berhasil diperbarui",
        "data": {
            "id": str(current_user.id),
            "full_name": current_user.full_name,
            "email": current_user.email,
            "phone_number": current_user.phone_number,
            "created_at": current_user.created_at.isoformat() if current_user.created_at else None
        }
    }), 200


@auth_bp.route("/fcm-token", methods=["POST"], strict_slashes=False)
@token_required
def update_fcm_token(current_user):
    payload = request.get_json(silent=True) or {}
    fcm_token = payload.get("fcm_token")

    if not fcm_token or not isinstance(fcm_token, str) or not fcm_token.strip():
        return jsonify({
            "status": "error",
            "error_code": "INVALID_INPUT_SCHEMA",
            "message": "Field 'fcm_token' wajib diisi",
            "details": ["Token FCM tidak boleh kosong"]
        }), 400

    current_user.fcm_token = fcm_token.strip()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Gagal menyimpan token FCM pengguna")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal menyimpan token FCM",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500

    return jsonify({
        "status": "success",
        "message": "Token FCM berhasil disinkronkan"
    }), 200


@auth_bp.route("/logout", methods=["POST"], strict_slashes=False)
@token_required
def logout(current_user):
    # Cabut seluruh token aktif pengguna via token_version dan hapus token FCM
    current_user.token_version = int(current_user.token_version or 1) + 1
    current_user.fcm_token = None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mencabut sesi otentikasi saat logout")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal mencabut sesi otentikasi saat logout",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500

    return jsonify({
        "status": "success",
        "message": "Berhasil logout dari sistem"
    }), 200

